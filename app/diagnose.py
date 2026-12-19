"""Find which part of a recipe Cookidoo refuses.

Creates one test recipe, fills it with a series of payloads from a bare minimum
up to a full Thermomix recipe, records which ones Cookidoo accepts, then deletes
the test recipe. Only used for troubleshooting.
"""

from __future__ import annotations

import copy
from http import HTTPStatus

import aiohttp
from cookidoo_api import Cookidoo, CookidooConfig, CookidooException

from .config import Settings
from .cookidoo_service import _RecipeErrorCapture, _localization, to_cookidoo
from .models import Recipe, Step, StepSettings


def _st(**kw) -> StepSettings:
    base = dict(mode="standard", time_seconds=None, temperature=None, speed=None, reverse=False)
    base.update(kw)
    return StepSettings(**base)


SAMPLE = Recipe(
    name="Test tomato soup",
    servings=4,
    yield_unit="portion",
    prep_time_minutes=10,
    total_time_minutes=35,
    ingredients=["100 g onions, halved", "30 g olive oil", "800 g tinned tomatoes", "500 g water"],
    steps=[
        Step(text="Place onions in mixing bowl and chop {settings}.", settings=_st(time_seconds=5, speed="5")),
        Step(text="Add oil and sauté {settings}.", settings=_st(time_seconds=180, temperature="120", speed="1")),
        Step(text="Add tomatoes and water and cook {settings}.",
             settings=_st(time_seconds=1200, temperature="100", speed="1", reverse=True)),
        Step(text="Knead {settings}.", settings=_st(mode="dough", time_seconds=60)),
        Step(text="Serve hot.", settings=None),
    ],
    hints=["Freezes well.", "Add basil to serve."],
    conversion_notes=[],
)

MINIMAL = {
    "name": "Test recipe (safe to delete)",
    "image": None,
    "isImageOwnedByUser": False,
    "tools": ["TM7"],
    "yield": {"value": 4, "unitText": "portion"},
    "prepTime": 1800,
    "cookTime": 1800,
    "totalTime": 3600,
    "ingredients": [{"type": "INGREDIENT", "text": "200g flour"}, {"type": "INGREDIENT", "text": "2 eggs"}],
    "instructions": [{"type": "STEP", "text": "Mix ingredients"}, {"type": "STEP", "text": "Bake at 180C"}],
    "hints": "",
    "workStatus": "PRIVATE",
    "recipeMetadata": {"requiresAnnotationsCheck": False},
}


def _variant(**changes) -> dict:
    p = copy.deepcopy(MINIMAL)
    for key, value in changes.items():
        if value is _DROP:
            p.pop(key, None)
        else:
            p[key] = value
    return p


_DROP = object()


def _full(model: str) -> dict:
    r = to_cookidoo(SAMPLE, model)
    return Cookidoo._build_custom_recipe_payload(
        name=r.name, ingredients=r.ingredients, steps=r.instructions, servings=r.serving_size,
        active_time=r.active_time, total_time=r.total_time, hints=r.hints, machine_types=r.tools,
        unit_text=r.unit_text, image=None, image_owned_by_user=False, work_status="PRIVATE",
        requires_annotations_check=False,
    )


def payloads(model: str) -> list[tuple[str, dict]]:
    full = _full(model)
    plain_steps = [{"type": "STEP", "text": s["text"]} for s in full["instructions"]]
    tts_only = [
        {**s, "annotations": [a for a in s.get("annotations", []) if a["type"] == "TTS"]}
        if s.get("annotations") else s
        for s in full["instructions"]
    ]
    return [
        ("minimal (library example)", _variant()),
        ("minimal without image fields", _variant(image=_DROP, isImageOwnedByUser=_DROP)),
        ("minimal, without recipeMetadata", _variant(recipeMetadata=_DROP)),
        (f"minimal, tools [{model}]", _variant(tools=[model])),
        ("minimal, hints text", _variant(hints="Freezes well.\nAdd basil to serve.")),
        ("minimal, real times", _variant(prepTime=600, cookTime=1500, totalTime=2100)),
        ("minimal, real ingredients", _variant(ingredients=full["ingredients"])),
        ("minimal, plain-text real steps", _variant(instructions=plain_steps)),
        ("full recipe, plain-text steps", {**full, "instructions": plain_steps}),
        ("full recipe, time/temp/speed settings only", {**full, "instructions": tts_only}),
        ("full recipe, all settings (incl. dough mode)", full),
        ('full recipe, unit "portions"', {**full, "yield": {"value": 4, "unitText": "portions"}}),
    ]


