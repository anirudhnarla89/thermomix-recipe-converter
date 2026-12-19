"""Turn step settings into the text Cookidoo shows, e.g. "10 min/100°C/reverse/speed 1"."""

from __future__ import annotations

from .models import SETTINGS_MARKER, Step, StepSettings


def format_time(seconds: int) -> str:
    seconds = max(0, int(seconds))
    if seconds < 60:
        return f"{seconds} sec"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min" if rest == 0 else f"{minutes} min {rest} sec"


def format_temperature(temperature: str) -> str:
    return "Varoma" if temperature == "varoma" else f"{temperature}°C"


def settings_phrase(settings: StepSettings | None) -> str:
    """The text for a step's settings. Empty when there is nothing to show."""
    if settings is None:
        return ""
    if settings.mode == "dough":
        return f"{format_time(settings.time_seconds)}/dough mode" if settings.time_seconds else "dough mode"
    if settings.mode == "turbo":
        return f"Turbo/{format_time(settings.time_seconds)}" if settings.time_seconds else "Turbo"
    parts: list[str] = []
    if settings.time_seconds:
        parts.append(format_time(settings.time_seconds))
    if settings.temperature:
        parts.append(format_temperature(settings.temperature))
    if settings.reverse:
        parts.append("reverse")
    if settings.speed:
        parts.append(f"speed {settings.speed}")
    return "/".join(parts)


def render_step(step: Step) -> tuple[str, str]:
    """Return (final step text, settings phrase inside it).

    The phrase replaces the {settings} marker. If the marker is missing, the phrase
    is added at the end of the step. Leftover markers are removed.
    """
    phrase = settings_phrase(step.settings)
    text = step.text.strip()
    if not phrase:
        return _tidy(text.replace(SETTINGS_MARKER, "")), ""
    if SETTINGS_MARKER in text:
        first, *rest = text.split(SETTINGS_MARKER)
        text = first + phrase + "".join(rest)
    elif phrase not in text:
        text = f"{text.rstrip(' .')} {phrase}."
    return _tidy(text), phrase


def _tidy(text: str) -> str:
    text = " ".join(text.split())
    for bad, good in ((" .", "."), (" ,", ","), ("..", ".")):
        text = text.replace(bad, good)
    return text.strip()
