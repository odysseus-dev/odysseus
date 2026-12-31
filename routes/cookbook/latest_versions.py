"""Newest released versions of Cookbook dependencies, for the "new version" hint."""

import asyncio
import re
import time

import httpx
from packaging.version import InvalidVersion, Version

FOUND_SECONDS = 6 * 3600
FAILED_SECONDS = 600
_cache: dict[str, tuple[float, dict | None]] = {}


async def _fetch(name: str) -> dict | None:
    try:
        async with httpx.AsyncClient(timeout=4) as client:
            response = await client.get(f"https://pypi.org/pypi/{name}/json")
            response.raise_for_status()
            info = response.json()["info"]
        return {"version": str(Version(info["version"])), "requires_python": str(info.get("requires_python") or "")}
    except (httpx.HTTPError, InvalidVersion, KeyError, TypeError, ValueError):
        return None


async def _latest(name: str) -> dict | None:
    cached = _cache.get(name)
    if cached and time.monotonic() - cached[0] < (FOUND_SECONDS if cached[1] else FAILED_SECONDS):
        return cached[1]
    latest = await _fetch(name)
    _cache[name] = (time.monotonic(), latest)
    return latest


async def newer_versions(installed: dict[str, str]) -> dict[str, dict]:
    """Of `installed` (distribution name to version), the ones with a newer stable release."""
    names = [name for name, version in installed.items() if version and re.fullmatch(r"[A-Za-z0-9._-]+", name)]
    newer = {}
    for name, latest in zip(names, await asyncio.gather(*(_latest(name) for name in names))):
        try:
            if latest and Version(latest["version"]) > Version(installed[name]):
                newer[name] = latest
        except InvalidVersion:
            continue
    return newer
