"""HTTP routes for the server-side live browser."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import shutil
import time
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi import Response
from fastapi.responses import StreamingResponse

from routes.prefs_routes import _load_for_user
from core.middleware import require_admin
from src.auth_helpers import get_current_user
from src.shutdown import is_shutting_down
from src.live_browser import (
    AUDIO_MONITOR,
    LiveBrowserError,
    audio_subprocess_env,
    check_address,
    live_browser,
)
from src.url_safety import OutboundAddressBlocked, SafeAsyncTransport

logger = logging.getLogger(__name__)

_FAVICON_TTL = 15 * 60
_FAVICON_MAX = 128
_FAVICON_MAX_BYTES = 128 * 1024
_favicon_cache: dict[str, tuple[float, bytes, str]] = {}
_FAVICON_SIGNATURES = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)


def _origin_key(raw: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(str(raw or "").strip())
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if scheme not in {"http", "https"} or not host:
            return None
        port = parsed.port or (443 if scheme == "https" else 80)
        return scheme, host, port
    except (TypeError, ValueError):
        return None


def _favicon_target(raw: str) -> str:
    key = _origin_key(raw)
    if key is None:
        raise ValueError("Invalid favicon origin")
    scheme, host, port = key
    default_port = 443 if scheme == "https" else 80
    netloc = f"[{host}]" if ":" in host else host
    if port != default_port:
        netloc += f":{port}"
    return urlunsplit((scheme, netloc, "/favicon.ico", "", ""))


def _looks_like_image(body: bytes, content_type: str) -> bool:
    if content_type in {"image/svg+xml", "image/x-icon", "image/vnd.microsoft.icon", "image/webp", "image/avif"}:
        return bool(body)
    return any(body.startswith(signature) for signature, _ in _FAVICON_SIGNATURES)


async def _fetch_favicon(target: str, origin: tuple[str, str, int]) -> tuple[bytes, str] | None:
    headers = {
        "Accept": "image/avif,image/webp,image/svg+xml,image/*;q=0.8",
        "User-Agent": "Mozilla/5.0 (compatible; OdysseusLiveBrowser/1.0)",
    }
    try:
        async with httpx.AsyncClient(
            timeout=5.0, follow_redirects=False, trust_env=False,
            transport=SafeAsyncTransport(block_private=True),
        ) as client:
            response = await client.get(target, headers=headers)
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location") or ""
                if not location:
                    return None
                redirected = urljoin(target, location)
                if _origin_key(redirected) != origin:
                    return None
                response = await client.get(redirected, headers=headers)
    except (httpx.HTTPError, OutboundAddressBlocked):
        return None
    if response.status_code != 200:
        return None
    body = response.content
    if not body or len(body) > _FAVICON_MAX_BYTES:
        return None
    content_type = (response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
    if not content_type.startswith("image/") or not _looks_like_image(body, content_type):
        return None
    return body, content_type


def setup_live_browser_routes() -> APIRouter:
    router = APIRouter(prefix="/api/live-browser", tags=["live-browser"])

    def _authorized(request: Request) -> None:
        # One browser is shared by the whole server, with its tabs and sign-ins.
        require_admin(request)

    async def _apply_browser_prefs(request: Request) -> bool:
        prefs = _load_for_user(get_current_user(request))
        enabled = bool(prefs.get("browser_block_adult"))
        await live_browser.apply_adult_block(enabled)
        block_ads = prefs.get("browser_block_ads")
        await live_browser.apply_ad_block(True if block_ads is None else bool(block_ads))
        try:
            live_browser.set_home_url(prefs.get("browser_home_url") or "")
        except LiveBrowserError as exc:
            logger.warning("Ignoring invalid saved browser home URL: %s", exc)
            live_browser.set_home_url("")
        live_browser.set_clear_on_close(bool(prefs.get("browser_clear_on_close")))
        await live_browser.ensure_custom_blocklist()
        return enabled

    async def _reject_blocked(url) -> None:
        if str(url or "").strip():
            await asyncio.to_thread(check_address, url)
        if live_browser.is_url_blocked(url):
            raise HTTPException(403, detail=live_browser.block_message_for(url))

    async def _guard_tab_state(result: dict) -> dict:
        if not isinstance(result, dict) or not result.get("running"):
            return result
        active = next(
            (tab for tab in result.get("tabs") or []
             if isinstance(tab, dict) and tab.get("active")),
            None,
        )
        blocked = str((active or {}).get("url") or "")
        if not live_browser.is_url_blocked(blocked):
            return result
        message = live_browser.block_message_for(blocked)
        try:
            await live_browser.navigate("url", "about:blank")
            result = await live_browser.tabs()
        except LiveBrowserError:
            pass
        result = dict(result)
        result.update({
            "blocked": True,
            "blocked_url": blocked,
            "blocked_message": message,
        })
        return result

    @router.get("/status")
    async def status(request: Request):
        _authorized(request)
        try:
            await _apply_browser_prefs(request)
            state = await live_browser.status()
            blocked = str(state.get("url") or "")
            if state.get("running") and live_browser.is_url_blocked(blocked):
                try:
                    await live_browser.navigate("url", "about:blank")
                    state = await live_browser.status()
                except LiveBrowserError:
                    pass
                state = dict(state)
                state.update({
                    "blocked": True,
                    "blocked_url": blocked,
                    "blocked_message": live_browser.block_message_for(blocked),
                })
            return state
        except LiveBrowserError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/focus")
    async def focus(request: Request):
        _authorized(request)
        try:
            return await live_browser.focus_state()
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/start")
    async def start(request: Request):
        _authorized(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        url = (body or {}).get("url")
        try:
            await _apply_browser_prefs(request)
            await _reject_blocked(url)
            return await live_browser.start(url)
        except LiveBrowserError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.post("/stop")
    async def stop(request: Request):
        _authorized(request)
        await _apply_browser_prefs(request)
        return await live_browser.stop()

    @router.post("/clear-data")
    async def clear_data(request: Request):
        _authorized(request)
        try:
            return {"ok": True, **await live_browser.clear_data()}
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.get("/frame.jpg")
    async def frame(request: Request):
        _authorized(request)
        if not await live_browser.ensure_stream():
            raise HTTPException(409, "The browser stream is not available")
        data, _ = await live_browser.latest_frame(-1, timeout=1.5)
        if not data:
            raise HTTPException(503, "Waiting for the browser frame")
        return Response(
            content=data,
            media_type="image/jpeg",
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/stream")
    async def stream(request: Request):
        _authorized(request)
        if not await live_browser.ensure_stream():
            raise HTTPException(409, "The browser stream is not available")

        async def frames():
            last = -1
            idle = 0
            try:
                while not is_shutting_down():
                    if await request.is_disconnected():
                        break
                    data, seq = await live_browser.latest_frame(last, timeout=5.0)
                    if not data:
                        idle += 1
                        yield ": keepalive\n\n"
                        continue
                    idle = 0
                    last = seq
                    payload = base64.b64encode(data).decode("ascii")
                    vw, vh = live_browser.viewport
                    yield f"event: frame\ndata: {json.dumps({'seq': seq, 'data': payload, 'w': vw, 'h': vh})}\n\n"
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    @router.get("/audio")
    async def audio(request: Request):
        _authorized(request)
        state = await live_browser.status()
        if not state.get("running"):
            raise HTTPException(409, "The browser is not running")
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise HTTPException(503, "Audio capture is unavailable")

        webm = request.query_params.get("fmt") == "webm"
        pcm = request.query_params.get("fmt") == "pcm"

        async def chunks():
            output = (
                ["-f", "s16le", "-acodec", "pcm_s16le"] if pcm else
                ["-c:a", "libopus", "-b:a", "96k", "-application", "lowdelay",
                 "-frame_duration", "10", "-f", "webm",
                 "-cluster_time_limit", "100", "-cluster_size_limit", "0"]
                if webm else
                ["-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3"]
            )
            proc = await asyncio.create_subprocess_exec(
                ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                "-fflags", "nobuffer", "-flags", "low_delay",
                "-fragment_size", "8192",
                "-f", "pulse", "-i", AUDIO_MONITOR,
                "-ac", "2", "-ar", "48000", *output, "-flush_packets", "1", "pipe:1",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=audio_subprocess_env(),
                start_new_session=True,
            )
            try:
                while not is_shutting_down():
                    if await request.is_disconnected():
                        break
                    try:
                        chunk = await asyncio.wait_for(proc.stdout.read(8192), timeout=5)
                    except asyncio.TimeoutError:
                        continue
                    if not chunk:
                        break
                    yield chunk
            except asyncio.CancelledError:
                return
            finally:
                with contextlib.suppress(Exception):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=3)

        return StreamingResponse(
            chunks(),
            media_type="audio/L16" if pcm else ("audio/webm" if webm else "audio/mpeg"),
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Encoding": "identity",
            },
        )

    @router.get("/favicon")
    async def favicon(request: Request, url: str = Query("", max_length=2048)):
        _authorized(request)
        key = _origin_key(url)
        if key is None:
            raise HTTPException(400, "Invalid favicon origin")
        try:
            target = _favicon_target(url)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        tabs_state = await live_browser.tabs()
        if not any(_origin_key(tab.get("url")) == key for tab in tabs_state.get("tabs") or []):
            raise HTTPException(404, "Favicon is only available for an open tab")
        cached = _favicon_cache.get(target)
        if cached and time.monotonic() - cached[0] <= _FAVICON_TTL:
            body, content_type = cached[1], cached[2]
        else:
            fetched = await _fetch_favicon(target, key)
            if fetched is None:
                raise HTTPException(404, "No favicon")
            body, content_type = fetched
            if len(_favicon_cache) >= _FAVICON_MAX:
                oldest = min(_favicon_cache.items(), key=lambda item: item[1][0])
                _favicon_cache.pop(oldest[0], None)
            _favicon_cache[target] = (time.monotonic(), body, content_type)
        return Response(
            content=body,
            media_type=content_type,
            headers={
                "Cache-Control": "private, max-age=300",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @router.get("/tabs")
    async def tabs(request: Request):
        _authorized(request)
        await _apply_browser_prefs(request)
        result = await live_browser.tabs()
        return await _guard_tab_state(result)

    @router.post("/tabs")
    async def tab_action(request: Request):
        _authorized(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            raise HTTPException(400, "Invalid tab payload")
        action = str(body.get("action") or "")
        url = str(body.get("url") or "") or None
        try:
            await _apply_browser_prefs(request)
            if action == "new":
                await _reject_blocked(url)
            result = await live_browser.tab_action(
                action,
                str(body.get("id") or "") or None,
                url,
            )
            return await _guard_tab_state(result)
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/navigate")
    async def navigate(request: Request):
        _authorized(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            await _apply_browser_prefs(request)
            await _reject_blocked((body or {}).get("url"))
            return await live_browser.navigate(
                (body or {}).get("action") or "", (body or {}).get("url")
            )
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/viewport")
    async def viewport(request: Request):
        _authorized(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            return await live_browser.set_viewport(
                (body or {}).get("width"), (body or {}).get("height")
            )
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc

    @router.post("/press")
    async def press(request: Request):
        _authorized(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        try:
            return await live_browser.press(str((body or {}).get("keys") or ""))
        except LiveBrowserError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.post("/input")
    async def send_input(request: Request):
        _authorized(request)
        try:
            payload = await request.json()
        except Exception:
            raise HTTPException(400, "Invalid input payload") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "Invalid input payload")
        allowed = {"input_mouse", "input_keyboard", "input_touch", "config", "ack"}
        if payload.get("type") == "batch":
            items = payload.get("items")
            if not isinstance(items, list) or not items or len(items) > 400:
                raise HTTPException(400, "Invalid input batch")
            if any(not isinstance(item, dict) or item.get("type") not in allowed for item in items):
                raise HTTPException(400, "Unsupported input type")
            if len(json.dumps(payload)) > 256_000:
                raise HTTPException(413, "Input payload is too large")
            try:
                for item in items:
                    await live_browser.send_input(item)
            except LiveBrowserError as exc:
                raise HTTPException(409, str(exc)) from exc
            return {"ok": True}
        if payload.get("type") not in allowed:
            raise HTTPException(400, "Unsupported input type")
        if len(json.dumps(payload)) > 64_000:
            raise HTTPException(413, "Input payload is too large")
        try:
            await live_browser.send_input(payload)
        except LiveBrowserError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"ok": True}

    return router
