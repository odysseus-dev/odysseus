"""Link preview metadata for chat hyperlinks.

The browser only calls this after the user clicks a link, so no third-party
page is fetched while a chat is merely being read. Responses are deliberately
small: a title, description, site name and an image URL. Page HTML is never
returned to the client.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Dict, Optional, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response

from src.auth_helpers import require_user
from src.url_safety import (
    OutboundAddressBlocked,
    SafeAsyncTransport,
    check_outbound_url,
    validate_outbound_url,
)

logger = logging.getLogger(__name__)

_MAX_URL = 2048
_MAX_HTML_BYTES = 384 * 1024
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
_MAX_REDIRECTS = 3
_FETCH_TOTAL_TIMEOUT = 8.0
_CACHE_TTL = 15 * 60
_CACHE_MAX = 128
_ALLOWED_IMAGE_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/jpg",
        "image/gif",
        "image/webp",
        "image/avif",
    }
)
_IMAGE_RESPONSE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox; frame-ancestors 'none'",
    "Cache-Control": "private, max-age=900",
}
_USER_AGENT = (
    "Mozilla/5.0 (compatible; OdysseusLinkPreview/1.0; +https://github.com/odysseus-dev/odysseus)"
)

_cache: Dict[str, Tuple[float, dict]] = {}


class PreviewError(Exception):
    """A preview could not be fetched; the message is safe for the client."""


class PreviewAddressBlocked(PreviewError):
    """The target or redirect destination resolves to a disallowed address."""


def _normalize_url(raw: str) -> str:
    value = str(raw or "").strip()
    if not value or len(value) > _MAX_URL:
        raise PreviewError("Invalid link")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise PreviewError("Invalid link")
    parsed = urlparse(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise PreviewError("Only http(s) links can be previewed")
    if parsed.username or parsed.password:
        raise PreviewError("Links with credentials cannot be previewed")
    # Fragments identify a section of the same page, not a different preview.
    return parsed._replace(fragment="").geturl()


def _clean_text(value, limit: int) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text[:limit]


def _cache_get(url: str) -> Optional[dict]:
    entry = _cache.get(url)
    if not entry:
        return None
    stored_at, value = entry
    if time.monotonic() - stored_at > _CACHE_TTL:
        _cache.pop(url, None)
        return None
    return value


def _cache_set(url: str, value: dict) -> None:
    if len(_cache) >= _CACHE_MAX:
        oldest = min(_cache.items(), key=lambda item: item[1][0])
        _cache.pop(oldest[0], None)
    _cache[url] = (time.monotonic(), value)


def _meta_content(soup, names: tuple[str, ...]) -> str:
    for tag in soup.find_all("meta"):
        key = (
            tag.get("property")
            or tag.get("name")
            or tag.get("itemprop")
            or ""
        ).strip().lower()
        if key in names:
            content = tag.get("content")
            if content:
                return str(content)
    return ""


_GENERIC_TITLES = {
    "reddit",
    "blocked",
    "access denied",
    "just a moment...",
    "attention required! | cloudflare",
}


def _slug_title(url: str) -> str:
    """Humanize the last meaningful URL path segment as a title fallback."""
    try:
        segments = [unquote(part) for part in urlparse(url).path.split("/") if part]
    except Exception:
        return ""
    while segments and (
        segments[-1].isdigit() or segments[-1].lower() in {"index.html", "index.htm"}
    ):
        segments.pop()
    if not segments:
        return ""
    slug = segments[-1]
    for suffix in (".html", ".htm", ".php", ".aspx"):
        if slug.lower().endswith(suffix):
            slug = slug[: -len(suffix)]
            break
    slug = re.sub(r"[-_]+", " ", slug).strip()
    if len(slug) < 3:
        return ""
    return slug[:1].upper() + slug[1:]


def _extract_preview(markup: str, base_url: str) -> dict:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(markup, "html.parser")
    title = (
        _meta_content(soup, ("og:title", "twitter:title"))
        or (soup.title.get_text(" ", strip=True) if soup.title else "")
    )
    description = _meta_content(
        soup,
        ("og:description", "twitter:description", "description"),
    )
    image = _meta_content(
        soup,
        ("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src"),
    )
    site_name = _meta_content(soup, ("og:site_name",))
    host = urlparse(base_url).hostname or ""
    clean_title = _clean_text(title, 240)
    slug_title = _slug_title(base_url)
    if (
        not clean_title
        or clean_title.strip().lower() == host.lower()
        or clean_title.strip().lower() in _GENERIC_TITLES
    ):
        clean_title = slug_title or clean_title

    if image:
        try:
            image_url = _normalize_url(urljoin(base_url, image.strip()))
            _validate_target_url(image_url)
            ok, _ = check_outbound_url(image_url, block_private=True)
            image = image_url if ok else ""
        except Exception:
            image = ""

    return {
        "url": base_url,
        "title": clean_title or host,
        "description": _clean_text(description, 320),
        "image": image or None,
        "site_name": _clean_text(site_name, 120) or host,
    }


_LOCALHOST_NAMES = frozenset(
    {"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"}
)


def _validate_target_url(url: str) -> str:
    cleaned = validate_outbound_url(url, block_private=True)
    host = (urlparse(cleaned).hostname or "").lower().rstrip(".")
    if host in _LOCALHOST_NAMES or host.endswith(".localhost"):
        raise OutboundAddressBlocked(f"private/shared/loopback address blocked: {host}")
    return cleaned


async def _fetch_preview(url: str) -> dict:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        "Accept-Language": "en-US,en;q=0.7",
    }
    timeout = httpx.Timeout(6.0, connect=4.0)
    current = _normalize_url(url)
    transport = SafeAsyncTransport(block_private=True)
    try:
        async with asyncio.timeout(_FETCH_TOTAL_TIMEOUT):
            async with httpx.AsyncClient(
                timeout=timeout,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
                headers=headers,
            ) as client:
                for _hop in range(_MAX_REDIRECTS + 1):
                    try:
                        current = _validate_target_url(current)
                    except OutboundAddressBlocked as exc:
                        raise PreviewAddressBlocked(f"Link cannot be previewed: {exc}") from exc
                    except ValueError as exc:
                        raise PreviewAddressBlocked(f"Link cannot be previewed: {exc}") from exc

                    try:
                        async with client.stream("GET", current) as response:
                            if response.status_code in {301, 302, 303, 307, 308}:
                                location = response.headers.get("location")
                                if not location:
                                    raise PreviewError("Link redirects without a destination")
                                try:
                                    current = _normalize_url(urljoin(current, location))
                                except PreviewError as exc:
                                    raise PreviewAddressBlocked(str(exc)) from exc
                                continue
                            if response.status_code >= 400:
                                raise PreviewError(f"Link returned HTTP {response.status_code}")

                            content_type = (response.headers.get("content-type") or "").lower()
                            if "html" not in content_type:
                                raise PreviewError("Link does not point to a web page")

                            chunks = []
                            total = 0
                            async for chunk in response.aiter_bytes():
                                chunks.append(chunk)
                                total += len(chunk)
                                if total >= _MAX_HTML_BYTES:
                                    break
                            body = b"".join(chunks)[:_MAX_HTML_BYTES]
                            charset_match = re.search(r"charset=([\w.-]+)", content_type)
                            charset = charset_match.group(1) if charset_match else "utf-8"
                            try:
                                markup = body.decode(charset, errors="replace")
                            except LookupError:
                                markup = body.decode("utf-8", errors="replace")
                            return await asyncio.to_thread(_extract_preview, markup, current)
                    except OutboundAddressBlocked as exc:
                        raise PreviewAddressBlocked(f"Link cannot be previewed: {exc}") from exc
    except TimeoutError as exc:
        raise PreviewError("Link preview timed out") from exc

    raise PreviewError("Too many redirects")


def _proxy_image_url(image_url: Optional[str]) -> Optional[str]:
    if not image_url:
        return None
    if image_url.startswith("/api/link-preview/image?url="):
        return image_url
    return f"/api/link-preview/image?url={quote(image_url, safe='')}"


def _detect_safe_image_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if len(data) >= 12 and data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis"):
        return "image/avif"
    return None


async def _fetch_preview_image(url: str) -> Tuple[bytes, str]:
    headers = {
        "User-Agent": _USER_AGENT,
        "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif;q=0.9,*/*;q=0.1",
    }
    timeout = httpx.Timeout(6.0, connect=4.0)
    current = _normalize_url(url)
    transport = SafeAsyncTransport(block_private=True)
    try:
        async with asyncio.timeout(_FETCH_TOTAL_TIMEOUT):
            async with httpx.AsyncClient(
                timeout=timeout,
                transport=transport,
                follow_redirects=False,
                trust_env=False,
                headers=headers,
            ) as client:
                for _hop in range(_MAX_REDIRECTS + 1):
                    try:
                        current = _validate_target_url(current)
                    except OutboundAddressBlocked as exc:
                        raise PreviewAddressBlocked(f"Preview image cannot be fetched: {exc}") from exc
                    except ValueError as exc:
                        raise PreviewAddressBlocked(f"Preview image cannot be fetched: {exc}") from exc

                    try:
                        async with client.stream("GET", current) as response:
                            if response.status_code in {301, 302, 303, 307, 308}:
                                location = response.headers.get("location")
                                if not location:
                                    raise PreviewError("Preview image redirects without a destination")
                                try:
                                    current = _normalize_url(urljoin(current, location))
                                except PreviewError as exc:
                                    raise PreviewAddressBlocked(str(exc)) from exc
                                continue
                            if response.status_code >= 400:
                                raise PreviewError(f"Preview image returned HTTP {response.status_code}")

                            content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                            if content_type not in _ALLOWED_IMAGE_TYPES:
                                raise PreviewError("Preview image has an unsupported content type")

                            chunks = []
                            total = 0
                            async for chunk in response.aiter_bytes():
                                total += len(chunk)
                                if total > _MAX_IMAGE_BYTES:
                                    raise PreviewError("Preview image exceeds maximum size")
                                chunks.append(chunk)
                            body = b"".join(chunks)
                            mime = _detect_safe_image_mime(body)
                            if not mime:
                                raise PreviewError("Preview image data is not a supported raster image")
                            return body, mime
                    except OutboundAddressBlocked as exc:
                        raise PreviewAddressBlocked(f"Preview image cannot be fetched: {exc}") from exc
    except TimeoutError as exc:
        raise PreviewError("Preview image timed out") from exc

    raise PreviewError("Too many redirects")


def setup_link_preview_routes() -> APIRouter:
    router = APIRouter(tags=["link-preview"])

    @router.get("/api/link-preview")
    async def preview_link(
        request: Request,
        url: str = Query(..., max_length=_MAX_URL),
    ):
        require_user(request)
        try:
            target = _normalize_url(url)
            target = _validate_target_url(target)
        except (PreviewError, OutboundAddressBlocked, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cached = _cache_get(target)
        if cached is not None:
            return cached

        try:
            data = await _fetch_preview(target)
            if data.get("image"):
                data = {**data, "image": _proxy_image_url(data["image"])}
        except PreviewAddressBlocked as exc:
            host = urlparse(target).hostname or target
            logger.info("link preview blocked for %s: %s", host, exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PreviewError as exc:
            host = urlparse(target).hostname or target
            logger.info("link preview unavailable for %s: %s", host, exc)
            data = {
                "url": target,
                "title": host,
                "description": "",
                "image": None,
                "site_name": host,
                "unavailable": True,
            }
        except Exception as exc:  # network/DNS/TLS failures are expected
            host = urlparse(target).hostname or target
            logger.info("link preview failed for %s: %s", host, type(exc).__name__)
            data = {
                "url": target,
                "title": host,
                "description": "",
                "image": None,
                "site_name": host,
                "unavailable": True,
            }

        _cache_set(target, data)
        return data

    @router.get("/api/link-preview/image")
    async def preview_image(
        request: Request,
        url: str = Query(..., max_length=_MAX_URL),
    ):
        require_user(request)
        try:
            target = _normalize_url(url)
            target = _validate_target_url(target)
        except (PreviewError, OutboundAddressBlocked, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            body, mime = await _fetch_preview_image(target)
        except PreviewAddressBlocked as exc:
            host = urlparse(target).hostname or target
            logger.info("link preview image blocked for %s: %s", host, exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PreviewError as exc:
            host = urlparse(target).hostname or target
            logger.info("link preview image unavailable for %s: %s", host, exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:
            host = urlparse(target).hostname or target
            logger.info("link preview image failed for %s: %s", host, type(exc).__name__)
            raise HTTPException(status_code=502, detail="Preview image unavailable") from exc

        return Response(content=body, media_type=mime, headers=_IMAGE_RESPONSE_HEADERS)

    return router
