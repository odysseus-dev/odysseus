# src/middleware.py
# Shared middleware, decorators, and request helpers

import os
import secrets
from collections.abc import Mapping
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.datastructures import Headers
from starlette.responses import JSONResponse, Response
from starlette.routing import get_route_path

from src.owner_identity import INTERNAL_TOOL_USER, auth_disabled


# Per-process token that lets the in-app tool layer hit admin-gated
# routes via HTTP loopback (the agent's tool calls don't carry the
# admin user's session cookie). Set once at import; tools read the
# same value from this module. Never persisted or exposed externally.
INTERNAL_TOOL_TOKEN = os.environ.get("ODYSSEUS_INTERNAL_TOKEN") or secrets.token_hex(32)
INTERNAL_TOOL_HEADER = "X-Odysseus-Internal-Token"


def get_application_route_path(scope: Mapping[str, object]) -> str:
    """Return the application-relative path used by Starlette routing.

    Uvicorn prefixes ``scope["path"]`` with a configured ASGI ``root_path``;
    Starlette removes that prefix before matching routes. Middleware policy
    must use the same path form or a deployment prefix can change which policy
    applies to an otherwise unchanged application route.
    """
    return get_route_path(scope)


def with_asgi_root_path(scope: Mapping[str, object], path: str) -> str:
    """Prefix an application path for a client-facing redirect target."""
    root_path = scope.get("root_path", "")
    if not isinstance(root_path, str) or not root_path:
        return path
    return f"{root_path.rstrip('/')}{path}"


def path_is_route_or_child(path: str, prefix: str) -> bool:
    """Return whether ``path`` is exactly ``prefix`` or below that route."""
    return path == prefix or path.startswith(prefix + "/")


def is_cors_preflight(method: str, headers) -> bool:
    """True for a genuine CORS preflight: an OPTIONS request carrying the
    Access-Control-Request-Method header. Such requests are credential-less by
    design and must reach CORSMiddleware to be answered -- gating them on auth
    401s the preflight and breaks every cross-origin browser/WebView client.
    Pure so it can be unit-tested without standing up the app."""
    return method == "OPTIONS" and "access-control-request-method" in headers


def require_admin(request: Request):
    """Raise 403 if the current user isn't an admin.
    Allows access when auth is explicitly disabled, or to the agent's own tools.
    """
    user = getattr(request.state, "current_user", None)
    # The auth middleware sets this name for the token of the agent's tools,
    # after checking that the request comes from this machine.
    if user == INTERNAL_TOOL_USER or auth_disabled():
        return
    auth_mgr = getattr(request.app.state, "auth_manager", None)
    if not auth_mgr or not auth_mgr.is_configured:
        raise HTTPException(403, "Admin only")
    if not user or not auth_mgr.is_admin(user):
        raise HTTPException(403, "Admin only")


def is_cross_site_write(method: str, headers: Mapping[str, str], allowed_origins: list[str]) -> bool:
    """Whether another website is making the user's browser change something here.

    Login cookies are SameSite, but with AUTH_ENABLED=false nothing else stops it.
    """
    if method in ("GET", "HEAD", "OPTIONS") or headers.get("authorization"):
        return False
    origin = headers.get("origin", "")
    if not origin or origin in allowed_origins or "*" in allowed_origins:
        return headers.get("sec-fetch-site") == "cross-site" and not origin
    # Browsers leave this header out on plain http, except for localhost.
    if headers.get("sec-fetch-site"):
        return headers["sec-fetch-site"] == "cross-site"
    here = {urlsplit("//" + headers.get(name, "")).hostname for name in ("host", "x-forwarded-host")}
    return urlsplit(origin).hostname not in here - {None}


class RejectCrossSiteWritesMiddleware:
    def __init__(self, app, allowed_origins: list[str]):
        self.app = app
        self.allowed_origins = [origin.strip().rstrip("/") for origin in allowed_origins]

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and is_cross_site_write(scope["method"], Headers(scope=scope), self.allowed_origins):
            response = JSONResponse({"detail": "This request came from another website, so it was refused. "
                                               "If you trust that site, add its address to ALLOWED_ORIGINS in .env."}, 403)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Add standard security headers to all responses."""

    async def dispatch(self, request: Request, call_next) -> Response:
        # Generate a per-request nonce for inline scripts
        nonce = secrets.token_hex(16)
        request.state.csp_nonce = nonce

        # Read the path BEFORE call_next. Starlette's Mount rewrites this same
        # scope dict when it matches -- it moves the mount prefix into root_path
        # and strips it from path -- so classifying afterwards would judge
        # "/static/api/tools/x/render" as "/api/tools/x/render" and hand a
        # static-mount 404 the relaxed tool-render policy.
        #
        # Application-relative, not request.url.path: uvicorn's --root-path
        # leaves the mount prefix on the raw URL, and the three route classes
        # below would then miss their own routes behind a reverse-proxy mount.
        # Same rule AuthMiddleware follows -- see get_application_route_path.
        path = get_application_route_path(request.scope)

        response = await call_next(request)

        # Tool render endpoints
        is_tool_render = path.startswith("/api/tools/") and path.endswith("/render")
        # Document library PDF preview endpoint
        is_document_pdf_preview = path.startswith("/api/document/") and path.endswith("/render-pdf")
        # Proxied link preview images stay sandboxed with no script/subresource execution
        scope = getattr(request, "scope", None)
        route_path = (
            get_application_route_path(scope)
            if isinstance(scope, Mapping)
            else path
        )
        is_link_preview_image = route_path.rstrip("/") == "/api/link-preview/image"
        # Visual report pages are self-contained HTML — need inline scripts + external images
        is_report = path.startswith("/api/research/report/")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

        is_https = (
            request.url.scheme == "https"
            or request.headers.get("X-Forwarded-Proto") == "https"
        )
        if is_https:
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        if is_report:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self'; "
                "img-src 'self' data: blob: https:; "
                "connect-src 'self'; "
                "frame-ancestors 'none'"
            )
        elif is_tool_render:
            # Skip framing headers for tools.
            pass
        elif is_document_pdf_preview:
            response.headers["X-Frame-Options"] = "SAMEORIGIN"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                "frame-ancestors 'self'"
            )
        elif is_link_preview_image:
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; "
                "sandbox; "
                "frame-ancestors 'none'"
            )
        else:
            response.headers["X-Frame-Options"] = "DENY"
            # NOTE: `style-src 'unsafe-inline'` is intentionally retained.
            # `static/index.html` and `static/login.html` ship inline <style>
            # blocks, and several JS modules build runtime `style=""` attrs.
            # Migrating to nonce-only requires templating the HTML files +
            # auditing every JS-set style attribute. Since inline styles
            # don't execute script, the residual risk is visual-only.
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                f"script-src 'self' 'nonce-{nonce}' https://cdn.jsdelivr.net; "
                "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
                "font-src 'self' https://cdn.jsdelivr.net; "
                "img-src 'self' data: blob: https:; "
                "media-src 'self' blob:; "
                "connect-src 'self'; "
                "frame-src 'self'; "
                "frame-ancestors 'none'"
            )
        return response
