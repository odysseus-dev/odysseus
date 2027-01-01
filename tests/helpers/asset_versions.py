"""Expected cache-busting references, read from the page that ships them.

The service worker and the modules must request the exact URL index.html does.
Deriving it here keeps that check without pinning today's version string.
"""
import re
from pathlib import Path

_INDEX = Path(__file__).resolve().parents[2] / "static" / "index.html"


def asset_version(asset: str) -> str:
    found = set(re.findall(r"(?<![\\w-])" + re.escape(asset) + r"\?v=([A-Za-z0-9_-]+)",
                           _INDEX.read_text(encoding="utf-8")))
    assert len(found) == 1, f"index.html must reference {asset} with one version, found {sorted(found)}"
    return found.pop()


def asset_ref(asset: str) -> str:
    return f"{asset}?v={asset_version(asset)}"