async def run(settings: Settings) -> dict:
    cfg = CookidooConfig(
        localization=await _localization(settings),
        email=settings.cookidoo_email,
        password=settings.cookidoo_password,
    )
    results: list[dict] = []
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        cookidoo = Cookidoo(session, cfg)
        await cookidoo.login()
        await cookidoo._ensure_endpoints()  # noqa: SLF001 - troubleshooting only
        create_url = cookidoo.api_endpoint / cookidoo._path("customer-recipes:recipe-create").format(  # noqa: SLF001
            **cfg.localization.__dict__
        )
        created = await cookidoo._request_json(  # noqa: SLF001
            "post", create_url, "create test recipe",
            json={"recipeName": "Test recipe (safe to delete)"},
            headers={"CONTENT-TYPE": "application/json"},
        )
        stub = created["recipeId"]
        try:
            for label, payload in payloads(settings.thermomix_model):
                _RecipeErrorCapture.last_error = ""
                try:
                    await cookidoo._patch_custom_recipe(stub, payload, "test")  # noqa: SLF001
                    results.append({"test": label, "ok": True})
                except CookidooException as e:
                    results.append({"test": label, "ok": False,
                                    "error": _RecipeErrorCapture.last_error or str(e)})
            try:
                fetched = await cookidoo.get_custom_recipe(stub)
                last_saved = {"name": fetched.name, "steps": len(fetched.instructions)}
            except CookidooException as e:
                last_saved = {"error": str(e)}
        finally:
            removed = True
            try:
                await cookidoo.remove_custom_recipe(stub)
            except CookidooException:
                removed = False
    return {"localization": cfg.localization.__dict__, "results": results,
            "after_tests": last_saved, "test_recipe_removed": removed, "status": HTTPStatus.OK}


