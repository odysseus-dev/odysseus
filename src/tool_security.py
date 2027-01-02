"""Server-side tool safety policy."""

from __future__ import annotations

import logging
from typing import Optional, Set

from src.whatsapp import names as whatsapp

logger = logging.getLogger(__name__)


# Every tool exposed by the built-in email MCP server
# (mcp_servers/email_server.py). Single source of truth: the fence tags
# (TOOL_TAGS), bare-name dispatch (tool_execution), native-call mapping
# (tool_schemas), and the non-admin blocklist below all derive from this set,
# so a tool added to the email server can't become reachable under its bare
# name without also being blocked for non-admins.
BUILTIN_EMAIL_TOOLS = frozenset({
    "list_email_accounts",
    "list_emails",
    "read_email",
    "search_emails",
    "scan_email_unsubscribes",
    "scan_spam",
    "unsubscribe_email",
    "send_email",
    "reply_to_email",
    "draft_email",
    "draft_email_reply",
    "ai_draft_email_reply",
    "archive_email",
    "delete_email",
    "mark_email_read",
    "bulk_email",
    "download_attachment",
    "block_sender",
    "manage_email_state",
})

NON_ADMIN_BLOCKED_TOOLS = BUILTIN_EMAIL_TOOLS | {
    "bash",
    "python",
    "manage_bg_jobs",
    "read_file",
    "write_file",
    "edit_file",
    "apply_patch",
    "grep",
    "glob",
    "ls",
    "get_workspace",
    "host_shell",
    "search_chats",
    "manage_memory",
    "manage_skills",
    "manage_tasks",
    "manage_endpoints",
    "manage_mcp",
    "manage_webhooks",
    "manage_tokens",
    "manage_documents",
    "manage_settings",
    "api_call",
    "app_api",
    "resolve_contact",
    "manage_contact",
    "manage_calendar",
    "vault_search",
    "vault_get",
    "vault_unlock",
    "download_model",
    "serve_model",
    "serve_preset",
    "stop_served_model",
    "cancel_download",
    # Read-only Cookbook inspection tools. They look harmless, but every one
    # of them calls a require_admin route over the internal loopback with the
    # process-wide INTERNAL_TOOL_TOKEN and never checks the session owner, so
    # a non-admin agent would inherit admin reach through them:
    # list_cached_models forwards a caller-chosen `host` into
    # /api/model/cached, which SSHes to that host with the app user's keys and
    # walks caller-chosen `model_dir`s; list_served_models / tail_serve_output
    # expose serve/download logs and running process command lines. Model
    # serving is admin-only in THREAT_MODEL.md, so block the read side too.
    "list_served_models",
    "tail_serve_output",
    "list_downloads",
    "search_hf_models",
    "list_cached_models",
    "list_serve_presets",
    "list_cookbook_servers",
}


# Tools that only ever touch the calling account's own records. Every signed-in
# account may use them. Without an account (and for API tokens) they stay blocked,
# because an empty owner would read everybody's rows. Contacts are not here: all
# accounts share one address book.
ACCOUNT_TOOLS = frozenset(BUILTIN_EMAIL_TOOLS | {"manage_calendar", "manage_tasks", "manage_memory"})


# Plan mode: the agent may investigate but must not mutate anything. Only these
# read-only/inspection tools stay enabled; everything else (writes, sends,
# manage_*, model serving, MCP, etc.) is blocked. Allowlist rather than blocklist
# so any newly added tool defaults to BLOCKED in plan mode — fail safe.
#
# bash/python are deliberately NOT here: the shell can mutate (write files, hit
# the network) and can't be constrained to read-only at the tool layer, so plan
# mode blocks it outright rather than relying on a prompt to keep it well-behaved.
# Code/file discovery is covered by the dedicated read-only tools below
# (read_file, grep, glob, ls) instead of freestyle shell.
# Carried by existing plan-mode callers through ToolPolicy and sealed authority.
PLAN_MODE_UNQUALIFIED_DENY = "plan_mode_unqualified_capabilities"

