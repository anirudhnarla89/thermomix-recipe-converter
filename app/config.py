"""Settings, read from environment variables (or a .env file).

On Google Cloud, the values entered on the app's Settings page (kept in Secret
Manager, see secret_store.py) take precedence over the environment.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, replace
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

SUPPORTED_MODELS = ("TM5", "TM6", "TM7")
# Fields the Settings page can change.
EDITABLE = (
    "anthropic_api_key",
    "cookidoo_email",
    "cookidoo_password",
    "cookidoo_country",
    "cookidoo_language",
    "thermomix_model",
)
SECRET_FIELDS = ("anthropic_api_key", "cookidoo_password")


@dataclass(frozen=True)
class Settings:
    claude_model: str
    anthropic_api_key: str
    cookidoo_email: str
    cookidoo_password: str
    cookidoo_country: str
    cookidoo_language: str
    thermomix_model: str
    app_password: str
    token_file: Path

    @property
    def claude_configured(self) -> bool:
        # The SDK also accepts ANTHROPIC_AUTH_TOKEN or an `ant auth login` profile.
        return bool(
            self.anthropic_api_key
            or os.getenv("ANTHROPIC_AUTH_TOKEN")
            or (Path.home() / ".config" / "anthropic").exists()
        )

    @property
    def cookidoo_configured(self) -> bool:
        return bool(self.cookidoo_email and self.cookidoo_password)

    def with_overrides(self, values: dict) -> "Settings":
        clean = {k: str(v).strip() for k, v in values.items() if k in EDITABLE and v is not None}
        if "cookidoo_password" in values and values["cookidoo_password"] is not None:
            clean["cookidoo_password"] = str(values["cookidoo_password"])  # keep spaces
        if "cookidoo_country" in clean:
            clean["cookidoo_country"] = clean["cookidoo_country"].lower()
        if clean.get("thermomix_model", "").upper() in SUPPORTED_MODELS:
            clean["thermomix_model"] = clean["thermomix_model"].upper()
        else:
            clean.pop("thermomix_model", None)
        return replace(self, **clean)


def load_settings() -> Settings:
    model = os.getenv("THERMOMIX_MODEL", "TM6").strip().upper()
    if model not in SUPPORTED_MODELS:
        model = "TM6"
    token_dir = Path(os.getenv("TOKEN_DIR", str(BASE_DIR)))
    return Settings(
        claude_model=os.getenv("CLAUDE_MODEL", "claude-opus-5-5").strip(),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY", "").strip(),
        cookidoo_email=os.getenv("COOKIDOO_EMAIL", "").strip(),
        cookidoo_password=os.getenv("COOKIDOO_PASSWORD", ""),
        cookidoo_country=os.getenv("COOKIDOO_COUNTRY", "gb").strip().lower(),
        cookidoo_language=os.getenv("COOKIDOO_LANGUAGE", "en-GB").strip(),
        thermomix_model=model,
        app_password=os.getenv("APP_PASSWORD", ""),
        token_file=token_dir / ".cookidoo_token.json",
    )