async def run_account(settings: Settings) -> dict:
    """Second round: account, the raw shape of a new recipe, and the copy-then-edit route."""
    cfg = CookidooConfig(
        localization=await _localization(settings),
        email=settings.cookidoo_email,
        password=settings.cookidoo_password,
    )
    out: dict = {}

    async def attempt(label: str, coro):
        _RecipeErrorCapture.last_error = ""
        try:
            value = await coro
            out[label] = {"ok": True, "value": value}
        except Exception as e:  # noqa: BLE001 - troubleshooting
            out[label] = {"ok": False, "error": _RecipeErrorCapture.last_error or f"{e.__class__.__name__}: {e}"}
        return out[label]

    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        c = Cookidoo(session, cfg)
        await c.login()
        await c._ensure_endpoints()  # noqa: SLF001

        async def sub():
            s = await c.get_active_subscription()
            return None if s is None else {k: str(v) for k, v in vars(s).items()}

        await attempt("subscription", sub())

        create_url = c.api_endpoint / c._path("customer-recipes:recipe-create").format(  # noqa: SLF001
            **cfg.localization.__dict__
        )

        async def raw(method, url, **kw):
            return await c._request_json(method, url, "test", **kw)  # noqa: SLF001

        stubs: list[str] = []
        try:
            created = await attempt("create blank", raw("post", create_url, json={"recipeName": "Test recipe (safe to delete)"},
                                                    headers={"CONTENT-TYPE": "application/json"}))
            if created["ok"]:
                stub = created["value"]["recipeId"]
                stubs.append(stub)
                details = c.api_endpoint / c._path("customer-recipes:recipe-details").format(  # noqa: SLF001
                    **cfg.localization.__dict__, id=stub
                )
                got = await attempt("raw blank recipe", raw("get", details))
                if got["ok"]:
                    content = got["value"].get("recipeContent", {})
                    # Send back exactly what Cookidoo returned (only editable fields).
                    same = {k: content.get(k) for k in MINIMAL if k in content}
                    await attempt("patch blank with its own content", raw(
                        "patch", details, json=same, headers={"CONTENT-TYPE": "application/json"},
                        accepted_statuses=(HTTPStatus.OK, HTTPStatus.NO_CONTENT), parse_response=False))
                    await attempt("patch blank with name only", raw(
                        "patch", details, json={"name": "Test recipe 2 (safe to delete)"},
                        headers={"CONTENT-TYPE": "application/json"},
                        accepted_statuses=(HTTPStatus.OK, HTTPStatus.NO_CONTENT), parse_response=False))

            async def first_recipe():
                found = await c.search_recipes(query="tomato soup")
                items = getattr(found, "recipes", None) or getattr(found, "results", None) or found
                first = list(items)[0]
                return {"id": first.id, "name": first.name}

            base = await attempt("find a Cookidoo recipe to copy", first_recipe())
            if base["ok"]:
                async def copy():
                    r = await c.add_custom_recipe_from(base["value"]["id"], 4)
                    stubs.append(r.id)
                    return {"id": r.id, "name": r.name, "steps": len(r.instructions), "tools": r.tools,
                            "unit": r.unit_text}
                copied = await attempt("copy it to Created Recipes", copy())
                if copied["ok"]:
                    cid = copied["value"]["id"]
                    from cookidoo_api.types import CookidooUpdateCustomRecipe
                    await attempt("edit the copy: rename", c.update_custom_recipe(
                        cid, CookidooUpdateCustomRecipe(name="Test copy (safe to delete)")))
                    await attempt("edit the copy: replace content", c.update_custom_recipe(
                        cid, CookidooUpdateCustomRecipe(
                            name="Test copy (safe to delete)", ingredients=["200 g flour", "2 eggs"],
                            instructions=["Mix ingredients", "Bake at 180°C"], serving_size=4,
                            total_time=3600, active_time=1800, unit_text="portion", hints=[])))
        finally:
            removed = []
            for sid in stubs:
                try:
                    await c.remove_custom_recipe(sid)
                    removed.append(sid)
                except CookidooException:
                    pass
            out["removed_test_recipes"] = {"created": len(stubs), "removed": len(removed)}
    for v in out.values():  # keep the answer readable
        if isinstance(v, dict) and v.get("ok") and not isinstance(v.get("value"), (dict, str, type(None))):
            v["value"] = str(v["value"])[:300]
    return out


