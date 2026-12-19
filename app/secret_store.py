"""Keep the Settings page's values in Google Secret Manager.

Used only when SETTINGS_SECRET is set (it is on Cloud Run). Talks to the Secret
Manager REST API with the Cloud Run service account's token from the metadata server.
"""

from __future__ import annotations

import base64
import json
import os
import time

import httpx

METADATA_TOKEN_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token"
)
API = "https://secretmanager.googleapis.com/v1"
CACHE_SECONDS = 30


class SecretStoreError(Exception):
    pass


class SecretStore:
    def __init__(self, secret_name: str) -> None:
        # secret_name: "projects/<project>/secrets/<name>"
        self.secret_name = secret_name
        self._cache: dict | None = None
        self._cache_time = 0.0
        self._token: tuple[str, float] | None = None

    @classmethod
    def from_env(cls) -> "SecretStore | None":
        name = os.getenv("SETTINGS_SECRET", "").strip()
        return cls(name) if name else None

    async def _auth(self, client: httpx.AsyncClient) -> dict:
        if not self._token or self._token[1] < time.time() + 60:
            resp = await client.get(METADATA_TOKEN_URL, headers={"Metadata-Flavor": "Google"})
            resp.raise_for_status()
            data = resp.json()
            self._token = (data["access_token"], time.time() + data.get("expires_in", 300))
        return {"Authorization": f"Bearer {self._token[0]}"}

    async def load(self) -> dict:
        if self._cache is not None and time.time() - self._cache_time < CACHE_SECONDS:
            return self._cache
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(
                f"{API}/{self.secret_name}/versions/latest:access", headers=await self._auth(client)
            )
            if resp.status_code in (404, 400, 412):
                values: dict = {}  # no version yet (or the latest was destroyed)
            else:
                if resp.status_code >= 400:
                    raise SecretStoreError(f"Could not read settings ({resp.status_code}).")
                raw = base64.b64decode(resp.json()["payload"]["data"])
                values = json.loads(raw or b"{}")
        self._cache, self._cache_time = values, time.time()
        return values

    async def save(self, values: dict) -> None:
        payload = base64.b64encode(json.dumps(values).encode()).decode()
        async with httpx.AsyncClient(timeout=10) as client:
            headers = await self._auth(client)
            old = await client.get(
                f"{API}/{self.secret_name}/versions", headers=headers, params={"filter": "state:ENABLED"}
            )
            resp = await client.post(
                f"{API}/{self.secret_name}:addVersion", headers=headers, json={"payload": {"data": payload}}
            )
            if resp.status_code >= 400:
                raise SecretStoreError(f"Could not save settings ({resp.status_code}).")
            new_name = resp.json()["name"]
            # Destroy the previous versions, so old passwords do not linger.
            if old.status_code < 400:
                for version in old.json().get("versions", []):
                    if version["name"] != new_name:
                        await client.post(f"{API}/{version['name']}:destroy", headers=headers, json={})
        self._cache, self._cache_time = values, time.time()
