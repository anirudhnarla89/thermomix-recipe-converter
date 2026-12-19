"""Web app: turn any recipe into a Thermomix recipe and save it to Cookidoo."""

from __future__ import annotations

import base64
import logging
import os
import secrets
from typing import Annotated

import anthropic
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from .config import BASE_DIR, EDITABLE, SECRET_FIELDS, Settings, load_settings
from .converter import ConversionError, ImageInput, build_content, convert_recipe
from .cookidoo_service import SaveError, save_recipe
from .models import ConvertResponse, Recipe
from .secret_store import SecretStore, SecretStoreError
from .sources import SourceError, recipe_from_url

logging.basicConfig(level=logging.INFO)

settings = load_settings()
store = SecretStore.from_env()
app = FastAPI(title="Thermomix Recipe Converter")
STATIC = BASE_DIR / "static"
app.mount("/static", StaticFiles(directory=STATIC), name="static")

IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}
MAX_IMAGES = 6
MAX_IMAGE_BYTES = 3_700_000  # Claude accepts up to 5 MB per image once base64-encoded
MAX_TEXT = 100_000

_claude: tuple[str, anthropic.AsyncAnthropic] | None = None


def claude(api_key: str = "") -> anthropic.AsyncAnthropic:
    """One client per API key; without a key the SDK finds credentials itself."""
    global _claude
    if _claude is None or _claude[0] != api_key:
        _claude = (api_key, anthropic.AsyncAnthropic(api_key=api_key) if api_key else anthropic.AsyncAnthropic())
    return _claude[1]


async def current_settings() -> Settings:
    """Environment settings, plus whatever was saved on the Settings page."""
    if store is None:
        return settings
    try:
        return settings.with_overrides(await store.load())
    except Exception as e:  # noqa: BLE001 - fall back to the environment, but log why
        logging.getLogger(__name__).warning("Could not load saved settings: %s", e)
        return settings


def check_password(x_app_password: Annotated[str | None, Header()] = None) -> None:
    if settings.app_password and not secrets.compare_digest(
        (x_app_password or "").encode(), settings.app_password.encode()
    ):
        raise HTTPException(status_code=401, detail="Wrong or missing app password.")


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html")


@app.get("/manifest.webmanifest", include_in_schema=False)
async def manifest() -> FileResponse:
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


