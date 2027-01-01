# app.py — slim orchestrator
import os
import sys

# A directly executed script is replayed by multiprocessing's spawn bootstrap
# under ``__mp_main__``. Re-enter through a guarded module so that child
# bootstraps do not execute this application's imports a second time.
if __name__ == "__main__" and not getattr(sys, "frozen", False):
    _app_root = os.path.dirname(os.path.abspath(__file__))
    _interpreter_flags = sys.orig_argv[1:-len(sys.argv)]
    if _interpreter_flags and _interpreter_flags[-1] in {"-m", "-c"}:
        _interpreter_flags.pop()
    os.execv(
        sys.executable,
        [sys.executable, *_interpreter_flags, os.path.join(_app_root, "src", "app_cli.py"), *sys.argv[1:]],
    )

import mimetypes
from pathlib import Path
import asyncio
import time
import shutil
import socket
from pathlib import Path

MIN_PYTHON_VERSION = (3, 11, 5)


def check_python_version(version_info=None) -> None:
    """Fail fast on Python < 3.11.5 (required for patched soupsieve>=4.0.0)."""
    current = tuple((version_info or sys.version_info)[:3])
    if current < MIN_PYTHON_VERSION:
        cur_str = ".".join(str(x) for x in current)
        req_str = ".".join(str(x) for x in MIN_PYTHON_VERSION)
        raise SystemExit(
            f"ERROR: Odysseus requires Python {req_str} or newer (found Python {cur_str}). "
            f"Python >= {req_str} is required for patched dependency constraints (soupsieve>=4.0.0). "
            "Upgrade Python and rebuild your virtual environment."
        )


check_python_version()

# On Windows, asyncio.create_subprocess_exec/shell require the ProactorEventLoop.
# When started via `python -m uvicorn` from a terminal, uvicorn sets this
# automatically. But the VS Code debugger (and other non-uvicorn entrypoints)
# use the default SelectorEventLoop, which raises NotImplementedError on any
# subprocess call. Force ProactorEventLoop here so the right loop is always
# used, regardless of how the process is launched.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    from core.platform_compat import prefer_ipv4_localhost

    prefer_ipv4_localhost()


def register_static_mime_types() -> None:
    """Force stable JS module MIME types across platforms.

    Some native Windows setups inherit stale/incorrect registry mappings for
    ``.js``/``.mjs``, which can make Starlette serve ES modules with a non-JS
    ``Content-Type`` and cause the UI to load but fail on click. Re-register the
    standard MIME types at startup so static assets are served consistently.
    """

    mimetypes.add_type("text/javascript", ".js")
    mimetypes.add_type("application/javascript", ".mjs")


register_static_mime_types()

# Windows: force HuggingFace/fastembed to COPY model files instead of symlinking.
# On a network-share/UNC data dir Windows can't follow HF's symlinks ([WinError
# 1463]), so the ONNX embedding model fails to load. huggingface_hub reads this
# at import time, so set it before anything pulls it in. (Mirrored in
# src/embeddings.py for non-server entrypoints.)
if os.name == "nt":
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS", "1")
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from dotenv import load_dotenv
# encoding="utf-8-sig" tolerates a UTF-8 BOM in .env — a common Windows gotcha
# when the file is saved from Notepad. Without this, the first key parses as
# "﻿AUTH_ENABLED" instead of "AUTH_ENABLED", so AUTH_ENABLED=false (etc.)
# is silently ignored and the user is unexpectedly forced to log in (issue #142).
# utf-8-sig reads plain UTF-8 (no BOM) identically, so this is safe everywhere.
load_dotenv(encoding="utf-8-sig")

import asyncio
import logging
import hashlib
import secrets
from datetime import datetime, timezone
from typing import Dict

from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Request, Response, HTTPException
from fastapi.responses import JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware

# Core imports
from core.constants import (
    BASE_DIR, STATIC_DIR, SESSIONS_FILE,
    REQUEST_TIMEOUT, OPENAI_API_KEY, AUTH_FILE,
)
from core.database import SessionLocal, ApiToken, hv2_bootstrap_ownership
from core.middleware import (
    InProcessCredential,
    RejectCrossSiteWritesMiddleware,
    SecurityHeadersMiddleware,
    get_application_route_path,
    is_cors_preflight,
    require_admin,
    path_is_route_or_child,
    with_asgi_root_path,
)
from core.auth import AuthManager, get_auth_manager, normalize_known_username
from core.exceptions import (
    SessionNotFoundError, InvalidFileUploadError,
    LLMServiceError, WebSearchError,
)

import bcrypt as _bcrypt

from src.app_helpers import abs_join, serve_html_with_nonce
from src.static_assets import CachedStaticFiles
from src.api_token_capabilities import authorize_api_token_request, check_selected_token_route
from src.generated_images import (
    GENERATED_IMAGE_HEADERS,
    build_generated_image_thumbnail_async,
    resolve_generated_image_path,
)
from src.owner_identity import auth_disabled
from starlette.responses import RedirectResponse

# ========= LOGGING =========
import logging.handlers
from core.constants import DATA_DIR
from core.log_safety import SanitizingFormatter

_root_logger = logging.getLogger()
_root_logger.setLevel(logging.INFO)
_formatter = SanitizingFormatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')

# Clear existing handlers to avoid duplicates
for _h in list(_root_logger.handlers):
    _root_logger.removeHandler(_h)

_console_h = logging.StreamHandler()
_console_h.setFormatter(_formatter)
_root_logger.addHandler(_console_h)

try:
    _log_dir = os.path.join(DATA_DIR, "logs")
    os.makedirs(_log_dir, exist_ok=True)
    _log_file = os.path.join(_log_dir, "app.log")

    # RotatingFileHandler is not multi-process safe (e.g. if uvicorn is run with --workers N).
    # Odysseus is single-process by convention, so this is acceptable, but be aware that
    # concurrent log rotation issues can arise if multiple workers are configured.
    _file_h = logging.handlers.RotatingFileHandler(
        _log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8"
    )
    _file_h.setFormatter(_formatter)
    _root_logger.addHandler(_file_h)
except Exception as e:
    _root_logger.warning(f"Failed to initialize file logging handler (falling back to console-only): {e}")

logger = logging.getLogger(__name__)

# ========= APP =========
# Lifespan is defined below (after all helpers it references are in scope)
# and passed to FastAPI so we can use the modern context-manager lifecycle
# instead of the deprecated @app.on_event("startup"/"shutdown") decorators.
app = FastAPI(
    dependencies=[Depends(check_selected_token_route)],
    title="AI Chat Application",
    description="Comprehensive AI chat with memory, research, and multi-modal capabilities",
    version="1.0.0",
)
if hv2_bootstrap_ownership is not None:
    from src.agent_runtime.native_lifecycle import NativeArbitrationConfig
    from src.agent_runtime.resource_arbitration import ArbitrationLimits

    app.state._native_arbitration_config = NativeArbitrationConfig(
        hv2_bootstrap_ownership.path.parent,
        ArbitrationLimits(2, 2, 1, 1),
        1000,
    )
    app.state._hv2_effective_config = {"startup_owned": True, "canonical_ingress": True,
                                       "canonical_cohort": "agent",
                                       "native_http": os.getenv("ODYSSEUS_HV2_NATIVE_HTTP", "").lower() in {"1", "true"},
                                       "workers": 2,
                                       "database": str(hv2_bootstrap_ownership.database_path)}
else:
    app.state._hv2_effective_config = {"startup_owned": False, "canonical_ingress": False,
                                       "native_http": False}

# ========= CORS =========
CORS_ALLOW_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]
allowed_origins = os.getenv("ALLOWED_ORIGINS", "http://localhost,http://127.0.0.1").split(",")
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=CORS_ALLOW_METHODS,
    allow_headers=[
        "Accept",
        "Authorization",
        "Content-Type",
        "X-API-Key",
        "X-Auth-Token",
        "X-Odysseus-Internal-Token",
        "X-Odysseus-Owner",
        "X-Requested-With",
        "X-TZ-Offset",
    ],
)

# ========= RESPONSE COMPRESSION (gzip) =========
# The frontend's text assets (style.css, index.html, the JS bundles) shipped
# uncompressed on every cold load. gzip cuts CSS/JS/HTML by ~75-85% on the wire
# with no behavioural change. Starlette's GZipMiddleware excludes
# `text/event-stream` by default, so the SSE streams (chat, shell, research,
# model-probe — all served with media_type="text/event-stream") are never
# compressed or buffered; only complete bodies over minimum_size are. The
# security-header middleware composes cleanly on top.
if os.getenv("RESPONSE_COMPRESSION_ENABLED", "true").strip().lower() not in {"0", "false", "no", "off"}:
    app.add_middleware(GZipMiddleware, minimum_size=1024, compresslevel=6)

# ========= SECURITY HEADERS MIDDLEWARE =========
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(RejectCrossSiteWritesMiddleware, allowed_origins=allowed_origins)


# ========= REQUEST TIMEOUT (FALLBACK FOR HUNG HANDLERS) =========
# If a single request takes longer than REQUEST_HARD_TIMEOUT, abort it and
# return 504 instead of holding the event loop hostage. Whitelisted paths
# (streaming, long-running shell exec, research) are exempt because they
# legitimately stay open. Without this, a single hung subprocess.run or
# missing-timeout httpx call locks up the entire server for everyone.
import asyncio as _asyncio
from starlette.middleware.base import BaseHTTPMiddleware as _BaseHTTPMiddleware
from starlette.responses import JSONResponse as _JSONResponse
import anyio as _anyio
from starlette.requests import ClientDisconnect as _ClientDisconnect

