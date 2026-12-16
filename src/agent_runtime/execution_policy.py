"""Server-owned execution policies for one chat: Plan, Ask, Auto and YOLO.

The policy is an approval and autonomy setting, chosen by the authenticated
owner of a chat through the policy route. It is never derived from request
text, model output, tool results, client runtime context or history, and it
never grants anything the request authority could not hold:

* ``plan``  investigates and proposes. Material mutations are withheld.
* ``ask``   (default) the request authority decides; anything the
  external-context gate refuses needs an exact, single-use approval.
* ``auto``  an explicit, expiring task grant over one workspace. Workspace
  reads, writes and contained execution are granted without per-call
  confirmation. After observations that came only from that workspace the
  gate does not interrupt them, and execution it lets through runs with the
  network isolated. Content from outside the workspace (web, mail, MCP,
  uploads, unverified history) still requires approval before a mutation.
* ``yolo``  the same grant with chosen operational permissions
  (``workspace``, ``network``, ``personal``, ``external``). Routine operations
  inside the grant can continue after observations. Sensitive actions still
  need exact consent, even on a clean first call.

No mode bypasses authentication, ownership, tenant isolation, explicit
denials or tool policy, resource roots, containment, operation validation,
the delegated-credential refusal or durable effect accounting. Administrative
changes are never autonomous. A grant is bound to the owner, chat, workspace
and project it was issued for. Admission and gate exceptions check it live.
Scheduled work carries only independent request authority. Ending a grant
does not stop commands already admitted.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from enum import Enum
import os
import secrets
import time
from typing import Any

from core.atomic_io import atomic_write_json, store_transaction


class PolicyMode(str, Enum):
    PLAN = "plan"
    ASK = "ask"
    AUTO = "auto"
    YOLO = "yolo"


AUTONOMOUS_MODES = frozenset({PolicyMode.AUTO, PolicyMode.YOLO})
PERMISSIONS = frozenset({"workspace", "network", "personal", "external"})
ALLOWED_PERMISSIONS = {
    PolicyMode.AUTO: frozenset({"workspace"}),
    PolicyMode.YOLO: PERMISSIONS,
}
DEFAULT_PERMISSIONS = {
    PolicyMode.AUTO: frozenset({"workspace"}),
    PolicyMode.YOLO: frozenset({"workspace", "personal"}),
}
DEFAULT_LIFETIME_S = {PolicyMode.AUTO: 2 * 3600, PolicyMode.YOLO: 3600}
MAX_LIFETIME_S = {PolicyMode.AUTO: 12 * 3600, PolicyMode.YOLO: 4 * 3600}
MIN_LIFETIME_S = 60
MAX_OBJECTIVE_CHARS = 500
_ENDED_RETENTION_S = 7 * 24 * 3600

# Workspace tools an Auto grant may run without per-call confirmation.
AUTONOMOUS_WORKSPACE_TOOLS = frozenset({
    "read_file", "ls", "glob", "grep", "get_workspace", "extract_text",
    "write_file", "edit_file", "apply_patch", "bash", "python",
})


# Code execution is autonomous only through producers that run inside the
# server's containment boundary. host_shell (the native client's host bridge)
# and remote execution never are.
CONTAINED_EXECUTION_TOOLS = frozenset({"bash", "python", "manage_bg_jobs"})


class PolicyError(ValueError):
    """An activation request the server refuses."""


def _effects():
    from src.tool_capabilities import ToolEffect as E
    return E


def permission_effects(permissions) -> frozenset:
    E = _effects()
    table = {
        "workspace": {E.READ_WORKSPACE, E.WRITE_WORKSPACE, E.EXECUTE_CODE},
        "network": {E.NETWORK_EGRESS, E.BROKERED_NETWORK_READ, E.READ_PUBLIC},
        "personal": {E.READ_PRIVATE, E.WRITE_PRIVATE, E.UI_SIDE_EFFECT},
        "external": {E.EXTERNAL_SIDE_EFFECT},
    }
    out = set()
    for name in permissions:
        out |= table[name]
    return frozenset(out)


def _ungated_effects() -> frozenset:
    E = _effects()
    return frozenset({E.READ_PUBLIC, E.READ_WORKSPACE, E.BROKERED_NETWORK_READ, E.USER_INTERACTION})


@dataclass(frozen=True)
class AutonomyGrant:
    grant_id: str
    mode: PolicyMode
    owner: str
    session_id: str
    workspace: str
    project_id: str | None
    permissions: frozenset[str]
    issued_at: float
    expires_at: float
    objective: str = ""
    status: str = "active"  # active | revoked | completed | expired
    ended_at: float | None = None

    def live(self, now: float | None = None) -> bool:
        return self.status == "active" and (time.time() if now is None else now) < self.expires_at

    def binding(self) -> "AutonomyBinding":
        return AutonomyBinding(self.grant_id, self.mode, self.permissions)

    def to_dict(self) -> dict[str, Any]:
        value = asdict(self)
        value["mode"] = self.mode.value
        value["permissions"] = sorted(self.permissions)
        return value

    @classmethod
    def from_dict(cls, value) -> "AutonomyGrant":
        if not isinstance(value, dict):
            raise ValueError("Malformed autonomy grant")
        grant = cls(str(value["grant_id"]), PolicyMode(value["mode"]), str(value["owner"]),
                    str(value["session_id"]), str(value["workspace"]),
                    value["project_id"] if value.get("project_id") else None,
                    frozenset(value["permissions"]), float(value["issued_at"]),
                    float(value["expires_at"]), str(value.get("objective") or ""),
                    str(value.get("status") or "active"),
                    float(value["ended_at"]) if value.get("ended_at") is not None else None)
        if (grant.mode not in AUTONOMOUS_MODES or not grant.permissions
                or not grant.permissions <= ALLOWED_PERMISSIONS[grant.mode]
                or grant.status not in {"active", "revoked", "completed", "expired"}):
            raise ValueError("Malformed autonomy grant")
        return grant

    def public(self) -> dict[str, Any]:
        value = self.to_dict()
        value.pop("owner", None)
        return value


@dataclass(frozen=True)
class AutonomyBinding:
    """What a request authority carries: a reference, re-checked live."""

    grant_id: str
    mode: PolicyMode
    permissions: frozenset[str]

    def __post_init__(self):
        if (not isinstance(self.grant_id, str) or not self.grant_id
                or not isinstance(self.mode, PolicyMode) or self.mode not in AUTONOMOUS_MODES
                or not isinstance(self.permissions, frozenset)
                or not self.permissions <= ALLOWED_PERMISSIONS[self.mode]):
            raise ValueError("Malformed autonomy binding")

    def current(self, *, owner, session_id, workspace, project_id) -> AutonomyGrant | None:
        """The live grant this binding names, if it still matches the authority."""
        grant = load_grant(self.grant_id)
        if (grant is None or not grant.live() or grant.binding() != self
                or (grant.owner, grant.session_id, grant.workspace, grant.project_id)
                != (owner, session_id, str(workspace or ""), project_id)):
            return None
        return grant

    def to_dict(self):
        return {"grant_id": self.grant_id, "mode": self.mode.value, "permissions": sorted(self.permissions)}

    @classmethod
    def from_dict(cls, value):
        if value is None:
            return None
        if not isinstance(value, dict) or set(value) != {"grant_id", "mode", "permissions"}:
            raise ValueError("Malformed autonomy binding")
        return cls(value["grant_id"], PolicyMode(value["mode"]), frozenset(value["permissions"]))


@dataclass(frozen=True)
class GateLift:
    """The gate's answer for an armed run under a live grant."""

    allowed: bool
    isolate_network: bool = False


