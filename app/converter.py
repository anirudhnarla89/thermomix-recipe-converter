"""Ask Claude to turn a recipe (text, web page, photos) into a Thermomix recipe."""

from __future__ import annotations

from dataclasses import dataclass

import anthropic

from .models import Recipe

SYSTEM_PROMPT = """You convert recipes into Thermomix {model} recipes, written the way Cookidoo \
recipes are written. The cook will check your result on screen, then save it to their Cookidoo \
account as a Created Recipe and cook from it on the machine.

Language: write everything in English, translating the source if needed.

Measurements: always use the metric system. Convert cups, ounces, pounds, fluid ounces, sticks of \
butter, tablespoons, teaspoons, inches and °F into grams, millilitres, centimetres and °C. Prefer \
grams, even for liquids where that is natural, because the Thermomix weighs ingredients in the \
bowl. Convert by ingredient density, not by volume alone (a cup of flour is about 125 g, a cup of \
sugar about 200 g). Round to practical amounts. Whole items stay counted, with a weight when it \
helps ("1 onion (approx. 100 g), halved"). "Pinch" and "to taste" can stay. Oven temperatures go \
in °C. Mention any conversion you are unsure of in conversion_notes.

Thermomix method:
- Do as much as possible in the mixing bowl, in an order that avoids washing it between steps \
(dry chopping or grating first, then wet work).
- Start steps with the amount being added, e.g. "Place 30 g olive oil in mixing bowl and \
sauté {{settings}}." Every ingredient in the list appears in a step.
- Use settings the way Cookidoo recipes do. Typical examples: chop onion or garlic 3-5 sec / \
speed 5; grate hard cheese 10-15 sec / speed 10; sauté 3-5 min / 120°C / speed 1; simmer sauces \
at 100°C / speed 1-2; stir chunky food or cook risotto with reverse at speed soft or 1 so it is \
not chopped; blend soup gradually to speed 10 for about 1 min; melt chocolate or butter at \
50-60°C / speed 2; steam with the Varoma at "varoma" temperature; knead with dough mode; whip \
cream or egg whites with the butterfly whisk at speed 3.5-4 (never above 4 with the whisk).
- Mention accessories when needed: butterfly whisk, simmering basket, Varoma, spatula, measuring \
cup on or off the lid.
- Keep within the 2.2 litre bowl (about 2 litres for hot liquids). If the original is too large, \
scale it to fit and say so in conversion_notes.
- Steps done away from the machine (oven, frying pan, resting, serving) have settings null.
- In each step with settings, put the literal marker {{settings}} where the settings belong. \
Do not write the settings out in the text yourself; they are generated from the settings field.
- One step per machine run, so each step has at most one set of settings.

Use servings, times and hints from the source when they are given; otherwise estimate them \
sensibly. If the input is not a recipe, or too unclear to convert, still return your best attempt \
and explain the problem in conversion_notes."""


class ConversionError(Exception):
    """The conversion failed. The message is shown to the user."""


@dataclass
class ImageInput:
    media_type: str
    data_base64: str


def build_content(
    *,
    text: str | None,
    page: tuple[str, str, str] | None,
    images: list[ImageInput],
    instructions: str | None,
) -> list[dict]:
    """Build the message content. page is (url, extracted text, how it was found)."""
    content: list[dict] = []
    for image in images:
        content.append(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": image.media_type, "data": image.data_base64},
            }
        )
    parts: list[str] = []
    if images:
        parts.append(
            f"The {'photo above shows' if len(images) == 1 else f'{len(images)} photos above show'} "
            "the recipe (possibly several pages of it)."
        )
    if page:
        url, page_text, how = page
        parts.append(f"<web_page url=\"{url}\" extracted_from=\"{how}\">\n{page_text}\n</web_page>")
    if text:
        parts.append(f"<pasted_recipe>\n{text}\n</pasted_recipe>")
    if instructions:
        parts.append(f"The cook's own requests for this conversion: {instructions}")
    parts.append("Convert this recipe into a Thermomix recipe.")
    content.append({"type": "text", "text": "\n\n".join(parts)})
    return content


async def convert_recipe(
    client: anthropic.AsyncAnthropic,
    *,
    model: str,
    thermomix_model: str,
    content: list[dict],
) -> Recipe:
    try:
        response = await client.beta.messages.parse(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT.format(model=thermomix_model),
            messages=[{"role": "user", "content": content}],
            output_format=Recipe,
            output_config={"effort": "medium"},
            # If Claude's safety checks decline a request, retry it on a fallback model.
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
    except anthropic.AuthenticationError as e:
        raise ConversionError("The Claude API key was rejected. Check ANTHROPIC_API_KEY in .env.") from e
    except anthropic.PermissionDeniedError as e:
        raise ConversionError("This Claude API key is not allowed to use this model.") from e
    except anthropic.RateLimitError as e:
        raise ConversionError("Claude is busy or your usage limit was reached. Try again shortly.") from e
    except anthropic.BadRequestError as e:
        raise ConversionError(f"Claude could not process this input: {e.message}") from e
    except anthropic.APIStatusError as e:
        raise ConversionError(f"Claude returned an error ({e.status_code}). Try again.") from e
    except anthropic.APIConnectionError as e:
        raise ConversionError("Could not reach Claude. Check the internet connection.") from e

    if response.stop_reason == "refusal":
        raise ConversionError("Claude declined to convert this input.")
    if response.stop_reason == "max_tokens":
        raise ConversionError("The recipe was too long to convert in one go. Try a shorter one.")
    recipe = response.parsed_output
    if recipe is None:
        raise ConversionError("Claude's answer could not be read. Try again.")
    return recipe