# SSE endpoints (e.g. /api/editor/bridge/events) end/abort mid-stream when the
# browser disconnects; Starlette's BaseHTTPMiddleware surfaces that as
# anyio.EndOfStream (and sometimes ClientDisconnect). Those are client-side
# events, not server errors, so we map them to a 499 instead of a 500 traceback.
_STREAM_CLIENT_EXC = (_anyio.EndOfStream, _ClientDisconnect)

REQUEST_HARD_TIMEOUT = float(os.getenv("REQUEST_HARD_TIMEOUT", "45"))
_TIMEOUT_EXEMPT_PREFIXES = (
    "/api/chat",            # streaming
    "/api/shell/stream",    # SSE
    "/api/research",        # multi-minute jobs
    "/api/model/download",  # tmux setup may run pip installs
    "/api/model/probe",     # SSE; iterates models with up to 8s timeout each
    "/api/model-endpoints", # /probe sub-route also iterates models
    "/api/cookbook/setup",  # remote pacman/apt installs
    "/api/upload",          # large files
    "/api/image",           # diffusion proxies (inpaint/harmonize/upscale/etc.) — own 120s httpx timeout
    "/api/editor",          # editor agent/bridge: generative steps can take 30-110s (SAM + local diffusion)
    "/api/memory/audit",    # retains own 120s LLM inactivity timeout
)


class _RequestTimeoutMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path or ""
        if any(path.startswith(p) for p in _TIMEOUT_EXEMPT_PREFIXES):
            return await call_next(request)
        try:
            return await _asyncio.wait_for(call_next(request), timeout=REQUEST_HARD_TIMEOUT)
        except _asyncio.TimeoutError:
            return _JSONResponse(
                {"detail": f"Request exceeded {REQUEST_HARD_TIMEOUT:.0f}s timeout"},
                status_code=504,
            )


async def _stop_own_background_tasks(request, *, reason):
    """Whoever uses Odysseus comes first: stop the background tasks that run for this person.

    Only the person at the browser does that, and only to their own tasks. An
    API token has no access to tasks, and a call of the agent itself is not its
    user. Without accounts every task belongs to the one user. With accounts, a
    request that names nobody (LOCALHOST_BYPASS) stops nothing.
    """
    from src.agent_runtime.authority import is_internal_tool_request
    from src.auth_helpers import is_delegated_credential

    owner = getattr(request.state, "current_user", None) or None
    if is_delegated_credential(request) or is_internal_tool_request(request) or (AUTH_ENABLED and not owner):
        return
    try:
        await task_scheduler.stop_background_tasks_for_foreground(owner=owner, reason=reason)
    except Exception:
        logging.getLogger("app.foreground_gate").debug("foreground task stop failed", exc_info=True)


class _InteractiveActivityMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        from src.agent_runtime.authority import is_internal_tool_request
        from src.interactive_gate import should_track_interactive_request, track_interactive_request

        path = request.url.path or ""
        # A visitor who is not signed in and a call of the agent itself neither
        # stop nor delay the work of an account.
        if getattr(request.state, "skipped_login", False) or not should_track_interactive_request(path, request.method):
            return await call_next(request)
        if is_internal_tool_request(request):
            return await call_next(request)
        asyncio.create_task(_stop_own_background_tasks(
            request, reason=f"foreground request {request.method} {path}"))
        async with track_interactive_request(path, request.method):
            return await call_next(request)


# Heavy image ops that can run 30-150 s; a deploy restart must not cut these off.
_HEAVY_IMAGE_OP_PREFIXES = (
    "/api/image/inpaint",
    "/api/image/replace-background",
    "/api/image/outpaint",
    "/api/image/extend",
    "/api/image/remove-bg",
    "/api/image/mask",
    "/api/image/upscale-local",
    "/api/image/denoise",
    "/api/image/enhance-face",
    "/api/gallery/ai-upscale",
    "/api/gallery/style-transfer",
    "/api/editor/agent",
)