def _sensitive_action(tool, content, effects) -> bool:
    """Risk is independent of permission scope. Unbounded programs cannot be
    classified by inspecting a command prefix. Scheduled instructions and
    skill changes can also execute outside this turn.
    """
    from backend.agent.capabilities import SENSITIVE_ADMIN_TOOLS
    from src.tool_capabilities import (
        _action_from_content, _PRIVATE_ACTION_READS, _PRIVATE_ACTION_WRITES,
    )
    from src.tool_utils import _parse_tool_args

    E = _effects()
    if tool in SENSITIVE_ADMIN_TOOLS or effects & {E.ADMIN_CHANGE, E.DESTRUCTIVE, E.EXECUTE_CODE}:
        return True
    if tool in {"vault_get", "vault_search", "run_editor_command", "send_to_session"}:
        return True
    if E.NETWORK_EGRESS in effects and E.BROKERED_NETWORK_READ not in effects:
        return True
    action = _action_from_content(tool, content)
    if E.EXTERNAL_SIDE_EFFECT in effects:
        # Only reversible mailbox flags. Sending, bulk operations and changes
        # to delivery rules require separate consent.
        return not (tool == "mark_email_read" or (
            tool == "manage_email_state" and action in {
                "favorite", "unfavorite", "mark_read", "mark_unread", "mark_done", "mark_undone"}))
    if tool in _PRIVATE_ACTION_READS:
        if action in _PRIVATE_ACTION_READS[tool]:
            return False
        if action not in _PRIVATE_ACTION_WRITES.get(tool, ()) or tool == "manage_skills":
            return True
    if action in {"update", "edit", "update_event"} and E.WRITE_PRIVATE in effects:
        args = _parse_tool_args(content)
        for key in ("items", "checklist_items"):
            if key in args:
                items = args[key]
                if not isinstance(items, list) or not items or any(
                        not isinstance(item, dict) or not isinstance(item.get("text"), str)
                        or not item["text"].strip() for item in items):
                    return True
        # Blanking a stored body is a deletion of its content, like a blank
        # write_file below.
        if any(isinstance(args.get(key), str) and not args[key].strip() for key in (
                "content", "body", "text", "description", "summary")):
            return True
    if tool == "update_document":
        return not isinstance(content, str) or not content.strip()
    if tool == "manage_tasks":
        if action == "pause":
            return False
        if action != "edit":
            return True
        args = _parse_tool_args(content)
        return bool(args.keys() - {"action", "task_id", "name"})
    if tool == "apply_patch":
        import json
        from src.workspace_broker.authority import exact_patch_text, parse_patch

        text = exact_patch_text(json.dumps(content) if isinstance(content, dict) else content)
        operations = parse_patch(text)
        return any(operation["kind"] == "delete" or _runs_outside_the_grant(operation.get("path"))
                   for operation in operations)
    if tool == "write_file":
        from src.agent_tools.filesystem_tools import _parse_write_intent
        if isinstance(content, dict):
            path, body = content.get("path"), content.get("content")
        else:
            path, body = _parse_write_intent(content)[:2]
        return not isinstance(body, str) or not body.strip() or _runs_outside_the_grant(path)
    if tool == "edit_file":
        args = _parse_tool_args(content)
        replacement = args.get("new_string")
        return (not isinstance(replacement, str) or not replacement.strip()
                or _runs_outside_the_grant(args.get("path") or args.get("file_path")))
    return False


