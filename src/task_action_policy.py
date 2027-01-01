"""Shared privilege policy for scheduled task actions."""

from __future__ import annotations

ADMIN_ONLY_TASK_ACTIONS = frozenset({
    "run_local",
    "run_script",
    "ssh_command",
    "cookbook_serve",
})


def is_admin_only_task_action(task_type: str | None, action: str | None) -> bool:
    return (task_type or "llm") == "action" and (action or "") in ADMIN_ONLY_TASK_ACTIONS


def admin_only_task_reason(
    task_type: str | None, action: str | None, output_target: str | None = None,
) -> str | None:
    """Why only an administrator may have this task. None if everybody may."""
    if is_admin_only_task_action(task_type, action):
        return f"Action '{action}' requires admin privileges"
    # Other accounts may use no MCP tool (is_public_blocked_tool), so a task
    # does not call one for them either.
    if (output_target or "").strip().lower().startswith("mcp__"):
        return "Sending the result through an MCP server requires admin privileges"
    return None


def owner_has_admin_task_privileges(owner: str | None) -> bool:
    try:
        from src.auth_helpers import _auth_disabled
        if _auth_disabled():
            return True
    except Exception:
        pass

    if owner:
        try:
            from core.middleware import INTERNAL_TOOL_USER
            if owner == INTERNAL_TOOL_USER:
                return True
        except Exception:
            pass

    try:
        from core.auth import AuthManager
        auth = AuthManager()
        if not auth.is_configured:
            return True
        if not owner:
            return False
        return bool(auth.is_admin(owner))
    except Exception:
        pass

    if not owner:
        return False

    return False
