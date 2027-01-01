# src/settings.py
"""Centralized settings and features management.

Single source of truth for reading/writing data/settings.json and data/features.json.
All modules should import from here instead of accessing files directly.
"""

import json
import time
import logging
import os
from typing import Any, Optional

from src.constants import SETTINGS_FILE, FEATURES_FILE

logger = logging.getLogger(__name__)

# Keys retained in the raw settings store for compatibility and rollback, but
# deliberately unavailable through generic settings APIs or agent tools.  They
# must stay in ``DEFAULT_SETTINGS`` so old files continue to load without data
# loss; callers that present or mutate settings should use this set as a
# tombstone boundary.
# tool_approval_mode ("ask"/"off"): before Harness V2, "off" bypassed the
# post-external-context approval gate on every run. No run reads it any more;
# approval and autonomy are the per-chat execution policy. A stored "off" is
# kept and reported to admins so the change is not silent on upgrade.
RETIRED_SETTING_KEYS = frozenset({"default_model_fallbacks", "tool_approval_mode"})

# Tiny TTL cache for settings/features. get_setting() is called on hot paths
# (every chat, every preprocess); without this it re-parses the JSON each call.
# Picks up edits within _CACHE_TTL seconds, which is fine for human-edited config.
_CACHE_TTL = 2.0
_settings_cache: tuple[float, dict] | None = None
_features_cache: tuple[float, dict] | None = None

def _invalidate_caches():
    global _settings_cache, _features_cache
    _settings_cache = None
    _features_cache = None

# ── Default values ──

