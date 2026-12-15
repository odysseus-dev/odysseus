"""Secret-scrubbing and explicit projection for settings responses.

Deliberately dependency-light (stdlib only) and separate from
``routes/auth_routes.py`` so it can be imported and unit-tested without dragging
in the FastAPI app / auth / database import chain.

When ``AUTH_ENABLED=true``, ``GET /api/auth/settings`` requires authentication
(unauthenticated callers receive 401 and delegated API tokens receive 403).
Authenticated non-admin callers receive only the explicit client-safe schema in
``USER_SETTINGS_ALLOWLIST`` via ``project_user_settings``, which also applies
``scrub_settings`` as defense-in-depth deep secret masking keyed on
secret-shaped names and sensitive capability handles.
"""

import re

_SECRET_KEY_PATTERNS = (
    "_api_key", "_apikey", "_password", "_passwd", "_pass", "_pwd",
    "_secret", "_client_secret", "_token", "_access_token", "_refresh_token",
    "_credential", "_credentials", "_key",
)
_SECRET_KEY_ALLOW = ("google_pse_cx",)  # public identifiers, not secrets
_SENSITIVE_KEY_EXACT = (
    # A stable global integration id is a capability handle for routes that can
    # trigger outbound webhook sends; do not expose it to non-admin settings
    # callers even though it is not secret-shaped.
    "reminder_webhook_integration_id",
    # Admin-only browser configuration; non-admin settings callers must not
    # receive the operator's private blocklist URL.
    "browser_blocklist_url",
)


def _canonical_key_name(name: str) -> str:
    """Normalize common JS-style key names so secret matching is style-agnostic."""
    n = (name or "").replace("-", "_")
    n = re.sub(r"(.)([A-Z][a-z]+)", r"\1_\2", n)
    n = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", n)
    return n.lower()


def is_secret_key(name: str) -> bool:
    n = _canonical_key_name(name)
    if n in _SECRET_KEY_ALLOW:
        return False
    if n in _SENSITIVE_KEY_EXACT:
        return True
    return any(n.endswith(p) or n == p.lstrip("_") for p in _SECRET_KEY_PATTERNS)


def _scrub_value(key, value):
    """Mask secret-shaped leaves, recursing into nested dicts/lists so a secret
    stored under a non-secret parent key (e.g.
    ``{"email_account": {"smtp_password": "..."}}``) is still blanked. Only
    non-empty *string* values are blanked; presence is preserved."""
    if isinstance(value, dict):
        return {
            k: ("" if (is_secret_key(k) and isinstance(v, str) and v)
                else _scrub_value(k, v))
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_value(key, item) for item in value]
    if is_secret_key(key) and isinstance(value, str) and value:
        return ""
    return value


def scrub_settings(settings: dict) -> dict:
    """Return a copy of ``settings`` with secret-shaped values masked (deep)."""
    if not isinstance(settings, dict):
        return {}
    return {k: _scrub_value(k, v) for k, v in (settings or {}).items()}


# Explicit client-safe settings schema exposed to authenticated non-admin users.
# Any operational, infrastructure, personal-style, webhook, path-root, or
# secret-bearing key NOT in this allowlist is omitted by default.
# search_provider, reminder_channel and research_endpoint_id/research_model are
# non-secret defaults static/js reads for every user (search label, email
# reminder bell, Deep Research panel). The ntfy topic stays out.
USER_SETTINGS_ALLOWLIST = frozenset({
    "agent_email_confirm",
    "auto_compact_threshold_percent",
    "image_gen_enabled",
    "image_quality",
    "keybinds",
    "reminder_channel",
    "research_endpoint_id",
    "research_model",
    "search_provider",
    "search_result_count",
    "search_safesearch",
    "stt_enabled",
    "stt_language",
    "stt_model",
    "stt_provider",
    "tts_enabled",
    "tts_model",
    "tts_provider",
    "tts_speed",
    "tts_voice",
    "vision_enabled",
})


def project_user_settings(settings: dict) -> dict:
    """Return ONLY the explicit allowlisted settings safe for authenticated non-admin users."""
    if not isinstance(settings, dict):
        return {}
    projected = {
        k: v for k, v in settings.items()
        if k in USER_SETTINGS_ALLOWLIST
    }
    return scrub_settings(projected)
