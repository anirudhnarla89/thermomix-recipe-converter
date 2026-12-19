"""Offline tests: no Claude or Cookidoo calls are made."""

from __future__ import annotations

import json

import pytest
from cookidoo_api import Cookidoo
from cookidoo_api.types import CookidooInstruction
from fastapi.testclient import TestClient

from app import main
from app.converter import build_content, ImageInput
from app.cookidoo_service import SavedRecipe, to_cookidoo
from app.models import Recipe, Step, StepSettings
from app.sources import SourceError, _check_public_host, extract_recipe
from app.thermomix import render_step, settings_phrase


def st(**kw) -> StepSettings:
    base = dict(mode="standard", time_seconds=None, temperature=None, speed=None, reverse=False)
    base.update(kw)
    return StepSettings(**base)


SAMPLE = Recipe(
    name="Tomato soup",
    servings=4,
    yield_unit="portions",
    prep_time_minutes=10,
    total_time_minutes=35,
    ingredients=["100 g onions, halved", "30 g olive oil", "800 g tinned tomatoes", "500 g water"],
    steps=[
        Step(text="Place onions in mixing bowl and chop {settings}. Scrape down.", settings=st(time_seconds=5, speed="5")),
        Step(text="Add oil and sauté {settings}.", settings=st(time_seconds=180, temperature="120", speed="1")),
        Step(text="Add tomatoes and water and cook {settings}.", settings=st(time_seconds=1200, temperature="100", speed="1", reverse=True)),
        Step(text="Steam the vegetables", settings=st(time_seconds=900, temperature="varoma", speed="1")),
        Step(text="Knead {settings}.", settings=st(mode="dough", time_seconds=120)),
        Step(text="Serve hot.", settings=None),
    ],
    hints=["Freezes well."],
    conversion_notes=["1 cup = 240 ml"],
)


def test_phrases():
    assert settings_phrase(st(time_seconds=5, speed="5")) == "5 sec/speed 5"
    assert settings_phrase(st(time_seconds=90, temperature="100", reverse=True, speed="soft")) == "1 min 30 sec/100°C/reverse/speed soft"
    assert settings_phrase(st(time_seconds=1200, temperature="varoma", speed="1")) == "20 min/Varoma/speed 1"
    assert settings_phrase(st(mode="dough", time_seconds=120)) == "2 min/dough mode"
    assert settings_phrase(st(mode="turbo", time_seconds=1)) == "Turbo/1 sec"
    assert settings_phrase(None) == ""


def test_render_step_marker_and_append():
    assert render_step(SAMPLE.steps[0]) == ("Place onions in mixing bowl and chop 5 sec/speed 5. Scrape down.", "5 sec/speed 5")
    assert render_step(SAMPLE.steps[3]) == ("Steam the vegetables 15 min/Varoma/speed 1.", "15 min/Varoma/speed 1")
    assert render_step(Step(text="Stir {settings}.", settings=None)) == ("Stir.", "")


def test_cookidoo_payload_builds_with_settings():
    payload = to_cookidoo(SAMPLE, "TM6")
    assert payload.tools == ["TM6"] and payload.total_time == 2100 and payload.active_time == 600
    assert payload.unit_text == "portion"  # "portions" normalised to Cookidoo's unit
    assert payload.instructions[-1] == "Serve hot."
    # Run the library's own payload builder: it checks every settings text is in its step.
    built = Cookidoo._build_custom_recipe_payload(
        name=payload.name, ingredients=payload.ingredients, steps=payload.instructions,
        servings=payload.serving_size, active_time=payload.active_time, total_time=payload.total_time,
        hints=payload.hints, machine_types=payload.tools, unit_text=payload.unit_text, image=None,
        image_owned_by_user=False, work_status="PRIVATE", requires_annotations_check=False,
    )
    steps = built["instructions"]
    tts = steps[2]["annotations"][0]
    assert tts["type"] == "TTS"
    assert tts["data"] == {"time": 1200, "temperature": {"value": 100, "unit": "C"}, "speed": "1", "direction": "CCW"}
    text = steps[2]["text"]
    pos = tts["position"]
    assert text[pos["offset"]: pos["offset"] + pos["length"]] == "20 min/100°C/reverse/speed 1"
    assert steps[3]["annotations"][0]["data"]["temperature"] == {"value": "varoma"}
    assert steps[4]["annotations"][0]["type"] == "MODE"
    json.dumps(built)