class _SlowRequestLogMiddleware(_BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        from src import activity
        path = request.url.path or ""
        heavy = any(path.startswith(p) for p in _HEAVY_IMAGE_OP_PREFIXES)
        if heavy:
            activity.begin_image_op(path)
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = getattr(response, "status_code", 0) or 0
            return response
        except _STREAM_CLIENT_EXC:
            # Client disconnected / SSE stream ended — not a server error.
            status = 499
            return _JSONResponse({"detail": "client disconnected"}, status_code=499)
        finally:
            if heavy:
                activity.end_image_op(path)
            elapsed = time.perf_counter() - start
            try:
                threshold = float(os.getenv("ODYSSEUS_SLOW_REQUEST_LOG_SECONDS", "0.75") or "0.75")
            except Exception:
                threshold = 0.75
            if elapsed >= threshold:
                logging.getLogger("app.slow_request").warning(
                    "slow_request method=%s path=%s status=%s elapsed=%.3fs",
                    request.method,
                    request.url.path,
                    status,
                    elapsed,
                )


app.add_middleware(_RequestTimeoutMiddleware)
app.add_middleware(_InteractiveActivityMiddleware)
app.add_middleware(_SlowRequestLogMiddleware)

# ========= AUTH =========
from routes.auth_routes import setup_auth_routes, SESSION_COOKIE

auth_manager = get_auth_manager()
app.state.auth_manager = auth_manager
AUTH_ENABLED = not auth_disabled()
LOCALHOST_BYPASS = os.getenv("LOCALHOST_BYPASS", "false").lower() == "true"
if LOCALHOST_BYPASS:
    logger.warning("LOCALHOST_BYPASS is enabled, loopback requests bypass authentication. Do not expose this instance to a network.")

if AUTH_ENABLED:
    AUTH_EXEMPT_EXACT = {
        "/api/auth/setup",
        "/api/auth/signup",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/status",
        "/api/auth/features",
        "/api/auth/integrations/presets",
        "/api/health",
        "/api/version",
        "/login",
        "/opensearch.xml",
    }
    AUTH_EXEMPT_PREFIXES = ["/static"]
    # Dynamic paths whose own handler proves identity via a path-embedded
    # secret instead of the session/bearer auth. The route handler at
    # routes/task_routes.py validates the per-task `webhook_token` itself
    # and returns 404 on mismatch, so the path is the credential — the
    # UI labels these URLs "no auth needed" precisely because external
    # callers (Zapier, n8n, curl) can't supply a session cookie. Without
    # this exemption AuthMiddleware rejects every POST with 401 before
    # the token is ever checked.
    import re as _re
    AUTH_EXEMPT_PATTERNS = [
        _re.compile(r"^/api/tasks/[^/]+/webhook/[^/]+/?$"),
    ]

    def _is_auth_exempt(path: str) -> bool:
        if path in AUTH_EXEMPT_EXACT:
            return True
        if any(path_is_route_or_child(path, p) for p in AUTH_EXEMPT_PREFIXES):
            return True
        return any(p.match(path) for p in AUTH_EXEMPT_PATTERNS)

    # In-memory token cache: prefix → [(token_id, token_hash, owner, scopes, generation)]. The DB
    # query was running on every API-bearer request and scanning bcrypt
    # checks linearly. With this cache, we hit the DB only when the cache
    # version bumps (token created/revoked) — see _token_cache_invalidate
    # in app.state, called by routes/api_token_routes.
    _token_cache: dict = {}
    _token_cache_lock = _asyncio.Lock()
    _token_cache_dirty = True
    # SHA-256 of a presented token → its cache entry, once bcrypt has accepted it.
    # Tokens are 256-bit random strings, so a fast digest is safe to look up. The
    # map is replaced with the token cache, so any invalidation forgets it.
    _verified_tokens: dict = {}
    # bcrypt releases the GIL; bound it so bad tokens cannot occupy every core.
    _token_check_slots = _asyncio.Semaphore(2)

    def _token_cache_invalidate():
        # Assign through State: writing to its __dict__ would shadow the attribute
        # and leave the cache dirty for good.
        app.state._token_cache_dirty = True
    app.state._token_cache = _token_cache
    app.state._token_cache_dirty = True
    from core.auth import invalidate_token_cache, register_token_cache_invalidator, token_change_marker
    register_token_cache_invalidator(_token_cache_invalidate)
    app.state.invalidate_token_cache = invalidate_token_cache

    def _refresh_token_cache():
        """Rebuild the prefix→[(id,hash)] map from the DB."""
        global _token_cache, _verified_tokens
        from collections import defaultdict
        new_map = defaultdict(list)
        db = SessionLocal()
        try:
            generations = {
                name: auth_manager.get_user_created_stamp(name)
                for name in auth_manager.users
            }
            rows = db.query(ApiToken).filter(ApiToken.is_active == True).all()
            for r in rows:
                owner_key = normalize_known_username(auth_manager.users, getattr(r, "owner", None))
                generation = generations.get(owner_key)
                if generation is None:
                    logger.warning(
                        "Ignoring active API token '%s' for unknown auth user '%s'",
                        getattr(r, "id", ""),
                        getattr(r, "owner", None),
                    )
                    continue
                scopes = [s.strip() for s in (getattr(r, "scopes", "") or "chat").split(",") if s.strip()]
                new_map[r.token_prefix].append((r.id, r.token_hash, owner_key, scopes, generation))
        finally:
            db.close()
        _token_cache = dict(new_map)
        _verified_tokens = {}
        app.state._token_cache = _token_cache
        app.state._token_cache_dirty = False

    def _token_sources():
        """Changes when another process changed the tokens or the accounts."""
        try:
            marker = token_change_marker().stat().st_mtime_ns
        except OSError:
            marker = 0
        return marker, getattr(getattr(app.state, "auth_manager", None), "_last_loaded_mtime", None)

    async def _refresh_token_cache_if_stale():
        sources = _token_sources()
        if getattr(app.state, "_token_cache_sources", None) != sources:
            app.state._token_cache_dirty = True
        if app.state._token_cache_dirty:
            async with _token_cache_lock:
                if app.state._token_cache_dirty:
                    await _asyncio.to_thread(_refresh_token_cache)
                    # As read before loading, so a change meanwhile is noticed next time.
                    app.state._token_cache_sources = sources

    async def _match_api_token(raw_token: str):
        """Return the active (id, hash, owner, scopes, generation) for a token, or None.

        bcrypt takes about 200 ms, so it runs off the event loop and only until a
        token is first accepted. Tokens can be revoked meanwhile, so a match
        counts only if the cache it came from is still current afterwards.
        """
        digest = hashlib.sha256(raw_token.encode()).digest()
        for _ in range(3):
            await _refresh_token_cache_if_stale()
            cache, verified = _token_cache, _verified_tokens
            if digest in verified:
                return verified[digest]
            match = None
            for entry in cache.get(raw_token[:8], ()):
                async with _token_check_slots:
                    accepted = await _asyncio.to_thread(
                        _bcrypt.checkpw, raw_token.encode(), entry[1].encode(),
                    )
                if accepted:
                    match = entry
                    break
            await _refresh_token_cache_if_stale()
            if cache is _token_cache:
                if match:
                    verified[digest] = match
                return match
        return None

    # Headers that prove a request was forwarded by a proxy/tunnel (cloudflared,
    # nginx, Caddy, Tailscale Funnel, …). cloudflared connects to the app FROM
    # 127.0.0.1, so without this check every tunneled request would look like
    # loopback and could bypass auth.
    _PROXY_FWD_HEADERS = (
        "cf-connecting-ip", "cf-ray", "cf-visitor",
        "x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded",
    )

    def _is_trusted_loopback(request: Request) -> bool:
        """True ONLY for a DIRECT loopback connection with no proxy/tunnel
        forwarding headers. A bare ``client.host in ('127.0.0.1','::1')`` check is
        unsafe behind a Cloudflare tunnel / reverse proxy: those connect from
        loopback, so a remote visitor would otherwise inherit local trust and
        slip past LOCALHOST_BYPASS or spoof the internal-tool path. Odysseus's own
        in-process agent loopback calls carry none of these headers, so they still
        qualify."""
        host = request.client.host if request.client else None
        if host not in ("127.0.0.1", "::1"):
            return False
        for _h in _PROXY_FWD_HEADERS:
            if request.headers.get(_h):
                return False
        return True

    class AuthMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            path = get_application_route_path(request.scope)
            # A genuine CORS preflight (OPTIONS + Access-Control-Request-Method)
            # carries no credentials by design and must reach CORSMiddleware to be
            # answered. AuthMiddleware is the outermost middleware, so gating the
            # preflight on auth 401s it before CORS can respond -- which blocks
            # every cross-origin browser/WebView client before the real request
            # is sent. Let real preflights through (only OPTIONS w/ the ACRM
            # header; never a credentialed request).
            if is_cors_preflight(request.method, request.headers):
                return await call_next(request)
            if _is_auth_exempt(path):
                request.state.skipped_login = True
                return await call_next(request)
            # A call from inside this server for one user, such as a Telegram
            # message. wrap() has already set the state of an API token.
            in_process = request.scope.get(InProcessCredential.SCOPE_KEY)
            if isinstance(in_process, InProcessCredential):
                auth_mgr = getattr(app.state, "auth_manager", None) or auth_manager
                created = auth_mgr.get_user_created_stamp(in_process.owner)
                if created is None or created != in_process.owner_created:
                    return JSONResponse(status_code=401, content={"error": "Account is inactive or pending deletion"})
                decision = authorize_api_token_request(request.method, request.scope, in_process.scopes)
                if not decision.allowed:
                    return JSONResponse(status_code=403, content={"error": decision.error})
                return await call_next(request)
            # In-process internal-tool token bypass. Used by the agent
            # tool layer when it HTTP-loopbacks to admin-gated routes
            # (no admin cookie available in that context). Restricted to
            # loopback clients + matching token to keep it locked down.
            try:
                from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN as _ITT, INTERNAL_TOOL_USER
                _hdr = request.headers.get(INTERNAL_TOOL_HEADER)
                if _hdr and secrets.compare_digest(_hdr, _ITT) and _is_trusted_loopback(request):
                    # Impersonation: when the agent's loopback call sets
                    # X-Odysseus-Owner, attribute the request to that user only
                    # if they exist. Authorization checks remain separate; this
                    # is just owner attribution for notes/calendar/etc.
                    _impersonate = (request.headers.get("X-Odysseus-Owner") or "").strip()
                    _auth_mgr = getattr(request.app.state, "auth_manager", None) or auth_manager
                    if _impersonate and _impersonate in getattr(_auth_mgr, "users", {}):
                        request.state.current_user = _impersonate
                    else:
                        request.state.current_user = INTERNAL_TOOL_USER
                    request.state.api_token = False
                    return await call_next(request)
            except Exception as _e:
                logger.warning("Internal tool auth header check failed", exc_info=_e)
            # Allow DIRECT localhost requests (internal service calls from
            # heartbeats etc.). Tunnel/proxy-forwarded requests are excluded by
            # _is_trusted_loopback so LOCALHOST_BYPASS can't be abused over a
            # Cloudflare tunnel / reverse proxy. An explicitly presented ody_
            # bearer token still follows its token capability boundary; local
            # requests without one keep the documented bypass behavior.
            auth_header = request.headers.get("authorization", "")
            auth_scheme, auth_separator, auth_credentials = auth_header.partition(" ")
            raw_api_token = (
                auth_credentials.lstrip(" ")
                if auth_separator and auth_scheme.casefold() == "bearer"
                else ""
            )
            if not raw_api_token.startswith("ody_"):
                raw_api_token = ""
            if (
                LOCALHOST_BYPASS
                and _is_trusted_loopback(request)
                and not raw_api_token
            ):
                return await call_next(request)
            if not auth_manager.is_configured:
                # No users yet — redirect to login for first-time setup
                if not path.startswith("/api/"):
                    return RedirectResponse(
                        url=with_asgi_root_path(request.scope, "/login"),
                        status_code=302,
                    )
                return JSONResponse(status_code=401, content={"error": "Setup required"})

            # --- Bearer token auth (API tokens for external integrations) ---
            if raw_api_token:
                raw_token = raw_api_token
                # Sanity check: tokens are "ody_" + 43 chars of base64
                if len(raw_token) < 12 or len(raw_token) > 100:
                    return JSONResponse(status_code=401, content={"error": "Invalid API token"})
                try:
                    match = await _match_api_token(raw_token)
                    if match:
                        matched_id, _hash, matched_owner, scopes, generation = match
                        matched_scopes = scopes or []
                        auth_mgr = getattr(app.state, "auth_manager", None) or auth_manager
                        if auth_mgr.get_user_created_stamp(matched_owner) != generation:
                            app.state._token_cache_dirty = True
                            return JSONResponse(status_code=401, content={"error": "API token owner account is inactive or pending deletion"})
                        route_decision = authorize_api_token_request(
                            request.method,
                            request.scope,
                            matched_scopes,
                        )
                        if not route_decision.allowed:
                            return JSONResponse(
                                status_code=403,
                                content={"error": route_decision.error},
                            )

                        # Update last_used_at off the hot path. Doing it
                        # inline used to keep the request open across an
                        # extra commit; do it fire-and-forget instead.
                        async def _touch_last_used(tid: str):
                            def _do():
                                _db = SessionLocal()
                                try:
                                    _db.query(ApiToken).filter(ApiToken.id == tid).update(
                                        {"last_used_at": datetime.utcnow()}
                                    )
                                    _db.commit()
                                finally:
                                    _db.close()
                            try:
                                await _asyncio.to_thread(_do)
                            except Exception as _e:
                                logger.debug("Failed to update token last_used_at", exc_info=_e)
                        _asyncio.create_task(_touch_last_used(matched_id))
                        # Keep bearer-token callers out of normal cookie/user
                        request.state.current_user = "api"
                        request.state.api_token = True
                        request.state.api_token_id = matched_id
                        request.state.api_token_owner = matched_owner
                        request.state.owner_created = generation
                        request.state.api_token_scopes = matched_scopes
                        return await call_next(request)
                except Exception:
                    logger.warning("API token auth error", exc_info=False)
                # Invalid bearer token — reject immediately
                return JSONResponse(status_code=401, content={"error": "Invalid API token"})

            # --- Cookie-based session auth ---
            token = request.cookies.get(SESSION_COOKIE)
            identity = auth_manager.get_session_identity(token)
            if identity is None:
                if path.startswith("/api/"):
                    return JSONResponse(status_code=401, content={"error": "Not authenticated"})
                return RedirectResponse(
                    url=with_asgi_root_path(request.scope, "/login"),
                    status_code=302,
                )

            # Attach current username to request state for downstream routes
            request.state.current_user, request.state.owner_created = identity
            request.state.api_token = False
            return await call_next(request)

    app.add_middleware(AuthMiddleware)
    logger.info("Auth middleware enabled (AUTH_ENABLED=true)")
else:
    logger.info("Auth middleware disabled (set AUTH_ENABLED=true to enable)")

# ========= STATIC FILES =========
os.makedirs(STATIC_DIR, exist_ok=True)


_static_files = CachedStaticFiles(directory=STATIC_DIR)
app.mount("/static", _static_files, name="static")

# ========= GENERATED IMAGES =========
@app.get("/api/generated-image/{filename}")
async def serve_generated_image(
    filename: str,
    request: Request,
    thumb: bool = False,
    w: int = 600,
):
    """Serve generated images from the data directory.

    ``?thumb=1&w=600`` returns a cached WebP preview for gallery tiles. The
    original bytes are still served for the full-size viewer and downloads.
    """
    # 1. Validate filename syntax upfront, rejecting malformed requests (400)
    # without probing the filesystem or database.
    from src.generated_images import GENERATED_IMAGE_RE
    if not isinstance(filename, str) or not GENERATED_IMAGE_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")

    # 2. Ownership verification:
    # If auth is enabled, verify caller identity, delegated token scope, and
    # ownership BEFORE probing disk, preventing existence oracles during
    # outages or unauthorized requests.
    from src.auth_helpers import (
        auth_disabled,
        effective_user,
        is_delegated_credential,
        require_api_token_scope,
    )
    if not auth_disabled():
        if is_delegated_credential(request):
            _user = require_api_token_scope(request, "chat")
        else:
            _user = effective_user(request)
        if not _user:
            raise HTTPException(status_code=401, detail="Not authenticated")

        from src.generated_images import get_registered_image_owner
        _reg_owner = get_registered_image_owner(filename)
        if _reg_owner is not None:
            if _reg_owner != _user:
                raise HTTPException(status_code=404, detail="Image not found")
        else:
            try:
                from core.database import (
                    SessionLocal as _SL,
                    GalleryImage as _GI,
                    Session as _DbSession,
                    ChatMessage as _CM,
                )
                _db = _SL()
                try:
                    _row = _db.query(_GI).filter(_GI.filename == filename).first()
                    if _row is not None:
                        if _row.owner:
                            if _row.owner != _user:
                                raise HTTPException(status_code=404, detail="Image not found")
                        elif _row.session_id:
                            _sess = _db.query(_DbSession).filter(_DbSession.id == _row.session_id).first()
                            if not _sess or not _sess.owner or _sess.owner != _user:
                                raise HTTPException(status_code=404, detail="Image not found")
                        else:
                            # Gallery record has no owner or session link -> fail closed
                            raise HTTPException(status_code=404, detail="Image not found")
                    else:
                        # Rowless image: check if referenced in a chat session owned by this user
                        _chat_ref = (
                            _db.query(_CM.id)
                            .join(_DbSession, _CM.session_id == _DbSession.id)
                            .filter(_DbSession.owner == _user, _CM.meta_data.like(f"%{filename}%"))
                            .first()
                        )
                        if not _chat_ref:
                            raise HTTPException(status_code=404, detail="Image not found")
                finally:
                    _db.close()
            except HTTPException:
                raise
            except Exception as _e:
                logger.warning("Image ownership verification failed for %r", filename, exc_info=_e)
                raise HTTPException(status_code=503, detail="Ownership verification unavailable")

    # 3. Resolve confined path and verify existence on disk
    img_path = resolve_generated_image_path(filename)

    ext = filename.rsplit('.', 1)[-1].lower()
    mime = {
        "png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
        "webp": "image/webp", "gif": "image/gif",
        "mp4": "video/mp4", "mov": "video/quicktime", "webm": "video/webm",
        "mkv": "video/x-matroska", "m4v": "video/mp4",
    }.get(ext, "application/octet-stream")
    if thumb and mime.startswith("image/"):
        try:
            thumb_path = await build_generated_image_thumbnail_async(img_path, width=w)
            return FileResponse(
                str(thumb_path),
                media_type="image/webp",
                headers=GENERATED_IMAGE_HEADERS,
            )
        except Exception as exc:
            logger.warning("Thumbnail generation failed for %r: %s", filename, exc)
    return FileResponse(
        str(img_path),
        media_type=mime,
        headers=GENERATED_IMAGE_HEADERS,
    )

# ========= YOUTUBE INIT =========
from services.youtube import init_youtube
init_youtube()

# ========= RAG (vector document RAG) =========
# VectorRAG (ChromaDB-backed personal-document semantic search). Initialized
# lazily via get_rag_manager() — returns None if ChromaDB isn't reachable
# (no server running on the configured host:port), in which case personal-doc
# routes return a clean 503 instead of busy-retrying every request.
#
# Note: this was previously hardcoded off because chromadb 1.4.1 / pydantic
# 2.12 were mutually incompatible at the time. With the current pins
# (chromadb 1.5.x + pydantic 2.13.x) the init works and Personal Docs
# (POST /api/personal/add_directory etc.) is functional again.
from src.rag_singleton import get_rag_manager
rag_manager = get_rag_manager()
rag_available = rag_manager is not None
if rag_available:
    logger.info("Vector document RAG initialized")
else:
    logger.info(
        "Vector document RAG not available at startup "
        "(ChromaDB may not be reachable yet — routes will retry lazily)"
    )

# ========= IMPORT CONFIG =========
from src.config import config

# ========= COMPONENT INITIALIZATION =========
from src.app_initializer import initialize_managers

components = initialize_managers(BASE_DIR, rag_manager)

session_manager   = components["session_manager"]
from src.assistant_log import set_session_manager as _set_asst_sm
_set_asst_sm(session_manager)
# Set the global session manager singleton (used by core.models.Session.add_message)
from core.models import set_session_manager_instance
set_session_manager_instance(session_manager)
app.state.session_manager = session_manager
memory_manager    = components["memory_manager"]
memory_vector     = components.get("memory_vector")
upload_handler    = components["upload_handler"]
app.state.upload_handler = upload_handler
personal_docs_mgr = components["personal_docs_manager"]
app.state.personal_docs_manager = personal_docs_mgr
api_key_manager   = components["api_key_manager"]
preset_manager    = components["preset_manager"]
chat_processor    = components["chat_processor"]
research_handler  = components["research_handler"]
app.state.research_handler = research_handler
chat_handler      = components["chat_handler"]
model_discovery   = components["model_discovery"]
skills_manager    = components["skills_manager"]

# TTS
from services.tts import get_tts_service

tts_service = get_tts_service()
logger.info("TTS service initialized (provider managed via admin settings)")

# ========= EXCEPTION HANDLERS =========
@app.exception_handler(SessionNotFoundError)
async def session_not_found_handler(request: Request, exc: SessionNotFoundError):
    return JSONResponse(status_code=404, content={"error": "SESSION_NOT_FOUND", "message": str(exc)})

@app.exception_handler(InvalidFileUploadError)
async def invalid_file_upload_handler(request: Request, exc: InvalidFileUploadError):
    return JSONResponse(status_code=400, content={"error": "INVALID_FILE_UPLOAD", "message": str(exc)})

@app.exception_handler(LLMServiceError)
async def llm_service_error_handler(request: Request, exc: LLMServiceError):
    return JSONResponse(status_code=502, content={"error": "LLM_SERVICE_ERROR", "message": str(exc)})

@app.exception_handler(WebSearchError)
async def web_search_error_handler(request: Request, exc: WebSearchError):
    return JSONResponse(status_code=502, content={"error": "WEB_SEARCH_ERROR", "message": str(exc)})

from routes.email.email_helpers import EmailNotConfiguredError

@app.exception_handler(EmailNotConfiguredError)
async def email_not_configured_handler(request: Request, exc: EmailNotConfiguredError):
    message = f"{exc}. Add or check your email account under Settings > Integrations."
    return JSONResponse(status_code=409, content={"error": "EMAIL_NOT_CONFIGURED", "message": message, "detail": message})

# ========= WEBHOOK MANAGER =========
from src.webhook_manager import WebhookManager

webhook_manager = WebhookManager(api_key_manager=api_key_manager)

# ========= INCLUDE ROUTERS =========

# Auth
auth_router = setup_auth_routes(auth_manager)
app.include_router(auth_router)


@app.post("/api/activity/heartbeat")
async def activity_heartbeat(request: Request):
    from functools import partial
    from src.interactive_gate import (
        mark_browser_activity,
        maybe_stop_background_tasks_for_heartbeat,
    )

    await mark_browser_activity()
    asyncio.create_task(maybe_stop_background_tasks_for_heartbeat(partial(_stop_own_background_tasks, request)))
    return {"ok": True}


# Uploads
from routes.upload_routes import setup_upload_routes
upload_router, upload_cleanup_func = setup_upload_routes(upload_handler)
app.include_router(upload_router)
upload_cleanup_task = None

# Emoji SVG proxy (same-origin, lazy-cached Twemoji) — lets the chat render
# emojis as flat SVG instead of system color glyphs.
from routes.emoji_routes import setup_emoji_routes
app.include_router(setup_emoji_routes())

# Sessions
from routes.session_routes import setup_session_routes
session_config = {"REQUEST_TIMEOUT": REQUEST_TIMEOUT, "OPENAI_API_KEY": OPENAI_API_KEY, "SESSIONS_FILE": SESSIONS_FILE}
app.include_router(setup_session_routes(
    session_manager,
    session_config,
    webhook_manager=webhook_manager,
    upload_handler=upload_handler,
    skills_manager=skills_manager,
))

# Per-chat execution policy (Plan / Ask / Auto / YOLO), owner-only.
from routes.execution_policy_routes import router as execution_policy_router
app.include_router(execution_policy_router)

# Admin Danger Zone wipes (Settings → System → Danger Zone)
from routes.admin_wipe.admin_wipe_routes import setup_admin_wipe_routes
app.include_router(setup_admin_wipe_routes(session_manager, memory_vector))

# Memory
from routes.memory.memory_routes import setup_memory_routes
memory_router = setup_memory_routes(memory_manager, session_manager, memory_vector=memory_vector)
app.include_router(memory_router)
from routes.skills_routes import setup_skills_routes
app.include_router(setup_skills_routes(skills_manager))

# Chat
from routes.chat_routes import setup_chat_routes
app.include_router(setup_chat_routes(
    session_manager, chat_handler, chat_processor,
    memory_manager, research_handler, upload_handler,
    memory_vector=memory_vector,
    webhook_manager=webhook_manager,
    skills_manager=skills_manager,
))

# Research (background deep-research tasks)
from routes.research.research_routes import setup_research_routes
app.include_router(setup_research_routes(research_handler, session_manager=session_manager))

# History
from routes.history.history_routes import setup_history_routes
history_router = setup_history_routes(session_manager, upload_handler=upload_handler)
app.include_router(history_router)

# Search
from routes.search.search_routes import setup_search_routes
from src.domain_vector import get_domain_vector_store
app.include_router(setup_search_routes(config, domain_store=get_domain_vector_store))

# Presets
from routes.preset_routes import setup_preset_routes
app.include_router(setup_preset_routes(preset_manager))

# Diagnostics
from routes.diagnostics_routes import setup_diagnostics_routes
app.include_router(setup_diagnostics_routes(rag_manager, rag_available, research_handler, memory_vector))

# Cleanup
from routes.cleanup.cleanup_routes import setup_cleanup_routes
app.include_router(setup_cleanup_routes(session_manager))

# Personal docs
from routes.personal_routes import setup_personal_routes
app.include_router(setup_personal_routes(personal_docs_mgr, rag_manager, rag_available))

# Embedding model management
from routes.embedding_routes import setup_embedding_routes
app.include_router(setup_embedding_routes())

# Models
from routes.model_routes import setup_model_routes
app.include_router(setup_model_routes(model_discovery))

# GitHub Copilot device-flow login
from routes.copilot_routes import setup_copilot_routes
app.include_router(setup_copilot_routes())

# ChatGPT Subscription device-flow login
from routes.chatgpt_subscription_routes import setup_chatgpt_subscription_routes
app.include_router(setup_chatgpt_subscription_routes())

# TTS
from routes.tts_routes import setup_tts_routes
app.include_router(setup_tts_routes(tts_service))

# Documents (artifacts/canvas)
from routes.document.document_routes import setup_document_routes
document_router = setup_document_routes(session_manager, upload_handler)
app.include_router(document_router)

# Signatures (reusable image stamps)
from routes.signature_routes import setup_signature_routes
app.include_router(setup_signature_routes())

# Gallery (image library)
from routes.gallery.gallery_routes import setup_gallery_routes
app.include_router(setup_gallery_routes())

# Persisted image-editor drafts (server-backed projects)
from routes.editor_draft_routes import setup_editor_draft_routes
app.include_router(setup_editor_draft_routes())

# Natural-language editor planning (planner wired to the configured chat model)
from routes.editor_agent_routes import setup_editor_agent_routes
app.include_router(setup_editor_agent_routes())

# Scheduled tasks + event bus
from src.task_scheduler import TaskScheduler
task_scheduler = TaskScheduler(session_manager)
from src.event_bus import set_task_scheduler
set_task_scheduler(task_scheduler)
from routes.task.task_routes import setup_task_routes
app.include_router(setup_task_routes(task_scheduler))

from routes.assistant_routes import setup_assistant_routes
app.include_router(setup_assistant_routes(task_scheduler))

# Link previews for clicked chat hyperlinks
from routes.link_preview_routes import setup_link_preview_routes
app.include_router(setup_link_preview_routes())

# Calendar (CalDAV)
from routes.calendar_routes import setup_calendar_routes
calendar_router = setup_calendar_routes(upload_handler=upload_handler)
app.include_router(calendar_router)

# Shell (user-facing command execution)
from routes.shell_routes import setup_shell_routes
app.include_router(setup_shell_routes())

# Cookbook (model download/serve/cache, cookbook state sync)
from routes.cookbook_routes import setup_cookbook_routes
app.include_router(setup_cookbook_routes())

from routes.workspace_routes import setup_workspace_routes
app.include_router(setup_workspace_routes())

# Hardware model fitting (cookbook "What Fits?" tab)
from routes.hwfit_routes import setup_hwfit_routes
app.include_router(setup_hwfit_routes())

# Model A/B Comparison
from routes.compare.compare_routes import setup_compare_routes
app.include_router(setup_compare_routes(session_manager))

# User Preferences
from routes.prefs_routes import setup_prefs_routes
app.include_router(setup_prefs_routes())

# Backup (export/import user data)
from routes.backup_routes import setup_backup_routes
app.include_router(setup_backup_routes(memory_manager, preset_manager, skills_manager))

from routes.font_routes import setup_font_routes
app.include_router(setup_font_routes())

# Per-model generation settings (Settings → Added Models)
from routes.model_customization import setup_model_customization_routes
app.include_router(setup_model_customization_routes())

# Server-side live browser (login handoff + streaming view)
from routes.live_browser.live_browser_routes import setup_live_browser_routes
app.include_router(setup_live_browser_routes())


# MCP (Model Context Protocol)
from src.mcp_manager import McpManager
from src.agent_tools import set_mcp_manager
from routes.mcp.mcp_routes import setup_mcp_routes

mcp_manager = McpManager()
set_mcp_manager(mcp_manager)
app.include_router(setup_mcp_routes(mcp_manager))
logger.info("MCP routes initialized")

# AI Interaction tools (debates, pipelines, self-managing AI, UI control)
from src.ai_interaction import set_session_manager as set_ai_session_manager, set_memory_manager as set_ai_memory_manager, set_rag_manager as set_ai_rag_manager
set_ai_session_manager(session_manager)
set_ai_memory_manager(memory_manager, memory_vector)
set_ai_rag_manager(rag_manager, personal_docs_mgr)
logger.info("AI interaction tools initialized (session, memory, RAG, UI control)")

# Webhooks
from routes.webhook.webhook_routes import setup_webhook_routes
app.include_router(setup_webhook_routes(webhook_manager, auth_manager, session_manager, api_key_manager))

# API Tokens
from routes.api_token_routes import setup_api_token_routes
app.include_router(setup_api_token_routes())

from routes.telegram_routes import setup_telegram_routes
from src.telegram.service import TelegramService
telegram_service = TelegramService(app=app, session_manager=session_manager, auth_manager=auth_manager)
app.include_router(setup_telegram_routes(telegram_service, auth_manager))

logger.info("Webhook & API token routes initialized")

# Notes (Google Keep-style notes/todos)
from routes.note.note_routes import setup_note_routes
app.include_router(setup_note_routes(task_scheduler, upload_handler=upload_handler))

# Email
from routes.email_routes import setup_email_routes
email_router = setup_email_routes()
app.include_router(email_router)

# Codex integration — HTTP surface for the Codex plugin/MCP bridge. Reuses
# api_token scopes (todos:read|write, email:read|draft|send) so external
# Codex sessions can only touch the data the user explicitly allowed. Mounted
# AFTER email so the codex_routes can borrow the email router for shared
# search/threading helpers.
from routes.codex_routes import setup_codex_routes, setup_claude_routes
app.include_router(setup_codex_routes(
    email_router=email_router,
    memory_router=memory_router,
    calendar_router=calendar_router,
    document_router=document_router,
    history_router=history_router,
))
app.include_router(setup_claude_routes())

from routes.vault.vault_routes import setup_vault_routes
app.include_router(setup_vault_routes())

# Contacts (CardDAV)
from routes.contacts.contacts_routes import setup_contacts_routes
app.include_router(setup_contacts_routes())

from companion import setup_companion_routes
app.include_router(setup_companion_routes())

# ========= ROUTES (kept in app.py) =========

@app.get("/opensearch.xml")
async def opensearch_description(request: Request):
    """OpenSearch descriptor so Firefox can add Odysseus as a search engine."""
    base = str(request.base_url).rstrip("/")
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<OpenSearchDescription xmlns="http://a9.com/-/spec/opensearch/1.1/">\n'
        '  <ShortName>SearxNG</ShortName>\n'
        '  <Description>Search with SearxNG</Description>\n'
        '  <InputEncoding>UTF-8</InputEncoding>\n'
        '  <Image width="16" height="16" type="image/x-icon">' + base + '/static/icon.ico</Image>\n'
        '  <Url type="text/html" method="get" template="' + base + '/?q={searchTerms}"/>\n'
        '</OpenSearchDescription>\n'
    )
    return Response(content=xml, media_type="application/opensearchdescription+xml")