PLAN_MODE_READONLY_TOOLS = {
    "read_file",
    "grep",
    "glob",
    "ls",
    "get_workspace",
    "web_search",
    "web_fetch",
    "search_chats",
    "list_models",
    "list_sessions",
    "list_served_models",
    "list_downloads",
    "list_cached_models",
    "search_hf_models",
    "list_serve_presets",
    "list_cookbook_servers",
    "resolve_contact",
    "chat_with_model",
    "ask_teacher",
    "get_editor_screenshot",
} | whatsapp.READ_TOOLS


# The agent's tool gate is a DENYLIST: execute_tool_block blocks any tool whose
# name is in `disabled_tools`. Plan mode's policy is the opposite — an allowlist
# (PLAN_MODE_READONLY_TOOLS). To apply an allowlist through a denylist, plan mode
# returns the inverse: every known tool name minus the allowlist.
#
# Known tool names come from FUNCTION_TOOL_SCHEMAS, but that source is imperfect:
# some tools are only XML-invocable (e.g. manage_notes, generate_image) and never
# appear there, and the import can fail outright. Either gap would drop a mutating
# tool from the subtraction and silently leave it enabled. This set is the static
# backstop for both: union it in so known mutators are always subtracted, and so a
# failed import still blocks them (fail closed, never open). Only mutators belong
# here — read-only tools are covered by the allowlist. Keep in sync when adding
# new mutating tools.
_PLAN_MODE_KNOWN_MUTATORS = {
    "write_file", "edit_file", "apply_patch", "todowrite",
    "create_document", "edit_document", "update_document",
    "suggest_document", "manage_documents", "create_session", "manage_session",
    "send_to_session", "pipeline", "manage_memory", "manage_skills",
    "manage_tasks", "manage_notes", "manage_endpoints", "manage_mcp",
    "manage_webhooks", "manage_tokens", "manage_settings", "manage_contact",
    "manage_calendar", "api_call", "app_api", "ui_control",
    "send_email", "reply_to_email", "bulk_email", "delete_email",
    "archive_email", "mark_email_read", "unsubscribe_email", "block_sender",
    "manage_email_state",
    # The draft tools create documents and download_attachment writes to
    # disk — mutating. They have no native schemas (yet), so without these
    # static entries plan-mode safety for their bare fence tags would depend
    # entirely on the MCP read-only inventory being present and current.
    "draft_email", "draft_email_reply", "ai_draft_email_reply",
    "download_attachment",
    "download_model", "serve_model",
    "stop_served_model", "cancel_download", "serve_preset",
    "generate_image", "edit_image", "generate_video", "trigger_research", "manage_research",
    "plan_edit", "run_editor_command", "ai_edit_image",
    # Shell is never read-only-safe; block it explicitly so it stays out of plan
    # mode even if the schema list fails to load.
    "bash", "python",
    # Controls shell processes (kill); plan mode can't run bash anyway.
    "manage_bg_jobs",
} | whatsapp.DRAFT_TOOLS | whatsapp.SEND_TOOLS


def browser_window_disabled_tools() -> Set[str]:
    """Every tool but the private browser, for a message typed in the browser window."""
    import src.agent_tools  # noqa: F401
    from src.tool_capabilities import KNOWN_CAPABILITY_TOOLS
    from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

    names = {(schema.get("function") or {}).get("name") for schema in FUNCTION_TOOL_SCHEMAS}
    return ({name for name in names if name} | set(KNOWN_CAPABILITY_TOOLS)) - {"private_browser"}


