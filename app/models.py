"""The recipe format the converter produces and the page edits."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

SETTINGS_MARKER = "{settings}"

Speed = Literal[
    "soft", "0.5", "1", "1.5", "2", "2.5", "3", "3.5", "4", "4.5", "5",
    "5.5", "6", "6.5", "7", "7.5", "8", "8.5", "9", "9.5", "10",
]
Temperature = Literal[
    "37", "40", "45", "50", "55", "60", "65", "70", "75", "80", "85", "90",
    "95", "98", "100", "105", "110", "115", "120", "varoma",
]
Mode = Literal["standard", "dough", "turbo"]


class StepSettings(BaseModel):
    """Thermomix settings for one step (what you would set on the machine)."""

    mode: Mode = Field(
        description='"standard" for time/temperature/speed, "dough" for dough (kneading) mode, '
        '"turbo" for turbo pulses.'
    )
    time_seconds: int | None = Field(
        description="Duration in seconds. For turbo, the length of one pulse (usually 1 or 2)."
    )
    temperature: Temperature | None = Field(
        description='Temperature in °C, or "varoma" for steaming. Null for no heating. '
        "Standard mode only."
    )
    speed: Speed | None = Field(description="Blade speed. Standard mode only.")
    reverse: bool = Field(
        description="Reverse blade rotation (protects food from being chopped). Standard mode only."
    )


class Step(BaseModel):
    text: str = Field(
        description="The instruction. If the step has settings, put the literal marker "
        "{settings} exactly where the settings belong, e.g. "
        '"Add onion and chop {settings}. Scrape down the sides of the bowl."'
    )
    settings: StepSettings | None = Field(
        description="Thermomix settings for this step, or null for steps done without the machine "
        "running (weighing, transferring, baking in the oven, serving)."
    )


class Recipe(BaseModel):
    name: str
    servings: int = Field(description="How many portions or pieces the recipe makes.")
    yield_unit: str = Field(
        description='Singular unit for servings, as Cookidoo uses it: "portion" in most cases, '
        '"serving" if the source says servings.'
    )
    prep_time_minutes: int = Field(description="Hands-on (active) time in minutes.")
    total_time_minutes: int = Field(
        description="Total time in minutes including cooking, baking and resting."
    )
    ingredients: list[str] = Field(
        description='One ingredient per line, metric quantity first, e.g. "200 g onions, halved".'
    )
    steps: list[Step]
    hints: list[str] = Field(
        description="Useful tips saved with the recipe (variations, storage, serving)."
    )
    conversion_notes: list[str] = Field(
        description="Notes for the cook about the conversion: assumptions, anything uncertain, "
        "quantities scaled to fit the mixing bowl, units that could not be converted exactly. "
        "These are shown before saving, not saved."
    )


class ConvertResponse(BaseModel):
    recipe: Recipe
    source_summary: str