@app.get("/")
async def serve_index(request: Request):
    static_path = abs_join(BASE_DIR, "static/index.html")
    if os.path.exists(static_path):
        return serve_html_with_nonce(request, static_path, _static_files.version)
    # No static bundle — fall back to a root-level index.html if one is shipped.
    # If neither exists, serve_html_with_nonce logs it and returns a generic 500:
    # a missing index.html is a broken deployment (server fault), not a client
    # "not found". This keeps the app-shell route consistent with the other
    # bundled-template routes instead of mislabelling the fault as a 404.
    return serve_html_with_nonce(request, abs_join(BASE_DIR, "index.html"))

@app.get("/notes")
async def serve_notes(request: Request):
    return await serve_index(request)

@app.get("/calendar")
async def serve_calendar(request: Request):
    return await serve_index(request)

# Per-tool deep-link routes — all serve the same SPA, the JS auto-opens
# the matching modal based on window.location.pathname. Each route also
# gets a unique favicon + page title via inline script in index.html so
# bookmarks render with tool-specific icons.
@app.get("/cookbook")
async def serve_cookbook(request: Request):
    return await serve_index(request)

@app.get("/email")
async def serve_email(request: Request):
    return await serve_index(request)

@app.get("/memory")
async def serve_memory(request: Request):
    return await serve_index(request)