def plan_mode_disabled_tools() -> Set[str]:
    """Tool names to add to the denylist in plan mode.

    Plan mode allows only PLAN_MODE_READONLY_TOOLS. The gate is a denylist, so
    return the inverse: every known tool name minus the allowlist. Known names
    come from the function-tool schemas, backstopped by _PLAN_MODE_KNOWN_MUTATORS
    (see above) so XML-only tools and a failed schema import can't leave a mutator
    enabled. The plan marker also restricts dynamically discovered operations
    at the authorization boundary, including aliases and backend rewrites."""
    try:
        # agent_tools / tool_parsing / tool_schemas form a mutually-circular
        # cluster that only resolves cleanly when entered via agent_tools.
        # Import it first so the lazy schema import works even from a cold
        # import (e.g. tests) — not just after the app has wired everything up.
        import src.agent_tools  # noqa: F401
        from src.tool_schemas import FUNCTION_TOOL_SCHEMAS

        all_names = {
            (t.get("function") or {}).get("name")
            for t in FUNCTION_TOOL_SCHEMAS
        }
        all_names.discard(None)
    except Exception as exc:
        logger.warning("Unable to load tool schemas for plan-mode gating: %s", exc)
        all_names = set()
    # Subtract the allowlist from all known tool names (schema-derived plus the
    # static mutator backstop). Fail closed: if the schema import failed above,
    # the backstop alone still blocks known mutators.
    disabled = (all_names | _PLAN_MODE_KNOWN_MUTATORS) - PLAN_MODE_READONLY_TOOLS
    return disabled | BUILTIN_EMAIL_TOOLS | {PLAN_MODE_UNQUALIFIED_DENY}


def plan_read_allowed(tool_name: str, *, backend_namespace: str = "native") -> bool:
    from src.tool_capabilities import qualified_native_capability

    if backend_namespace != "native":
        return False
    qualified = qualified_native_capability(tool_name)
    if qualified is not None:
        return qualified.plan_readable
    return tool_name in PLAN_MODE_READONLY_TOOLS


def email_tool_policy_names(tool_name: str) -> frozenset:
    """All policy-equivalent spellings of an email tool name.

    A bare built-in integration tool name and its MCP-qualified
    mcp__<server>__<name> form dispatch to the same server tool, but policy
    sources spell them either way — plan mode and the MCP settings toggle write
    qualified names into denylists, chat-level toggles write bare ones. Every
    gate must match against the full alias set, or a call in one spelling slips
    past a denylist entry written in the other. Other names alias only to
    themselves.
    """
    if not isinstance(tool_name, str):
        return frozenset((tool_name,))
    if tool_name in BUILTIN_EMAIL_TOOLS:
        return frozenset((tool_name, f"mcp__email__{tool_name}"))
    if tool_name.startswith("mcp__email__"):
        bare = tool_name[len("mcp__email__"):]
        if bare in BUILTIN_EMAIL_TOOLS:
            return frozenset((tool_name, bare))
    return frozenset((tool_name,))


def is_public_blocked_tool(tool_name: Optional[str]) -> bool:
    """Return True when a non-admin/public user must not execute this tool.

    This is a security gate, so it fails CLOSED: a malformed non-string tool
    name can't be matched against the blocklist or the ``mcp__`` namespace, so
    it is treated as blocked rather than silently allowed through. ``None`` /
    empty string means there is no tool to gate.
    """
    if tool_name is None or tool_name == "":
        return False
    if not isinstance(tool_name, str):
        return True
    return tool_name in NON_ADMIN_BLOCKED_TOOLS or tool_name.startswith("mcp__")


def _is_existing_account(owner: Optional[str]) -> bool:
    try:
        from core.auth import AuthManager
        from src.owner_identity import RESERVED_AUTH_USERNAMES, owner_key

        account = owner_key(owner)
        if not account or account in RESERVED_AUTH_USERNAMES:
            return False
        # None for an account that does not exist or is being deleted.
        return AuthManager().get_user_created_stamp(account) is not None
    except Exception as exc:
        logger.warning("Unable to look up an account: %s", exc)
        return False


def is_own_account_tool(tool_name: Optional[str], owner: Optional[str]) -> bool:
    """True when this account may use the tool for its own records."""
    return (isinstance(tool_name, str) and tool_name.removeprefix("mcp__email__") in ACCOUNT_TOOLS
            and (tool_name in ACCOUNT_TOOLS or tool_name.removeprefix("mcp__email__") in BUILTIN_EMAIL_TOOLS)
            and _is_existing_account(owner))


