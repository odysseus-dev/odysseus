"""Helpers for keeping sensitive data out of logs.

Endpoint URLs configured by admins can embed credentials in the userinfo
(``https://user:pass@host``) or query string (``?api_key=...``). Logging them
raw leaks those secrets, so route/diagnostic logs run URLs through
``redact_url`` first. Reconstructing the URL without userinfo/query/fragment
also doubles as a sanitizer barrier for CodeQL's clear-text-logging query.
"""

from __future__ import annotations

import logging
from typing import Optional
from urllib.parse import urlparse, urlunparse


def redact_url(url: str) -> str:
    """Return a URL safe for logs by removing userinfo and query/fragment.

    Keeps scheme, host, port and path so logs stay useful for debugging.
    """
    try:
        parsed = urlparse(url or "")
        host = parsed.hostname or ""
        if ":" in host:  # IPv6 literal - re-bracket so host:port stays unambiguous
            host = f"[{host}]"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urlunparse((parsed.scheme, host, parsed.path, "", "", ""))
    except Exception:
        return "<endpoint>"


def safe_error_message(
    context: str,
    exc: BaseException,
    *,
    logger: Optional[logging.Logger] = None,
    public_message: Optional[str] = None,
) -> str:
    """Log exception context server-side and return a client-safe message.

    Avoids reflecting raw exception text (which can include filesystem paths,
    internal URLs, credentials, or stack details) to external HTTP callers.
    """
    if logger is not None:
        logger.error("%s: %s", context, exc)
    if public_message:
        return public_message
    return f"{context} ({type(exc).__name__})"