DEFAULT_SETTINGS = {
    # Agent email safety: when True, the MCP send_email / reply_to_email
    # tools don't SMTP directly. They stage the composed message into the
    # scheduled_emails table with status='agent_draft' and return a
    # pending_id + the rendered email so the user can review and approve
    # (or cancel) before it actually goes out. Default ON because models
    # have been observed inventing signatures and sending to real
    # recipients without confirmation.
    "agent_email_confirm": True,
    # Address of the Ajax Router (tool picker) that Cookbook started; "" = none.
    "ajax_router_url": "",
    "image_gen_enabled": False,
    "image_model": "",
    "image_edit_model": "",
    "image_quality": "medium",
    # Optional editor planner/caption endpoints. Empty uses configured chat
    # fallback without probing a developer-specific host.
    "editor_agent_base_url": "",
    "editor_agent_model": "",
    "editor_caption_base_url": "",
    "editor_caption_model": "",
    "vision_model": "",
    "vision_enabled": True,
    # Ordered fallback chain for the Vision model (image analysis, OCR, tagging).
    "vision_model_fallbacks": [],
    # Public base URL used to build clickable deep-links in outgoing alerts
    # (e.g., urgency alert email). Example: "https://chat.example.com"
    "app_public_url": "",
    "tts_enabled": True,
    "tts_provider": "disabled",
    "tts_model": "tts-1",
    "tts_voice": "alloy",
    "tts_speed": "1",
    # Custom TTS endpoint URL. Only used when tts_provider is "custom";
    # configured ModelEndpoints use endpoint:<id>. OpenAI-compatible servers
    # use /audio/speech; xAI/Grok URLs use native /v1/tts; OpenRouter GPT Audio
    # models use /chat/completions streaming audio.
    "tts_endpoint_url": "",
    "tts_api_key": "",
    "tts_api_key_endpoint": "",
    "search_provider": "searxng",
    # Default fallback chain — when the primary provider fails or
    # rate-limits, we try DuckDuckGo next. Free, no API key required, so
    # safe to ship on by default for every user.
    "search_fallback_chain": ["duckduckgo"],
    "search_url": "",
    "search_result_count": 5,
    # SafeSearch level applied to every provider that exposes one.
    # "strict"   — apply the provider's strongest filtering level (default;
    #              keeps unrelated low-quality/spam recommendations out)
    # "moderate" — provider-default filtering behavior
    # "off"      — disable filtering entirely (advanced users only)
    #
    # Providers that honor this setting (translated to each provider's native
    # param in src/search/providers.py:_safesearch_for):
    #     SearXNG       safesearch=0/1/2 (JSON API, HTML scrape, news fallback)
    #     Brave Search  safesearch=off/moderate/strict
    #     DuckDuckGo    safesearch=off/moderate/on (library + HTML kp param)
    #     Google PSE    safe=active (omitted for "off"; PSE has no middle tier)
    #     Serper.dev    safe=active (omitted for "off"; proxies Google's `safe`)
    #     You.com       safesearch=off/moderate/strict
    #     Keenable      moderation=moderate/strict (omitted for "off")
    #     Exa           moderation=true (omitted for "off"; no middle tier)
    # Providers NOT touched: Tavily (no SafeSearch knob; filters at index time),
    # Parallel (no SafeSearch knob)
    # and any custom backend reached via search_url — they keep whatever the
    # backend itself decides, so operators stay in control of self-hosted /
    # niche search instances.
    # You.com honors safesearch=off|moderate|strict on both free and keyed paths.
    "search_safesearch": "strict",
    # Admin-global URL for a plain-text custom blocklist used by Private
    # Browser for every user. Empty disables the remote list.
    "browser_blocklist_url": "",
    "brave_api_key": "",
    "google_pse_key": "",
    "google_pse_cx": "",
    "tavily_api_key": "",
    "serper_api_key": "",
    "ydc_api_key": "",
    "keenable_api_key": "",
    "exa_api_key": "",
    "parallel_api_key": "",
    "research_endpoint_id": "",
    "research_model": "",
    "research_search_provider": "",
    "research_max_tokens": 16384,
    "research_extraction_timeout_seconds": 90,
    # Lightweight planning/query LLM calls happen before any search starts.
    # Keep them separately tunable so slow local backends are not capped by
    # the old 30s/60s per-call defaults.
    "research_planning_timeout_seconds": 90,
    "research_query_timeout_seconds": 90,
    "research_extraction_concurrency": 3,
    # Hard wall-clock cap on a single deep-research run. The previous 600s
    # (10 min) default cut off slow local / edge LLMs mid-synthesis; 1800s
    # (30 min) is comfortable for most local setups while still bounding
    # runaway jobs. Set to 0 to disable the cap entirely (unlimited) — only
    # for very long deep-research runs, since a stalled job then runs an
    # unbounded model/API bill. Other values are bounded to [60, 86400].
    # Tune via Settings or by editing data/settings.json.
    "research_run_timeout_seconds": 1800,
    "agent_max_tool_calls": 0,
    "tool_approval_mode": "ask",  # retired: see RETIRED_SETTING_KEYS
    # Native Windows and macOS have no sandbox for the agent's Bash and Python.
    # On runs them unsandboxed in a signed-in administrator's live chat; off refuses
    # them there. Linux always uses its sandbox and ignores this.
    "agent_unsandboxed_commands": True,
    # Prompt-injection guard: when on, tools that read private data or mutate
    # state require approval after the run has seen untrusted external content.
    "external_untrusted_context_gate": False,
    # Suggested follow-up chips under assistant answers (search, browse and
    # model-generated questions). Env ODYSSEUS_SPEC_FOLLOWUPS can still force
    # them off for a deployment.
    "followup_suggestions": True,
    # Signed-in administrators get full tool access in live chats by default.
    # Turn it off in Settings to restore narrow per-request
    # authority (explicitly disabled tools and policy restrictions still apply).
    "preview_full_access": True,
    "agent_max_rounds": 20,  # per-message agent step cap (clamped 1..200)
    # Soft input-token budget for the agent loop. The DEFAULT value (6000) is the
    # "auto" sentinel: it means "scale the budget to the model's context window"
    # (#1230) — so long-context models aren't capped at 6000. Set ANY OTHER value
    # to enforce an explicit cap (clamped to the window only — hard_max does not
    # apply to explicit budgets, #1230); set 0 to disable soft-trimming. The
    # default is treated as auto because the settings-save path materializes
    # defaults, so a persisted 6000 can't be told apart from a deliberate 6000 —
    # to pin a budget near the default, use a nearby value (e.g. 5999).
    "agent_input_token_budget": 6000,
    # Ceiling on the *auto-derived* input budget; a configurable setting since #1273
    # (the merged #1230 left it a module constant). No effect on an explicit budget
    # — a deliberate value is honoured (#1230). Default matches
    # `src.context_budget.DEFAULT_HARD_MAX`; lower this for
    # cost-paranoid setups, raise it on premium APIs with very large windows you
    # want to actually use (e.g. 900_000 to fill a 1M-context model). See
    # `compute_input_token_budget`.
    "agent_input_token_hard_max": 200_000,
    "auto_compact_threshold_percent": 85,
    # Extra directory roots that read_file / write_file may access, in
    # addition to the built-in project data/ and system temp dirs. Each
    # entry is an absolute path. Sensitive subpaths (.ssh, .gnupg, shell
    # rc files, SSH key files) are always blocked regardless of roots.
    "tool_path_extra_roots": [],
    "task_endpoint_id": "",
    "task_model": "",
    "default_endpoint_id": "",
    "default_model": "",
    # Optional prose style used only for normal document writing/editing.
    # Email replies use email_writing_style instead because greetings,
    # signatures, and mailbox identity rules are medium-specific.
    "document_writing_style": "",
    "email_writing_style": "",
    # Legacy ordered fallback chain for the default chat model. Values remain
    # stored for compatibility and rollback reference, but model routing no
    # longer reads this key.
    "default_model_fallbacks": [],
    # When True, non-admin users inherit the global default model/endpoint when
    # they have no personal defaults. When False, users only use their personal
    # defaults. Default is False.
    "share_defaults_with_users": False,
    "utility_endpoint_id": "",
    "utility_model": "",
    # Ordered fallback chain for the Utility model (summarization, naming,
    # tidy actions, etc.).
    "utility_model_fallbacks": [],
    # Opt-in reasoning effort for utility/background LLM calls. Empty keeps the
    # provider default; a value is sent only to utility-chain candidates whose
    # model advertises that level.
    "utility_reasoning_effort": "",
    "teacher_model": "",
    "teacher_enabled": False,
    # Skills: minimum self-reported confidence for an auto-written (LLM-authored)
    # DRAFT skill to be injected into the agent prompt. Published skills always
    # qualify. Keeps low-confidence auto-skills out of context until they're
    # vetted/published. 0 disables the gate.
    "skill_autosave_min_confidence": 0.85,
    # Reminders
    "reminder_channel": "browser",   # "browser" | "email" | "ntfy" | "webhook"
    "reminder_llm_synthesis": False,
    "reminder_llm_persona": "",
    "reminder_ntfy_topic": "Reminders",
    "reminder_email_to": "",
    # Generic outbound webhook channel: pick any saved Integration as the
    # target and supply a JSON payload template. Use {{title}} and {{message}}
    # as placeholders — they are JSON-escaped before substitution, so the
    # rendered string is always valid JSON. Works with Discord, Slack, Teams,
    # ntfy (JSON mode), or any service that accepts a POST with a JSON body.
    "reminder_webhook_integration_id": "",
    "reminder_webhook_payload_template": "",
    # Email triage scanner rules. Running/paused state and schedule live in
    # Tasks via the built-in `check_email_urgency` task.
    "urgent_email_prompt": (
        "Flag as urgent: explicit deadlines, time-sensitive requests, "
        "work-blocking issues, messages from people I report to, or anything "
        "where a delayed reply costs money/trust. Someone waiting outside, "
        "at the door, locked out, or unable to get in is urgent now. "
        "Newsletters, marketing, automated digests, and FYI-only updates are "
        "NOT urgent."
    ),
    # Keyboard shortcuts (action: key combination)
    "keybinds": {
        "search": "ctrl+k",
        "new_session": "ctrl+alt+n",
        "star_session": "ctrl+alt+s",
        "delete_session": "ctrl+alt+d",
        "admin_panel": "ctrl+shift+u",
        "cancel": "escape",
    },
}