def test_standard_without_speed_stays_plain_text():
    payload = to_cookidoo(SAMPLE.model_copy(update={"steps": [Step(text="Heat {settings}.", settings=st(time_seconds=60, temperature="50"))]}), "TM6")
    assert payload.instructions == ["Heat 1 min/50°C."]


def test_json_ld_extraction():
    html = """<html><head><title>X</title><script type="application/ld+json">
    {"@context":"https://schema.org","@graph":[{"@type":"WebPage"},{"@type":["Recipe"],
     "name":"Pancakes","recipeYield":["4"],"totalTime":"PT20M",
     "recipeIngredient":["1 cup flour","2 eggs"],
     "recipeInstructions":[{"@type":"HowToSection","name":"Batter","itemListElement":[{"@type":"HowToStep","text":"Mix <b>well</b>."}]},
                           {"@type":"HowToStep","text":"Fry."}]}]}
    </script></head><body>junk</body></html>"""
    text, how = extract_recipe(html)
    assert how == "recipe data on the page"
    assert "Title: Pancakes" in text and "- 1 cup flour" in text and "Mix well." in text and "Fry." in text and "## Batter" in text


def test_page_text_fallback_and_empty():
    body = "<p>" + "Mix flour and water. " * 10 + "</p>"
    text, how = extract_recipe(f"<html><title>Bread</title><body><nav>menu</nav><article>{body}</article></body></html>")
    assert how == "page text" and "Mix flour" in text and "menu" not in text
    with pytest.raises(SourceError):
        extract_recipe("<html><body>hi</body></html>")


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["http://127.0.0.1/x", "http://localhost:8000/", "http://10.0.0.5/", "file:///etc/passwd", "http://169.254.169.254/"])
async def test_private_links_refused(url):
    with pytest.raises(SourceError):
        await _check_public_host(url)


def test_build_content_orders_images_first():
    content = build_content(text="t", page=("https://x", "p", "page text"), images=[ImageInput("image/jpeg", "AAA")], instructions="for 6")
    assert content[0]["type"] == "image" and content[-1]["type"] == "text"
    assert "<pasted_recipe>" in content[-1]["text"] and "for 6" in content[-1]["text"] and 'url="https://x"' in content[-1]["text"]


@pytest.fixture
def client(monkeypatch):
    async def fake_convert(_client, *, model, thermomix_model, content):
        assert model == "claude-opus-5-5"
        return SAMPLE

    saved = {}

    async def fake_save(recipe, settings):
        saved["recipe"] = recipe
        return SavedRecipe(id="abc", name=recipe.name, url="https://cookidoo.co.uk/created-recipes/en-GB/abc")

    monkeypatch.setattr(main, "convert_recipe", fake_convert)
    monkeypatch.setattr(main, "save_recipe", fake_save)
    monkeypatch.setattr(main, "claude", lambda key="": None)
    monkeypatch.setattr(main, "store", None)
    monkeypatch.setattr(main, "settings", main.settings.__class__(**{**main.settings.__dict__, "anthropic_api_key": "sk-test", "app_password": ""}))
    c = TestClient(main.app)
    c.saved = saved
    return c


def test_api_flow(client):
    assert client.get("/").status_code == 200
    assert client.get("/api/status").json()["thermomix_model"] in ("TM5", "TM6", "TM7")
    assert client.post("/api/convert", data={}).status_code == 400
    r = client.post("/api/convert", data={"text": "2 cups flour, mix"}, files=[("images", ("p.jpg", b"\xff\xd8\xff", "image/jpeg"))])
    assert r.status_code == 200, r.text
    assert r.json()["recipe"]["name"] == "Tomato soup"
    assert r.json()["source_summary"] == "Converted from pasted text, 1 photo"
    bad = client.post("/api/convert", files=[("images", ("a.pdf", b"x", "application/pdf"))])
    assert bad.status_code == 400
    s = client.post("/api/save", json=r.json()["recipe"])
    assert s.status_code == 200 and s.json()["id"] == "abc"


def test_password(client, monkeypatch):
    monkeypatch.setattr(main, "settings", main.settings.__class__(**{**main.settings.__dict__, "app_password": "pw"}))
    assert client.post("/api/convert", data={"text": "x"}).status_code == 401
    assert client.post("/api/convert", data={"text": "x"}, headers={"X-App-Password": "pw"}).status_code == 200


class FakeStore:
    def __init__(self):
        self.values = {}

    async def load(self):
        return dict(self.values)

    async def save(self, values):
        self.values = dict(values)