def is_tool_blocked_for_owner(tool_name: Optional[str], owner: Optional[str]) -> bool:
    return (is_public_blocked_tool(tool_name) and not owner_is_admin_or_single_user(owner)
            and not is_own_account_tool(tool_name, owner))


def owner_is_admin_or_single_user(owner: Optional[str]) -> bool:
    """Return True for admins, or in intentional single-user mode.

    Single-user mode means the operator explicitly disabled auth
    (``AUTH_ENABLED=false``) — the local/self-host default where the owner has
    full access to their own box.

    The pre-setup window (auth ENABLED but no admin created yet) is treated as
    NON-admin: returning True there would hand server-execution tools
    (``bash``/``python``) to any caller before setup completes. The auth
    middleware already 401s ``/api/`` requests pre-setup, so this is
    defense-in-depth for callers that bypass it (e.g. trusted loopback).
    """
    try:
        from src.auth_helpers import _auth_disabled

        if _auth_disabled():
            return True

        from core.auth import AuthManager

        auth = AuthManager()
        if not auth.is_configured:
            return False
        return bool(owner and auth.is_admin(owner))
    except Exception as exc:
        logger.warning("Unable to evaluate owner admin status: %s", exc)
        return False


def _full_access_setting_enabled() -> bool:
    """Read the global Full Access opt-in, failing closed on bad settings."""
    try:
        from src.settings import load_settings

        return bool(load_settings().get("preview_full_access"))
    except Exception:
        return False


def signed_in_admin(owner: Optional[str]) -> bool:
    """Local operator privileges alone do not establish a signed-in chat."""
    from src.owner_identity import RESERVED_AUTH_USERNAMES, auth_disabled, owner_key

    account = owner_key(owner)
    if auth_disabled() or not account or account in RESERVED_AUTH_USERNAMES:
        return False
    return owner_is_admin_or_single_user(owner)


def trusted_full_access(owner: Optional[str]) -> bool:
    """Only a signed-in administrator can use the Full Access switch."""
    return signed_in_admin(owner) and _full_access_setting_enabled()


def blocked_tools_for_owner(owner: Optional[str]) -> Set[str]:
    """Tools to hide/disable for this owner under public-user policy."""
    if owner_is_admin_or_single_user(owner):
        return set()
    return set(NON_ADMIN_BLOCKED_TOOLS - ACCOUNT_TOOLS if _is_existing_account(owner) else NON_ADMIN_BLOCKED_TOOLS)


TOOL_OFF_HELP = (
    'This tool is turned off in Settings, so nothing was run. Do not guess its result. If the user needs it, '
    'tell them to turn it on here, and include this link exactly: '
    '[Open Built-in Tools](#settings-tools--builtin-tools)'
)


def turned_off_tool_help(tool_name: str, owner: Optional[str]) -> str:
    """Explain a refused tool when a setting or sign-in requirement applies."""
    from src.containment import ASK_ADMIN_HELP, commands_turned_off, unsandboxed_command_help
    if not owner_is_admin_or_single_user(owner):
        return ASK_ADMIN_HELP if tool_name in {"bash", "python"} and commands_turned_off() else ""
    from src.settings import get_setting
    if tool_name in (get_setting("disabled_tools", []) or []):
        return TOOL_OFF_HELP
    if tool_name in {"bash", "python"} and commands_turned_off():
        return unsandboxed_command_help()
    return ""


def delegated_credential_blocked_tools() -> Set[str]:
    """Tools an agent run driven by a bearer API token must not reach.

    Deliberately not owner-dependent. ``blocked_tools_for_owner`` asks whether
    the OWNER is an admin, and for a token that question is always answered
    yes: minting a token is an admin-only action, so the empty set comes back
    for every token in existence. A token is a long-lived credential the owner
    hands to a third party, so it is capped at the non-admin policy no matter
    who minted it. WhatsApp is open to every signed-in person, but only to them.
    """
    return set(NON_ADMIN_BLOCKED_TOOLS | whatsapp.ALL_TOOLS)