def without_retired_settings(settings: dict) -> dict:
    """Return a shallow copy suitable for generic settings interfaces."""
    if not isinstance(settings, dict):
        return {}
    return {
        key: value
        for key, value in settings.items()
        if key not in RETIRED_SETTING_KEYS
    }

DEFAULT_FEATURES = {
    "web_search": True,
    "web_fetch": True,
    "deep_research": False,
    "memory": True,
    "document_editor": True,
    "rag": True,
    "sensitive_filter": True,
    "gallery": True,
}


# ── Settings (data/settings.json) ──

def load_settings() -> dict:
    """Load settings merged with defaults. Always returns a complete dict."""
    global _settings_cache
    now = time.monotonic()
    if _settings_cache and (now - _settings_cache[0]) < _CACHE_TTL:
        return _settings_cache[1]
    from core.optional_json import read_optional_json

    saved = read_optional_json(SETTINGS_FILE, store="settings")
    merged = {**DEFAULT_SETTINGS, **saved}
    # Missing switches use the product defaults. Malformed saved values must
    # never opt a user into broader authority or disable approval.
    merged["preview_full_access"] = merged["preview_full_access"] is True
    merged["external_untrusted_context_gate"] = merged["external_untrusted_context_gate"] is not False
    _settings_cache = (now, merged)
    return merged