@app.get("/gallery")
async def serve_gallery(request: Request):
    return await serve_index(request)

@app.get("/tasks")
async def serve_tasks(request: Request):
    return await serve_index(request)

@app.get("/library")
async def serve_library(request: Request):
    return await serve_index(request)

@app.get("/backgrounds")
async def serve_backgrounds(request: Request):
    """Sandbox page for prototyping background effects. No auth required."""
    return serve_html_with_nonce(request, abs_join(BASE_DIR, "static/backgrounds.html"))

@app.get("/login")
async def serve_login(request: Request):
    if not AUTH_ENABLED:
        return RedirectResponse(url="/", status_code=302)
    return serve_html_with_nonce(request, abs_join(BASE_DIR, "static/login.html"))

@app.get("/api/version")
async def get_version():
    from core.constants import APP_BUILD_VERSION, APP_SOURCE_COMMIT, APP_VERSION
    return {
        "version": APP_VERSION,
        "build": APP_BUILD_VERSION,
        "source_commit": APP_SOURCE_COMMIT,
    }


_DEBUG_INFO_GIT = None


@app.get("/api/debug-info")
async def get_debug_info(request: Request):
    """Non-secret runtime details for the "Copy chat" debug block (key presence only).

    The server's search setup and environment are for administrators.
    """
    global _DEBUG_INFO_GIT
    import os
    import subprocess
    from datetime import timedelta
    from core.constants import APP_BUILD_VERSION, APP_SOURCE_COMMIT, APP_VERSION
    from src.settings import load_settings

    root = os.path.dirname(os.path.abspath(__file__))
    if _DEBUG_INFO_GIT is None:
        try:
            out = await asyncio.to_thread(
                subprocess.run,
                ["git", "-C", root, "status", "--porcelain", "--untracked-files=no"],
                capture_output=True, text=True, timeout=5,
            )
            _DEBUG_INFO_GIT = bool(out.stdout.strip()) if out.returncode == 0 else None
        except Exception:
            _DEBUG_INFO_GIT = None

    app_info = {
        "version": APP_VERSION, "build": APP_BUILD_VERSION,
        "source_commit": APP_SOURCE_COMMIT, "local_changes": _DEBUG_INFO_GIT,
    }
    try:
        require_admin(request)
    except HTTPException:
        return {"app": app_info}

    def _mtime(rel):
        try:
            ts = os.path.getmtime(os.path.join(root, rel))
        except OSError:
            return None
        return datetime.fromtimestamp(ts, timezone.utc).astimezone(
            timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")

    s = dict(load_settings())
    key_fields = {
        "brave": "brave_api_key", "google_pse": "google_pse_key", "tavily": "tavily_api_key",
        "serper": "serper_api_key", "you_com": "ydc_api_key",
    }
    legacy = bool(str(s.get("search_api_key") or "").strip())
    keys = {p: bool(str(s.get(f) or "").strip()) or (legacy and p != "you_com") for p, f in key_fields.items()}
    env_names = (
        "ODYSSEUS_SEARCH_PROVIDER", "ODYSSEUS_SPEC_ROUTER_MODEL", "ODYSSEUS_SPEC_MODE",
        "ODYSSEUS_SPEC_TOOL_FORMAT", "ODYSSEUS_SPEC_THINK_ROUTER", "ODYSSEUS_SPEC_THINK_MODEL",
        "ODYSSEUS_SPEC_THINK_MIN_P",
    )
    return {
        "app": app_info,
        "search": {
            "provider": os.environ.get("ODYSSEUS_SEARCH_PROVIDER", "").strip().lower()
            or s.get("search_provider") or "searxng",
            "fallback_chain": list(s.get("search_fallback_chain") or []),
            "research_provider": s.get("research_search_provider") or "",
            "result_count": s.get("search_result_count"),
            "keys": keys,
        },
        "harness": {
            "updated": _mtime("src/agent_runtime/canonical_engine.py"),
            "ui_updated": _mtime("static/js/chat.js"),
            "env": {k: os.environ[k] for k in env_names if k in os.environ},
        },
    }


@app.get("/api/busy")
async def get_busy():
    """Report in-flight heavy work so a deploy can wait instead of dropping it."""
    from src import activity
    return {
        "busy_image_ops": activity.heavy_image_ops_active(),
        **activity.activity(),
    }

@app.get("/api/health")
async def health_check() -> Dict[str, str]:
    return {"status": "healthy", "timestamp": datetime.now(timezone.utc).isoformat()}

@app.post("/api/client-perf")
async def client_perf(request: Request):
    """Low-volume frontend timing reports for stalls that happen before SSE logs."""
    try:
        data = await request.json()
    except Exception:
        data = {}
    try:
        kind = str(data.get("type") or "client").replace("\n", " ")[:80]
        total_ms = float(data.get("total_ms") or 0)
        stages = data.get("stages") if isinstance(data.get("stages"), list) else []
        stage_txt = " ".join(
            f"{str(s.get('name') or '')[:40]}={float(s.get('delta_ms') or 0):.0f}ms"
            for s in stages[:20]
            if isinstance(s, dict)
        )
        extra = str(data.get("extra") or "").replace("\n", " ")[:200]
        logging.getLogger("app.client_perf").warning(
            "client_perf type=%s total=%.0fms %s%s",
            kind,
            total_ms,
            stage_txt,
            f" extra={extra}" if extra else "",
        )
    except Exception:
        logging.getLogger("app.client_perf").debug("client_perf log failed", exc_info=True)
    return {"ok": True}

@app.get("/api/ready")
async def readiness_check() -> JSONResponse:
    """Readiness / integrity self-check — DB, data dir, local-first storage.

    Unlike /api/health (liveness), this returns 503 unless every critical
    subsystem is whole, so an orchestrator can gate traffic on real readiness.
    """
    from src.readiness import check_readiness
    result = check_readiness()
    return JSONResponse(status_code=200 if result.get("ready") else 503, content=result)

@app.get("/api/runtime")
async def runtime_info() -> Dict[str, object]:
    in_docker = os.path.exists("/.dockerenv")
    if not in_docker:
        try:
            with open("/proc/1/cgroup", "r", encoding="utf-8", errors="ignore") as fh:
                cg = fh.read()
            in_docker = any(marker in cg for marker in ("docker", "containerd", "kubepods"))
        except Exception:
            in_docker = False
    ollama_url = (
        os.getenv("OLLAMA_BASE_URL")
        or os.getenv("OLLAMA_URL")
        or ("http://host.docker.internal:11434/v1" if in_docker else "http://127.0.0.1:11434/v1")
    )
    network_mode = os.getenv("ODYSSEUS_CONTAINER_NETWORK_MODE", "").strip()
    host_gateway_reachable = False
    host_gateway_address = ""
    if in_docker and network_mode != "host":
        try:
            resolved = socket.getaddrinfo("host.docker.internal", None)
            for item in resolved:
                sockaddr = item[4] if len(item) >= 5 else ()
                candidate = sockaddr[0] if sockaddr else ""
                if candidate:
                    host_gateway_address = str(candidate)
                    break
            host_gateway_reachable = True
        except OSError:
            host_gateway_reachable = False
        if not host_gateway_address:
            host_gateway_address = _docker_default_gateway_ip()
    container: Dict[str, object] = {
        "engine": "docker" if in_docker else "",
        "networkMode": network_mode,
        "hostAccess": bool(in_docker and network_mode == "host"),
        "hostGatewayReachable": host_gateway_reachable,
    }
    if host_gateway_address:
        container["hostGatewayAddress"] = host_gateway_address
    command_names = (
        "ip",
        "ss",
        "arp",
        "nmap",
        "ping",
        "dig",
        "ssh",
        "git",
        "docker",
    )
    commands = {name: bool(shutil.which(name)) for name in command_names}
    capabilities = {
        "networkInspection": bool(commands["ip"] and (commands["ss"] or commands["arp"])),
        "lanScan": bool(commands["nmap"]),
        "dnsLookup": bool(commands["dig"]),
        "sshClient": bool(commands["ssh"]),
        "git": bool(commands["git"]),
        "dockerClient": bool(commands["docker"]),
    }
    return {
        "in_docker": in_docker,
        "ollama_base_url": ollama_url,
        "container": container,
        "commands": commands,
        "capabilities": capabilities,
    }


def _docker_default_gateway_ip() -> str:
    try:
        with open("/proc/net/route", "r", encoding="utf-8", errors="ignore") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) < 3 or parts[1] != "00000000":
                    continue
                raw = parts[2]
                if len(raw) != 8:
                    continue
                octets = [str(int(raw[i:i + 2], 16)) for i in range(6, -1, -2)]
                return ".".join(octets)
    except Exception:
        return ""
    return ""