def test_settings_page(client, monkeypatch):
    store = FakeStore()
    monkeypatch.setattr(main, "store", store)
    monkeypatch.setattr(main, "settings", main.settings.__class__(**{**main.settings.__dict__, "app_password": "pw", "anthropic_api_key": ""}))
    h = {"X-App-Password": "pw"}
    assert client.get("/api/settings").status_code == 401
    assert client.get("/api/status").json()["settings_editable"] is True
    r = client.put("/api/settings", headers=h, json={"anthropic_api_key": "sk-test", "cookidoo_email": "a@b.c",
                                                      "cookidoo_password": "p w", "cookidoo_country": "US", "cookidoo_language": "en-US", "thermomix_model": "TM7"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body == {"cookidoo_email": "a@b.c", "cookidoo_country": "us", "cookidoo_language": "en-US", "thermomix_model": "TM7",
                    "anthropic_api_key_set": True, "cookidoo_password_set": True}
    # A blank secret keeps the saved one.
    client.put("/api/settings", headers=h, json={"anthropic_api_key": "", "cookidoo_password": ""})
    assert store.values["anthropic_api_key"] == "sk-test" and store.values["cookidoo_password"] == "p w"
    assert client.put("/api/settings", headers=h, json={"thermomix_model": "TM9"}).status_code == 400
    status = client.get("/api/status").json()
    assert status["claude_configured"] and status["cookidoo_configured"] and status["thermomix_model"] == "TM7"


def test_settings_hidden_without_store(client):
    assert client.get("/api/status").json()["settings_editable"] is False


# ---------- saving: retries and error reporting ----------

import logging

from cookidoo_api import CookidooAuthException, CookidooRequestException

from app import cookidoo_service as cs


class FakeCookidoo:
    def __init__(self, refuse):
        self.refuse = refuse  # how many fills Cookidoo refuses
        self.calls = []

    async def create_custom_recipe(self, recipe):
        self.calls.append(("create", recipe))
        if self.refuse > 0:
            self.refuse -= 1
            logging.getLogger("cookidoo_api.cookidoo").debug(
                "Response from %s [%s]: %s", "https://cookidoo.co.uk/created-recipes/en-GB/STUB", 400, '{"error":"bad unit"}')
            e = CookidooRequestException("Update custom recipe failed due to request exception.")
            e.add_note("Orphaned custom recipe stub id: STUB")
            raise e
        return cs.SavedRecipe("NEW", recipe.name, "u")

    async def update_custom_recipe(self, rid, recipe):
        self.calls.append(("update", rid, recipe))
        if self.refuse > 0:
            self.refuse -= 1
            raise CookidooRequestException("Update custom recipe failed due to request exception.")
        return cs.SavedRecipe(rid, recipe.name, "u")

    async def remove_custom_recipe(self, rid):
        self.calls.append(("remove", rid))


def odd_unit_recipe():
    return SAMPLE.model_copy(update={"yield_unit": "cookies"})


@pytest.mark.anyio
async def test_save_first_try():
    fake = FakeCookidoo(refuse=0)
    created, note = await cs._create_with_fallbacks(fake, cs.save_attempts(SAMPLE, "TM6"))
    assert created.id == "NEW" and note == "" and len(fake.calls) == 1


@pytest.mark.anyio
async def test_save_falls_back_and_reuses_stub():
    fake = FakeCookidoo(refuse=2)  # refuses the full recipe and the "portion" unit version
    created, note = await cs._create_with_fallbacks(fake, cs.save_attempts(odd_unit_recipe(), "TM6"))
    assert created.id == "STUB" and "saved as text" in note
    last = fake.calls[-1][2]
    assert last.unit_text == "portion" and all(isinstance(i, str) for i in last.instructions)
    assert "20 min/100°C/reverse/speed 1" in last.instructions[2]
    assert [c[0] for c in fake.calls] == ["create", "update", "update"]


@pytest.mark.anyio
async def test_save_gives_up_keeps_named_recipe_for_manual_entry():
    fake = FakeCookidoo(refuse=9)
    with pytest.raises(cs.ContentRefused) as info:
        await cs._create_with_fallbacks(fake, cs.save_attempts(odd_unit_recipe(), "TM6"))
    assert info.value.stub_id == "STUB"
    assert all(c[0] != "remove" for c in fake.calls)  # the named recipe is kept
    assert cs._RecipeErrorCapture.last_error == '400: {"error":"bad unit"}'


def test_capture_ignores_login_requests():
    cs._RecipeErrorCapture.last_error = ""
    logging.getLogger("cookidoo_api.cookidoo").debug("Response from %s [%s]: %s", "https://ciam.example/token", 400, "access_token=secret")
    assert cs._RecipeErrorCapture.last_error == ""
