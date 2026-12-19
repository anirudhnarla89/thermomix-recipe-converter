"""A converted recipe as a web page with schema.org Recipe data, for Cookidoo to import."""

from __future__ import annotations

import html
import json

from .models import Recipe
from .thermomix import render_step


def recipe_json_ld(recipe: Recipe) -> dict:
    return {
        "@context": "https://schema.org",
        "@type": "Recipe",
        "name": recipe.name,
        "recipeYield": f"{recipe.servings} {recipe.yield_unit}",
        "prepTime": f"PT{max(recipe.prep_time_minutes, 0)}M",
        "totalTime": f"PT{max(recipe.total_time_minutes, 0)}M",
        "recipeIngredient": recipe.ingredients,
        "recipeInstructions": [
            {"@type": "HowToStep", "text": render_step(s)[0]} for s in recipe.steps if s.text.strip()
        ],
        "description": " ".join(recipe.hints),
    }


def recipe_page(recipe: Recipe) -> str:
    data = json.dumps(recipe_json_ld(recipe), ensure_ascii=False).replace("<", "\\u003c")
    e = html.escape
    ingredients = "".join(f"<li>{e(i)}</li>" for i in recipe.ingredients)
    steps = "".join(f"<li>{e(render_step(s)[0])}</li>" for s in recipe.steps if s.text.strip())
    return (
        "<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
        f"<title>{e(recipe.name)}</title><meta name=robots content=noindex>"
        f'<script type="application/ld+json">{data}</script></head><body>'
        f"<h1>{e(recipe.name)}</h1><h2>Ingredients</h2><ul>{ingredients}</ul>"
        f"<h2>Method</h2><ol>{steps}</ol></body></html>"
    )
