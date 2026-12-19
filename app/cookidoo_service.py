"""Save a converted recipe to Cookidoo ("Created Recipes").

Uses the unofficial cookidoo-api library. Cookidoo has no official API, so this
can stop working if Vorwerk changes Cookidoo.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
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
    CookidooInstruction,
    CookidooModeAnnotation,
    CookidooTemperatureSetting,
    CookidooTTSAnnotation,
)

from .config import Settings
from .models import Recipe, Step
from .thermomix import render_step

_LOGGER = logging.getLogger(__name__)


class SaveError(Exception):
    """Saving failed. The message is shown to the user."""


@dataclass
class SavedRecipe:
    id: str
    name: str
    url: str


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
        annotation = CookidooTTSAnnotation(
            slot=phrase,
            time=s.time_seconds,
            temperature=CookidooTemperatureSetting(value=s.temperature) if s.temperature else None,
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
        unit_text=recipe.yield_unit.strip() or "portion",
        hints=[h.strip() for h in recipe.hints if h.strip()],
    )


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
    payload = to_cookidoo(recipe, settings.thermomix_model)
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
                created = await cookidoo.create_custom_recipe(payload)
            except CookidooAuthException:
                if not logged_in:
                    raise
                await cookidoo.login()
                created = await cookidoo.create_custom_recipe(payload)
            _save_token(cookidoo, settings.token_file)
        except CookidooAuthException as e:
            raise SaveError("Cookidoo rejected the login. Check COOKIDOO_EMAIL and COOKIDOO_PASSWORD.") from e
        except ValueError as e:
            raise SaveError(f"The recipe is not valid for Cookidoo: {e}") from e
        except CookidooException as e:
            notes = " ".join(getattr(e, "__notes__", []))
            _LOGGER.exception("Cookidoo save failed")
            raise SaveError(
                f"Cookidoo did not accept the recipe ({e.__class__.__name__}: {e}). {notes}".strip()
            ) from e
    return SavedRecipe(id=created.id, name=created.name, url=created.url)
