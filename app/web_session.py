"""Sign in to Cookidoo the way its website does, and call its API with the website's cookies.

The library signs in as the mobile app, and Cookidoo currently refuses recipe edits from
that sign-in. The website signs in through its own OAuth2 proxy, which leaves session
cookies on cookidoo.<tld>; the website's recipe editor works with those.
See https://github.com/miaucl/cookidoo-api/blob/master/docs/browser-login-flow/README.md
"""

from __future__ import annotations

import re
from http import HTTPStatus
from urllib.parse import quote, urlparse

import aiohttp

CIAM_LOGIN_URL = "https://ciam.prod.cookidoo.vorwerk-digital.com/login-srv/login"
BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-GB,en;q=0.9",
}
REQUEST_ID = re.compile(r'name="requestId"\s+value="([^"]+)"|value="([^"]+)"\s+name="requestId"')


class WebLoginError(Exception):
    pass


class CookidooWeb:
    """A signed-in website session for one Cookidoo site (e.g. cookidoo.co.uk, en-GB)."""

    def __init__(self, session: aiohttp.ClientSession, site_url: str, language: str) -> None:
        parsed = urlparse(site_url)
        self.base = f"{parsed.scheme}://{parsed.netloc}"
        self.language = language
        self.session = session

    async def login(self, email: str, password: str) -> None:
        start = (
            f"{self.base}/profile/{self.language}/login?redirectAfterLogin="
            + quote(f"/foundation/{self.language}", safe="")
        )
        async with self.session.get(start, headers=BROWSER_HEADERS) as r:
            page = await r.text()
        m = REQUEST_ID.search(page)
        if not m:
            raise WebLoginError("Could not find Cookidoo's login form.")
        request_id = m.group(1) or m.group(2)
        async with self.session.post(
            CIAM_LOGIN_URL,
            data={"requestId": request_id, "username": email, "password": password},
            headers=BROWSER_HEADERS,
        ) as r:
            await r.read()
            final_url = str(r.url)
        if not self.logged_in:
            raise WebLoginError(f"Cookidoo did not sign in (ended at {urlparse(final_url).netloc}).")

    @property
    def logged_in(self) -> bool:
        host = urlparse(self.base).netloc
        cookies = self.session.cookie_jar.filter_cookies(f"https://{host}/")
        return "v-is-authenticated" in cookies or "_oauth2_proxy" in cookies

    async def request(self, method: str, path: str, json: object | None = None,
                      xhr: bool = True) -> tuple[int, object]:
        headers = {**BROWSER_HEADERS, "Accept": "application/json"}
        if xhr:
            # The website's editor sends every call with this header (see pl-customer-recipes).
            headers["X-Requested-With"] = "xmlhttprequest"
            headers["Origin"] = self.base
            headers["Referer"] = f"{self.base}{path}/edit" if method.lower() == "patch" else f"{self.base}{path}"
        if json is not None:
            headers["Content-Type"] = "application/json"
        async with self.session.request(method, f"{self.base}{path}", json=json, headers=headers,
                                        allow_redirects=False) as r:
            text = await r.text()
            try:
                body: object = await r.json(content_type=None) if text else None
            except ValueError:
                body = text[:500]
            return r.status, body

    def recipes_path(self, recipe_id: str = "") -> str:
        path = f"/created-recipes/{self.language}"
        return f"{path}/{recipe_id}" if recipe_id else path


def new_session() -> aiohttp.ClientSession:
    return aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))


OK = (HTTPStatus.OK, HTTPStatus.CREATED, HTTPStatus.NO_CONTENT)
