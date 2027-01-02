"""Server-owned request admission, independent of model tool availability."""
from __future__ import annotations

from contextlib import aclosing, contextmanager
from starlette.requests import Request
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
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
from src.agent_runtime.execution_policy import AutonomyBinding, AUTONOMOUS_MODES, PolicyMode
from src.owner_identity import acting_owner as _owner, is_local_operator
from src.tool_policy import ToolPolicy, build_effective_tool_policy
from src.whatsapp.names import (
    ALL_TOOLS as WHATSAPP_TOOLS, DRAFT_TOOLS as WHATSAPP_DRAFT_TOOLS, SEND_TOOLS as WHATSAPP_SEND_TOOLS,
)
from src.tool_security import (
    PLAN_MODE_UNQUALIFIED_DENY, owner_is_admin_or_single_user,
    plan_read_allowed,
)
from src.turn_contract import (
    FAMILY_TOOLS, canonical_tool, requested_capabilities,
    RequiredReadOperation, required_read_operation_for_request, selected_tools_for_request,
)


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


_ATTACHMENT_REF = "odysseus://attachment/"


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
        from src.tool_capabilities import qualified_native_capability
        qualified = qualified_native_capability(transport_tool)
        if qualified is not None and transport_tool != "create_document":
            return cls(tool, qualified.canonical_input(content), transport_tool=transport_tool)
        if tool == "read_file" and content.strip().startswith(_ATTACHMENT_REF):
            # A call with only a path reaches here as that path. Attachments
            # are bound, granted and approved by their structured form.
            content = _json({"path": content.strip()})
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


def _whole_attachment_read(operation):
    """The input that reads all of the attachment a read_file call takes a part of."""
    if (operation.tool != "read_file" or _ATTACHMENT_REF not in operation.input
            or not operation.input.startswith("{")):
        return None
    path = json.loads(operation.input).get("path")
    return _json({"path": path}) if isinstance(path, str) and path.startswith(_ATTACHMENT_REF) else None


def _read_arguments(tool, action, content):
    """The arguments of a declared read, without those that ask for nothing.

    A grant stores a read as JSON, while some tools receive their calls as
    text. Models also spell out defaults: an empty filter, archived=false.
    """
    from src.turn_contract import _SAFE_READ_ARGS

    declared = _SAFE_READ_ARGS.get((tool, action))
    if declared is None:
        return None
    if content.startswith("{"):
        args = json.loads(content)
    elif tool in {"list_sessions", "list_models"}:
        args = {"filter": content.strip()}
    elif tool == "manage_memory":
        args = {"action": action, "text": content.partition("\n")[2].strip()}
    else:
        return None
    return {name: value for name, value in args.items()
            if value not in (None, "") and not (value is False and declared.get(name) is bool)}


def is_same_read(operation, content):
    """Whether *operation* is the read that *content* stores for the same tool."""
    wanted = _read_arguments(operation.tool, operation.action, content)
    asked = _read_arguments(operation.tool, operation.action, operation.input)
    if wanted is None or asked is None:
        return False
    if "limit" not in wanted and type(asked.get("limit")) is int and asked["limit"] > 0:
        # The request named no number, and a page of the list is the same list.
        del asked["limit"]
    return _json(asked) == _json(wanted)


