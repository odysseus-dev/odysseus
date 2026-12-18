"""Server-owned request admission, independent of model tool availability."""
from __future__ import annotations

from contextlib import aclosing, contextmanager
from starlette.requests import Request
from contextvars import ContextVar
from dataclasses import dataclass, replace
from functools import wraps
from inspect import signature
import json
import os
from pathlib import Path
import re
from uuid import uuid4

from src.agent_runtime.resources import (
    FilesystemRoot, ExternalResource, NativeBackendResource, OwnedScope,
    ProcessLaunchScope, ProcessResource, BackgroundJobResource,
    BrowserSessionResource, BrowserPageResource,
    backend_from_dict, intersect_roots, seal_owned_scopes,
)
from src.tool_policy import ToolPolicy, build_effective_tool_policy
from src.turn_contract import (
    FAMILY_TOOLS, canonical_tool, requested_capabilities,
    RequiredReadOperation, required_read_operation_for_request, selected_tools_for_request,
)


def _owner(value):
    return str(value or "").strip().casefold()


def _owner_created(owner):
    """The owner account's creation stamp at admission, or None.

    Stored on the authority so a long agent run that outlives its account
    cannot write as a same-named account created later (see
    core.auth.AuthManager.account_mutation_guard).
    """
    if not owner:
        return None
    try:
        from src.owner_identity import auth_disabled
        if auth_disabled():
            return None
        from core.auth import get_auth_manager
        stamp = get_auth_manager().get_user_created_stamp(owner)
    except Exception:
        return None
    if isinstance(stamp, bool) or not isinstance(stamp, (int, float)):
        return None
    return float(stamp)


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate operation argument")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError("Non-finite operation argument")


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