def _runs_outside_the_grant(path) -> bool:
    """A workspace write that git itself will later execute or obey.

    Commands need a card under YOLO; a file under ``.git`` (a hook, or config
    naming one) is a command the user runs later with no card and no sandbox.
    Check the selector here and every bound destination before dispatch.
    """
    if not isinstance(path, str) or not path.strip():
        return True
    parts = path.strip().replace("\\", "/").split("/")
    return any(part.rstrip(" .").casefold() == ".git" for part in parts)


def _git_directory(path):
    def present(name):
        return os.path.lexists(os.path.join(path, name))

    return ((present("objects") and present("refs"))
            or (present("commondir") and present("gitdir")))


def yolo_git_target(binding, operation) -> bool:
    """Check the dispatcher's sealed paths, including separate Git directories."""
    if (binding is None or binding.mode is not PolicyMode.YOLO or operation is None
            or operation.operation.tool not in {"write_file", "edit_file", "apply_patch"}):
        return False
    # Inspect only observed ancestors within the root, never follow gitfiles.
    return any(_runs_outside_the_grant(target.resource.path)
               or any(_git_directory(parent.path) for parent in target.resource.ancestors)
               for target in operation.bindings)


def yolo_requires_confirmation(binding, tool_name, content) -> bool:
    """Apply the sealed ceiling on every call, before any gate bypass."""
    from src.tool_capabilities import KNOWN_CAPABILITY_TOOLS, capabilities_for_action
    from src.turn_contract import canonical_tool

    if binding is None or binding.mode is not PolicyMode.YOLO:
        return False
    tool = canonical_tool(str(tool_name or ""))
    caps = capabilities_for_action(tool, content)
    if tool not in KNOWN_CAPABILITY_TOOLS or not caps.known or not caps.effects <= granted_effects(binding):
        return True
    try:
        return _sensitive_action(tool, content, caps.effects)
    except (TypeError, ValueError):
        return True