# ========= LIFECYCLE =========

@asynccontextmanager
async def _lifespan(application):
    """Own application services for one ASGI lifespan."""
    from src import shutdown

    config = getattr(application.state, "_native_arbitration_config", None)
    if config is not None:
        if (application is not app or shutdown.is_shutting_down()
                or getattr(application.state, "_native_arbitration_started", False)):
            raise RuntimeError("Native arbitration requires a fresh application process")
        application.state._native_arbitration_started = True
    native = None
    from src.workspace_broker import runtime as protected_runtime
    try:
        # SEC-01: a launcher-configured protected workspace is authenticated
        # and status-reconciled before any run can start, or startup fails.
        await protected_runtime.open_configured_workspace(hv2_bootstrap_ownership)
        if config is not None:
            from src.agent_runtime.native_lifecycle import NativeArbitrationLifecycle

            native = NativeArbitrationLifecycle.start(config)
        await _startup_event()
        if native is not None:
            if shutdown.is_shutting_down():
                raise RuntimeError("Shutdown interrupted native arbitration startup")
            application.state._native_arbitration = native
            native = None  # Shutdown now owns the published binding.
        yield
    finally:
        if native is not None:
            native.close()
            unfinished = await native.drain(10)
            if unfinished:
                logger.warning("Native startup cleanup left %s operation(s) unfinished", unfinished)
        await _shutdown_event(application)
        protected_runtime.close_protected_workspace()

