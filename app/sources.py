"""Fetch a recipe web page and pull out the recipe."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import socket
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx
from bs4 import BeautifulSoup

MAX_PAGE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 60_000
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36"
)


class SourceError(Exception):
    """A link could not be read. The message is shown to the user."""


async def _check_public_host(url: str) -> None:
    """Refuse links to this computer or the local network."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SourceError("Only http:// and https:// links are supported.")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(parsed.hostname, None)
    except socket.gaierror as e:
        raise SourceError(f"Could not find the website {parsed.hostname}.") from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise SourceError("Links to local or private addresses are not allowed.")


async def fetch_page(url: str) -> str:
    url = url.strip()
    if not urlparse(url).scheme:
        url = "https://" + url
    async with httpx.AsyncClient(
        timeout=20, follow_redirects=False, headers={"User-Agent": USER_AGENT}
    ) as client:
        for _ in range(6):
            await _check_public_host(url)
            try:
                async with client.stream("GET", url) as resp:
                    if resp.is_redirect and "location" in resp.headers:
                        url = urljoin(url, resp.headers["location"])
                        continue
                    if resp.status_code >= 400:
                        raise SourceError(
                            f"The website answered with error {resp.status_code}. "
                            "Try pasting the recipe text instead."
                        )
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > MAX_PAGE_BYTES:
                            raise SourceError("That page is too large to read.")
                    return body.decode(resp.encoding or "utf-8", errors="replace")
            except httpx.HTTPError as e:
                raise SourceError(f"Could not load the page: {e.__class__.__name__}.") from e
    raise SourceError("The link redirected too many times.")


def _iter_json_ld(soup: BeautifulSoup):
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or tag.get_text() or "")
        except (json.JSONDecodeError, TypeError):
            continue
        stack: list[Any] = [data]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                yield item
                for key in ("@graph", "mainEntity", "itemListElement"):
                    if key in item:
                        stack.append(item[key])


def _is_recipe(item: dict) -> bool:
    kind = item.get("@type")
    kinds = kind if isinstance(kind, list) else [kind]
    return "Recipe" in kinds


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        text = BeautifulSoup(value, "html.parser").get_text(" ", strip=True)
        return re.sub(r"\s+([.,;:!?])", r"\1", text)
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        return ", ".join(t for t in (_text(v) for v in value) if t)
    if isinstance(value, dict):
        return _text(value.get("text") or value.get("name"))
    return str(value)


def _instructions(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.extend(line.strip() for line in _text(value).split("\n") if line.strip())
    elif isinstance(value, list):
        for v in value:
            _instructions(v, out)
    elif isinstance(value, dict):
        if value.get("@type") == "HowToSection":
            out.append(f"## {_text(value.get('name'))}")
            _instructions(value.get("itemListElement"), out)
        else:
            text = _text(value.get("text") or value.get("name"))
            if text:
                out.append(text)


def recipe_from_json_ld(item: dict) -> str:
    lines = [f"Title: {_text(item.get('name'))}"]
    for label, key in (
        ("Description", "description"),
        ("Yield", "recipeYield"),
        ("Prep time", "prepTime"),
        ("Cook time", "cookTime"),
        ("Total time", "totalTime"),
    ):
        if item.get(key):
            lines.append(f"{label}: {_text(item.get(key))}")
    lines.append("\nIngredients:")
    lines.extend(f"- {_text(i)}" for i in item.get("recipeIngredient") or item.get("ingredients") or [])
    steps: list[str] = []
    _instructions(item.get("recipeInstructions"), steps)
    lines.append("\nMethod:")
    n = 0
    for s in steps:
        if s.startswith("## "):
            lines.append(s)
        else:
            n += 1
            lines.append(f"{n}. {s}")
    return "\n".join(lines)


def page_text(soup: BeautifulSoup) -> str:
    for tag in soup(["script", "style", "noscript", "svg", "nav", "footer", "header", "form", "iframe"]):
        tag.decompose()
    root = soup.find("article") or soup.find("main") or soup.body or soup
    lines = [line.strip() for line in root.get_text("\n").splitlines()]
    return "\n".join(line for line in lines if line)


def extract_recipe(html: str) -> tuple[str, str]:
    """Return (recipe text, how it was found)."""
    soup = BeautifulSoup(html, "html.parser")
    for item in _iter_json_ld(soup):
        if _is_recipe(item):
            return recipe_from_json_ld(item), "recipe data on the page"
    title = soup.title.get_text(strip=True) if soup.title else ""
    text = page_text(soup)
    if len(text) > MAX_TEXT_CHARS:
        text = text[:MAX_TEXT_CHARS]
        how = "page text (long page, only the first part was read)"
    else:
        how = "page text"
    if len(text) < 80:
        raise SourceError(
            "Could not find a recipe on that page (it may need a login or load with "
            "JavaScript). Try pasting the recipe text or a screenshot instead."
        )
    return f"Page title: {title}\n\n{text}", how


async def recipe_from_url(url: str) -> tuple[str, str]:
    html = await fetch_page(url)
    return extract_recipe(html)
