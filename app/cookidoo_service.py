"""Save a converted recipe to Cookidoo ("Created Recipes").

Uses the unofficial cookidoo-api library. Cookidoo has no official API, so this
can stop working if Vorwerk changes Cookidoo.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

import aiohttp
from cookidoo_api import (
    Cookidoo,
    CookidooAuthException,
    CookidooConfig,
    CookidooException,
    get_localization_options,
)
from cookidoo_api.types import (
    CookidooCreateCustomRecipe,
    CookidooUpdateCustomRecipe,
    CookidooInstruction,
    CookidooModeAnnotation,
    CookidooTemperatureSetting,
    CookidooTTSAnnotation,
)

from .config import Settings
from .models import Recipe, Step
from .thermomix import render_step

_LOGGER = logging.getLogger(__name__)

UNIT_ALIASES = {
    "portion": "portion", "portions": "portion", "people": "portion", "person": "portion",
    "persons": "portion", "serving": "serving", "servings": "serving",
}


class _RecipeErrorCapture(logging.Handler):
    """Keep Cookidoo's error answer to recipe requests.

    cookidoo-api only logs response bodies at debug level. This keeps the body of a
    failed request to a created-recipes address (never the login or token requests),
    so the reason can be shown and logged.
    """

    last_error: str = ""

    def emit(self, record: logging.LogRecord) -> None:
        if record.msg == "Response from %s [%s]: %s" and isinstance(record.args, tuple):
            url, status, body = record.args
            if "created-recipes" in str(url) and int(status) >= 400:
                _RecipeErrorCapture.last_error = f"{status}: {str(body)[:500]}"
                _LOGGER.warning("Cookidoo refused a recipe request (%s): %s", status, str(body)[:2000])
        # Nothing else from the library's debug output is kept or shown.


_lib_logger = logging.getLogger("cookidoo_api")
_lib_logger.addHandler(_RecipeErrorCapture())
_lib_logger.setLevel(logging.DEBUG)
_lib_logger.propagate = False  # keep the library's debug lines (tokens included) out of the logs


class SaveError(Exception):
    """Saving failed. The message is shown to the user."""


class ContentRefused(Exception):
    """Cookidoo created the recipe but refused every version of its contents."""

    def __init__(self, stub_id: str, cause: Exception) -> None:
        super().__init__(str(cause))
        self.stub_id = stub_id
        self.cause = cause


@dataclass
class SavedRecipe:
    id: str
    name: str
    url: str
    warning: str = ""
    # True when only the name was saved and the cook pastes the rest in Cookidoo.
    needs_manual_entry: bool = False


def to_instruction(step: Step) -> str | CookidooInstruction:
    """Convert one step, attaching the Thermomix settings to the settings text."""
    text, phrase = render_step(step)
    s = step.settings
    if not phrase or s is None:
        return text
    if s.mode in ("dough", "turbo"):
        annotation = CookidooModeAnnotation(slot=phrase, mode=s.mode, time=s.time_seconds)
    elif s.speed is None:
        # Cookidoo's settings need a speed; without one the settings stay as plain text.
        return text
    else:
        temperature = None
        if s.temperature:
            # Cookidoo stores temperatures as numbers, and Varoma as the word "varoma".
            value = s.temperature if s.temperature == "varoma" else int(s.temperature)
            temperature = CookidooTemperatureSetting(value=value)
        annotation = CookidooTTSAnnotation(
            slot=phrase,
            time=s.time_seconds,
            temperature=temperature,
            speed=s.speed,
            direction="CCW" if s.reverse else None,
        )
    return CookidooInstruction(text=text, annotations=[annotation])


def to_cookidoo(recipe: Recipe, thermomix_model: str) -> CookidooCreateCustomRecipe:
    total = max(recipe.total_time_minutes, 0) * 60
    active = min(max(recipe.prep_time_minutes, 0) * 60, total)
    return CookidooCreateCustomRecipe(
        name=recipe.name.strip(),
        ingredients=[i.strip() for i in recipe.ingredients if i.strip()],
        instructions=[to_instruction(s) for s in recipe.steps if s.text.strip()],
        serving_size=max(recipe.servings, 1),
        total_time=total,
        active_time=active,
        tools=[thermomix_model],
        unit_text=normalize_unit(recipe.yield_unit),
        hints=[h.strip() for h in recipe.hints if h.strip()],
    )


def normalize_unit(unit: str) -> str:
    unit = unit.strip().lower()
    return UNIT_ALIASES.get(unit, unit or "portion")


def plain_steps(recipe: Recipe) -> list[str]:
    """Steps with the settings written into the text but not attached as machine settings."""
    return [render_step(s)[0] for s in recipe.steps if s.text.strip()]


def save_attempts(recipe: Recipe, thermomix_model: str) -> list[tuple[str, CookidooCreateCustomRecipe]]:
    """The recipe as Cookidoo should get it, then simpler versions to try if it is refused."""
    full = to_cookidoo(recipe, thermomix_model)
    attempts = [("", full)]
    if full.unit_text not in ("portion", "serving"):
        full = replace(full, unit_text="portion")
        attempts.append((f'The unit "{recipe.yield_unit}" was changed to "portion".', full))
    attempts.append((
        "Cookidoo did not accept the Thermomix settings, so they were saved as text in the steps.",
        replace(full, instructions=plain_steps(recipe)),
    ))
    return attempts


def _stub_id(error: Exception) -> str | None:
    for note in getattr(error, "__notes__", []):
        if m := re.search(r"stub id: (\S+)", note):
            return m.group(1)
    return None


def _as_update(recipe: CookidooCreateCustomRecipe) -> CookidooUpdateCustomRecipe:
    return CookidooUpdateCustomRecipe(
        name=recipe.name, ingredients=recipe.ingredients, instructions=recipe.instructions,
        serving_size=recipe.serving_size, total_time=recipe.total_time, active_time=recipe.active_time,
        tools=recipe.tools, unit_text=recipe.unit_text, hints=recipe.hints,
    )


async def _create_with_fallbacks(cookidoo: Cookidoo, attempts) -> tuple[object, str]:
    """Create the recipe; if Cookidoo refuses it, fill the same recipe with simpler versions."""
    _RecipeErrorCapture.last_error = ""
    note, first = attempts[0]
    try:
        return await cookidoo.create_custom_recipe(first), note
    except CookidooAuthException:
        raise
    except CookidooException as e:
        stub = _stub_id(e)
        if stub is None:
            raise
        last: Exception = e
    for note, attempt in attempts[1:]:
        try:
            _LOGGER.info("Retrying the save with a simpler recipe: %s", note)
            return await cookidoo.update_custom_recipe(stub, _as_update(attempt)), note
        except CookidooAuthException:
            raise
        except CookidooException as e:
            last = e
    # The recipe exists with its name; keep it so the cook can paste the rest in Cookidoo.
    raise ContentRefused(stub, last)


async def _localization(settings: Settings):
    options = await get_localization_options(
        country=settings.cookidoo_country, language=settings.cookidoo_language
    )
    if not options:
        raise SaveError(
            f"Unknown Cookidoo country/language: {settings.cookidoo_country} / "
            f"{settings.cookidoo_language}. Check COOKIDOO_COUNTRY and COOKIDOO_LANGUAGE in .env."
        )
    return options[0]


def _save_token(cookidoo: Cookidoo, path: Path) -> None:
    try:
        cookidoo.save_token(path)
        os.chmod(path, 0o600)
    except (CookidooException, OSError) as e:
        _LOGGER.warning("Could not store the Cookidoo login: %s", e)


async def save_recipe(recipe: Recipe, settings: Settings) -> SavedRecipe:
    if not settings.cookidoo_configured:
        raise SaveError("Add COOKIDOO_EMAIL and COOKIDOO_PASSWORD to .env first.")
    attempts = save_attempts(recipe, settings.thermomix_model)
    cfg = CookidooConfig(
        localization=await _localization(settings),
        email=settings.cookidoo_email,
        password=settings.cookidoo_password,
    )
    async with aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True)) as session:
        cookidoo = Cookidoo(session, cfg)
        try:
            # Reuse the stored login if there is one; log in again if it has expired.
            logged_in = False
            if settings.token_file.exists():
                try:
                    cookidoo.load_token(settings.token_file)
                    logged_in = True
                except CookidooException:
                    pass
            if not logged_in:
                await cookidoo.login()
            try:
                created, warning = await _create_with_fallbacks(cookidoo, attempts)
            except CookidooAuthException:
                if not logged_in:
                    raise
                await cookidoo.login()
                created, warning = await _create_with_fallbacks(cookidoo, attempts)
            _save_token(cookidoo, settings.token_file)
        except ContentRefused as e:
            _LOGGER.warning("Cookidoo refused the recipe contents (%s); kept recipe %s with its name only",
                            _RecipeErrorCapture.last_error or e.cause, e.stub_id)
            language = cfg.localization.language
            return SavedRecipe(
                id=e.stub_id,
                name=recipe.name.strip(),
                url=f"{cookidoo.api_endpoint}/created-recipes/{language}/{e.stub_id}",
                warning="Cookidoo is refusing changes to created recipes right now (its own website "
                "editor fails the same way), so only the recipe's name was saved. Your converted recipe "
                "is below: copy it, and add it in Cookidoo once their editor works again. Saving here "
                "tries the full recipe first every time, so it will work again on its own.",
                needs_manual_entry=True,
            )
        except CookidooAuthException as e:
            raise SaveError("Cookidoo rejected the login. Check COOKIDOO_EMAIL and COOKIDOO_PASSWORD.") from e
        except ValueError as e:
            raise SaveError(f"The recipe is not valid for Cookidoo: {e}") from e
        except CookidooException as e:
            _LOGGER.exception("Cookidoo save failed")
            reason = _RecipeErrorCapture.last_error or f"{e.__class__.__name__}: {e}"
            raise SaveError(f"Cookidoo did not accept the recipe. Cookidoo said: {reason}") from e
    return SavedRecipe(id=created.id, name=created.name, url=created.url, warning=warning)