@dataclass(frozen=True)
class OperationGrant:
    tool: str
    actions: frozenset[str] | None = None
    inputs: frozenset[str] | None = None
    requires_autonomy: bool = False

    def __post_init__(self):
        if not isinstance(self.tool, str) or not self.tool or canonical_tool(self.tool) != self.tool:
            raise ValueError("Grant requires a canonical tool identity")
        if type(self.requires_autonomy) is not bool:
            raise TypeError("Grant autonomy requirement must be a boolean")
        for values in (self.actions, self.inputs):
            if values is not None and (not isinstance(values, frozenset)
                                      or any(not isinstance(v, str) for v in values)):
                raise TypeError("Grant limits must be immutable string sets")

    def permits(self, operation):
        return (self.tool == operation.tool
                and (self.actions is None or operation.action in self.actions)
                and (self.inputs is None or operation.input in self.inputs
                     or _whole_attachment_read(operation) in self.inputs
                     or any(is_same_read(operation, content) for content in self.inputs)))

    def intersect(self, other):
        if self.tool != other.tool:
            raise ValueError("Cannot intersect different operation classes")
        def limits(left, right):
            return right if left is None else left if right is None else left & right
        return OperationGrant(self.tool, limits(self.actions, other.actions),
                              limits(self.inputs, other.inputs),
                              self.requires_autonomy or other.requires_autonomy)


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
    # Operations the server may ask the authenticated user to approve exactly.
    # Sealed at ingress from the request's own words; never granted, never
    # inherited, and never derived from a tool schema or a model proposal.
    approvable: frozenset[str] = frozenset()
    project_id: str | None = None
    # Older snapshots lack evidence of either project-bound or unbound scope.
    project_scope_known: bool = True
    # A reference to the chat's Auto/YOLO grant, issued only by the owner's
    # policy route, checked live for admission and external-context exceptions.
    autonomy: "AutonomyBinding | None" = None
    # Action-scoped eligibility for exact approval, separate from execution grants.
    approval_grants: tuple[OperationGrant, ...] = ()
    # The owner account's creation stamp when the request was admitted.
    owner_created: float | None = None
    # True only when built in-memory for a signed-in trusted owner's live chat
    # (never persisted, inherited, delegated, or restored from tasks/jobs).
    live_owner_chat: bool = False
    personal_chat: bool = False
    # A scheduled task whose own text asks to write a note. Set when the task is
    # loaded, and like live_owner_chat never persisted or handed to a child.
    task_writes_notes: bool = False
    # A scheduled task run, with the same limits as task_writes_notes.
    scheduled_task: bool = False
    full_access_granted: bool = False
    narrowed_authority: "RequestAuthority | None" = field(default=None, repr=False, compare=False)

    def __post_init__(self):
        if (not isinstance(self.request_id, str) or not self.request_id
                or any(not isinstance(v, str) for v in (self.owner, self.session_id, self.workspace))
                or not isinstance(self.grants, tuple)
                or any(not isinstance(g, OperationGrant) for g in self.grants)
                or len({g.tool for g in self.grants}) != len(self.grants)
                or not isinstance(self.denied, frozenset)
                or any(not isinstance(n, str) or canonical_tool(n) != n for n in self.denied)
                or not isinstance(self.approvable, frozenset)
                or any(not isinstance(n, str) or canonical_tool(n) != n for n in self.approvable)
                or not isinstance(self.approval_grants, tuple)
                or any(not isinstance(g, OperationGrant) or not g.actions or g.inputs is not None
                       or g.requires_autonomy for g in self.approval_grants)
                or len({g.tool for g in self.approval_grants}) != len(self.approval_grants)
                or any(type(v) is not bool for v in (
                    self.block_all, self.disable_mcp, self.inherited,
                    self.live_owner_chat, self.personal_chat, self.task_writes_notes,
                    self.scheduled_task,
                    self.full_access_granted))
                or type(self.project_scope_known) is not bool
                or (self.project_id is not None and (not self.project_scope_known
                    or not isinstance(self.project_id, str) or not self.project_id.strip()))
                or (self.autonomy is not None and not isinstance(self.autonomy, AutonomyBinding))
                or (self.narrowed_authority is not None and not isinstance(self.narrowed_authority, RequestAuthority))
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
    def empty(cls, *, owner=None, session_id=None, workspace=None, project_id=None):
        return cls(uuid4().hex, _owner(owner), str(session_id or ""), str(workspace or ""),
                   resource_roots=(), backend_resources=(), owned_scopes=(), launch_scopes=(), job_resources=(), browser_sessions=(), browser_pages=(),
                   project_id=str(project_id).strip() if project_id else None)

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
        return (_owner(self.owner) == _owner(owner) and self.session_id == str(session_id or "")
                and self.workspace == str(workspace or ""))

    def owner_is_current(self):
        from core.account_operations import account_generation_is_current

        return account_generation_is_current(self.owner, self.owner_created)

    def restricted(self, operation):
        if (self.block_all or operation.tool in self.denied
                or (self.disable_mcp and (operation.tool.startswith("mcp__")
                                         or operation.transport_tool.startswith("mcp__")))):
            return True
        if PLAN_MODE_UNQUALIFIED_DENY not in self.denied:
            return False
        if not plan_read_allowed(operation.transport_tool):
            return True
        from src.agent_runtime.remote_resources import mcp_dispatch_name

        names = {operation.transport_tool, mcp_dispatch_name(operation.transport_tool)}
        return any(
            resource.tool_id in names and not self.plan_allows_backend(operation, resource)
            for resource in self.backend_resources
        )

    def plan_allows_backend(self, operation, backend):
        return (PLAN_MODE_UNQUALIFIED_DENY not in self.denied
                or plan_read_allowed(operation.transport_tool, backend_namespace=backend.namespace))

    @property
    def approvable_tools(self):
        return self.approvable | {grant.tool for grant in self.approval_grants}

    def permits_approval(self, operation):
        return (not self.inherited and not self.restricted(operation)
                and (operation.tool in self.approvable
                     or any(grant.permits(operation) for grant in self.approval_grants)))

    def permits(self, operation, *, allow_autonomy=True):
        if self.restricted(operation):
            return False

        def permits(grant, candidate):
            if not grant.permits(candidate):
                return False
            if not grant.requires_autonomy:
                return True
            from src.agent_runtime.execution_policy import active_binding, grant_covers

            active = active_binding(self) if allow_autonomy else None
            return active is not None and grant_covers(active, candidate.transport_tool, candidate.input).allowed

        if operation.tool in WHATSAPP_SEND_TOOLS:
            # Only the user's confirmation of the exact message sends it. No
            # grant can replace that, in any permission mode.
            return False
        if any(permits(grant, operation) for grant in self.grants):
            return True
        # A manager can already have an independent read grant. Preserve it
        # and evaluate only the sealed, proposal-eligible write under YOLO.
        from backend.agent.capabilities import CARD_ONLY_PROPOSALS
        if (allow_autonomy and self.autonomy is not None and self.autonomy.mode is PolicyMode.YOLO
                and operation.tool not in CARD_ONLY_PROPOSALS
                and not self.inherited and operation.transport_tool == operation.tool
                and any(g.permits(operation) for g in self.approval_grants)
                and NativeBackendResource(operation.tool) in self.backend_resources):
            from src.agent_runtime.execution_policy import active_binding, gate_lift

            active = active_binding(self)
            return active is not None and gate_lift(
                active, operation.tool, operation.input, external_origin=False).allowed
        if operation.tool != "read_file" or "odysseus://attachment/" not in operation.input:
            return False
        from src.agent_runtime.owned_resources import attachment_selector

        try:
            identifier = attachment_selector(operation)
            args = json.loads(operation.input)
            if set(args) - {"path", "offset", "limit"}:
                return False
        except (ValueError, TypeError):
            return False
        if not any(scope.namespace == "attachments" and scope.record_ids is not None
                   and identifier in scope.record_ids for scope in self.owned_scopes):
            return False
        target = replace(operation, input=_json({"path": args["path"]}))
        return any(permits(grant, target) for grant in self.grants)

    def without_autonomy(self):
        return replace(self, autonomy=None,
                       grants=tuple(grant for grant in self.grants if not grant.requires_autonomy))

    def without_full_access(self):
        """Return the authority this request would hold without Full Access."""
        if not self.full_access_granted and self.narrowed_authority is None:
            return self
        base = self.narrowed_authority
        if base is None:
            return replace(self, full_access_granted=False, live_owner_chat=False)
        base_tools = {grant.tool for grant in base.grants}
        extra_grants = tuple(
            grant for grant in self.grants
            if grant.tool in {"read_file", "read_email"} and grant.inputs is not None
            and grant.tool not in base_tools
        )
        grants = (*base.grants, *extra_grants) if extra_grants else base.grants
        backends = base.backend_resources
        if extra_grants:
            extra_tools = {g.tool for g in extra_grants}
            backends = tuple(dict.fromkeys((
                *backends,
                *(r for r in self.backend_resources if canonical_tool(r.tool_id) in extra_tools),
            )))
        return replace(
            base,
            request_id=self.request_id,
            owner=self.owner,
            session_id=self.session_id,
            grants=grants,
            backend_resources=backends,
            denied=base.denied | self.denied,
            block_all=base.block_all or self.block_all,
            disable_mcp=base.disable_mcp or self.disable_mcp,
            inherited=self.inherited,
            project_id=self.project_id,
            project_scope_known=self.project_scope_known,
            autonomy=self.autonomy,
            process_resources=self.process_resources,
            job_resources=self.job_resources,
            browser_sessions=self.browser_sessions,
            browser_pages=self.browser_pages,
            owner_created=self.owner_created,
            live_owner_chat=self.live_owner_chat,
            full_access_granted=False,
            narrowed_authority=None,
        )

    def restrict(self, policy=None, disabled_tools=()):
        policy = policy or ToolPolicy()
        narrowed = self.narrowed_authority.restrict(policy, disabled_tools) if self.narrowed_authority is not None else None
        return replace(self, denied=self.denied | frozenset(
            canonical_tool(n) for n in set(disabled_tools or ()) | policy.all_disabled_names()),
            block_all=self.block_all or policy.block_all_tool_calls,
            disable_mcp=self.disable_mcp or policy.disable_mcp,
            narrowed_authority=narrowed)

    def is_policy_restriction_of(self, parent):
        """Same sealed request and provenance, with only sticky policy limits."""
        return self == replace(parent, denied=parent.denied | self.denied,
                               block_all=parent.block_all or self.block_all,
                               disable_mcp=parent.disable_mcp or self.disable_mcp)

    def intersect(self, child):
        if not isinstance(child, RequestAuthority):
            raise TypeError("Child authority must be server-owned RequestAuthority")
        grants = []
        roots = ()
        backends = ()
        owned = ()
        launches = processes = jobs = ()
        browser_sessions = browser_pages = ()
        autonomy = None
        if (self.owner, self.session_id, self.workspace, self.project_id) == (
                child.owner, child.session_id, child.workspace, child.project_id):
            # Delegated work in the same chat and workspace stays inside the
            # parent's grant; its own grants are still the intersection below.
            autonomy = self.autonomy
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
        # The result keeps its own narrow copy, or a later follow-up would keep the wide grants.
        narrowed = None
        if self.narrowed_authority is not None or child.narrowed_authority is not None:
            base, other = self.without_full_access(), child.without_full_access()
            if child.workspace == self.workspace:
                # If either side dropped the chat's automatic workspace, both do.
                shared = base.workspace and other.workspace
                base, other = replace(base, workspace=shared), replace(other, workspace=shared)
            narrowed = base.intersect(other)
        return replace(self, grants=tuple(grants), denied=self.denied | child.denied,
                       block_all=self.block_all or child.block_all,
                       disable_mcp=self.disable_mcp or child.disable_mcp, inherited=True,
                       approvable=frozenset(), approval_grants=(),
                       project_scope_known=(self.project_scope_known and (
                           self.project_id is not None or child.project_scope_known)),
                       resource_roots=roots, backend_resources=backends, owned_scopes=owned,
                       launch_scopes=launches, process_resources=processes, job_resources=jobs,
                       browser_sessions=browser_sessions, browser_pages=browser_pages,
                       autonomy=autonomy,
                       live_owner_chat=False, task_writes_notes=False, scheduled_task=False,
                       full_access_granted=False,
                       narrowed_authority=narrowed)

    def continuation(self, *, owner=None, session_id=None):
        """A server continuation may rebind a session, never change owner/grants.

        The local operator of an install without sign-in continues in any of its
        chats: the startup sweep stores them under the account that exists.
        """
        base = self.without_full_access()
        if _owner(base.owner) != _owner(owner) and not is_local_operator(_owner(base.owner)):
            return RequestAuthority.empty(owner=owner, session_id=session_id)
        rebound = str(session_id or "")
        if base.project_id is not None and base.session_id != rebound:
            return RequestAuthority.empty(owner=owner, session_id=session_id)
        return replace(base, session_id=rebound, inherited=True, approval_grants=(),
                       live_owner_chat=False, task_writes_notes=False, scheduled_task=False,
                       full_access_granted=False,
                       narrowed_authority=None,
                       owned_scopes=tuple(replace(s, thread_id=rebound) for s in base.owned_scopes) if rebound else (),
                       process_resources=tuple(r for r in base.process_resources if r.thread_id == rebound),
                       job_resources=tuple(r for r in base.job_resources if r.thread_id == rebound),
                       browser_sessions=tuple(r for r in base.browser_sessions if r.thread_id == rebound),
                       browser_pages=tuple(r for r in base.browser_pages if r.session.thread_id == rebound))

    def to_dict(self):
        proposal = {"approval_grants": [{"tool": g.tool, "actions": sorted(g.actions)}
                                        for g in self.approval_grants]} if self.approval_grants else {}
        return {"version": 10 if proposal else 9, **proposal, "request_id": self.request_id, "owner": self.owner,
                "autonomy": self.autonomy.to_dict() if self.autonomy is not None else None,
                "session_id": self.session_id, "workspace": self.workspace,
                "project_id": self.project_id, "project_scope_known": self.project_scope_known,
                "grants": [{"tool": g.tool,
                            "actions": None if g.actions is None else sorted(g.actions),
                            "inputs": None if g.inputs is None else sorted(g.inputs),
                            "requires_autonomy": g.requires_autonomy} for g in self.grants],
                "denied": sorted(self.denied), "approvable": sorted(self.approvable),
                "block_all": self.block_all,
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
                or value["version"] not in {1, 2, 3, 4, 5, 6, 7, 8, 9, 10}
                or (value["version"] >= 7 and not {"project_id", "project_scope_known"} <= value.keys())
                or (value["version"] >= 8 and "autonomy" not in value)
                or (value["version"] == 10 and not isinstance(value.get("approval_grants"), list))):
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
        binding = AutonomyBinding.from_dict(value["autonomy"]) if value["version"] >= 8 else None
        # A v8 autonomous snapshot flattened independent and dependent grants.
        # It cannot establish any independent grants for replay or scheduling.
        grants = () if value["version"] == 8 and binding is not None else tuple(
            OperationGrant(g["tool"], limits(g["actions"]), limits(g["inputs"]),
                           g["requires_autonomy"] if value["version"] >= 9 else False)
            for g in value["grants"])
        return cls(value["request_id"], value["owner"], value["session_id"], value["workspace"],
                   grants, limits(value["denied"]),
                   value["block_all"], value["disable_mcp"], value["inherited"],
                   tuple(FilesystemRoot.from_dict(r) for r in roots),
                   tuple(backend_from_dict(r) for r in backends), tuple(OwnedScope.from_dict(s) for s in owned),
                   tuple(ProcessLaunchScope.from_dict(s) for s in process_fields["launch_scopes"]),
                   tuple(ProcessResource.from_dict(r) for r in process_fields["process_resources"]),
                   tuple(BackgroundJobResource.from_dict(r) for r in process_fields["job_resources"]),
                   tuple(BrowserSessionResource.from_dict(r) for r in value["browser_sessions"]) if value["version"] >= 5 else (),
                   tuple(BrowserPageResource.from_dict(r) for r in value["browser_pages"]) if value["version"] >= 5 else (),
                   # Older snapshots predate sealed approvability: fail closed.
                   limits(value["approvable"]) or frozenset() if value["version"] >= 6 else frozenset(),
                   project_id=value["project_id"] if value["version"] >= 7 else None,
                   project_scope_known=value["project_scope_known"] if value["version"] >= 7 else False,
                   autonomy=binding,
                   approval_grants=tuple(OperationGrant(g["tool"], limits(g["actions"]))
                                         for g in value["approval_grants"]) if value["version"] == 10 else (),
                   owner_created=(float(value["owner_created"])
                                  if type(value.get("owner_created")) in (int, float) else None))


def current_capability_scope(authority: RequestAuthority) -> dict:
    """Resolve the qualified native read's live scope in one ordinary SQLite snapshot."""
    import sqlite3
    from sqlalchemy.exc import SQLAlchemyError
    from core.database import engine
    from src.agent_runtime.project_authority import ProjectAuthorityError, verify_project_membership

    if not authority.owner or not authority.session_id or engine.dialect.name != "sqlite":
        raise ValueError("Qualified capability requires a current local owner and project scope")
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("BEGIN")
            # Read from the same authoritative database as the session. The
            # ordinary model incarnation does not require waking the held store.
            row = connection.exec_driver_sql(
                """SELECT s.incarnation, sp.project_id
                   FROM main.sessions s LEFT JOIN main.session_projects sp ON sp.session_id = s.id
                   WHERE s.id = ? AND s.owner = ?""",
                (authority.session_id, authority.owner),
            ).one_or_none()
            if (row is None or not isinstance(row[0], str) or not row[0]
                    or row[1] != authority.project_id):
                raise ValueError("Qualified capability owner, session or project is unavailable")
            incarnation, project_id = row
            project_revision = None
            if project_id is not None:
                if connection.exec_driver_sql(
                    """SELECT 1 FROM temp.sqlite_master WHERE name COLLATE NOCASE
                       IN ('projects', 'project_members', 'session_projects')"""
                ).first():
                    raise ValueError("Qualified capability project scope is unavailable")
                membership = verify_project_membership(
                    connection.connection.driver_connection, authority.owner, project_id,
                    authority.session_id,
                )
                project_revision = membership.revision
                if type(project_revision) is not int or project_revision <= 0:
                    raise ValueError("Qualified capability project revision is unavailable")
    except (ProjectAuthorityError, SQLAlchemyError, sqlite3.Error) as error:
        raise ValueError("Qualified capability scope is unavailable") from error
    return {
        "request_id": authority.request_id,
        "owner": authority.owner,
        "session_id": authority.session_id,
        "session_incarnation": incarnation,
        "project_id": project_id,
        "project_revision": project_revision,
        "workspace": authority.workspace,
    }


_BROWSER_READ_ACTIONS = frozenset({"open", "navigate", "snapshot", "text", "read", "find",
    "screenshot", "scroll", "back", "forward", "wait", "status", "close", "tabs", "session_info"})
_BROWSER_INTERACTION_ACTIONS = frozenset({"click", "fill", "type", "press", "evaluate", "select"})


@dataclass(frozen=True)
class SemanticIntent:
    """Routing facts, with no execution permission or provider inventory."""
    capabilities: frozenset[str]
    selected_tools: frozenset[str] | None
    required_read: RequiredReadOperation | None


def _trusted_user_rows(history):
    """The user's own earlier messages, without injected context or tool results."""
    trusted_history = []
    for row in history or ():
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
    return trusted_history


def _trusted_user_texts(history):
    return [row["content"] for row in _trusted_user_rows(history) if isinstance(row["content"], str)]


def interpret_request(request_text, *, history=(), workspace=None, active_document=False,
                      image_attachment=False):
    if not isinstance(request_text, str):
        raise TypeError("Intent requires request text")
    # Routing may use model/tool history. Admission may only inherit intent
    # from trusted user requests; a model's proposal or attempted tool call
    # cannot establish a new authorized operation class.
    history = tuple(history or ())
    trusted_history = _trusted_user_rows(history)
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



def _trusted_local_mcp_request_tools(request_text: str, intent: SemanticIntent, *,
                                     include_declared_reads=False) -> set[str]:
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
        if not (explicitly_named or (include_declared_reads and read_ok)):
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


# The owner's own records and mailbox. Email to other people keeps its own "confirm before sending" setting.
PERSONAL_TOOLS = frozenset({
    "manage_notes", "manage_calendar", "manage_tasks", "manage_memory", "manage_skills", "manage_contact",
    "manage_documents", "create_document", "edit_document", "update_document", "suggest_document",
    "list_email_accounts", "list_emails", "search_emails", "read_email", "download_attachment",
    "scan_email_unsubscribes", "scan_spam", "unsubscribe_email", "draft_email", "draft_email_reply",
    "ai_draft_email_reply", "send_email", "reply_to_email", "archive_email", "delete_email",
    "mark_email_read", "manage_email_state", "bulk_email", "block_sender",
    # Public pages only: these readers refuse private addresses for every account.
    "web_fetch", "pdf_extract", "youtube_tool",
})


def create_request_authority(request_text, *, owner=None, session_id=None, workspace=None,
                             history=(), policy=None, active_document=False,
                             image_attachment=False, capabilities=None, client_runtime_context=None,
                             execution_allowed=False, project_id=None, autonomy=None,
                             autonomy_enables_execution=False, canonical_catalog=False,
                             observations=frozenset(),
                             allow_manager_proposals=False, personal_changes=False,
                             allow_full_access=False, full_access_default_workspace=False,
                             live_owner_chat=False):
    """Deterministic server policy over semantic facts, never schema inventory.

    ``autonomy`` is the chat's Auto/YOLO binding from the owner's policy route.
    A live grant for this exact owner, chat, workspace and project makes the
    workspace execution floor independent of how the request is worded, and
    under YOLO turns approval-only tools inside the chosen permissions into
    grants. Eligibility (``execution_allowed``), tool policy and denials are
    unchanged; a stale or mismatched binding is dropped.

    ``observations`` adds tools for reading only, whatever the wording suggests.

    ``personal_changes`` runs every action of PERSONAL_TOOLS in a live chat without asking.
    Background and follow-up runs keep the narrower grants.
    """
    if not isinstance(request_text, str):
        raise TypeError("Authority requires trusted request text")
    owner = _owner(owner)
    grant = None
    if autonomy is not None:
        if not isinstance(autonomy, AutonomyBinding):
            raise TypeError("Autonomy must be a server-issued binding")
        grant = autonomy.current(owner=owner, session_id=str(session_id or ""),
                                 workspace=str(workspace or ""),
                                 project_id=str(project_id).strip() if project_id else None)
    autonomous_workspace = bool(grant is not None and workspace and "workspace" in grant.permissions)
    if autonomy_enables_execution and not autonomous_workspace:
        execution_allowed = False
    policy = policy or build_effective_tool_policy(last_user_message=request_text)
    intent = interpret_request(request_text, history=history, active_document=active_document,
                               workspace=workspace, image_attachment=image_attachment)
    families = intent.capabilities
    if capabilities is not None:
        families |= frozenset(capabilities)
    # Only interactive requests from signed-in administrators may use Full Access.
    full_access = False
    if allow_full_access:
        try:
            from src.tool_security import trusted_full_access
            full_access = trusted_full_access(owner)
        except Exception:
            full_access = False
    if full_access:
        families |= frozenset(FAMILY_TOOLS)
    tools = set().union(*(FAMILY_TOOLS.get(f, ()) for f in families))
    selected = None if full_access else intent.selected_tools
    if selected is not None:
        tools = tools & set(selected) if families else set(selected)
        if tools & {"web_search", "web_fetch"}:
            tools.add("private_browser")
    operation = None if full_access else intent.required_read
    if operation is not None and canonical_tool(operation.tool) in {canonical_tool(n) for n in tools}:
        tools = {canonical_tool(operation.tool)}
    else:
        operation = None
    tools.update(_trusted_local_mcp_request_tools(request_text, intent,
        include_declared_reads=canonical_catalog))
    from backend.agent.capabilities import (
        resolve_capabilities, presentation_text, workspace_presentation, WORKSPACE_TOOLS,
        email_service_intent, workspace_email_tools, explicit_execution_request, explanatory_request,
        EXACT_WORKSPACE_WRITERS, canonical_observation_tools, cookbook_proposals, explicit_manager_write,
        explicitly_read_only_request, requested_email_changes, EMAIL_CHANGE_TOOLS, EMAIL_FLAG_ACTIONS)
    explicit_write = explicit_manager_write(request_text) if canonical_catalog and operation is None and not full_access else None
    if explicit_write is not None:
        tools.add(explicit_write[0])
    # A family mention is presentation input. It never grants a sensitive class.
    routing_text = presentation_text(request_text)
    if not full_access and not workspace_presentation(routing_text) and not explicit_execution_request(request_text):
        # An explicit local-network lookup is a host operation chosen by interpret_request;
        # it stays a candidate (approval-only, never granted) rather than being stripped.
        lan_host_lookup = intent.selected_tools == frozenset({'host_shell'})
        tools.difference_update(FAMILY_TOOLS['shell_files'] - {
            'read_file', 'grep', 'glob', 'ls', 'get_workspace', 'extract_text'}
            - ({'host_shell'} if lan_host_lookup else set()))
    # A coding target containing a service noun is a workspace request. A
    # mixed request that explicitly asks to use the mail service keeps only the
    # specific email operations it names, never the whole family.
    if not full_access and workspace and workspace_presentation(request_text):
        tools.difference_update(FAMILY_TOOLS['email'] | FAMILY_TOOLS['cookbook_admin'])
        if email_service_intent(request_text):
            tools |= workspace_email_tools(request_text)
    if families <= {'unknown'}:
        tools.update({'read_file', 'web_search', 'web_fetch'})
    # The coding floor serves requests that name no other service. A request to
    # explain how something is done is answered in words and executes nothing.
    workspace_execution = bool(workspace) and (workspace_presentation(request_text) or (
        families <= {'unknown'} and not explanatory_request(request_text)))
    autonomy_floor = (WORKSPACE_TOOLS - tools if execution_allowed is True and autonomous_workspace
                      and not workspace_execution else frozenset())
    tools.update(autonomy_floor)
    if execution_allowed is True and workspace_execution:
        tools.update(WORKSPACE_TOOLS)
    if personal_changes:
        tools |= PERSONAL_TOOLS
    observation_only = frozenset(observations) - tools
    exact_only = frozenset()
    tools.update(observation_only)
    if canonical_catalog:
        # Keep the existing consent ceiling for mutations while exposing
        # eligible observations independently of lexical task families.
        from src.whatsapp.agent import available_tools as available_whatsapp_tools

        whatsapp_tools = available_whatsapp_tools(owner)
        observation_only = (canonical_observation_tools(workspace_bound=bool(workspace)) - tools
                            - (WHATSAPP_TOOLS - whatsapp_tools))
        tools.update(observation_only)
        if workspace and execution_allowed and not autonomy_enables_execution:
            exact_only = EXACT_WORKSPACE_WRITERS - tools
        if (allow_manager_proposals and owner and session_id and intent.required_read is None
                and 'create_document' not in tools and not explicitly_read_only_request(request_text)):
            # An unclassified request can propose a new document in the
            # current owner's collection through Gate08's exact approval.
            exact_only |= {'create_document'}
        if allow_manager_proposals and owner and session_id and intent.required_read is None:
            from src.agent_runtime.user_mcp import proposable_tools, trusted_reads

            read_only = explicitly_read_only_request(request_text)
            proposed = proposable_tools(request_text, history, read_only=read_only)
            tools |= trusted_reads(proposed)
            exact_only |= proposed - tools
            if not read_only:
                exact_only |= cookbook_proposals(request_text) - tools
                exact_only |= whatsapp_tools & WHATSAPP_SEND_TOOLS
                tools |= whatsapp_tools & WHATSAPP_DRAFT_TOOLS
        tools.update(exact_only)
        from src.tool_security import is_tool_blocked_for_owner

        if owner_is_admin_or_single_user(owner):
            # Generic API operations still require a separately bound approval.
            tools.add('app_api')
            from src.integrations import enabled_integrations

            if enabled_integrations():
                tools.add('api_call')
            else:
                tools.discard('api_call')
        else:
            tools = {name for name in tools if not is_tool_blocked_for_owner(name, owner)}
            # Only administrators can open pages in the browser.
            tools.discard('private_browser')
    from src.agent_runtime.remote_resources import seal_backends
    backends = seal_backends(sorted(tools), context=client_runtime_context, owner=owner)
    if canonical_catalog:
        # Only the generic API selector can bind its backend during exact
        # approval. Other external capabilities require a seal at ingress.
        tools.intersection_update({canonical_tool(r.tool_id) for r in backends} | {'api_call'})
    external_tools = frozenset(canonical_tool(r.tool_id) for r in backends
        if isinstance(r, ExternalResource) and canonical_tool(r.tool_id) in WORKSPACE_TOOLS)
    resolution = resolve_capabilities(candidates=tools,
        policy=policy or build_effective_tool_policy(last_user_message=request_text),
        execution_allowed=execution_allowed, workspace_bound=workspace_execution,
        required_read=operation, external_tools=external_tools, request_text=request_text,
        observation_only=observation_only, exact_only=exact_only, canonical_catalog=canonical_catalog,
        explicit_write=explicit_write,
        allow_manager_proposals=allow_manager_proposals and intent.required_read is None and bool(owner and session_id))
    from src.agent_runtime.execution_policy import AUTONOMOUS_WORKSPACE_TOOLS

    dependent = autonomy_floor | (WORKSPACE_TOOLS if autonomy_enables_execution and execution_allowed
                                  else frozenset())
    grants = [replace(candidate, requires_autonomy=True) if candidate.tool in dependent else candidate
              for candidate in resolution.grants
              if candidate.tool not in dependent or candidate.tool in AUTONOMOUS_WORKSPACE_TOOLS]
    # An external workspace producer cannot supply the native sandbox boundary.
    approvable = set(resolution.approvable) - autonomy_floor
    if full_access or personal_changes:
        # Trusted owners with Full Access enabled get unrestricted actions on
        # non-denied, non-external-workspace tools within Harness V2's sealed
        # backends and policy ceiling.
        effective_policy = policy or build_effective_tool_policy(last_user_message=request_text)
        granted_map = {g.tool: g for g in grants}
        email_changes = requested_email_changes(request_text, _trusted_user_texts(history))
        for name in sorted(tools):
            canon = canonical_tool(name)
            if not full_access and canon not in PERSONAL_TOOLS:
                continue
            if canon in resolution.denied or effective_policy.blocks(canon):
                continue
            if effective_policy.disable_mcp and canon.startswith("mcp__"):
                continue
            if canon in external_tools and canon in WORKSPACE_TOOLS:
                continue
            if canon in WORKSPACE_TOOLS and canon not in {"read_file", "grep", "glob", "ls", "get_workspace"} and not execution_allowed:
                continue
            if canon in WHATSAPP_SEND_TOOLS:
                continue
            if (not personal_changes and canon in EMAIL_CHANGE_TOOLS
                    and email_changes.get(canon, frozenset()) is not None):
                # Mail holds text from other people. A change the user did not
                # order can still be proposed, and the user answers for it.
                actions = email_changes.get(canon, frozenset())
                if canon == "manage_email_state":
                    actions |= EMAIL_FLAG_ACTIONS | {"list_blocked"}
                granted_map.pop(canon, None)
                if actions:
                    granted_map[canon] = OperationGrant(canon, actions)
                approvable.add(canon)
                continue
            if canon == "private_browser":
                granted_map[canon] = OperationGrant(
                    canon, _BROWSER_READ_ACTIONS | _BROWSER_INTERACTION_ACTIONS
                )
            else:
                granted_map[canon] = OperationGrant(canon)
            approvable.discard(canon)
        grants = [granted_map[name] for name in sorted(granted_map)]
    if grant is not None and grant.mode is PolicyMode.YOLO:
        from src.agent_runtime.execution_policy import yolo_grants
        granted = {g.tool for g in grants}
        for tool in sorted(approvable):
            if tool not in granted and tool not in external_tools and yolo_grants(grant, tool):
                grants.append(OperationGrant(tool, requires_autonomy=True))
                approvable.discard(tool)
    # Seal resource scope for eligible native proposals at ingress. An owned
    # collection scope is required at dispatch in addition to the exact approval.
    owned_tools = {grant.tool for grant in grants}
    owned_tools.update(resource.tool_id for resource in backends
                       if isinstance(resource, NativeBackendResource)
                       and resource.tool_id in exact_only
                       and resource.tool_id in approvable)
    thread_id = str(session_id or "")
    live_chat = False
    if live_owner_chat or allow_full_access:
        try:
            import src.tool_security as _tool_security
            live_chat = bool(_tool_security.signed_in_admin(owner))
        except Exception:
            live_chat = False
    effective_policy = policy or build_effective_tool_policy(last_user_message=request_text)
    # Seal the narrower grants and filesystem roots before the chat's
    # automatic workspace can become part of a background job.
    narrowed = (
        create_request_authority(
            request_text,
            owner=owner,
            session_id=session_id,
            workspace=None if full_access_default_workspace else workspace,
            history=history,
            policy=effective_policy,
            active_document=active_document,
            image_attachment=image_attachment,
            capabilities=capabilities,
            client_runtime_context=client_runtime_context,
            execution_allowed=execution_allowed,
            project_id=project_id,
            autonomy=autonomy,
            autonomy_enables_execution=autonomy_enables_execution,
            canonical_catalog=canonical_catalog,
            observations=observations,
            allow_manager_proposals=allow_manager_proposals,
            allow_full_access=False,
            live_owner_chat=live_chat,
        )
        if full_access or personal_changes
        else None
    )
    authority = RequestAuthority(uuid4().hex, owner, thread_id,
        str(workspace or ""), tuple(grants), backend_resources=tuple(
            r for r in backends if canonical_tool(r.tool_id) in resolution.ceiling),
        owned_scopes=seal_owned_scopes(owner, thread_id, owned_tools),
        approvable=frozenset(approvable),
        project_id=str(project_id).strip() if project_id else None,
        autonomy=grant.binding() if grant is not None else None,
        approval_grants=() if personal_changes else tuple(g for g in resolution.approval_grants
                              if NativeBackendResource(g.tool) in backends),
        owner_created=_owner_created(owner),
        live_owner_chat=live_chat,
        personal_chat=personal_changes,
        full_access_granted=full_access,
        narrowed_authority=narrowed)
    return authority.restrict(effective_policy)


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
    if "live_owner_chat" not in context:
        from src.auth_helpers import is_delegated_credential
        from src.agent_runtime.runtime_selection import unattended_native_runtime
        context["live_owner_chat"] = (
            not is_delegated_credential(request)
            and not unattended_native_runtime(context.get("client_runtime_context"))
        )
    authority = create_request_authority(request_text, **context)
    if hasattr(request.state, "owner_created"):
        authority = replace(authority, owner_created=request.state.owner_created)
    return authority


@contextmanager
def bind_request_authority(authority):
    if not isinstance(authority, RequestAuthority):
        raise TypeError("Authority must be server-owned RequestAuthority")
    parent = _ACTIVE.get()
    # Rebinding the same sealed request with sticky policy limits is not child
    # delegation. Changed grants/resources/provenance still intersect normally.
    if parent is not None and not authority.is_policy_restriction_of(parent):
        authority = parent.intersect(authority)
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
                    client_runtime_context=parameters.get("client_runtime_context"),
                    # Fail closed: administrator identity alone is not execution
                    # permission. Callers that need it pass a sealed authority.
                    execution_allowed=False)
        if not isinstance(authority, RequestAuthority):
            raise TypeError("Missing or malformed server request authority")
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