async def run_probe(settings: Settings) -> dict:
    """Third round: different ways of sending an edit, and creating a full recipe in one step."""
    cfg = CookidooConfig(
        localization=await _localization(settings),
        email=settings.cookidoo_email,
        password=settings.cookidoo_password,
    )
    out: dict = {}
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        c = Cookidoo(session, cfg)
        await c.login()
        await c._ensure_endpoints()  # noqa: SLF001
        loc = cfg.localization.__dict__
        create_url = c.api_endpoint / c._path("customer-recipes:recipe-create").format(**loc)  # noqa: SLF001

        def details(rid):
            return c.api_endpoint / c._path("customer-recipes:recipe-details").format(**loc, id=rid)  # noqa: SLF001

        stubs: list[str] = []

        async def call(label, method, url, body, headers=None):
            _RecipeErrorCapture.last_error = ""
            h = {"CONTENT-TYPE": "application/json", **(headers or {})}
            try:
                result = await c._request_json(  # noqa: SLF001
                    method, url, "probe", json=body, headers=h,
                    accepted_statuses=(HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.NO_CONTENT),
                )
                if isinstance(result, dict) and result.get("recipeId") and method == "post":
                    stubs.append(result["recipeId"])
                    content = result.get("recipeContent", {})
                    out[label] = {"ok": True, "saved": {k: content.get(k) for k in (
                        "name", "recipeIngredient", "recipeInstructions", "tool", "recipeYield", "prepTime", "totalTime")}}
                else:
                    out[label] = {"ok": True}
            except Exception as e:  # noqa: BLE001 - troubleshooting
                out[label] = {"ok": False, "error": _RecipeErrorCapture.last_error or f"{e.__class__.__name__}: {e}"}

        try:
            await call("create blank", "post", create_url, {"recipeName": "Probe (safe to delete)"})
            stub = stubs[0] if stubs else None
            if stub:
                d = details(stub)
                name = {"name": "Probe renamed"}
                await call("patch name, Accept-Language en-GB", "patch", d, name, {"Accept-Language": loc["language"]})
                await call("patch name, merge-patch content type", "patch", d, name,
                           {"CONTENT-TYPE": "application/merge-patch+json"})
                await call("put full minimal", "put", d, MINIMAL)
                await call("patch unknown field (shows allowed fields)", "patch", d, {"bogus": 1})
                await call("patch wrapped in recipeContent", "patch", d, {"recipeContent": name})
                await call("patch status/workStatus only", "patch", d, {"workStatus": "PRIVATE"})
            await call("create with unknown field (shows allowed fields)", "post", create_url,
                       {"recipeName": "Probe 2 (safe to delete)", "bogus": 1})
            full_create = {"recipeName": "Probe 3 (safe to delete)", **{k: v for k, v in MINIMAL.items() if k != "name"}}
            await call("create with full content", "post", create_url, full_create)
            await call("create with schema.org field names", "post", create_url, {
                "recipeName": "Probe 4 (safe to delete)",
                "recipeIngredient": ["200g flour", "2 eggs"],
                "recipeInstructions": ["Mix ingredients", "Bake at 180C"],
                "recipeYield": {"value": 4, "unitText": "portion"},
                "tool": ["TM6"],
            })
        finally:
            removed = 0
            for sid in stubs:
                try:
                    await c.remove_custom_recipe(sid)
                    removed += 1
                except CookidooException:
                    pass
            out["removed_test_recipes"] = {"created": len(stubs), "removed": removed}
    return out



async def run_import_probe(settings: Settings, page_url: str) -> dict:
    """Fourth round: can Cookidoo import a recipe from a page outside Cookidoo?"""
    cfg = CookidooConfig(
        localization=await _localization(settings),
        email=settings.cookidoo_email,
        password=settings.cookidoo_password,
    )
    out: dict = {"page": page_url}
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        c = Cookidoo(session, cfg)
        await c.login()
        await c._ensure_endpoints()  # noqa: SLF001
        create_url = c.api_endpoint / c._path("customer-recipes:recipe-create").format(  # noqa: SLF001
            **cfg.localization.__dict__
        )
        stubs: list[str] = []
        for label, body in (
            ("import from our page (recipeUrl)", {"recipeUrl": page_url, "servingSize": 4}),
            ("import from our page (url)", {"url": page_url}),
        ):
            _RecipeErrorCapture.last_error = ""
            try:
                result = await c._request_json(  # noqa: SLF001
                    "post", create_url, "probe", json=body, headers={"CONTENT-TYPE": "application/json"},
                    accepted_statuses=(HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.NO_CONTENT),
                )
                if isinstance(result, dict) and result.get("recipeId"):
                    stubs.append(result["recipeId"])
                    out[label] = {"ok": True, "saved": result.get("recipeContent")}
                else:
                    out[label] = {"ok": True, "result": str(result)[:300]}
            except Exception as e:  # noqa: BLE001 - troubleshooting
                out[label] = {"ok": False, "error": _RecipeErrorCapture.last_error or f"{e.__class__.__name__}: {e}"}
        removed = 0
        for sid in stubs:
            try:
                await c.remove_custom_recipe(sid)
                removed += 1
            except CookidooException:
                pass
        out["removed_test_recipes"] = {"created": len(stubs), "removed": removed}
    return out


