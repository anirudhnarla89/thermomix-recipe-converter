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