_DAY = r"(?:day|weekday|weekend|week|month|hour|(?:mon|tues|wednes|thurs|fri|satur|sun)day|morning|afternoon|evening|night)"
_LEADING_TIME = re.compile(
    rf"^\s*(?:(?:every|each)\s+(?:other\s+|single\s+)?{_DAY}(?:\s+{_DAY})?|daily|weekly|monthly)"
    r"(?:\s+at\s+(?:noon|midnight|\d{1,2}(?:[:.]\d{2})?\s*(?:am|pm)?))?\s*[,:]?\s+(?=\w)", re.I)


def _task_request(prompt):
    """What a task asks for, without when it runs: "Every evening, add a note" asks to add a note."""
    return _LEADING_TIME.sub("", str(prompt or ""), count=1)


def _task_observations(prompt, task_type):
    from backend.agent.capabilities import named_collection_reads

    return named_collection_reads(prompt) if task_type == "llm" else frozenset()


def seal_task_authority(prompt, task_type, action, *, owner=None, parent_authority=MISSING_AUTHORITY):
    """Only direct ingress grants; a model-created task is capped by its parent."""
    operation = task_operation(task_type, action, prompt)
    authority = create_request_authority(_task_request(prompt), owner=owner,
        execution_allowed=(task_type == 'llm' and owner_is_admin_or_single_user(owner)),
        observations=_task_observations(prompt, task_type),
        allow_full_access=False)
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
        # A scheduled task cannot inherit the live chat's expanded grants or default workspace.
        parent = parent.without_full_access()
        authority = parent.without_autonomy().intersect(replace(authority, session_id=parent.session_id,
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


# Direct execution tools a version-5 snapshot may grant and current policy would not.
# High-impact tools are classified separately; these are the ones that are granted
# rather than approvable, so a stored grant would skip approval.
_LEGACY_EXECUTION_TOOLS = frozenset({
    "bash", "python", "host_shell", "write_file", "edit_file", "apply_patch", "manage_bg_jobs",
})


def _current_task_authority(prompt, task_type, action, *, owner, workspace):
    """The grants a fresh seal of this task would carry, before parent intersection."""
    operation = task_operation(task_type, action, prompt)
    authority = create_request_authority(
        _task_request(prompt), owner=owner, workspace=workspace or None,
        execution_allowed=(task_type == "llm" and owner_is_admin_or_single_user(owner)),
        observations=_task_observations(prompt, task_type),
        allow_full_access=False)
    if operation is not None:
        authority = replace(authority, grants=(OperationGrant(
            operation.tool, inputs=frozenset({operation.input})),))
    return authority


def _narrow_legacy_task_authority(authority, prompt, task_type, action):
    """Keep only grants the current policy would still grant for this task.

    A version-5 snapshot has no sealed approvability. Its direct grants can name
    operations a fresh authority would refuse or leave for exact approval.
    Narrowing never adds a grant and never copies approvability onto the restore.
    """
    current = _current_task_authority(
        prompt, task_type, action, owner=authority.owner, workspace=authority.workspace)
    allowed = {grant.tool: grant for grant in current.grants}
    kept = tuple(grant.intersect(allowed[grant.tool]) for grant in authority.grants if grant.tool in allowed)
    if kept == authority.grants and not authority.approvable_tools:
        return authority
    return replace(authority, grants=kept, approvable=frozenset(), approval_grants=())


def _narrow_legacy_background_authority(authority):
    """A background snapshot has no request text, so intent cannot be revalidated.

    Execution and high-impact grants fail closed. Read grants that current policy
    still treats as ordinary stay. Nothing is added.
    """
    from backend.agent.capabilities import high_impact
    kept = tuple(grant for grant in authority.grants
                 if grant.tool not in _LEGACY_EXECUTION_TOOLS and not high_impact(grant.tool))
    if kept == authority.grants and not authority.approvable_tools:
        return authority
    return replace(authority, grants=kept, approvable=frozenset(), approval_grants=())


def _task_authority_for(authority, owner, session_id):
    """Fit a stored task authority to the owner and the chat of this run."""
    # A task from the Tasks panel is saved before it has a chat.
    without_chat = not authority.inherited and not authority.session_id
    owner = _owner(owner)
    if owner != authority.owner and is_local_operator(_owner(authority.owner)):
        # Saved without sign-in. The startup sweep then stores the task under
        # the account that exists, and the same operator still runs it.
        def owned(resource):
            return replace(resource, owner=owner) if getattr(resource, "owner", "") else resource
        authority = replace(
            authority, owner=owner, owner_created=_owner_created(owner),
            resource_roots=tuple(owned(root) for root in authority.resource_roots),
            backend_resources=tuple(owned(backend) for backend in authority.backend_resources),
            owned_scopes=tuple(owned(scope) for scope in authority.owned_scopes),
            launch_scopes=tuple(replace(scope, root=owned(scope.root)) for scope in authority.launch_scopes),
            process_resources=(), job_resources=(), browser_sessions=(), browser_pages=())
    authority = authority.without_autonomy().continuation(owner=owner, session_id=session_id)
    if without_chat and authority.session_id:
        # Its grants for notes, documents and the like had no collection yet.
        authority = replace(authority, owned_scopes=seal_owned_scopes(
            authority.owner, authority.session_id, {grant.tool for grant in authority.grants}))
    return authority


def _with_trusted_mcp(authority, prompt):
    """Add the reading tools of trusted MCP servers. The trust and the connection are those of this run."""
    from src.agent_runtime.remote_resources import seal_backends
    from src.agent_runtime.user_mcp import proposable_tools, trusted_reads

    if not owner_is_admin_or_single_user(authority.owner):
        return authority
    # A tool can have a grant of its own already (ODYSSEUS_LOCAL_MCP_READ_TOOLS).
    # Naming its server twice would make the whole authority invalid.
    names = trusted_reads(proposable_tools(prompt, read_only=True)) - {grant.tool for grant in authority.grants}
    backends = seal_backends(sorted(names), owner=authority.owner)
    return replace(authority, backend_resources=tuple(dict.fromkeys((*authority.backend_resources, *backends))),
                   grants=(*authority.grants, *(OperationGrant(backend.tool_id) for backend in backends)))


def _same_mcp_backend_scope(sealed, current):
    return (isinstance(current, ExternalResource)
            and replace(sealed, incarnation=current.incarnation) == current)


def _refresh_task_mcp_identities(authority):
    """Re-bind sealed MCP resources to the current connection incarnation.

    Only the connection may change. The manager's configuration identity is
    process-local, so legacy snapshots and server restarts require a new seal.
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
                refreshed.append(current)
                changed = changed or current != resource
                continue
        refreshed.append(resource)

    if not changed:
        return authority
    return replace(authority, backend_resources=tuple(refreshed))


def _any_calendar_days(authority):
    """A task that may list the owner's calendar may say for which days."""
    listing = '{"action":"list_events"}'
    return replace(authority, grants=tuple(
        replace(grant, actions=frozenset({"list_events"}), inputs=None)
        if grant.tool == "manage_calendar" and grant.inputs == frozenset({listing}) else grant
        for grant in authority.grants))


# Reading grants are generous with the word "notes", so this looks for the writing itself.
_A_NOTE = r"(?:notes?|check-?lists?|to-?do lists?|shopping lists?)\b"
_WRITES_A_NOTE = re.compile(
    r"\b(?:add|write|make|create|update|edit|leave|take|start|append)"
    r"(?: (?!(?:of|from|about|with|and|or|then|what|in|to|for|based)\b)[\w'’-]{1,30}){0,4} " + _A_NOTE
    + r"|\b(?:add|append|save|put|store|copy|write)"
    r"(?: (?!(?:from|and|or|then|what|which|is|are)\b)[\w'’-]{1,30}){1,10} (?:to|into|as)"
    r"(?: (?:my|a|an|the|this|that|new)){0,2}(?: [\w'’-]{1,30}){0,2} " + _A_NOTE, re.I)
_NEGATION = re.compile(r"(?:\b(?:not|never|without|no)|n['’]t)\b[^.!?;]{0,20}$", re.I)


def _asks_to_write_a_note(prompt):
    text = " ".join(_task_request(prompt).split())
    return any(not _NEGATION.search(text[max(0, found.start() - 30):found.start()])
               for found in _WRITES_A_NOTE.finditer(text))


def restore_task_authority(snapshot, prompt, task_type, action, *, owner=None, session_id=None):
    try:
        value = json.loads(snapshot)
        if value["task_input"] != [prompt, task_type, action]:
            raise ValueError("Scheduled request changed")
        document = value["authority"]
        authority = RequestAuthority.from_dict(document)
        version = document.get("version") if isinstance(document, dict) else None
        if type(version) is int and version < 6:
            authority = _narrow_legacy_task_authority(authority, prompt, task_type, action)
        # Continuation marks even direct schedules as inherited. Only a
        # direct schedule may pick up newly trusted tools at run time.
        direct_schedule = not authority.inherited
        authority = _task_authority_for(authority, owner, session_id)
        if task_type == "llm":
            authority = _any_calendar_days(authority)
            authority = replace(
                authority, scheduled_task=True, task_writes_notes=_asks_to_write_a_note(prompt))
        if direct_schedule:
            authority = _refresh_task_mcp_identities(authority)
        return _with_trusted_mcp(authority, prompt) if task_type == "llm" and direct_schedule else authority
    except (ValueError, TypeError, KeyError, AttributeError):
        return RequestAuthority.empty(owner=owner, session_id=session_id)


def task_needs_permission(snapshot, prompt, task_type, action, *, owner=None):
    """Whether a task has no usable permission, as when an earlier version saved it.

    Nothing grants one afterwards except its owner, by hand. A task whose
    permission is readable but too small for its action is not reported here:
    a model may have created it, and its limits are deliberate.
    """
    authority = restore_task_authority(snapshot, prompt, task_type, action, owner=owner)
    return not authority.inherited or not authority.owner_is_current()


def _background_path(job_id):
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("Invalid background authority identity")
    from src.bg_jobs import _JOBS_DIR
    return Path(_JOBS_DIR) / (job_id + ".authority.json")


def save_background_authority(job_id, authority, *, resource=None):
    from core.atomic_io import atomic_write_json
    if resource is None or resource.job_id != job_id:
        raise ValueError("Background authority requires exact job linkage")
    saved = authority.without_full_access()
    atomic_write_json(_background_path(job_id), {"authority": saved.to_dict(), "job": resource.to_dict()})


def restore_background_authority(job_id, *, owner=None, session_id=None):
    try:
        value = json.loads(_background_path(job_id).read_text())
        resource = BackgroundJobResource.from_dict(value["job"])
        from src.agent_runtime.process_resources import validate_job
        validate_job(resource)
        document = value["authority"]
        authority = RequestAuthority.from_dict(document)
        version = document.get("version") if isinstance(document, dict) else None
        if type(version) is int and version < 6:
            authority = _narrow_legacy_background_authority(authority)
        if (resource.job_id, resource.owner, resource.thread_id, resource.request_id) != (
                job_id, authority.owner, authority.session_id, authority.request_id):
            raise ValueError("Background authority linkage changed")
        if authority.session_id != str(session_id or ""):
            raise ValueError("Background session changed")
        return authority.continuation(owner=owner, session_id=session_id)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return RequestAuthority.empty(owner=owner, session_id=session_id)