async def run_web_probe(settings: Settings) -> dict:
    """Sixth round: does a recipe save when signed in the way the website signs in?"""
    from .web_session import OK, CookidooWeb, new_session

    loc = await _localization(settings)
    out: dict = {}
    async with new_session() as session:
        web = CookidooWeb(session, loc.url, loc.language)
        try:
            await web.login(settings.cookidoo_email, settings.cookidoo_password)
            out["website sign-in"] = {"ok": True}
        except Exception as e:  # noqa: BLE001 - troubleshooting
            out["website sign-in"] = {"ok": False, "error": f"{e.__class__.__name__}: {e}"}
            return out
        status, body = await web.request("post", web.recipes_path(), {"recipeName": "Probe (safe to delete)"})
        out["create"] = {"ok": status in OK, "status": status}
        if status not in OK or not isinstance(body, dict):
            out["create"]["body"] = str(body)[:300]
            return out
        rid = body["recipeId"]
        try:
            status, body = await web.request("patch", web.recipes_path(rid), _full(settings.thermomix_model))
            out["fill in full recipe"] = {"ok": status in OK, "status": status}
            if status not in OK:
                out["fill in full recipe"]["body"] = str(body)[:300]
                status, body = await web.request("patch", web.recipes_path(rid), MINIMAL)
                out["fill in minimal recipe"] = {"ok": status in OK, "status": status, "body": str(body)[:300]}
            status, body = await web.request("get", web.recipes_path(rid))
            if isinstance(body, dict):
                content = body.get("recipeContent", {})
                out["saved"] = {"name": content.get("name"),
                                "ingredients": len(content.get("recipeIngredient") or []),
                                "steps": len(content.get("recipeInstructions") or []),
                                "settings": sum(1 for s in content.get("recipeInstructions") or []
                                                if isinstance(s, dict) and s.get("annotations"))}
        finally:
            status, _ = await web.request("delete", web.recipes_path(rid))
            out["test recipe removed"] = status in OK
    return out