@dataclass(frozen=True)
class ExactOperation:
    tool: str
    input: str
    action: str | None = None
    transport_tool: str = ""

    @classmethod
    def normalize(cls, tool, content):
        if not isinstance(tool, str) or not tool.strip() or not isinstance(content, str):
            raise ValueError("Operation requires a tool name and string input")
        transport_tool = tool.strip()
        tool = canonical_tool(transport_tool)
        normalized = content
        payload = None
        raw_input = tool in {"bash", "python"} or tool.startswith("scheduled__")
        if not raw_input and content.lstrip().startswith("{"):
            payload = json.loads(content, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
            if not isinstance(payload, dict):
                raise ValueError("Structured tool input must be an object")
            normalized = _json(payload)
        # Reuse the runtime's existing multiplexed-action normalization; this
        # classifies input and never grants permission or changes the input.
        from src.tool_capabilities import _action_from_content
        action = _action_from_content(tool, content)
        if tool == "private_browser" and isinstance(payload, dict):
            action = payload.get("action")
            if action is not None and not isinstance(action, str):
                raise ValueError("Browser action must be a string")
            action = action.strip().casefold() if action else None
        return cls(tool, normalized, action, transport_tool)


@dataclass(frozen=True)
class OperationGrant:
    tool: str
    actions: frozenset[str] | None = None
    inputs: frozenset[str] | None = None

    def __post_init__(self):
        if not isinstance(self.tool, str) or not self.tool or canonical_tool(self.tool) != self.tool:
            raise ValueError("Grant requires a canonical tool identity")
        for values in (self.actions, self.inputs):
            if values is not None and (not isinstance(values, frozenset)
                                      or any(not isinstance(v, str) for v in values)):
                raise TypeError("Grant limits must be immutable string sets")

    def permits(self, operation):
        return (self.tool == operation.tool
                and (self.actions is None or operation.action in self.actions)
                and (self.inputs is None or operation.input in self.inputs))

    def intersect(self, other):
        if self.tool != other.tool:
            raise ValueError("Cannot intersect different operation classes")
        def limits(left, right):
            return right if left is None else left if right is None else left & right
        return OperationGrant(self.tool, limits(self.actions, other.actions),
                              limits(self.inputs, other.inputs))


@dataclass(frozen=True)
class RequestAuthority:
    request_id: str
    owner: str
    session_id: str
    workspace: str
    grants: tuple[OperationGrant, ...] = ()
    denied: frozenset[str] = frozenset()
    block_all: bool = False
    disable_mcp: bool = False
    inherited: bool = False
    # None is only the trusted constructor's instruction to seal a workspace.
    # Persisted/child authorities always carry an explicit tuple, including ().
    resource_roots: tuple[FilesystemRoot, ...] | None = None
    backend_resources: tuple[ExternalResource | NativeBackendResource, ...] | None = None
    owned_scopes: tuple[OwnedScope, ...] | None = None
    launch_scopes: tuple[ProcessLaunchScope, ...] | None = None
    process_resources: tuple[ProcessResource, ...] = ()
    job_resources: tuple[BackgroundJobResource, ...] | None = None
    browser_sessions: tuple[BrowserSessionResource, ...] | None = None
    browser_pages: tuple[BrowserPageResource, ...] | None = None
    # The owner account's creation stamp when the request was admitted.
    owner_created: float | None = None

    def __post_init__(self):
        if (not isinstance(self.request_id, str) or not self.request_id
                or any(not isinstance(v, str) for v in (self.owner, self.session_id, self.workspace))
                or not isinstance(self.grants, tuple)
                or any(not isinstance(g, OperationGrant) for g in self.grants)
                or len({g.tool for g in self.grants}) != len(self.grants)
                or not isinstance(self.denied, frozenset)
                or any(not isinstance(n, str) or canonical_tool(n) != n for n in self.denied)
                or any(type(v) is not bool for v in (self.block_all, self.disable_mcp, self.inherited))
                or (self.owner_created is not None and type(self.owner_created) is not float)):
            raise ValueError("Malformed request authority")
        if self.resource_roots is None:
            roots = ()
            # With no workspace, bash/python run in the agent workspace
            # (agent_cwd), so the file tools get that same root (#6679).
            # Imported here: authority -> execution is a new edge, and
            # tool_execution imports this module at load time.
            from src import tool_execution
            try:
                root = self.workspace
                if not root:
                    # Vetted like agent_cwd(): a symlinked agent workspace
                    # raises and so grants no root.
                    root = tool_execution.default_agent_workspace()
                roots = (FilesystemRoot.seal(root, owner=self.owner),)
            except (OSError, ValueError, RuntimeError):
                pass  # An unresolved workspace grants no filesystem root.
            object.__setattr__(self, "resource_roots", roots)
        if (not isinstance(self.resource_roots, tuple)
                or any(not isinstance(r, FilesystemRoot) or (r.owner and r.owner != self.owner)
                       for r in self.resource_roots)):
            raise ValueError("Malformed request resource roots")
        if self.backend_resources is None:
            from src.agent_runtime.remote_resources import seal_backends
            object.__setattr__(self, "backend_resources", seal_backends((g.tool for g in self.grants), owner=self.owner))
        if self.owned_scopes is None:
            object.__setattr__(self, "owned_scopes", seal_owned_scopes(
                self.owner, self.session_id, (g.tool for g in self.grants)))
        if (not isinstance(self.backend_resources, tuple)
                or any(not isinstance(r, (ExternalResource, NativeBackendResource))
                       or (isinstance(r, ExternalResource) and r.owner and r.owner != self.owner) for r in self.backend_resources)
                or not isinstance(self.owned_scopes, tuple)
                or any(not isinstance(s, OwnedScope) or (s.owner, s.thread_id) != (self.owner, self.session_id)
                       for s in self.owned_scopes)):
            raise ValueError("Malformed backend or owned resource scope")
        from src.agent_runtime.process_resources import seal_launch_scopes, seal_jobs
        if self.launch_scopes is None:
            object.__setattr__(self, "launch_scopes", seal_launch_scopes(self))
        if self.job_resources is None:
            object.__setattr__(self, "job_resources", seal_jobs(self))
        for field, kind in (("launch_scopes", ProcessLaunchScope), ("process_resources", ProcessResource),
                            ("job_resources", BackgroundJobResource)):
            values = getattr(self, field)
            if not isinstance(values, tuple) or any(not isinstance(r, kind) for r in values):
                raise ValueError("Malformed process resource scope")
        if any(r.owner != self.owner for r in (*self.process_resources, *self.job_resources)):
            raise ValueError("Process resource owner changed")
        if any(s.root.owner and s.root.owner != self.owner for s in self.launch_scopes):
            raise ValueError("Launch resource owner changed")
        if any(r.thread_id != self.session_id for r in self.job_resources):
            raise ValueError("Job resource thread changed")
        if any(r.thread_id != (self.session_id or "request:" + self.request_id) for r in self.process_resources):
            raise ValueError("Process resource thread changed")
        from src.browser_identity import seal_browser_resources
        sessions, pages = seal_browser_resources(self) if self.browser_sessions is None or self.browser_pages is None else ((), ())
        if self.browser_sessions is None:
            object.__setattr__(self, "browser_sessions", sessions)
        if self.browser_pages is None:
            object.__setattr__(self, "browser_pages", pages)
        for values, kind in ((self.browser_sessions, BrowserSessionResource), (self.browser_pages, BrowserPageResource)):
            if not isinstance(values, tuple) or any(not isinstance(r, kind) for r in values):
                raise ValueError("Malformed browser resource scope")
            for r in values:
                session = r.session if isinstance(r, BrowserPageResource) else r
                if (session.owner, session.thread_id) != (self.owner, self.session_id):
                    raise ValueError("Browser owner/thread binding changed")

    @classmethod
    def empty(cls, *, owner=None, session_id=None, workspace=None):
        return cls(uuid4().hex, _owner(owner), str(session_id or ""), str(workspace or ""),
                   resource_roots=(), backend_resources=(), owned_scopes=(), launch_scopes=(), job_resources=(), browser_sessions=(), browser_pages=())

    @classmethod
    def admitted_empty(cls, *, owner=None, session_id=None, workspace=None):
        """No grants, admitted now for the owner's current account.

        ``empty()`` carries no account generation, which the generation fence
        reads as a revoked account once auth is configured. Use this where
        new work starts without a parent authority, so it is fenced against
        a later deletion instead of refused outright.
        """
        return replace(cls.empty(owner=owner, session_id=session_id, workspace=workspace),
                       owner_created=_owner_created(_owner(owner)))

    def bound_to(self, *, owner=None, session_id=None, workspace=None):
        return (self.owner == _owner(owner) and self.session_id == str(session_id or "")
                and self.workspace == str(workspace or ""))

    def owner_is_current(self):
        from core.account_operations import account_generation_is_current

        return account_generation_is_current(self.owner, self.owner_created)

    def restricted(self, operation):
        return (self.block_all or operation.tool in self.denied
                or (self.disable_mcp and (operation.tool.startswith("mcp__")
                                         or operation.transport_tool.startswith("mcp__"))))

    def permits(self, operation):
        return not self.restricted(operation) and any(g.permits(operation) for g in self.grants)

    def restrict(self, policy=None, disabled_tools=()):
        policy = policy or ToolPolicy()
        return replace(self, denied=self.denied | frozenset(
            canonical_tool(n) for n in set(disabled_tools or ()) | policy.all_disabled_names()),
            block_all=self.block_all or policy.block_all_tool_calls,
            disable_mcp=self.disable_mcp or policy.disable_mcp)

    def intersect(self, child):
        if not isinstance(child, RequestAuthority):
            raise TypeError("Child authority must be server-owned RequestAuthority")
        grants = []
        roots = ()
        backends = ()
        owned = ()
        launches = processes = jobs = ()
        browser_sessions = browser_pages = ()
        if (self.owner, self.session_id, self.workspace) == (child.owner, child.session_id, child.workspace):
            theirs = {g.tool: g for g in child.grants}
            grants = [g.intersect(theirs[g.tool]) for g in self.grants if g.tool in theirs]
            roots = intersect_roots(self.resource_roots, child.resource_roots)
            backends = tuple(r for r in self.backend_resources if r in child.backend_resources)
            owned = tuple(s for left in self.owned_scopes for right in child.owned_scopes
                          if (s := left.intersect(right)) is not None)
            from src.agent_runtime.process_resources import intersect_observed, intersect_launch_scopes, validate_job
            launches = intersect_launch_scopes(self.launch_scopes, child.launch_scopes)
            processes = intersect_observed(self.process_resources, child.process_resources, lambda r: r.validate())
            jobs = intersect_observed(self.job_resources, child.job_resources, validate_job)
            from src.browser_identity import intersect_browser
            browser_sessions, browser_pages = intersect_browser(self.browser_sessions, self.browser_pages,
                child.browser_sessions, child.browser_pages)
        return replace(self, grants=tuple(grants), denied=self.denied | child.denied,
                       block_all=self.block_all or child.block_all,
                       disable_mcp=self.disable_mcp or child.disable_mcp, inherited=True,
                       resource_roots=roots, backend_resources=backends, owned_scopes=owned,
                       launch_scopes=launches, process_resources=processes, job_resources=jobs,
                       browser_sessions=browser_sessions, browser_pages=browser_pages)

    def continuation(self, *, owner=None, session_id=None):
        """A server continuation may rebind a session, never change owner/grants."""
        if self.owner != _owner(owner):
            return RequestAuthority.empty(owner=owner, session_id=session_id)
        rebound = str(session_id or "")
        return replace(self, session_id=rebound, inherited=True,
                       owned_scopes=tuple(replace(s, thread_id=rebound) for s in self.owned_scopes) if rebound else (),
                       process_resources=tuple(r for r in self.process_resources if r.thread_id == rebound),
                       job_resources=tuple(r for r in self.job_resources if r.thread_id == rebound),
                       browser_sessions=tuple(r for r in self.browser_sessions if r.thread_id == rebound),
                       browser_pages=tuple(r for r in self.browser_pages if r.session.thread_id == rebound))

    def to_dict(self):
        return {"version": 5, "request_id": self.request_id, "owner": self.owner,
                "session_id": self.session_id, "workspace": self.workspace,
                "grants": [{"tool": g.tool,
                            "actions": None if g.actions is None else sorted(g.actions),
                            "inputs": None if g.inputs is None else sorted(g.inputs)} for g in self.grants],
                "denied": sorted(self.denied), "block_all": self.block_all,
                "disable_mcp": self.disable_mcp, "inherited": self.inherited,
                "resource_roots": [r.to_dict() for r in self.resource_roots],
                "backend_resources": [r.to_dict() for r in self.backend_resources],
                "owned_scopes": [s.to_dict() for s in self.owned_scopes],
                "launch_scopes": [s.to_dict() for s in self.launch_scopes],
                "process_resources": [r.to_dict() for r in self.process_resources],
                "job_resources": [r.to_dict() for r in self.job_resources],
                "browser_sessions": [r.to_dict() for r in self.browser_sessions],
                "browser_pages": [r.to_dict() for r in self.browser_pages],
                "owner_created": self.owner_created}

    @classmethod
    def from_dict(cls, value):
        if (not isinstance(value, dict) or type(value.get("version")) is not int
                or value["version"] not in {1, 2, 3, 4, 5}):
            raise ValueError("Unsupported authority snapshot")
        def limits(value):
            if value is None:
                return None
            if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
                raise ValueError("Malformed authority limits")
            return frozenset(value)
        roots = value["resource_roots"] if value["version"] >= 2 else []
        if not isinstance(roots, list):
            raise ValueError("Malformed request resource snapshot")
        backends = value["backend_resources"] if value["version"] >= 3 else []
        owned = value["owned_scopes"] if value["version"] >= 3 else []
        process_fields = {name: value[name] if value["version"] >= 4 else []
                          for name in ("launch_scopes", "process_resources", "job_resources")}
        if any(not isinstance(v, list) for v in process_fields.values()):
            raise ValueError("Malformed process resource snapshot")
        if not isinstance(backends, list) or not isinstance(owned, list):
            raise ValueError("Malformed request resource scope snapshot")
        if value["version"] >= 5 and any(not isinstance(value.get(name), list) for name in ("browser_sessions", "browser_pages")):
            raise ValueError("Malformed browser resource scope snapshot")
        return cls(value["request_id"], value["owner"], value["session_id"], value["workspace"],
                   tuple(OperationGrant(g["tool"], limits(g["actions"]), limits(g["inputs"]))
                         for g in value["grants"]), limits(value["denied"]),
                   value["block_all"], value["disable_mcp"], value["inherited"],
                   tuple(FilesystemRoot.from_dict(r) for r in roots),
                   tuple(backend_from_dict(r) for r in backends), tuple(OwnedScope.from_dict(s) for s in owned),
                   tuple(ProcessLaunchScope.from_dict(s) for s in process_fields["launch_scopes"]),
                   tuple(ProcessResource.from_dict(r) for r in process_fields["process_resources"]),
                   tuple(BackgroundJobResource.from_dict(r) for r in process_fields["job_resources"]),
                   tuple(BrowserSessionResource.from_dict(r) for r in value["browser_sessions"]) if value["version"] >= 5 else (),
                   tuple(BrowserPageResource.from_dict(r) for r in value["browser_pages"]) if value["version"] >= 5 else (),
                   owner_created=(float(value["owner_created"])
                                  if type(value.get("owner_created")) in (int, float) else None))


_BROWSER_READ_ACTIONS = frozenset({"open", "navigate", "snapshot", "text", "read", "find",
    "screenshot", "scroll", "back", "forward", "wait", "status", "close", "tabs", "session_info",
    "batch"})
# Interaction classes are admitted on a strict router (spec) surface whenever
# the server itself offered private_browser: the router decides the tool set,
# so requiring the verb in the text would break "browse X then click Y".
_BROWSER_INTERACTION_ACTIONS = frozenset({"click", "fill", "type", "press", "evaluate", "select"})


@dataclass(frozen=True)
class SemanticIntent:
    """Routing facts, with no execution permission or provider inventory."""
    capabilities: frozenset[str]
    selected_tools: frozenset[str] | None
    required_read: RequiredReadOperation | None


def interpret_request(request_text, *, history=(), workspace=None, active_document=False,
                      image_attachment=False):
    if not isinstance(request_text, str):
        raise TypeError("Intent requires request text")
    # Routing may use model/tool history. Admission may only inherit intent
    # from trusted user requests; a model's proposal or attempted tool call
    # cannot establish a new authorized operation class.
    history = tuple(history or ())
    trusted_history = []
    for row in history:
        get = row.get if isinstance(row, dict) else lambda key, default=None: getattr(row, key, default)
        metadata = get("metadata") or {}
        if isinstance(metadata, str):
            try:
                metadata = json.loads(metadata)
            except ValueError:
                metadata = {}
        if (get("role") == "user" and isinstance(metadata, dict)
                and metadata.get("trusted") is not False and not metadata.get("tool_gate_untrusted")):
            trusted_history.append({"role": "user", "content": get("content", "")})
    families = requested_capabilities(request_text, trusted_history,
        active_document=active_document, workspace=bool(workspace), image_attachment=image_attachment)
    selected = selected_tools_for_request(request_text)
    if (families <= {"unknown"} and selected is None
            and re.search(r"\b(?:lan|local\s+(?:network|ip)|tailscale|arp|ip\s+route|default\s+route|subnet|network\s+interface|neighbor\s+table|wifi|ethernet)\b", request_text, re.I)
            and re.search(r"\b(?:find|check|inspect|show|list|lookup|locate)\b", request_text, re.I)
            and not re.search(r"\b(?:web|internet|online)\b", request_text, re.I)):
        # An explicit local-network lookup is a host operation. The existing
        # router already chooses host_shell; neither its schema nor bridge
        # availability grants Bash/Python alongside this request.
        return SemanticIntent(frozenset({"shell_files"}), frozenset({"host_shell"}), None)
    return SemanticIntent(families, selected, required_read_operation_for_request(request_text, history))



def _trusted_local_mcp_request_tools(request_text: str, intent: SemanticIntent) -> set[str]:
    """Seal local MCP operations from operator declarations and trusted request intent.

    Discovery validates an operator-declared tool but cannot grant it. For the
    notes family, only an explicit request for local notes admits matching
    read operations and explicitly requested non-destructive write verbs. Other
    MCP domains require the user to name the qualified operation explicitly.
    """
    from src.tool_capabilities import (
        LOCAL_MCP_READ_TOOLS_ENV, LOCAL_MCP_WRITE_TOOLS_ENV,
        _local_mcp_tools, _is_declared_local_mcp_read_tool,
        _is_declared_local_mcp_write_tool, capabilities_for_tool, ToolEffect,
    )
    from src.tool_utils import get_mcp_manager

    manager = get_mcp_manager()
    if manager is None:
        return set()

    request = request_text.casefold()
    local_notes = (
        intent.selected_tools is None
        and intent.required_read is None
        and "notes" in intent.capabilities
        and re.search(r"\b(?:local|on my computer|on this machine)\b", request)
    )
    write_verbs = {
        "create": r"\b(?:create|add|make)\b",
        "add": r"\b(?:add|create)\b",
        "write": r"\bwrite\b",
        "save": r"\bsave\b",
        "update": r"\b(?:update|edit|modify|change)\b",
        "edit": r"\b(?:edit|update|modify|change)\b",
        "append": r"\bappend\b",
        "modify": r"\b(?:modify|edit|update|change)\b",
    }
    negative_write = re.search(
        r"\b(?:do not|don't|never|without|no)\s+(?:\w+\s+){0,2}"
        r"(?:create|add|make|write|save|update|edit|append|modify)\b",
        request,
    )
    declared = _local_mcp_tools(LOCAL_MCP_READ_TOOLS_ENV) | _local_mcp_tools(LOCAL_MCP_WRITE_TOOLS_ENV)
    admitted = set()
    for name in sorted(declared):
        parts = name.split("__", 2)
        if len(parts) != 3 or parts[0] != "mcp":
            continue
        _, server, bare = parts
        if manager.is_builtin(server):
            continue
        conn = manager.get_server_status(server)
        if conn.get("status") != "connected" or conn.get("transport") != "stdio":
            continue
        resource = manager.resource_identity(name)
        if resource is None or resource.namespace != "mcp" or resource.endpoint_id != f"stdio:{server}":
            continue
        rows = manager._tools.get(server, [])
        row = next((item for item in rows if item.get("name") == bare), None)
        if row is None:
            continue
        read_ok = _is_declared_local_mcp_read_tool(name)
        write_ok = _is_declared_local_mcp_write_tool(name)
        if not (read_ok or write_ok):
            continue
        caps = capabilities_for_tool(name)
        if not caps.known or caps.effects != frozenset({
            ToolEffect.READ_PRIVATE if read_ok else ToolEffect.WRITE_PRIVATE
        }):
            continue
        ann = row.get("annotations") or {}
        destructive = ann.get("destructiveHint") if isinstance(ann, dict) else getattr(ann, "destructiveHint", None)
        if destructive is True:
            continue
        if write_ok and re.match(r"^(?:delete|remove|erase|destroy|drop|purge)(?:_|$)", bare, re.I):
            continue

        # Exact qualified names in the trusted request permit any configured
        # and validated local operation. Model/tool content is not an input.
        explicitly_named = bool(re.search(
            r"(?<![A-Za-z0-9_])" + re.escape(name.casefold()) + r"(?![A-Za-z0-9_])",
            request,
        ))
        if not explicitly_named:
            if not local_notes or not re.search(r"(?:^|_)notes?(?:_|$)", bare, re.I):
                continue
            if write_ok:
                action = bare.split("_", 1)[0].casefold()
                if action not in write_verbs or not re.search(write_verbs[action], request):
                    continue
                if negative_write:
                    continue
        admitted.add(name)
    return admitted

def create_request_authority(request_text, *, owner=None, session_id=None, workspace=None,
                             history=(), policy=None, active_document=False,
                             image_attachment=False, capabilities=None, client_runtime_context=None,
                             spec_surface=False):
    """Deterministic server policy over semantic facts, never schema inventory."""
    if not isinstance(request_text, str):
        raise TypeError("Authority requires trusted request text")
    intent = interpret_request(request_text, history=history, active_document=active_document,
                               workspace=workspace, image_attachment=image_attachment)
    families = intent.capabilities
    if capabilities is not None:
        families |= frozenset(capabilities)
    if spec_surface:
        # Strict router (spec) surface: agent_loop builds the final tool set in
        # src/spec_router.py AFTER this runs, so turn_contract.offered is still
        # the compact inventory here. The router already limits schemas to its
        # picks + sticky prior tools + ask_user/update_plan, and
        # _resolve_tool_blocks drops calls to unoffered tools, so admit every
        # family and let the spec surface be the boundary. Selected-tool
        # narrowing is skipped for the same reason.
        families |= frozenset(FAMILY_TOOLS)
    tools = set().union(*(FAMILY_TOOLS.get(f, ()) for f in families))
    # Admins and single-user installs have full access to their own box only
    # while the explicit Full Access setting is on.
    try:
        from src.tool_security import trusted_full_access
        full_access = trusted_full_access(owner)
    except Exception:
        full_access = False
    if full_access:
        # Trusted owners with full access enabled may use any built-in tool;
        # explicit admin disables still apply through the policy restriction.
        families |= frozenset(FAMILY_TOOLS)
        tools = set().union(*(FAMILY_TOOLS.get(f, ()) for f in families))
    # A browser pick names the starting call, not the permission surface: if
    # the page is blocked (captcha, dead endpoint) the model must be able to
    # fall back to search/fetch for every caller. Other explicit picks keep
    # their narrower grant; real restrictions come from settings policy.
    selected = None if (spec_surface or full_access) else intent.selected_tools
    if selected is not None and not (set(selected) & {"private_browser"}):
        tools = tools & set(selected) if families else set(selected)
    # Sibling additions for a selected read: searching without reading its
    # results is a dead end, and a browser is the fallback when the query tool
    # hits a captcha.
    if "web_search" in tools:
        tools.add("web_fetch")
    if tools & {"web_search", "web_fetch"}:
        tools.add("private_browser")
    if "shell_files" in families and tools & {"ls", "get_workspace"}:
        # `ls`/`get_workspace` are native aliases for a shell read, but an
        # interactive turn may only offer `bash` (no workspace bridge), so the
        # same shell read would be authorized for a tool the model cannot call.
        tools.add("bash")
    operation = intent.required_read
    # The request still names the starting read, but it must not seal the
    # grant to that one call or to the exact arguments the parser inferred.
    # Otherwise a natural follow-up (another page, a different date range) is
    # denied even though the tool itself is permitted.
    if (operation is not None
            and canonical_tool(operation.tool) in {canonical_tool(n) for n in tools}):
        if not full_access:
            tools = {canonical_tool(operation.tool)}
    else:
        operation = None
    tools.update(_trusted_local_mcp_request_tools(request_text, intent))
    if active_document:
        # An open editor is an explicit editing surface. The turn contract
        # already keeps the document family available while a document is open;
        # authority must admit the same mutation tools even when the wording
        # ("try again", confirmations, etc.) does not restate the edit.
        tools.update({"edit_document", "update_document", "suggest_document"})
    grants = []
    for name in sorted(tools | {"ask_user", "update_plan"}):
        name = canonical_tool(name)
        actions = inputs = None
        if name == "private_browser":
            actions = _BROWSER_READ_ACTIONS
            if (spec_surface or full_access
                    or re.search(r"\b(?:browser|browse|private_browser)\b", request_text, re.I)):
                # A browser the user asked for (or the full owner's browser)
                # must be able to follow the page: clicking a search result is
                # part of browsing, not a separate verb the text has to name.
                # A browser offered only as static-Web fallback stays read-only.
                actions |= _BROWSER_INTERACTION_ACTIONS
        if (operation is not None and not full_access
                and name == canonical_tool(operation.tool)):
            inputs = frozenset({ExactOperation.normalize(name, _json(operation.execution_args())).input})
        grants.append(OperationGrant(name, actions, inputs))
    authority = RequestAuthority(uuid4().hex, _owner(owner), str(session_id or ""),
                                 str(workspace or ""), tuple(grants),
                                 owner_created=_owner_created(_owner(owner)))
    if client_runtime_context is not None:
        from src.agent_runtime.remote_resources import seal_backends
        authority = replace(authority, backend_resources=seal_backends(
            (g.tool for g in authority.grants), context=client_runtime_context, owner=authority.owner))
    return authority.restrict(policy or build_effective_tool_policy(last_user_message=request_text))


_ACTIVE: ContextVar[RequestAuthority | None] = ContextVar("request_authority", default=None)
MISSING_AUTHORITY = object()


def active_request_authority():
    return _ACTIVE.get()


def is_internal_tool_request(request):
    """HTTP authentication/owner attribution does not make a tool payload user intent."""
    from core.middleware import INTERNAL_TOOL_HEADER, INTERNAL_TOOL_TOKEN
    return (request.headers.get(INTERNAL_TOOL_HEADER) == INTERNAL_TOOL_TOKEN
            or getattr(request.state, "current_user", None) == "internal-tool")


def require_user_approval_request(request):
    if is_internal_tool_request(request):
        from fastapi import HTTPException
        raise HTTPException(403, "Tool requests cannot submit user approval decisions.")


def refuse_internal_tool_request(request: Request):
    """Refuse agent tool loopback on operator-only admin routes.

    ``core.middleware.require_admin`` accepts the internal-tool token so
    agent tools can reach admin-gated routes without a cookie. The vault,
    data export/import and API token routes are operator surfaces and are
    never an agent destination, so they reject that token themselves, the
    same way the execution-policy and MCP mutation routes do. A browser
    admin session is unaffected."""
    if is_internal_tool_request(request):
        from fastapi import HTTPException
        raise HTTPException(403, "This endpoint is not available to the agent tool bridge; use an interactive admin session.")


def request_authority_for_http(request, request_text, **context):
    """Known tool loopback is a continuation, never a fresh user grant source."""
    if is_internal_tool_request(request):
        return RequestAuthority.admitted_empty(owner=context.get("owner"),
            session_id=context.get("session_id"), workspace=context.get("workspace")).restrict(context.get("policy"))
    authority = create_request_authority(request_text, **context)
    if hasattr(request.state, "owner_created"):
        authority = replace(authority, owner_created=request.state.owner_created)
    return authority


@contextmanager
def bind_request_authority(authority):
    if not isinstance(authority, RequestAuthority):
        raise TypeError("Authority must be server-owned RequestAuthority")
    parent = _ACTIVE.get()
    authority = parent.intersect(authority) if parent is not None else authority
    token = _ACTIVE.set(authority)
    try:
        yield authority
    finally:
        _ACTIVE.reset(token)


def _request_text(messages):
    for message in reversed(messages or ()):
        metadata = message.get("metadata") or {}
        if (message.get("role") != "user" or metadata.get("trusted") is False
                or metadata.get("tool_gate_untrusted")):
            continue
        content = message.get("content", "")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(p.get("text", "") for p in content
                             if isinstance(p, dict) and p.get("type") == "text")
    return ""


def with_request_authority(func):
    """Bind once per invocation; model rounds/fallbacks never recreate grants."""
    call_signature = signature(func)
    @wraps(func)
    async def wrapped(*args, **kwargs):
        bound = call_signature.bind(*args, **kwargs)
        bound.apply_defaults()
        parameters = bound.arguments
        parent = active_request_authority()
        authority = parameters.get("request_authority", MISSING_AUTHORITY)
        if authority is MISSING_AUTHORITY:
            approval = parameters.get("exact_approval")
            if parent is not None:
                authority = parent
            elif approval is not None:
                authority = approval.pending.request_authority or RequestAuthority.admitted_empty(
                    owner=parameters.get("owner"), session_id=parameters.get("session_id"),
                    workspace=parameters.get("workspace"))
            elif (parameters.get("_parent_run_id") or parameters.get("_is_teacher_run")
                  or parameters.get("workload") == "background"):
                authority = RequestAuthority.admitted_empty(owner=parameters.get("owner"),
                    session_id=parameters.get("session_id"), workspace=parameters.get("workspace"))
            else:
                authority = create_request_authority(_request_text(parameters.get("messages")),
                    owner=parameters.get("owner"), session_id=parameters.get("session_id"),
                    workspace=parameters.get("workspace"),
                    history=getattr(parameters.get("history_session"), "history", ()) or (),
                    active_document=bool(parameters.get("active_document")),
                    client_runtime_context=parameters.get("client_runtime_context"))
        if not isinstance(authority, RequestAuthority):
            raise TypeError("Missing or malformed server request authority")
        if parent is None and parameters.get("exact_approval") is not None:
            authority = replace(authority, inherited=False)
        authority = authority.restrict(parameters.get("tool_policy"), parameters.get("disabled_tools"))
        with bind_request_authority(authority) as effective:
            if "request_authority" in parameters:
                parameters["request_authority"] = effective
            async with aclosing(func(*bound.args, **bound.kwargs)) as stream:
                async for chunk in stream:
                    yield chunk
    return wrapped


def task_operation(task_type, action, prompt):
    if task_type == "action":
        tool = ("bash" if action in {"run_local", "run_script", "ssh_command"}
                else "serve_model" if action == "cookbook_serve" else "scheduled__" + str(action))
        return ExactOperation.normalize(tool, str(prompt or ""))
    if task_type == "research":
        return ExactOperation.normalize("trigger_research", str(prompt or ""))
    return None


def seal_task_authority(prompt, task_type, action, *, owner=None, parent_authority=MISSING_AUTHORITY):
    """Only direct ingress grants; a model-created task is capped by its parent."""
    operation = task_operation(task_type, action, prompt)
    authority = create_request_authority(str(prompt or ""), owner=owner)
    if operation is not None:
        authority = replace(authority, grants=(OperationGrant(operation.tool,
            inputs=frozenset({operation.input})),))
        if task_type == "action" and action == "cookbook_serve":
            # The direct admin scheduling ingress selects the native Cookbook
            # producer. Restore never infers this from task names/availability.
            # Any model-created task still intersects with its parent's ceiling.
            backend = NativeBackendResource("serve_model")
            authority = replace(authority, backend_resources=tuple(dict.fromkeys(
                (*authority.backend_resources, backend))))
    parent = active_request_authority() if parent_authority is MISSING_AUTHORITY else parent_authority
    if parent_authority is None:
        parent = RequestAuthority.admitted_empty(owner=owner)
    if parent is not None:
        authority = parent.intersect(replace(authority, session_id=parent.session_id,
                                            workspace=parent.workspace,
                                            resource_roots=parent.resource_roots,
                                            backend_resources=parent.backend_resources,
                                            owned_scopes=parent.owned_scopes,
                                            launch_scopes=parent.launch_scopes,
                                            process_resources=parent.process_resources,
                                            job_resources=parent.job_resources,
                                            browser_sessions=parent.browser_sessions,
                                            browser_pages=parent.browser_pages))
    return _json({"task_input": [prompt, task_type, action], "authority": authority.to_dict()})


def _same_mcp_backend_scope(sealed, current):
    return (
        getattr(sealed, "namespace", None) == getattr(current, "namespace", None)
        and getattr(sealed, "endpoint_id", None) == getattr(current, "endpoint_id", None)
        and getattr(sealed, "server_id", None) == getattr(current, "server_id", None)
        and getattr(sealed, "tool_id", None) == getattr(current, "tool_id", None)
    )


def _refresh_task_mcp_identities(authority):
    """Re-bind sealed MCP resources to the current connection incarnation.

    MCP resource identities include a per-connection UUID. A reconnect after
    the task was sealed therefore changes only that incarnation. Refresh it
    when server/endpoint/tool/owner still match, so scheduled tasks survive
    MCP restarts without broadening their authority.
    """
    if not authority.backend_resources:
        return authority
    try:
        from src.tool_utils import get_mcp_manager
        manager = get_mcp_manager()
    except Exception:
        return authority
    if manager is None:
        return authority

    refreshed = []
    changed = False
    for resource in authority.backend_resources:
        if getattr(resource, "external", False) and getattr(resource, "namespace", "") == "mcp":
            try:
                current = manager.resource_identity(resource.tool_id)
            except Exception:
                current = None
            if current is not None and _same_mcp_backend_scope(resource, current):
                current_owner = str(getattr(current, "owner", "") or "").strip().casefold()
                task_owner = str(getattr(authority, "owner", "") or "").strip().casefold()
                if current_owner and task_owner and current_owner != task_owner:
                    refreshed.append(resource)
                    continue
                refreshed.append(current)
                changed = changed or current != resource
                continue
        refreshed.append(resource)

    if not changed:
        return authority
    return replace(authority, backend_resources=tuple(refreshed))


def restore_task_authority(snapshot, prompt, task_type, action, *, owner=None, session_id=None):
    try:
        value = json.loads(snapshot)
        if value["task_input"] != [prompt, task_type, action]:
            raise ValueError("Scheduled request changed")
        restored = RequestAuthority.from_dict(value["authority"]).continuation(owner=owner, session_id=session_id)
        return _refresh_task_mcp_identities(restored)
    except (ValueError, TypeError, KeyError, AttributeError):
        return RequestAuthority.empty(owner=owner, session_id=session_id)


def _background_path(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("Invalid background authority identity")
    from src.bg_jobs import _JOBS_DIR
    return Path(_JOBS_DIR) / (job_id + ".authority.json")


def save_background_authority(job_id, authority, *, resource=None):
    from core.atomic_io import atomic_write_json
    if resource is None or resource.job_id != job_id:
        raise ValueError("Background authority requires exact job linkage")
    atomic_write_json(_background_path(job_id), {"authority": authority.to_dict(), "job": resource.to_dict()})


def restore_background_authority(job_id, *, owner=None, session_id=None):
    try:
        value = json.loads(_background_path(job_id).read_text())
        resource = BackgroundJobResource.from_dict(value["job"])
        from src.agent_runtime.process_resources import validate_job
        validate_job(resource)
        authority = RequestAuthority.from_dict(value["authority"])
        if (resource.job_id, resource.owner, resource.thread_id, resource.request_id) != (
                job_id, authority.owner, authority.session_id, authority.request_id):
            raise ValueError("Background authority linkage changed")
        if authority.session_id != str(session_id or ""):
            raise ValueError("Background session changed")
        return authority.continuation(owner=owner, session_id=session_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return RequestAuthority.empty(owner=owner, session_id=session_id)