def canonical_tts_destination(url: Any) -> str:
    """Normalize a custom TTS endpoint URL for destination-binding checks.

    Preserves scheme, host, non-default port, path (minus trailing slash),
    params, and query so changing host, port, or path produces a different
    destination key.
    """
    if not isinstance(url, str):
        return ""
    raw = url.strip()
    if not raw:
        return ""
    from urllib.parse import urlparse, urlunparse

    try:
        parsed = urlparse(raw)
    except ValueError:
        return raw.rstrip("/")
    scheme = (parsed.scheme or "").lower()
    hostname = (parsed.hostname or "").lower()
    try:
        port = parsed.port
    except ValueError:
        port = None
    default_port = (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    if hostname:
        host_part = f"[{hostname}]" if ":" in hostname else hostname
        netloc = host_part if (port is None or default_port) else f"{host_part}:{port}"
        if parsed.username:
            userinfo = parsed.username
            if parsed.password:
                userinfo += f":{parsed.password}"
            netloc = f"{userinfo}@{netloc}"
    else:
        netloc = (parsed.netloc or "").lower()
    path = (parsed.path or "").rstrip("/")
    return urlunparse((scheme, netloc, path, parsed.params, parsed.query, ""))


def bind_tts_api_key_to_destination(
    settings: dict,
    *,
    prev: Optional[dict] = None,
    explicit_keys: Optional[set] = None,
) -> dict:
    """Bind ``tts_api_key`` to its canonical ``tts_endpoint_url`` destination.

    Ensures a saved bearer key is never silently carried over when the custom
    TTS destination changes, supports explicit clearing (empty string), and
    clears orphaned keys when no destination URL is configured.
    """
    if not isinstance(settings, dict):
        return settings
    prev = prev if isinstance(prev, dict) else {}

    raw_key = settings.get("tts_api_key", "")
    new_key = raw_key.strip() if isinstance(raw_key, str) else ""
    raw_prev_key = prev.get("tts_api_key", "")
    prev_key = raw_prev_key.strip() if isinstance(raw_prev_key, str) else ""

    new_dest = canonical_tts_destination(settings.get("tts_endpoint_url", ""))
    prev_dest = canonical_tts_destination(prev.get("tts_endpoint_url", ""))
    bound_dest = canonical_tts_destination(settings.get("tts_api_key_endpoint", ""))
    if not bound_dest:
        bound_dest = canonical_tts_destination(prev.get("tts_api_key_endpoint", ""))

    if not new_key or not new_dest:
        settings["tts_api_key"] = ""
        settings["tts_api_key_endpoint"] = ""
        return settings

    if explicit_keys is not None:
        key_explicitly_supplied = "tts_api_key" in explicit_keys
        if key_explicitly_supplied:
            settings["tts_api_key"] = new_key
            settings["tts_api_key_endpoint"] = new_dest
            return settings
        existing_dest = bound_dest or prev_dest
        if existing_dest and existing_dest != new_dest:
            settings["tts_api_key"] = ""
            settings["tts_api_key_endpoint"] = ""
            return settings
        settings["tts_api_key"] = new_key
        settings["tts_api_key_endpoint"] = new_dest
        return settings

    # Generic save_settings() path where caller passed the full settings dict.
    existing_dest = bound_dest or prev_dest
    if existing_dest and existing_dest != new_dest and new_key == prev_key:
        settings["tts_api_key"] = ""
        settings["tts_api_key_endpoint"] = ""
        return settings

    settings["tts_api_key"] = new_key
    settings["tts_api_key_endpoint"] = new_dest
    return settings


def save_settings(settings: dict):
    """Persist settings to disk (atomic; see core.atomic_io)."""
    from core.optional_json import read_optional_json, write_optional_json

    prev = read_optional_json(SETTINGS_FILE, store="settings")
    bind_tts_api_key_to_destination(settings, prev=prev)
    write_optional_json(SETTINGS_FILE, settings, store="settings", indent=2)
    _invalidate_caches()


def held_native_authority_enabled() -> bool:
    """Select explicit offline policy initialization, separately from enrollment."""
    return os.getenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "").lower() in {"1", "true"}