app.router.lifespan_context = _lifespan


async def _startup_event():
    global upload_cleanup_task
    from src import shutdown
    if shutdown.is_shutting_down():
        return
    logger.info("Application starting up...")

    # Enforce single-writer deployment contract across processes
    _writer_lock_path = os.path.join(DATA_DIR, "odysseus.lock")
    os.makedirs(DATA_DIR, exist_ok=True)
    _lock_f = open(_writer_lock_path, "a+b")
    if os.name != "nt":
        import fcntl
        try:
            fcntl.flock(_lock_f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            app.state._writer_lock_file = _lock_f
            logger.info("Acquired single-writer deployment lock (%s)", _writer_lock_path)
        except (BlockingIOError, OSError) as e:
            _lock_f.close()
            logger.error(
                "Another Odysseus process holds the writer lock (%s). "
                "Odysseus enforces a single-writer deployment: %s",
                _writer_lock_path, e
            )
            raise RuntimeError(
                f"Concurrent writer deployment detected on {_writer_lock_path}; another process is running. Aborting startup."
            ) from e

    webhook_manager.set_loop(asyncio.get_running_loop())
    # Wipe any leftover explicitly-marked incognito sessions from previous process
    # (never infers incognito state from display names like Nobody or Incognito).
    try:
        from src.incognito_cleanup import purge_incognito_sessions
        purge_incognito_sessions(
            startup_mode=True,
            session_manager=session_manager,
            limit=500,
        )
    except Exception as e:
        logger.debug("Incognito purge skipped (%s)", type(e).__name__)
    # Strong refs to fire-and-forget startup tasks. Without this, Python may
    # GC tasks created with `asyncio.create_task(...)` before they finish.
    _startup_tasks: list[asyncio.Task] = getattr(app.state, "_startup_tasks", [])
    app.state._startup_tasks = _startup_tasks
    from src.background_tool_jobs import BackgroundToolJobs
    from routes.chat_routes import _active_streams
    from src import agent_runs
    app.state.background_tool_jobs = BackgroundToolJobs(
        is_busy=lambda sid: sid in _active_streams or agent_runs.is_active(sid),
        session_manager=session_manager, research_handler=research_handler,
    )
    app.state.background_tool_delivery_task = asyncio.create_task(app.state.background_tool_jobs.run())
    _startup_tasks.append(app.state.background_tool_delivery_task)
    if upload_cleanup_func:
        upload_cleanup_task = asyncio.create_task(upload_cleanup_func())
    # Does nothing unless an administrator turned Telegram on.
    await telegram_service.start()
    # Always-on monitor that auto-continues the agent when a background bash
    # job (#!bg) finishes — re-invokes the turn with the job output.
    try:
        from src.bg_monitor import start_bg_monitor
        _startup_tasks.append(start_bg_monitor())
    except Exception as _e:
        logger.warning("Failed to start background-job monitor: %s", _e)
    # MCP servers can be slow or blocked by local tooling. Connect them after
    # the web server is accepting traffic instead of delaying the whole UI.
    async def _startup_mcp_connections():
        try:
            from src.builtin_mcp import register_builtin_servers
            await register_builtin_servers(mcp_manager)
        except Exception as e:
            logger.warning(f"Built-in MCP registration failed (non-critical): {type(e).__name__}: {e}")
        if shutdown.is_shutting_down():
            return
        try:
            await mcp_manager.connect_all_enabled()
        except asyncio.TimeoutError:
            logger.warning("User MCP startup timed out (non-critical)")
        except Exception as e:
            logger.warning(f"MCP startup failed (non-critical): {type(e).__name__}: {e}")

    _startup_tasks.append(asyncio.create_task(_startup_mcp_connections()))

    # Semantic tool selection is part of the agent serving contract. Initialize
    # it in a background thread by default so startup remains nonblocking while
    # harness deployments can wait for the explicit readiness state.
    from src.tool_index import prewarm_tool_index, tool_index_prewarm_enabled
    if tool_index_prewarm_enabled():
        async def _warmup_tool_index():
            status = await asyncio.to_thread(prewarm_tool_index)
            if status.get("ready"):
                logger.info(
                    "[startup] Tool index pre-warmed lanes=%s tools=%s duration_ms=%s",
                    [lane.get("name") for lane in status.get("lanes", [])],
                    status.get("builtin_tools"),
                    status.get("duration_ms"),
                )
            else:
                logger.warning(
                    "Tool index warmup degraded (non-critical): %s",
                    status.get("error_type") or status.get("state"),
                )

        _startup_tasks.append(asyncio.create_task(_warmup_tool_index()))
    else:
        logger.info("Tool index prewarm disabled (ODYSSEUS_TOOL_INDEX_PREWARM=0)")

    # Model endpoint pings remain opt-in. They can compete with the first seconds
    # of UI use on slow or busy machines and are not required for local startup.
    _startup_warmups_enabled = str(os.getenv("ODYSSEUS_STARTUP_WARMUPS", "")).lower() in {"1", "true", "yes", "on"}
    if _startup_warmups_enabled:
        async def _warmup_endpoints():
            try:
                import httpx
                urls = (
                    await asyncio.to_thread(model_discovery.warmup_ping_urls)
                    if model_discovery else []
                )
                for url in urls:
                    try:
                        async with httpx.AsyncClient(timeout=5.0) as client:
                            await client.get(url)
                        logger.info(f"Warmup ping OK: {url}")
                    except Exception as e:
                        logger.debug(f"Warmup ping failed for endpoint: {e}")
            except Exception as e:
                logger.debug(f"Warmup ping skipped: {e}")

        _startup_tasks.append(asyncio.create_task(_warmup_endpoints()))
    else:
        logger.info("Model endpoint warmups disabled (set ODYSSEUS_STARTUP_WARMUPS=1 to enable)")

    # Keep-alive is opt-in. The ping path performs model discovery, and when
    # stale LAN endpoints are configured it can add periodic backend pressure
    # that delays unrelated UI requests such as Notes/Documents.
    _keepalive_enabled = str(os.getenv("ODYSSEUS_MODEL_KEEPALIVE", "")).lower() in {"1", "true", "yes", "on"}
    if _keepalive_enabled:
        async def _keepalive_loop():
            while True:
                try:
                    await asyncio.sleep(60)
                    await _warmup_endpoints()
                except Exception as e:
                    logger.warning(f"Keepalive loop error: {e}")
                    await asyncio.sleep(300)  # Back off on error

        _startup_tasks.append(asyncio.create_task(_keepalive_loop()))

    async def _ensure_default_tasks():
        # Create/reconcile default automation tasks + personal assistant for every user.
        owners = set()
        try:
            import json as _json
            auth_path = AUTH_FILE
            with open(auth_path, encoding="utf-8") as f:
                users = _json.load(f).get("users", {})
            owners.update(users.keys())
        except Exception as e:
            logger.debug(f"Default task auth-owner scan: {e}")

        # Also reconcile owners already present in scheduled_tasks. This cleans
        # up stale/demo/deleted-user built-ins that are no longer in auth.json;
        # otherwise their old scheduled rows can keep firing forever.
        try:
            from core.database import SessionLocal, ScheduledTask
            from src.task_scheduler import HOUSEKEEPING_DEFAULTS
            builtin_names = []
            for defs in HOUSEKEEPING_DEFAULTS.values():
                builtin_names.append(defs["name"])
                builtin_names.extend(defs.get("legacy_names") or [])
            db_seed = SessionLocal()
            try:
                rows = db_seed.query(ScheduledTask.owner).filter(
                    (ScheduledTask.action.in_(list(HOUSEKEEPING_DEFAULTS.keys())))
                    | (ScheduledTask.name.in_(builtin_names))
                ).distinct().all()
                owners.update(row[0] for row in rows if row[0])
            finally:
                db_seed.close()
        except Exception as e:
            logger.debug(f"Default task existing-owner scan: {e}")

        try:
            for uname in sorted(owners):
                try:
                    await task_scheduler.ensure_defaults(uname)
                except Exception as e:
                    logger.debug(f"ensure_defaults({uname}): {e}")
        except Exception as e:
            logger.debug(f"Default tasks: {e}")

    # Reconcile built-in tasks before the runner starts. Otherwise legacy
    # scheduled built-ins can fire once before being converted to event tasks.
    await _ensure_default_tasks()
    if shutdown.is_shutting_down():
        return

    # Disk-backed skills are not covered by the DB legacy-owner sweep. Repair
    # ownerless or deleted/test-owner SKILL.md files so strict owner filtering
    # does not make an existing library look empty after auth/account changes.
    try:
        from services.memory.builtin_skills import install_builtin_skills
        installed = install_builtin_skills(skills_manager, ())
        if installed:
            logger.info("Installed %s built-in skill file(s)", installed)
    except Exception as e:
        logger.debug(f"Built-in skill installation skipped: {e}")

    try:
        import json as _json
        auth_path = AUTH_FILE
        with open(auth_path, encoding="utf-8") as f:
            users = _json.load(f).get("users", {})
        primary_owner = None
        for uname, udata in users.items():
            if udata.get("is_admin") is True:
                primary_owner = uname
                break
        if not primary_owner and users:
            primary_owner = next(iter(users))
        if primary_owner:
            changed = skills_manager.backfill_owner(primary_owner, set(users.keys()))
            if changed:
                logger.info("Assigned %s legacy skill file(s) to %s", changed, primary_owner)
    except Exception as e:
        logger.debug(f"Skill owner backfill skipped: {e}")

    # Start scheduled task runner — skip when running under a cron-driven
    # deployment where an external worker drives task firing. Mirrors
    # `ODYSSEUS_INPROCESS_POLLERS` from the email pollers.
    _tasks_inprocess = os.environ.get("ODYSSEUS_INPROCESS_TASKS", "1").strip().lower()
    if _tasks_inprocess not in ("0", "false", "no", "off", ""):
        await task_scheduler.start()
    else:
        logger.info(
            "In-process task scheduler disabled (ODYSSEUS_INPROCESS_TASKS=0); "
            "drive task firing externally (e.g. cron)."
        )
    if shutdown.is_shutting_down():
        return
    # Periodic null-owner sweep — re-runs the legacy-owner assignment hourly
    # so any data created while auth was disabled / localhost-bypassed gets
    # claimed by the admin instead of staying world-visible (M19).
    async def _null_owner_sweep_loop():
        while True:
            try:
                await asyncio.sleep(3600)
                from core.database import _migrate_assign_legacy_owner
                await asyncio.to_thread(_migrate_assign_legacy_owner)
            except Exception as e:
                logger.debug(f"Null-owner sweep skipped: {e}")
                await asyncio.sleep(3600)

    _startup_tasks.append(asyncio.create_task(_null_owner_sweep_loop()))

    # Skills Audit is scheduled per owner by TaskScheduler. Do not also start
    # an ownerless audit here: its sidecar results cannot be read back through
    # an authenticated owner's skill namespace, and its model activity can
    # defer the real per-owner task at the same time of night.

    # Cookbook serve lifecycle — kills scheduler-launched serves whose
    # window-end has passed. Paired with the cookbook_serve builtin
    # action; both are no-ops unless a scheduled task actually launches
    # something with end_after_min set. Removing this line + the
    # cookbook_serve entry in BUILTIN_ACTIONS + src/cookbook_serve_lifecycle.py
    # removes the feature.
    from src.cookbook_serve_lifecycle import cookbook_serve_lifecycle_loop
    _startup_tasks.append(asyncio.create_task(cookbook_serve_lifecycle_loop()))

    # Reconcile the processes a previous run left behind: tear down orphaned
    # containment grants, and stop trusting background-job records whose pid the
    # kernel has since reassigned. Runs once, and deliberately runs *here* —
    # every record it sees predates this run, which is what makes "I cannot
    # identify this process" a safe thing to act on. See src/process_reaper.py.
    from src.process_reaper import reap_orphans_at_startup
    _startup_tasks.append(asyncio.create_task(reap_orphans_at_startup()))

    from src.browser_tool import ensure_at_startup
    _startup_tasks.append(asyncio.create_task(ensure_at_startup()))

    logger.info("Application startup complete")

def _begin_runtime_shutdown(application=None):
    """Start shutdown once, including from the pre-uvicorn-wait signal path."""
    from src import shutdown as _shutdown

    if application is None:
        application = app
    task = getattr(application.state, '_runtime_shutdown_task', None)
    if task is None:
        native = getattr(application.state, "_native_arbitration", None)
        if native is not None:
            native.close()
        _shutdown.request_shutdown()
        startup_tasks = list(getattr(application.state, '_startup_tasks', ()))
        if upload_cleanup_task is not None:
            startup_tasks.append(upload_cleanup_task)
        from routes.chat_helpers import chat_tasks_for_shutdown
        from routes.skills_routes import cancel_skill_jobs_for_shutdown
        startup_tasks.extend(chat_tasks_for_shutdown())
        startup_tasks.extend(cancel_skill_jobs_for_shutdown())
        task = asyncio.create_task(_shutdown.stop_runtime(
            scheduler=task_scheduler, research_handler=research_handler,
            startup_tasks=startup_tasks,
            drain_native=native.drain if native is not None else None,
        ))
        application.state._runtime_shutdown_task = task
    return task


async def _shutdown_event(application=None):
    if application is None:
        application = app
    task = getattr(application.state, '_application_shutdown_task', None)
    if task is None:
        task = asyncio.create_task(_shutdown_application(application))
        application.state._application_shutdown_task = task
    done, _ = await asyncio.wait({task}, timeout=27)
    if done:
        task.result()
    else:
        logger.warning('Application shutdown deadline reached')


async def _shutdown_application(application):
    logger.info("Application shutting down...")
    from src import shutdown
    # asyncio.wait does not forward a lifespan cancellation into the owner.
    runtime_task = _begin_runtime_shutdown(application)
    done, _ = await asyncio.wait({runtime_task}, timeout=11)
    if not done or runtime_task.result():
        # Cleanup still owns these transports. Do not sever them underneath a
        # pending save/tool or report a complete shutdown after its deadline.
        logger.warning('Application shutdown deadline reached with unfinished runtime cleanup')
        return
    if getattr(application.state, "_native_arbitration", None) is not None:
        application.state._native_arbitration = None
    completed = True
    try:
        from src.agent_tools.web_tools import shutdown_private_browser_sessions
        completed = await shutdown.close_resource(shutdown_private_browser_sessions()) and completed
    except Exception as e:
        completed = False
        logger.warning(f"Private browser shutdown error: {e}")
    try:
        from src.live_browser import live_browser
        completed = await shutdown.close_resource(live_browser.shutdown()) and completed
    except Exception as e:
        completed = False
        logger.warning(f"Browser panel shutdown error: {e}")
    # Close webhook manager
    try:
        completed = await shutdown.close_resource(webhook_manager.close()) and completed
    except Exception as e:
        completed = False
        logger.warning(f"Webhook manager shutdown error: {e}")
    try:
        completed = await shutdown.close_resource(telegram_service.stop()) and completed
    except Exception as e:
        completed = False
        logger.warning("Telegram shutdown error: %s", type(e).__name__)
    # Disconnect all MCP servers
    try:
        completed = await shutdown.close_resource(mcp_manager.disconnect_all()) and completed
    except Exception as e:
        completed = False
        logger.warning(f"MCP shutdown error: {e}")
    # The ASGI loop owns the primary provider client. Close it only after
    # runtime producers have drained, on this same loop.
    try:
        llm_core = sys.modules.get("src.llm_core")
        if llm_core is not None:
            completed = await shutdown.close_resource(llm_core.aclose_loop_http_client()) and completed
    except Exception as e:
        completed = False
        logger.warning("Provider client shutdown error: %s", e)
    _lock_f = getattr(app.state, "_writer_lock_file", None)
    if _lock_f:
        try:
            if os.name != "nt":
                import fcntl
                fcntl.flock(_lock_f, fcntl.LOCK_UN)
            _lock_f.close()
        except Exception:
            pass
    if completed:
        logger.info("Application shutdown complete")
    else:
        logger.warning("Application shutdown incomplete: supporting resource cleanup failed")


if __name__ == "__main__":
    # Frozen launchers retain their existing direct server path. Source
    # execution has already re-entered through the guarded CLI shim.
    from src.app_cli import start_server

    start_server(app, _begin_runtime_shutdown)