@app.get("/sw.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    return FileResponse(STATIC / "sw.js", media_type="text/javascript")


# Recipes published for Cookidoo to import, by unguessable token (kept in memory only).
PUBLISHED: dict[str, Recipe] = {}
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")


@app.get("/r/{token}", include_in_schema=False)
async def published_recipe(token: str) -> HTMLResponse:
    from .publish import recipe_page

    recipe = PUBLISHED.get(token)
    if recipe is None:
        raise HTTPException(404, "Not found")
    return HTMLResponse(recipe_page(recipe))


@app.get("/api/status")
async def status() -> dict:
    cur = await current_settings()
    return {
        "claude_configured": cur.claude_configured,
        "cookidoo_configured": cur.cookidoo_configured,
        "thermomix_model": cur.thermomix_model,
        "cookidoo_country": cur.cookidoo_country,
        "cookidoo_language": cur.cookidoo_language,
        "password_required": bool(settings.app_password),
        # The Settings page works only where values can be stored, and only behind a password.
        "settings_editable": store is not None and bool(settings.app_password),
    }


@app.get("/api/settings", dependencies=[Depends(check_password)])
async def get_settings() -> dict:
    if store is None or not settings.app_password:
        raise HTTPException(404, "Settings are edited in the .env file here.")
    cur = await current_settings()
    out = {k: getattr(cur, k) for k in EDITABLE if k not in SECRET_FIELDS}
    out.update({f"{k}_set": bool(getattr(cur, k)) for k in SECRET_FIELDS})
    return out


@app.put("/api/settings", dependencies=[Depends(check_password)])
async def put_settings(values: dict) -> dict:
    if store is None or not settings.app_password:
        raise HTTPException(404, "Settings are edited in the .env file here.")
    try:
        saved = dict(await store.load())
        for key in EDITABLE:
            value = values.get(key)
            if value is None or (key in SECRET_FIELDS and value == ""):
                continue  # blank secret field: keep the saved one
            saved[key] = value
        if saved.get("thermomix_model", "TM6") not in ("TM5", "TM6", "TM7"):
            raise HTTPException(400, "Thermomix model must be TM5, TM6 or TM7.")
        await store.save(saved)
    except SecretStoreError as e:
        raise HTTPException(502, str(e)) from e
    if values.get("cookidoo_email") or values.get("cookidoo_password"):
        settings.token_file.unlink(missing_ok=True)  # sign in again with the new login
    return await get_settings()


@app.post("/api/check-password", dependencies=[Depends(check_password)])
async def password_ok() -> dict:
    return {"ok": True}


@app.post("/api/convert", dependencies=[Depends(check_password)])
async def convert(
    text: Annotated[str, Form()] = "",
    url: Annotated[str, Form()] = "",
    instructions: Annotated[str, Form()] = "",
    images: Annotated[list[UploadFile], File()] = [],
) -> ConvertResponse:
    text, url, instructions = text.strip(), url.strip(), instructions.strip()
    images = [i for i in images if i.filename]
    if not (text or url or images):
        raise HTTPException(400, "Paste a recipe, a link or add a photo first.")
    if len(text) > MAX_TEXT:
        raise HTTPException(400, "That text is too long. Paste just the recipe.")
    if len(images) > MAX_IMAGES:
        raise HTTPException(400, f"Add at most {MAX_IMAGES} photos.")

    image_inputs: list[ImageInput] = []
    for upload in images:
        if upload.content_type not in IMAGE_TYPES:
            raise HTTPException(400, f"{upload.filename}: use a JPEG, PNG, WebP or GIF photo.")
        data = await upload.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise HTTPException(400, f"{upload.filename} is too large (max 3.7 MB).")
        image_inputs.append(ImageInput(upload.content_type, base64.standard_b64encode(data).decode()))

    sources: list[str] = []
    page = None
    if url:
        try:
            page_text, how = await recipe_from_url(url)
        except SourceError as e:
            raise HTTPException(422, str(e)) from e
        page = (url, page_text, how)
        sources.append(f"link ({how})")
    if text:
        sources.append("pasted text")
    if image_inputs:
        sources.append(f"{len(image_inputs)} photo{'s' if len(image_inputs) > 1 else ''}")

    cur = await current_settings()
    if not cur.claude_configured:
        raise HTTPException(400, "Add a Claude API key first (Settings).")
    content = build_content(text=text, page=page, images=image_inputs, instructions=instructions)
    try:
        recipe = await convert_recipe(
            claude(cur.anthropic_api_key),
            model=cur.claude_model,
            thermomix_model=cur.thermomix_model,
            content=content,
        )
    except ConversionError as e:
        raise HTTPException(502, str(e)) from e
    return ConvertResponse(recipe=recipe, source_summary="Converted from " + ", ".join(sources))


@app.post("/api/save", dependencies=[Depends(check_password)])
async def save(recipe: Recipe) -> dict:
    if not recipe.name.strip() or not recipe.ingredients or not recipe.steps:
        raise HTTPException(400, "The recipe needs a name, ingredients and steps.")
    try:
        saved = await save_recipe(recipe, await current_settings())
    except SaveError as e:
        raise HTTPException(502, str(e)) from e
    return {"id": saved.id, "name": saved.name, "url": saved.url, "warning": saved.warning,
            "needs_manual_entry": saved.needs_manual_entry}


@app.post("/api/diagnose-cookidoo", dependencies=[Depends(check_password)])
async def diagnose_cookidoo(mode: str = "", page: str = "") -> dict:
    """Troubleshooting: find which part of a recipe Cookidoo refuses."""
    from . import diagnose

    cur = await current_settings()
    if not cur.cookidoo_configured:
        raise HTTPException(400, "Add your Cookidoo login first (Settings).")
    try:
        if mode == "mine":
            return await diagnose.run_mine_probe(cur)
        if mode == "webxhr":
            return await diagnose.run_web_xhr_probe(cur)
        if mode == "webjs":
            return await diagnose.run_web_editor_probe(cur)
        if mode == "web":
            return await diagnose.run_web_probe(cur)
        if mode == "import" and page.startswith("https://"):
            return await diagnose.run_import_probe(cur, page)
        if mode == "import":
            token = secrets.token_urlsafe(24)
            PUBLISHED[token] = diagnose.SAMPLE
            try:
                return await diagnose.run_import_probe(cur, f"{PUBLIC_URL}/r/{token}")
            finally:
                PUBLISHED.pop(token, None)
        runner = {"account": diagnose.run_account, "probe": diagnose.run_probe}.get(mode, diagnose.run)
        return await runner(cur)
    except Exception as e:  # noqa: BLE001 - report what happened
        logging.getLogger(__name__).exception("Cookidoo diagnostics failed")
        raise HTTPException(502, f"Diagnostics failed: {e.__class__.__name__}: {e}") from e