def get_setting(key: str, default: Any = None) -> Any:
    """Read a single setting value."""
    if key == "disabled_tools" and held_native_authority_enabled():
        from src.agent_runtime.tool_policy_authority import ToolPolicyError, list_disabled_tools_in_db

        try:
            from src.database import SessionLocal

            with SessionLocal() as db:
                return list_disabled_tools_in_db(db.connection())
        except ToolPolicyError:
            raise
        except Exception:
            raise ToolPolicyError("Authoritative tool policy is unavailable") from None
    return load_settings().get(key, default)


# Per-user settings (user prefs override the global admin default). Used for
# keys that a user is allowed to choose individually — currently the vision
# model + image-generation model. The owner argument is the authed username
# resolved by FastAPI deps; an empty/None owner falls through to the global.
_PER_USER_KEYS = {
    "vision_model", "vision_enabled", "vision_model_fallbacks",
    "image_model", "image_edit_model", "image_gen_enabled", "image_quality",
    # Default chat endpoint / model — without per-user resolution every new
    # account inherited whatever the most-recent admin picked, which then
    # got injected into the chat composer on first open.
    "default_endpoint_id", "default_model",
    "utility_endpoint_id", "utility_model", "utility_model_fallbacks",
    "utility_reasoning_effort",
    "research_endpoint_id", "research_model",
}


def get_user_setting(key: str, owner: str = "", default: Any = None) -> Any:
    """Resolve `key` from the caller's per-user prefs first, falling back to
    the global setting. Only the small whitelist in `_PER_USER_KEYS` is
    eligible — for any other key this is equivalent to `get_setting(key)`.

    Falls back gracefully if the prefs module can't be imported (cycle/early
    boot) — admin-global settings keep working.
    """
    if key == "image_gen_enabled":
        global_val = get_setting("image_gen_enabled", default if default is not None else False)
        if not global_val:
            return False
        if owner:
            try:
                from routes.prefs_routes import _load_for_user
                prefs = _load_for_user(owner) or {}
                if "image_gen_enabled" in prefs and prefs["image_gen_enabled"] is not None:
                    return bool(prefs["image_gen_enabled"])
            except Exception:
                pass
        return bool(global_val)

    if owner and key in _PER_USER_KEYS:
        try:
            from routes.prefs_routes import _load_for_user
            prefs = _load_for_user(owner) or {}
            if key in prefs and prefs[key] not in (None, ""):
                return prefs[key]
        except Exception:
            pass
    return get_setting(key, default)


# ── Features (data/features.json) ──

def load_features() -> dict:
    """Load feature flags merged with defaults."""
    global _features_cache
    now = time.monotonic()
    if _features_cache and (now - _features_cache[0]) < _CACHE_TTL:
        return _features_cache[1]
    try:
        with open(FEATURES_FILE, "r", encoding="utf-8") as f:
            saved = json.load(f)
        if not isinstance(saved, dict):
            raise ValueError("features must be an object")
        merged = {**DEFAULT_FEATURES, **saved}
    except (FileNotFoundError, PermissionError, json.JSONDecodeError, ValueError):
        merged = dict(DEFAULT_FEATURES)
    _features_cache = (now, merged)
    return merged


def save_features(features: dict):
    """Persist feature flags to disk (atomic)."""
    from core.atomic_io import atomic_write_json
    atomic_write_json(FEATURES_FILE, features, indent=2)
    _invalidate_caches()