def grant_covers(grant: AutonomyGrant, tool_name, content) -> GateLift:
    """Eligibility under a live grant. The confirmation gate still applies."""
    from src.tool_capabilities import capabilities_for_action
    from src.turn_contract import canonical_tool

    E = _effects()
    capabilities = capabilities_for_action(tool_name, content)
    if not capabilities.known or E.ADMIN_CHANGE in capabilities.effects:
        return GateLift(False)
    effects = capabilities.effects - _ungated_effects()
    executes = E.EXECUTE_CODE in effects
    tool = canonical_tool(str(tool_name or ""))
    if executes and tool not in CONTAINED_EXECUTION_TOOLS:
        return GateLift(False)
    if grant.mode is PolicyMode.AUTO and tool not in AUTONOMOUS_WORKSPACE_TOOLS:
        return GateLift(False)
    if not effects <= permission_effects(grant.permissions):
        return GateLift(False)
    return GateLift(True, isolate_network=executes and "network" not in grant.permissions)


def gate_lift(grant: AutonomyGrant, tool_name, content, *, external_origin: bool) -> GateLift:
    """Whether a live grant can lift the external-context gate."""
    if grant.mode is PolicyMode.AUTO and external_origin:
        return GateLift(False)
    if yolo_requires_confirmation(grant, tool_name, content):
        return GateLift(False)
    return grant_covers(grant, tool_name, content)


def granted_effects(binding: AutonomyBinding) -> frozenset:
    E = _effects()
    return permission_effects(binding.permissions) | {E.READ_PUBLIC, E.USER_INTERACTION}


def yolo_grants(grant: AutonomyGrant, tool: str) -> bool:
    """Only promote bounded operations. A manager's default action cannot
    confer a grant over the rest of its actions.
    """
    from backend.agent.capabilities import EXACT_PROPOSAL_WRITERS

    return (grant.mode is PolicyMode.YOLO
            and tool in EXACT_PROPOSAL_WRITERS | {"mark_email_read"}
            and grant_covers(grant, tool, None).allowed)


# ── Store ────────────────────────────────────────────────────────────────────
def _store_path() -> str:
    from src.constants import DATA_DIR
    return os.path.join(DATA_DIR, "execution_policies.json")


def _empty() -> dict[str, Any]:
    return {"version": 1, "sessions": {}, "grants": {}}


