# src/app_helpers.py
import logging
import os

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
from starlette.requests import Request

from src.static_assets import StaticVersion, use_versioned_addresses

logger = logging.getLogger(__name__)


def abs_join(base_dir: str, rel: str) -> str:
    """Join paths and return absolute path."""
    return os.path.abspath(os.path.join(base_dir, rel))

def serve_html_with_nonce(
    request: Request, file_path: str, static_version: StaticVersion | None = None,
) -> HTMLResponse:
    """Read an app-bundled HTML page and inject the CSP nonce into inline <script> tags.

    Callers pass fixed, server-owned template paths (index/login/backgrounds),
    never a client-supplied path. So any read failure here — a missing file
    (broken deployment) or a permission/IO error — is a server fault, not a
    client "not found": map all of them to a logged 500 so a missing core
    template surfaces in 5xx alerting instead of hiding behind a 404. If a
    future caller serves a client-influenced path where 404 is correct, branch
    that at the call site rather than defaulting this shared helper to 404.

    With ``static_version``, the page names its scripts and styles by version.
    """
    try:
        with open(file_path, "r", encoding="utf-8") as f:
            html = f.read()
    except OSError:
        logger.exception("Failed to read page %s", file_path)
        raise HTTPException(500, "Internal server error")
    nonce = getattr(request.state, "csp_nonce", "")
    html = html.replace("{{CSP_NONCE}}", nonce)
    if static_version is not None:
        try:
            html = use_versioned_addresses(html, static_version.current(), nonce)
        except OSError:
            # The plain addresses work too, they are just checked on every load.
            logger.warning("Could not read the static files to version them", exc_info=True)
    return HTMLResponse(html)
