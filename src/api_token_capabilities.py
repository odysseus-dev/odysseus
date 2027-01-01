"""Default-deny route capabilities for ``ody_`` API tokens.

The auth middleware consults this manifest only after it has validated a bearer
token. Browser sessions, internal-tool requests, auth exemptions, preflight
requests, and auth-disabled deployments stay on their existing auth paths.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import product
from typing import Iterable, Mapping, Sequence

from fastapi import HTTPException, Request


API_TOKEN_FORBIDDEN_ERROR = "API token is not authorized for this endpoint"

CHAT_SCOPES = frozenset({"chat"})
TODO_READ_SCOPES = frozenset({"todos:read", "todos:write"})
TODO_WRITE_SCOPES = frozenset({"todos:write"})
EMAIL_READ_SCOPES = frozenset({"email:read", "email:draft", "email:send"})
EMAIL_DRAFT_SCOPES = frozenset({"email:draft", "email:send"})
EMAIL_SEND_SCOPES = frozenset({"email:send"})
MEMORY_READ_SCOPES = frozenset({"memory:read", "memory:write"})
MEMORY_WRITE_SCOPES = frozenset({"memory:write"})
CALENDAR_READ_SCOPES = frozenset({"calendar:read", "calendar:write"})
CALENDAR_WRITE_SCOPES = frozenset({"calendar:write"})
DOCS_READ_SCOPES = frozenset({"documents:read", "documents:write"})
DOCS_WRITE_SCOPES = frozenset({"documents:write"})

COOKBOOK_READ_SCOPES = frozenset({"cookbook:read", "cookbook:launch"})
COOKBOOK_LAUNCH_SCOPES = frozenset({"cookbook:launch"})

ALL_API_TOKEN_SCOPES = frozenset().union(
    CHAT_SCOPES,
    TODO_READ_SCOPES,
    EMAIL_READ_SCOPES,
    MEMORY_READ_SCOPES,
    CALENDAR_READ_SCOPES,
    DOCS_READ_SCOPES,
    COOKBOOK_READ_SCOPES,
)


ScopeSet = frozenset[str]
ScopeOptions = tuple[ScopeSet, ...]


def _one_of(scopes: Iterable[str]) -> ScopeOptions:
    """Return alternatives where any one accepted scope authorizes a route."""
    return tuple(frozenset({scope}) for scope in sorted(scopes))


def _one_from_each(*groups: Iterable[str]) -> ScopeOptions:
    """Return alternatives requiring one accepted scope from every group."""
    normalized = [tuple(sorted(group)) for group in groups]
    return tuple(frozenset(option) for option in product(*normalized))


@dataclass(frozen=True)
class ApiTokenRouteCapability:
    methods: frozenset[str]
    path: str
    scope_options: ScopeOptions

    def accepts(self, token_scopes: Iterable[str] | str | None) -> bool:
        scopes = normalize_api_token_scopes(token_scopes)
        return any(required.issubset(scopes) for required in self.scope_options)


@dataclass(frozen=True)
class ApiTokenRouteDecision:
    allowed: bool
    error: str | None = None


def _methods(*methods: str) -> frozenset[str]:
    return frozenset(method.upper() for method in methods)


def _capability(
    method: str,
    path: str,
    scopes: Iterable[str],
) -> ApiTokenRouteCapability:
    return ApiTokenRouteCapability(_methods(method), path, _one_of(scopes))


def _normalize_route_path(path: str) -> str | None:
    """Normalize the single trailing slash FastAPI redirects by default.

    Everything else stays strict. ASGI ``scope['path']`` is already decoded, so
    question marks and hashes can be legitimate path-segment data rather than
    query or fragment delimiters. Repeated separators, dot segments,
    backslashes, and control characters are treated as malformed instead of
    being normalized into a capability match.
    """
    if not isinstance(path, str) or not path.startswith("/"):
        return None
    if any(ord(char) < 32 or ord(char) == 127 for char in path):
        return None
    if "\\" in path:
        return None
    if path != "/" and path.endswith("/"):
        path = path[:-1]
    if path != "/" and (path.endswith("/") or "//" in path):
        return None
    parts = path.split("/")[1:]
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return path


def _path_template_matches(template: str, path: str) -> bool:
    template_parts = template.split("/")[1:]
    path_parts = path.split("/")[1:]
    if len(template_parts) != len(path_parts):
        return False
    for expected, actual in zip(template_parts, path_parts):
        if expected.startswith("{") and expected.endswith("}"):
            if not actual:
                return False
            continue
        if expected != actual:
            return False
    return True


def _has_encoded_path_separator(scope: Mapping[str, object]) -> bool:
    """Reject encoded delimiters whose decoding can differ across HTTP layers."""
    raw_path = scope.get("raw_path")
    if not isinstance(raw_path, (bytes, bytearray)):
        return False
    lowered = bytes(raw_path).split(b"?", 1)[0].lower()
    return any(encoded in lowered for encoded in (b"%2f", b"%5c", b"%00"))


def normalize_api_token_scopes(
    token_scopes: Iterable[str] | str | None,
) -> frozenset[str]:
    if isinstance(token_scopes, str):
        values: Iterable[object] = token_scopes.split(",")
    else:
        values = token_scopes or ()
    return frozenset(
        normalized
        for scope in values
        if (normalized := str(scope).strip())
    )


_BOOTSTRAP_SCOPES = _one_of(ALL_API_TOKEN_SCOPES)
_EMAIL_DOCUMENT_DRAFT_SCOPES = _one_from_each(
    EMAIL_DRAFT_SCOPES,
    DOCS_WRITE_SCOPES,
)


# A router-level dependency on existing chat handlers does not opt new
# endpoints into bearer access. Each supported method and template is explicit.
_CHAT_ROUTES = (
    ("POST", "/api/chat"),
    ("POST", "/api/chat_stream"),
    ("GET", "/api/chat/resume/{session_id}"),
    ("POST", "/api/chat/stop/{session_id}"),
    ("POST", "/api/chat/finish/{session_id}"),
    ("GET", "/api/chat/stream_status/{session_id}"),
    ("POST", "/api/inject_context/{session_id}"),
    ("GET", "/api/search"),
    ("POST", "/api/rewrite"),
    ("GET", "/api/sessions"),
    ("POST", "/api/session"),
    ("PATCH", "/api/session/{sid}"),
    ("POST", "/api/session/{sid}/inject_messages"),
    ("POST", "/api/session/{sid}/delete"),
    ("POST", "/api/sessions/bulk-delete"),
    ("GET", "/api/session/{sid}/deletion-info"),
    ("DELETE", "/api/session/{sid}"),
    ("DELETE", "/api/sessions/all"),
    ("POST", "/api/session/{sid}/archive"),
    ("POST", "/api/session/{sid}/unarchive"),
    ("GET", "/api/sessions/archived"),
    ("GET", "/api/session/{sid}/export"),
    ("POST", "/api/sessions/save"),
    ("POST", "/api/session/{session_id}/important"),
    ("POST", "/api/session/{session_id}/compact"),
    ("POST", "/api/sessions/auto-sort"),
    ("GET", "/api/session/{session_id}/context_info"),
    ("GET", "/api/history/{session_id}"),
    ("POST", "/api/session/{session_id}/truncate"),
    ("POST", "/api/session/{session_id}/message"),
    ("POST", "/api/session/{session_id}/delete-messages"),
    ("POST", "/api/session/{session_id}/edit-message"),
    ("POST", "/api/session/{session_id}/mark-stopped"),
    ("POST", "/api/session/{session_id}/update-last-meta"),
    ("POST", "/api/session/{session_id}/merge-last-assistant"),
    ("POST", "/api/session/{session_id}/fork"),
    ("GET", "/api/conversations/topics"),
    ("GET", "/api/session/{session_id}/context"),
    ("POST", "/api/session/{session_id}/memory-extraction"),
    ("POST", "/api/session/{session_id}/skill-injection"),
    ("POST", "/api/session/{session_id}/memory-injection"),
    ("POST", "/api/session/{session_id}/generation-settings"),
    ("GET", "/api/sessions/{session_id}/execution-policy"),
    ("PUT", "/api/sessions/{session_id}/execution-policy"),
    ("DELETE", "/api/sessions/{session_id}/execution-policy"),
    ("POST", "/api/sessions/{session_id}/execution-policy/complete"),
    ("POST", "/api/editor/plan"),
    ("POST", "/api/editor/bridge/command"),
    ("GET", "/api/editor/bridge/events"),
    ("POST", "/api/editor/bridge/result"),
    ("POST", "/api/editor/bridge/await"),
    ("POST", "/api/editor/agent"),
    ("GET", "/api/editor/image-models"),
    ("GET", "/api/editor/agent-models"),
    ("POST", "/api/editor/self-check"),
)

# Direct email routes require one exact scope. The Codex handlers below
# support different scope alternatives and keep their own per-action gates.
_EMAIL_ROUTES = (
    ("GET", "/api/email/list", "email:read"),
    ("GET", "/api/email/unread-state", "email:read"),
    ("GET", "/api/email/unsubscribe/scan", "email:read"),
    ("GET", "/api/email/contacts", "email:read"),
    ("GET", "/api/email/search", "email:read"),
    ("GET", "/api/email/read/{uid}", "email:read"),
    ("GET", "/api/email/attachments/{uid}", "email:read"),
    ("GET", "/api/email/attachment/{uid}/{index}", "email:read"),
    ("GET", "/api/email/attachments-download/{uid}", "email:read"),
    ("POST", "/api/email/attachments-download-bulk", "email:read"),
    ("POST", "/api/email/messages-download-bulk", "email:read"),
    ("GET", "/api/email/inline-image/{uid}", "email:read"),
    ("GET", "/api/email/folders", "email:read"),
    ("POST", "/api/email/schedule", "email:send"),
    ("GET", "/api/email/scheduled", "email:read"),
    ("DELETE", "/api/email/scheduled/{sid}", "email:send"),
    ("GET", "/api/email/pending", "email:read"),
    ("DELETE", "/api/email/pending/{sid}", "email:draft"),
    ("GET", "/api/email/resolve-contact", "email:read"),
    ("POST", "/api/email/send", "email:send"),
    ("POST", "/api/email/draft", "email:draft"),
    ("POST", "/api/email/summarize", "email:read"),
    ("POST", "/api/email/translate", "email:read"),
    ("POST", "/api/email/ai-reply", "email:draft"),
    ("GET", "/api/email/urgency-state", "email:read"),
)

API_TOKEN_ROUTE_CAPABILITIES: tuple[ApiTokenRouteCapability, ...] = (
    # Admission is only the first check. Handlers still enforce ownership,
    # per-action permissions, deployment policy and interactive-only options.
    _capability("POST", "/api/v1/chat", CHAT_SCOPES),
    _capability("GET", "/api/default-chat", CHAT_SCOPES),
    _capability("GET", "/api/tools", CHAT_SCOPES),
    _capability("GET", "/api/generated-image/{filename}", CHAT_SCOPES),
    _capability("POST", "/api/presets/expand", CHAT_SCOPES),
    _capability("GET", "/api/codex/chat/{session_id}", CHAT_SCOPES),
    *(_capability(method, path, CHAT_SCOPES) for method, path in _CHAT_ROUTES),
    _capability("POST", "/api/upload", CHAT_SCOPES | DOCS_WRITE_SCOPES),
    _capability("HEAD", "/api/upload/{file_id}", CHAT_SCOPES | DOCS_READ_SCOPES),
    _capability("GET", "/api/upload/{file_id}", CHAT_SCOPES | DOCS_READ_SCOPES),
    _capability("GET", "/api/upload/{file_id}/vision", CHAT_SCOPES | DOCS_READ_SCOPES),
    _capability("PUT", "/api/upload/{file_id}/vision", CHAT_SCOPES | DOCS_WRITE_SCOPES),
    *(_capability(method, path, {scope}) for method, path, scope in _EMAIL_ROUTES),
    _capability("GET", "/api/models", CHAT_SCOPES),
    _capability("GET", "/api/companion/ping", CHAT_SCOPES),
    _capability("GET", "/api/companion/info", CHAT_SCOPES),
    _capability("GET", "/api/companion/models", CHAT_SCOPES),
    ApiTokenRouteCapability(
        _methods("GET"),
        "/api/codex/capabilities",
        _BOOTSTRAP_SCOPES,
    ),
    ApiTokenRouteCapability(
        _methods("GET"),
        "/api/codex/plugin.zip",
        _BOOTSTRAP_SCOPES,
    ),
    ApiTokenRouteCapability(
        _methods("GET"),
        "/api/claude/plugin.zip",
        _BOOTSTRAP_SCOPES,
    ),
    # Cookbook also requires the admin owner check in _require_cookbook_scope.
    _capability("GET", "/api/codex/cookbook/tasks", COOKBOOK_READ_SCOPES),
    _capability("GET", "/api/codex/cookbook/servers", COOKBOOK_READ_SCOPES),
    _capability("GET", "/api/codex/cookbook/output/{session_id}", COOKBOOK_READ_SCOPES),
    _capability("GET", "/api/codex/cookbook/cached", COOKBOOK_READ_SCOPES),
    _capability("GET", "/api/codex/cookbook/presets", COOKBOOK_READ_SCOPES),
    _capability("POST", "/api/codex/cookbook/serve", COOKBOOK_LAUNCH_SCOPES),
    _capability("POST", "/api/codex/cookbook/stop/{session_id}", COOKBOOK_LAUNCH_SCOPES),
    _capability("POST", "/api/codex/cookbook/preset/{name}", COOKBOOK_LAUNCH_SCOPES),
    _capability("POST", "/api/codex/cookbook/adopt", COOKBOOK_LAUNCH_SCOPES),
    _capability("GET", "/api/codex/todos", TODO_READ_SCOPES),
    _capability("POST", "/api/codex/todos", TODO_READ_SCOPES),
    _capability("GET", "/api/codex/emails", EMAIL_READ_SCOPES),
    _capability("GET", "/api/codex/emails/{uid}", EMAIL_READ_SCOPES),
    ApiTokenRouteCapability(
        _methods("POST"),
        "/api/codex/emails/draft-document",
        _EMAIL_DOCUMENT_DRAFT_SCOPES,
    ),
    _capability("POST", "/api/codex/emails/draft", EMAIL_DRAFT_SCOPES),
    _capability("POST", "/api/codex/emails/send", EMAIL_SEND_SCOPES),
    _capability("GET", "/api/codex/memory", MEMORY_READ_SCOPES),
    _capability("POST", "/api/codex/memory", MEMORY_WRITE_SCOPES),
    _capability("DELETE", "/api/codex/memory/{memory_id}", MEMORY_WRITE_SCOPES),
    _capability("GET", "/api/codex/calendar/events", CALENDAR_READ_SCOPES),
    _capability("POST", "/api/codex/calendar/events", CALENDAR_WRITE_SCOPES),
    _capability(
        "DELETE",
        "/api/codex/calendar/events/{uid}",
        CALENDAR_WRITE_SCOPES,
    ),
    _capability("GET", "/api/codex/documents", DOCS_READ_SCOPES),
    _capability("GET", "/api/codex/documents/{doc_id}", DOCS_READ_SCOPES),
    _capability("POST", "/api/codex/documents", DOCS_WRITE_SCOPES),
    _capability("DELETE", "/api/codex/documents/{doc_id}", DOCS_WRITE_SCOPES),
)


def _validate_manifest(capabilities: Sequence[ApiTokenRouteCapability]) -> None:
    seen: set[tuple[str, str]] = set()
    for capability in capabilities:
        if _normalize_route_path(capability.path) != capability.path:
            raise RuntimeError(
                f"Malformed API-token capability path: {capability.path!r}"
            )
        if not capability.methods or not capability.scope_options:
            raise RuntimeError("API-token capabilities must declare methods and scopes")
        for required in capability.scope_options:
            if not required or not required.issubset(ALL_API_TOKEN_SCOPES):
                raise RuntimeError("API-token capability contains an unknown scope")
        for method in capability.methods:
            key = (method, capability.path)
            if key in seen:
                raise RuntimeError(
                    f"Duplicate API-token capability: {method} {capability.path}"
                )
            seen.add(key)


_validate_manifest(API_TOKEN_ROUTE_CAPABILITIES)
_BY_ROUTE = {
    (method, capability.path): capability
    for capability in API_TOKEN_ROUTE_CAPABILITIES
    for method in capability.methods
}
_TEMPLATES = tuple(item for item in API_TOKEN_ROUTE_CAPABILITIES if "{" in item.path)


async def check_selected_token_route(request: Request) -> None:
    """Confirm the template FastAPI actually selected before calling the handler.

    The middleware runs before routing. A literal route can take precedence
    over a parameter at the same position (for example upload statistics).
    """
    if not getattr(request.state, "api_token", False):
        return
    path = getattr(request.scope.get("route"), "path", None)
    capability = _BY_ROUTE.get((request.method, path))
    if capability is None or not capability.accepts(request.state.api_token_scopes):
        raise HTTPException(403, API_TOKEN_FORBIDDEN_ERROR)


def find_api_token_route_capability(
    method: str,
    path: str,
) -> ApiTokenRouteCapability | None:
    normalized = _normalize_route_path(path)
    if normalized is None:
        return None
    method = method.upper()
    exact = _BY_ROUTE.get((method, normalized))
    if exact is not None:
        return exact
    for capability in _TEMPLATES:
        if method in capability.methods and _path_template_matches(capability.path, normalized):
            return capability
    return None


def authorize_api_token_route(
    method: str,
    path: str,
    token_scopes: Iterable[str] | str | None,
) -> ApiTokenRouteDecision:
    capability = find_api_token_route_capability(method, path)
    if capability is not None and capability.accepts(token_scopes):
        return ApiTokenRouteDecision(allowed=True)
    return ApiTokenRouteDecision(allowed=False, error=API_TOKEN_FORBIDDEN_ERROR)


def authorize_api_token_request(
    method: str,
    scope: Mapping[str, object],
    token_scopes: Iterable[str] | str | None,
) -> ApiTokenRouteDecision:
    from core.middleware import get_application_route_path

    if _has_encoded_path_separator(scope):
        return ApiTokenRouteDecision(allowed=False, error=API_TOKEN_FORBIDDEN_ERROR)
    return authorize_api_token_route(
        method,
        get_application_route_path(scope),
        token_scopes,
    )