async def run_web_editor_probe(settings: Settings) -> dict:
    """Seventh round: read how Cookidoo's own website editor sends a recipe."""
    import re as _re
    from urllib.parse import urljoin

    from .web_session import BROWSER_HEADERS, OK, CookidooWeb, new_session

    loc = await _localization(settings)
    out: dict = {"pages": {}, "snippets": []}
    async with new_session() as session:
        web = CookidooWeb(session, loc.url, loc.language)
        await web.login(settings.cookidoo_email, settings.cookidoo_password)
        status, body = await web.request("post", web.recipes_path(), {"recipeName": "Probe (safe to delete)"})
        if status not in OK or not isinstance(body, dict):
            return {"create": status, "body": str(body)[:300]}
        rid = body["recipeId"]
        try:
            status, got = await web.request("get", web.recipes_path(rid))
            out["stored shape"] = {k: (type(v).__name__ if not isinstance(v, dict) else sorted(v))
                                   for k, v in (got or {}).items()} if isinstance(got, dict) else str(got)[:300]
            if isinstance(got, dict):
                content = got.get("recipeContent") or {}
                for label, payload in (("same content back", content),
                                       ("same content wrapped", {"recipeContent": content})):
                    s, b = await web.request("patch", web.recipes_path(rid), payload)
                    out[label] = {"status": s, "body": str(b)[:300]}

            scripts: list[str] = []
            for path in (f"/created-recipes/{loc.language}/{rid}/edit",
                         f"/created-recipes/{loc.language}/{rid}/edit/ingredients-and-preparation-steps?active=steps"):
                async with session.get(web.base + path, headers={**BROWSER_HEADERS, "Accept": "text/html"}) as r:
                    html = await r.text()
                    out["pages"][path.replace(rid, "{id}")] = {"status": r.status, "ended at": str(r.url).replace(rid, "{id}")}
                    if path.endswith("/edit"):
                        out["edit page tags"] = sorted(set(_re.findall(r"<([a-z]+-[a-z-]+)", html)))[:60]
                        out["edit page actions"] = sorted(set(
                            _re.sub(r"[0-9A-Z]{26}", "{id}", f"<{t}> {a}={v}")
                            for t, a, v in _re.findall(r'<([a-z][a-z-]*)[^>]*?\s([a-z-]+)="([^"]*created-recipes[^"]*)"', html)))[:60]
                        out["edit page forms"] = [_re.sub(r"[0-9A-Z]{26}", "{id}", f)[:400]
                                                  for f in _re.findall(r"<(?:form|core-form|core-handle-form)[^>]*>", html)][:20]
                        out["edit page links"] = sorted(set(u for u in _re.findall(r'(?:src|href)="([^"]+)"', html) if ".js" in u or "editor" in u))[:40]
                    for src in _re.findall(r'<script[^>]+src="([^"]+)"', html):
                        full = urljoin(str(r.url), src)
                        if full not in scripts:
                            scripts.append(full)
                    for m in _re.finditer(r'(?:import\(|from\s*)"([^"]+\.m?js)"', html):
                        full = urljoin(str(r.url), m.group(1))
                        if full not in scripts:
                            scripts.append(full)
            out["scripts found"] = len(scripts)
            pattern = _re.compile(r'(?:\.patch\(|recipeIngredient|instructions:|csrf|xsrf|X-Requested-With|withCredentials|setRequestHeader)', _re.I)
            seen = set()
            queue = list(scripts)
            fetched = 0
            while queue and fetched < 60 and len(out["snippets"]) < 40:
                url = queue.pop(0)
                fetched += 1
                try:
                    async with session.get(url, headers=BROWSER_HEADERS) as r:
                        js = (await r.content.read(6_000_000)).decode("utf-8", "replace")
                except Exception:  # noqa: BLE001
                    continue
                for m in _re.finditer(r'["\'`](\.{0,2}/?[\w./-]+\.m?js)["\'`]', js):
                    full = urljoin(url, m.group(1))
                    if full not in scripts and full.startswith("http") and len(scripts) < 200:
                        scripts.append(full)
                        queue.append(full)
                out.setdefault("script list", []).append(url.split("?")[0][-90:])
                if "pl-customer-recipes" not in url and "pl-core" not in url and "pl-recipe" not in url:
                    continue
                for m in pattern.finditer(js):
                    start = max(0, m.start() - 350)
                    snippet = js[start:m.end() + 600]
                    key = snippet[300:420]
                    if key in seen:
                        continue
                    seen.add(key)
                    out["snippets"].append({"file": url.rsplit("/", 1)[-1][:80], "text": snippet})
                    if len(out["snippets"]) >= 40:
                        break
            out["scripts read"] = fetched
        finally:
            status, _ = await web.request("delete", web.recipes_path(rid))
            out["test recipe removed"] = status in OK
    return out