def _load() -> dict[str, Any]:
    import json

    try:
        with open(_store_path(), encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return _empty()
    except (OSError, ValueError):
        # Fail closed: an unreadable store activates nothing. Every chat is Ask.
        return _empty()
    if (not isinstance(data, dict) or data.get("version") != 1
            or not isinstance(data.get("sessions"), dict) or not isinstance(data.get("grants"), dict)):
        return _empty()
    return data


def _save(data) -> None:
    atomic_write_json(_store_path(), data, indent=2)


def _key(owner: str, session_id: str) -> str:
    return f"{owner}\x00{session_id}"


def load_grant(grant_id: str) -> AutonomyGrant | None:
    data = _load()
    record = data["grants"].get(str(grant_id or ""))
    try:
        grant = AutonomyGrant.from_dict(record) if record else None
    except (KeyError, TypeError, ValueError):
        return None
    if grant is None or data["sessions"].get(_key(grant.owner, grant.session_id)) != {
        "mode": grant.mode.value, "grant_id": grant.grant_id,
    }:
        return None
    return grant


@dataclass(frozen=True)
class PolicyState:
    mode: PolicyMode
    grant: AutonomyGrant | None = None

    def binding(self) -> AutonomyBinding | None:
        return self.grant.binding() if self.grant is not None and self.grant.live() else None

    def public(self) -> dict[str, Any]:
        return {"mode": self.mode.value,
                "grant": self.grant.public() if self.grant is not None else None,
                "server_time": time.time()}


def _end(data, grant_id: str, status: str, now: float) -> None:
    record = data["grants"].get(grant_id)
    if isinstance(record, dict) and record.get("status") == "active":
        record["status"] = status
        record["ended_at"] = now


def _prune(data, now: float) -> None:
    for grant_id, record in list(data["grants"].items()):
        ended = record.get("ended_at") if isinstance(record, dict) else None
        if not isinstance(record, dict) or (ended is not None and now - float(ended) > _ENDED_RETENTION_S):
            data["grants"].pop(grant_id, None)


@store_transaction(_store_path)
def session_policy(owner: str, session_id: str) -> PolicyState:
    """The chat's policy. An ended or expired grant leaves the chat in Ask."""
    if not owner or not session_id:
        return PolicyState(PolicyMode.ASK)
    data = _load()
    entry = data["sessions"].get(_key(owner, session_id))
    if not isinstance(entry, dict):
        return PolicyState(PolicyMode.ASK)
    try:
        mode = PolicyMode(entry.get("mode"))
    except ValueError:
        return PolicyState(PolicyMode.ASK)
    if mode not in AUTONOMOUS_MODES:
        return PolicyState(mode)
    grant = load_grant(entry.get("grant_id"))
    now = time.time()
    if grant is None or grant.owner != owner or grant.session_id != session_id:
        return PolicyState(PolicyMode.ASK)
    if not grant.live(now):
        if grant.status == "active":
            _end(data, grant.grant_id, "expired", now)
            data["sessions"][_key(owner, session_id)] = {"mode": PolicyMode.ASK.value}
            _save(data)
            grant = replace(grant, status="expired", ended_at=now)
        return PolicyState(PolicyMode.ASK, grant)
    return PolicyState(mode, grant)


def _require_plan_exit(entry):
    # Check the same snapshot we are about to replace, under the store lock.
    if isinstance(entry, dict) and entry.get("mode") == PolicyMode.PLAN.value:
        raise PermissionError("API tokens cannot take a chat out of Plan mode")


@store_transaction(_store_path)
def set_policy(owner: str, session_id: str, mode: PolicyMode | str, *, workspace: str = "",
               project_id: str | None = None, permissions=None, lifetime_s: int | None = None,
               objective: str = "", delegated: bool = False) -> PolicyState:
    """Authenticated owner activation. Replaces and ends any previous grant."""
    if not owner or not session_id:
        raise PolicyError("A policy requires an authenticated owner and chat")
    mode = PolicyMode(mode)
    data = _load()
    now = time.time()
    _prune(data, now)
    key = _key(owner, session_id)
    previous = data["sessions"].get(key)
    if delegated and mode in AUTONOMOUS_MODES:
        raise PermissionError("API tokens cannot activate autonomous execution")
    if delegated and mode is not PolicyMode.PLAN:
        _require_plan_exit(previous)
    if isinstance(previous, dict) and previous.get("grant_id"):
        _end(data, previous["grant_id"], "revoked", now)
    if mode not in AUTONOMOUS_MODES:
        data["sessions"][key] = {"mode": mode.value}
        _save(data)
        return PolicyState(mode)
    chosen = DEFAULT_PERMISSIONS[mode] if permissions is None else frozenset(permissions)
    if mode is PolicyMode.YOLO and permissions is None and not workspace:
        chosen = chosen - {"workspace"}
    if not chosen or not chosen <= ALLOWED_PERMISSIONS[mode]:
        raise PolicyError(f"{mode.value} permits only {sorted(ALLOWED_PERMISSIONS[mode])}")
    lifetime = DEFAULT_LIFETIME_S[mode] if lifetime_s is None else lifetime_s
    if type(lifetime) is not int or not MIN_LIFETIME_S <= lifetime <= MAX_LIFETIME_S[mode]:
        raise PolicyError(
            f"{mode.value} lifetime must be {MIN_LIFETIME_S}..{MAX_LIFETIME_S[mode]} seconds")
    grant = AutonomyGrant(
        secrets.token_hex(16), mode, owner, session_id, str(workspace or ""),
        str(project_id) if project_id else None, chosen, now, now + lifetime,
        str(objective or "")[:MAX_OBJECTIVE_CHARS])
    data["grants"][grant.grant_id] = grant.to_dict()
    data["sessions"][key] = {"mode": mode.value, "grant_id": grant.grant_id}
    _save(data)
    return PolicyState(mode, grant)


@store_transaction(_store_path)
def end_policy(owner: str, session_id: str, *, status: str = "revoked", delegated: bool = False) -> PolicyState:
    """Revoke or complete the chat's grant. The chat returns to Ask."""
    if status not in {"revoked", "completed"}:
        raise PolicyError("Unknown grant ending")
    data = _load()
    key = _key(owner, session_id)
    entry = data["sessions"].get(key)
    if delegated:
        _require_plan_exit(entry)
    grant = None
    if isinstance(entry, dict) and entry.get("grant_id"):
        _end(data, entry["grant_id"], status, time.time())
        record = data["grants"].get(entry["grant_id"])
        grant = AutonomyGrant.from_dict(record) if isinstance(record, dict) else None
    data["sessions"][key] = {"mode": PolicyMode.ASK.value}
    _save(data)
    return PolicyState(PolicyMode.ASK, grant)


def active_binding(authority) -> AutonomyGrant | None:
    """The live grant a request authority carries, re-checked now."""
    binding = getattr(authority, "autonomy", None)
    if binding is None or not authority.project_scope_known:
        return None
    return binding.current(owner=authority.owner, session_id=authority.session_id,
                           workspace=authority.workspace, project_id=authority.project_id)