async def run_web_xhr_probe(settings: Settings) -> dict:
    """Eighth round: send edits the way the website's editor does (XHR header, partial bodies)."""
    from .web_session import OK, CookidooWeb, new_session

    loc = await _localization(settings)
    full = _full(settings.thermomix_model)
    plain_steps = [{"type": "STEP", "text": s["text"]} for s in full["instructions"]]
    tries = [
        ("tools only", {"tools": [settings.thermomix_model]}),
        ("times + yield", {"totalTime": 3600, "prepTime": 900, "yield": {"value": 4, "unitText": "portion"}}),
        ("name only", {"name": "Probe renamed"}),
        ("ingredients only", {"ingredients": full["ingredients"]}),
        ("plain steps only", {"instructions": plain_steps}),
        ("steps with settings", {"instructions": full["instructions"]}),
        ("hints only", {"hints": full["hints"]}),
        ("full recipe", full),
    ]
    out: dict = {}
    async with new_session() as session:
        web = CookidooWeb(session, loc.url, loc.language)
        await web.login(settings.cookidoo_email, settings.cookidoo_password)
        status, body = await web.request("post", web.recipes_path(), {"recipeName": "Probe (safe to delete)"})
        if status not in OK or not isinstance(body, dict):
            return {"create": status, "body": str(body)[:300]}
        rid = body["recipeId"]
        try:
            for label, payload in tries:
                s, b = await web.request("patch", web.recipes_path(rid), payload)
                out[label] = {"ok": s in OK, "status": s} if s in OK else {"ok": False, "status": s, "body": str(b)[:250]}
            s, got = await web.request("get", web.recipes_path(rid))
            if isinstance(got, dict):
                c = got.get("recipeContent", {})
                out["saved"] = {"name": c.get("name"), "ingredients": len(c.get("recipeIngredient") or []),
                                "steps": len(c.get("recipeInstructions") or []),
                                "steps with settings": sum(1 for x in c.get("recipeInstructions") or []
                                                           if isinstance(x, dict) and x.get("annotations")),
                                "keys": sorted(c)}
        finally:
            s, _ = await web.request("delete", web.recipes_path(rid))
            out["test recipe removed"] = s in OK
    return out


async def run_mine_probe(settings: Settings) -> dict:
    """Ninth round (read only): how do recipes made on the website differ from ours?"""
    from .web_session import OK, CookidooWeb, new_session
    from cookidoo_api.const import CUSTOM_RECIPES_PATH_ACCEPT

    loc = await _localization(settings)
    out: dict = {"site": loc.url, "language": loc.language}
    async with new_session() as session:
        web = CookidooWeb(session, loc.url, loc.language)
        await web.login(settings.cookidoo_email, settings.cookidoo_password)
        headers = {"Accept": CUSTOM_RECIPES_PATH_ACCEPT, "X-Requested-With": "xmlhttprequest"}
        async with session.get(web.base + web.recipes_path(), headers=headers) as r:
            listing = await r.json(content_type=None) if r.status == 200 else None
            out["list status"] = r.status
        items = (listing or {}).get("items") or []
        out["recipe count"] = len(items)

        def shape(rec: dict) -> dict:
            c = rec.get("recipeContent") or {}
            return {"status": rec.get("status"), "workStatus": rec.get("workStatus"),
                    "top keys": sorted(rec), "content keys": sorted(c),
                    "ingredients": len(c.get("recipeIngredient") or []),
                    "steps": len(c.get("recipeInstructions") or []),
                    "createdAt": rec.get("createdAt"), "modifiedAt": rec.get("modifiedAt"),
                    "language": c.get("inLanguage") or rec.get("locale") or rec.get("language")}

        out["recipes"] = [shape(x) for x in items[:15]]
        status, body = await web.request("post", web.recipes_path(), {"recipeName": "Probe (safe to delete)"})
        if status in OK and isinstance(body, dict):
            rid = body["recipeId"]
            try:
                s, got = await web.request("get", web.recipes_path(rid))
                out["new probe recipe"] = shape(got) if isinstance(got, dict) else str(got)[:200]
                if isinstance(got, dict):
                    out["new probe raw (no ids)"] = {k: v for k, v in got.items() if k not in ("recipeId", "authorId")}
            finally:
                s, _ = await web.request("delete", web.recipes_path(rid))
                out["test recipe removed"] = s in OK
    return out
