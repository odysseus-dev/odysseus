"""Opaque exact-action approvals with explicit task and chat scopes.

The server still seals and claims the first displayed action exactly once. The
selected scope then bypasses only the automatic post-external-context approval
gate for the rest of the resumed task or chat session. Browser-visible fields
are display copies, never authority.
"""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
import secrets
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Any, Optional, TYPE_CHECKING

from src.email_approval import email_preview
from src.tool_approval_scopes import (
    CHAT_SESSION_APPROVAL_DECISION,
    DENY_APPROVAL_DECISION,
    TASK_APPROVAL_DECISION,
    ToolApprovalScope,
    scope_for_decision,
)
from src.tool_capabilities import ToolCapabilities, capabilities_for_action, qualified_native_capability
from src.agent_runtime.authority import ExactOperation, RequestAuthority, _json, current_capability_scope
from src.agent_runtime.resources import NativeBackendResource
from src.owner_identity import acting_owner as _normalized_owner

if TYPE_CHECKING:
    from src.agent_runtime.mailbox import MailboxMessage
    from src.agent_runtime.resource_binding import BoundFilesystemOperation
    from src.agent_runtime.remote_resources import BoundBackendOperation
    from src.agent_runtime.owned_resources import BoundOwnedOperation
    from src.agent_runtime.process_resources import BoundProcessOperation
    from src.browser_identity import BoundBrowserOperation


DEFAULT_APPROVAL_TTL_SECONDS = 10 * 60
DEFAULT_MAX_PENDING_APPROVALS = 2048


def _normalized_workspace(workspace: Any) -> str:
    if not isinstance(workspace, str) or not workspace.strip():
        return ""
    return os.path.realpath(os.path.expanduser(workspace))


_MAX_APPROVAL_SELECTED_TOOLS = 512
_MAX_APPROVAL_TOOL_NAME_CHARS = 512
_MAX_APPROVAL_CONTINUATION_QUERY_CHARS = 4000


def _normalized_selected_tools(
    selected_tools: Any,
    *,
    required_tool: Any = None,
) -> tuple[str, ...]:
    if isinstance(selected_tools, str):
        selected_tools = (selected_tools,)
    try:
        values = selected_tools or ()
        names = {
            name.strip()
            for name in values
            if (
                isinstance(name, str)
                and name.strip()
                and len(name.strip()) <= _MAX_APPROVAL_TOOL_NAME_CHARS
            )
        }
        required_name = str(required_tool or "").strip()
        if required_name and len(required_name) <= _MAX_APPROVAL_TOOL_NAME_CHARS:
            names.add(required_name)
        ordered = sorted(names)
        if len(ordered) <= _MAX_APPROVAL_SELECTED_TOOLS:
            return tuple(ordered)
        kept = ordered[:_MAX_APPROVAL_SELECTED_TOOLS]
        if required_name and required_name in names and required_name not in kept:
            kept[-1] = required_name
            kept.sort()
        return tuple(kept)
    except TypeError:
        return ()


def _normalized_continuation_query(value: Any) -> str:
    # The query is server-derived from the interrupted run and already lives in
    # session history. Keep the pending copy bounded because approvals are held
    # in memory until consumed or expired.
    return str(value or "").strip()[:_MAX_APPROVAL_CONTINUATION_QUERY_CHARS]


def _canonical_digest(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def document_content_digest(content: Any) -> str:
    """Return the stable server-side fingerprint used to seal a document."""
    return hashlib.sha256(str(content or "").encode("utf-8")).hexdigest()


def _binding_payload(
    *,
    owner: Any,
    session_id: Any,
    origin_run_id: Any,
    tool_name: Any,
    content: Any,
    workspace: Any,
    document_id: Any,
    document_version: Any,
    document_digest: Any,
    external_untrusted_context_seen: bool,
    selected_tools: Any,
    continuation_query: Any,
    external_origin_seen: bool = True,
    external_sources: Any = (),
    replayed_outside_text: Optional[bool] = None,
    private_read_after_outside: bool = False,
    effects: tuple[str, ...],
    result_integrity: str,
    request_authority: RequestAuthority | None = None,
    resource_operation=None,
    backend_operation=None,
    owned_operation=None,
    process_operation=None,
    browser_operation=None,
    exact_only=False,
    qualified_binding=None,
    mailbox_message=None,
) -> dict[str, Any]:
    payload = {
        "exact_only": exact_only,
        "owner": _normalized_owner(owner),
        "session_id": str(session_id or ""),
        "origin_run_id": str(origin_run_id or ""),
        "tool_name": str(tool_name or ""),
        "content": str(content or ""),
        "workspace": _normalized_workspace(workspace),
        "document_id": str(document_id or ""),
        "document_version": (
            int(document_version) if document_version is not None else None
        ),
        "document_digest": str(document_digest or "").strip().lower(),
        "external_untrusted_context_seen": bool(external_untrusted_context_seen),
        # Whether that taint came from outside the bound workspace. Only a
        # workspace-origin taint can be lifted by the chat's Auto policy.
        "external_origin_seen": bool(external_untrusted_context_seen) and bool(external_origin_seen),
        # A card without names counts as outside text.
        "external_sources": (list(external_sources or ("prior tool results",))
                             if external_untrusted_context_seen else []),
        **(
            {"replayed_outside_text": bool(replayed_outside_text)}
            if replayed_outside_text is not None
            else {}
        ),
        "private_read_after_outside": (
            bool(external_untrusted_context_seen) and bool(private_read_after_outside)
        ),
        "selected_tools": list(
            _normalized_selected_tools(selected_tools, required_tool=tool_name)
        ),
        "continuation_query": _normalized_continuation_query(continuation_query),
        "effects": list(effects),
        "result_integrity": str(result_integrity),
        "request_authority": request_authority.to_dict() if request_authority is not None else None,
        "resource_operation": resource_operation.to_dict() if resource_operation is not None else None,
        "backend_operation": backend_operation.to_dict() if backend_operation is not None else None,
        "owned_operation": owned_operation.to_dict() if owned_operation is not None else None,
        "process_operation": process_operation.to_dict() if process_operation is not None else None,
        "browser_operation": browser_operation.to_dict() if browser_operation is not None else None,
    }
    if qualified_binding is not None:
        payload["qualified_operation"] = qualified_binding
    if mailbox_message is not None:
        payload["mailbox_message"] = mailbox_message.to_dict()
    return payload


def _native_capability_for_approval(backend_operation):
    if backend_operation is not None and isinstance(backend_operation.resource, NativeBackendResource):
        capability = qualified_native_capability(backend_operation.transport_tool)
        if capability is not None and capability.allows_exact_approval:
            return capability
    return None


def _qualified_approval_binding(capability, operation, authority, backend, *, expires_at):
    if (authority is None or not authority.project_scope_known
            or authority.inherited or authority.restricted(operation)
            or (not authority.permits(operation) and not authority.permits_approval(operation))
            or (backend.request_id, backend.owner, backend.session_id) != (
                authority.request_id, authority.owner, authority.session_id)
            or (backend.transport_tool, backend.exact_input) != (
                operation.transport_tool, operation.input)):
        raise ValueError("Qualified approval requires matching originating request authority")
    return _json({
        "version": 1,
        "capability_id": capability.identity,
        "material_revision": capability.material_revision,
        "policy_epoch": capability.policy_epoch,
        "arguments_digest": _canonical_digest({"arguments": json.loads(operation.input)}),
        "scope": current_capability_scope(authority),
        "expires_at": expires_at,
    })


@dataclass(frozen=True)
class PendingToolApproval:
    approval_id: str
    owner: str
    session_id: str
    origin_run_id: str
    tool_name: str
    content: str
    workspace: str
    document_id: str
    document_version: int | None
    document_digest: str
    external_untrusted_context_seen: bool
    effects: tuple[str, ...]
    result_integrity: str
    digest: str
    created_at: float
    expires_at: float
    # Server-only continuation state. Both fields are digest-bound and never
    # exposed in the browser payload.
    selected_tools: tuple[str, ...] = ()
    continuation_query: str = ""
    # The originating user request is internal continuation context only; it
    # is never displayed or treated as authorization for the sealed action.
    request_text: str = ""
    request_authority: RequestAuthority | None = None
    # Server-resolved targets at proposal time; never read from the approval UI.
    resource_operation: BoundFilesystemOperation | None = None
    backend_operation: BoundBackendOperation | None = None
    owned_operation: BoundOwnedOperation | None = None
    process_operation: BoundProcessOperation | None = None
    browser_operation: BoundBrowserOperation | None = None
    exact_only: bool = False
    qualified_binding: str | None = None
    mailbox_message: "MailboxMessage | None" = None
    # Unknown origin is external: only a recorded workspace origin is liftable.
    external_origin_seen: bool = True
    # Names of the untrusted text that the run had seen when it asked.
    external_sources: tuple[str, ...] = ()
    replayed_outside_text: Optional[bool] = None
    private_read_after_outside: bool = False
    # In-process presentation and evidence carried by this exact card.
    # This field does not contribute to any approval match or grant.
    continuation: Any = field(default=None, repr=False, compare=False)
    email_preview: dict | None = field(default=None, repr=False, compare=False)

    def public_payload(self, *, reason: str | None = None) -> dict[str, Any]:
        payload = {
            "kind": "tool_approval",
            "approval_id": self.approval_id,
            # The browser already owns this chat id. Persisting it with the
            # resolved card lets history-derived session grants remain bound to
            # this exact chat and prevents inheritance by a forked session.
            "session_id": self.session_id,
            "question": "Allow this task to continue?",
            "description": reason or (
                "Untrusted context influenced this run, so continuing with "
                "otherwise-gated actions needs your explicit approval."
            ),
            "options": [
                {
                    "label": "Allow for this task",
                    "value": TASK_APPROVAL_DECISION,
                    "description": (
                        "Execute the sealed action and allow every otherwise-gated "
                        "action needed to finish this request. Current tool, account, "
                        "workspace, and sandbox restrictions still apply."
                    ),
                },
                {
                    "label": "Allow for this chat session",
                    "value": CHAT_SESSION_APPROVAL_DECISION,
                    "description": (
                        "Execute the sealed action and stop asking at this gate for "
                        "later requests in this chat. Current tool, account, workspace, "
                        "and sandbox restrictions still apply."
                    ),
                },
                {
                    "label": "Deny",
                    "value": DENY_APPROVAL_DECISION,
                    "description": "Do not execute the proposed action.",
                },
            ],
            "action": {
                "tool": self.tool_name,
                # Show the complete sealed input so approval never hides
                # trailing lines.  This is not read back as authority.
                "content": self.content,
                "digest": self.digest[:16],
                "effects": list(self.effects),
                "workspace": self.workspace or None,
                "document_id": self.document_id or None,
                "document_version": self.document_version,
            },
        }
        from src.agent_runtime.user_mcp import describe

        if mcp_source := describe(self.tool_name):
            payload["action"]["mcp_source"] = mcp_source
        elif self.email_preview is not None:
            payload["action"]["email"] = deepcopy(self.email_preview)
        if self.exact_only:
            payload['question'] = 'Allow this exact operation?'
            payload['options'] = [
                {'label': 'Allow once', 'value': TASK_APPROVAL_DECISION,
                 'description': 'Execute only the displayed operation and arguments, once.'},
                {'label': 'Deny', 'value': DENY_APPROVAL_DECISION,
                 'description': 'Do not execute this operation.'},
            ]
        return payload



@dataclass
class ExactToolApproval:
    """A consumed exact first action plus an explicit continuation scope."""

    pending: PendingToolApproval
    scope: ToolApprovalScope = ToolApprovalScope.TASK
    # The seam consumed by agent_loop. Both chat-card allow choices cover the
    # complete resumed task, because one-action scope there immediately
    # re-entered the same gate on the next round. Callers with no resumable
    # chat still get SINGLE_ACTION, which leaves the gate armed behind the
    # sealed action.
    allow_remaining_actions: bool = True
    _claimed: bool = field(default=False, init=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def grants_chat_session(self) -> bool:
        return self.scope is ToolApprovalScope.CHAT_SESSION

    def _matches_unlocked(
        self,
        *,
        owner: Any,
        session_id: Any,
        tool_name: Any,
        content: Any,
        workspace: Any,
        request_authority: RequestAuthority | None,
    ) -> bool:
        if self._claimed:
            return False
        saved = self.pending.request_authority
        if saved is not None:
            try:
                operation = ExactOperation.normalize(tool_name, content)
                current = request_authority if request_authority is not None else saved
                if (not isinstance(current, RequestAuthority)
                        or current.request_id != saved.request_id
                        or not current.bound_to(owner=saved.owner, session_id=saved.session_id,
                                                workspace=saved.workspace)
                        or (current.project_id, current.project_scope_known)
                        != (saved.project_id, saved.project_scope_known)
                        or current.restricted(operation) or saved.restricted(operation)
                        or (any(g.permits(operation) for g in saved.approval_grants)
                            and not current.permits_approval(operation))
                        or (current.inherited and not (current.permits(operation) and saved.permits(operation)))
                        or (any(grant.tool == operation.tool and grant.requires_autonomy
                                for grant in saved.grants)
                            and not saved.permits(operation)
                            and not saved.permits_approval(operation))):
                    return False
            except (TypeError, ValueError):
                return False
        qualified_binding = None
        capability = _native_capability_for_approval(self.pending.backend_operation)
        if capability is not None:
            if self.pending.qualified_binding is None:
                return False
            try:
                operation = ExactOperation.normalize(tool_name, content)
                tool_name, content = operation.transport_tool, operation.input
                authority = request_authority if request_authority is not None else self.pending.request_authority
                if authority is None or not authority.bound_to(owner=owner, session_id=session_id, workspace=workspace):
                    return False
                qualified_binding = _qualified_approval_binding(
                    capability, operation, authority, self.pending.backend_operation,
                    expires_at=self.pending.expires_at,
                )
            except (ValueError, TypeError, RecursionError):
                return False
            if qualified_binding != self.pending.qualified_binding or time.time() >= self.pending.expires_at:
                return False
        elif self.pending.qualified_binding is not None:
            return False
        capabilities = capabilities_for_action(tool_name, content)
        effects = tuple(sorted(effect.value for effect in capabilities.effects))
        result_integrity = capabilities.result_integrity.value
        if (
            effects != self.pending.effects
            or result_integrity != self.pending.result_integrity
        ):
            return False
        expected = _binding_payload(
            owner=owner,
            session_id=session_id,
            origin_run_id=self.pending.origin_run_id,
            tool_name=tool_name,
            content=content,
            workspace=workspace,
            document_id=self.pending.document_id,
            document_version=self.pending.document_version,
            document_digest=self.pending.document_digest,
            external_untrusted_context_seen=(
                self.pending.external_untrusted_context_seen
            ),
            external_origin_seen=self.pending.external_origin_seen,
            external_sources=self.pending.external_sources,
            replayed_outside_text=self.pending.replayed_outside_text,
            private_read_after_outside=self.pending.private_read_after_outside,
            selected_tools=self.pending.selected_tools,
            continuation_query=self.pending.continuation_query,
            effects=effects,
            result_integrity=result_integrity,
            request_authority=self.pending.request_authority,
            resource_operation=self.pending.resource_operation,
            backend_operation=self.pending.backend_operation,
            owned_operation=self.pending.owned_operation,
            process_operation=self.pending.process_operation,
            browser_operation=self.pending.browser_operation,
            exact_only=self.pending.exact_only,
            qualified_binding=qualified_binding,
            mailbox_message=self.pending.mailbox_message,
        )
        return _canonical_digest(expected) == self.pending.digest

    def matches(
        self,
        *,
        owner: Any,
        session_id: Any,
        tool_name: Any,
        content: Any,
        workspace: Any,
        request_authority: RequestAuthority | None = None,
    ) -> bool:
        with self._lock:
            return self._matches_unlocked(
                owner=owner,
                session_id=session_id,
                tool_name=tool_name,
                content=content,
                workspace=workspace,
                request_authority=request_authority,
            )

    def claim(
        self,
        *,
        owner: Any,
        session_id: Any,
        tool_name: Any,
        content: Any,
        workspace: Any,
        request_authority: RequestAuthority | None = None,
    ) -> bool:
        with self._lock:
            if not self._matches_unlocked(
                owner=owner,
                session_id=session_id,
                tool_name=tool_name,
                content=content,
                workspace=workspace,
                request_authority=request_authority,
            ):
                return False
            self._claimed = True
            return True


class ToolApprovalStore:
    """Thread-safe pending approval registry with destructive consumption."""

    def __init__(
        self,
        *,
        ttl_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS,
        max_pending: int = DEFAULT_MAX_PENDING_APPROVALS,
    ):
        self._ttl_seconds = max(1, int(ttl_seconds))
        self._max_pending = max(1, int(max_pending))
        self._pending: dict[str, PendingToolApproval] = {}
        self._lock = threading.Lock()

    def _purge_expired_locked(self, now: float) -> None:
        expired = [
            approval_id
            for approval_id, pending in self._pending.items()
            if pending.expires_at <= now
        ]
        for approval_id in expired:
            self._pending.pop(approval_id, None)

    def create(
        self,
        *,
        owner: Any,
        session_id: Any,
        origin_run_id: Any,
        tool_name: Any,
        content: Any,
        workspace: Any,
        document_id: Any = None,
        document_version: Any = None,
        document_digest: Any = None,
        selected_tools: Any = None,
        continuation_query: Any = None,
        external_untrusted_context_seen: bool,
        capabilities: ToolCapabilities,
        external_origin_seen: bool = True,
        external_sources: Any = (),
        replayed_outside_text: Optional[bool] = None,
        private_read_after_outside: bool = False,
        request_text: Any = "",
        request_authority: RequestAuthority | None = None,
        client_runtime_context: dict | None = None,
        exact_only: bool = False,
        mailbox_message: "MailboxMessage | None" = None,
    ) -> PendingToolApproval:
        if request_authority is not None and not isinstance(request_authority, RequestAuthority):
            raise TypeError("Approval authority must be server-owned RequestAuthority")
        if mailbox_message is not None:
            from src.agent_runtime.mailbox import MailboxMessage

            if (not isinstance(mailbox_message, MailboxMessage)
                    or ExactOperation.normalize(tool_name, content).tool != "read_email" or not exact_only):
                raise ValueError("Selected mailbox approval must bind an exact read")
            mailbox_message.bind_read(content, owner=_normalized_owner(owner), session_id=str(session_id or ""))
        now = time.time()
        expires_at = now + self._ttl_seconds
        from src.agent_runtime.resource_binding import requires_filesystem_binding, resolve_filesystem_operation
        from src.agent_runtime.resources import FilesystemRoot
        resource_operation = None
        backend_operation = None
        owned_operation = None
        process_operation = None
        browser_operation = None
        filesystem_call = False
        from src.agent_runtime.remote_resources import BoundBackendOperation, resolve_backend
        from src.agent_runtime.owned_resources import needs_owned_binding, resolve_owned_operation
        try:
            operation = ExactOperation.normalize(tool_name, content)
            filesystem_call = requires_filesystem_binding(operation)
            backend = resolve_backend(operation.transport_tool, context=client_runtime_context, content=operation.input, owner=_normalized_owner(owner))
            if request_authority is not None and request_authority.inherited:
                if not request_authority.permits(operation) or backend not in request_authority.backend_resources:
                    raise ValueError("Child approval exceeds originating authority")
            backend_operation = BoundBackendOperation(backend,
                request_authority.request_id if request_authority is not None else "",
                _normalized_owner(owner), str(session_id or ""), operation.transport_tool, operation.input)
            from src.agent_runtime.process_resources import (
                LAUNCH_TOOLS, needs_process_binding, resolve_process_operation, seal_launch_scope)
            if request_authority is not None and needs_process_binding(operation, backend):
                process_authority = request_authority
                if (not request_authority.inherited and operation.tool in LAUNCH_TOOLS
                        and not any(s.backend == backend for s in request_authority.launch_scopes)):
                    # Launch scopes exist only for granted bash/python, but the
                    # approval exists to admit an ungranted one. Seal its launch
                    # boundary now, in the request's workspace, the same way an
                    # ungranted filesystem action gets its root below (#6635).
                    # With no workspace bound, bash/python run in the agent
                    # workspace (agent_cwd), so the launch is sealed there.
                    roots = request_authority.resource_roots
                    if not roots:
                        from src.tool_execution import default_agent_workspace
                        roots = (FilesystemRoot.seal(workspace or default_agent_workspace(),
                                                     owner=_normalized_owner(owner)),)
                    if len(roots) == 1:
                        from dataclasses import replace
                        process_authority = replace(
                            request_authority, launch_scopes=(seal_launch_scope(backend, roots[0]),))
                process_operation = resolve_process_operation(process_authority, operation, backend)
            from src.browser_identity import native_browser, resolve_browser_operation
            if native_browser(operation, backend):
                if request_authority is None:
                    raise ValueError("Browser approval requires originating resource authority")
                browser_operation = resolve_browser_operation(request_authority, operation)
            if isinstance(backend, NativeBackendResource) and needs_owned_binding(operation):
                resolved_owned = resolve_owned_operation(operation, owner=_normalized_owner(owner),
                    thread_id=str(session_id or ""), request_id=backend_operation.request_id,
                    document_id=document_id)
                if request_authority is not None and request_authority.inherited:
                    if not all(any(scope.permits(r) for scope in request_authority.owned_scopes) for r in resolved_owned.resources):
                        raise ValueError("Child approval exceeds originating record scope")
                owned_operation = resolved_owned
                if owned_operation.document_id:
                    document_id = owned_operation.document_id
                    document_version = owned_operation.document_version
                    document_digest = owned_operation.document_digest
        except (ValueError, TypeError, OSError, RuntimeError, AttributeError):
            pass  # Unresolved proposals are never reconstructed at execution.
        if (filesystem_call and backend_operation is not None
                and isinstance(backend_operation.resource, NativeBackendResource)):
            try:
                roots = request_authority.resource_roots if request_authority is not None else ()
                if not roots and (request_authority is None or not request_authority.inherited):
                    from src.tool_execution import default_agent_workspace
                    roots = (FilesystemRoot.seal(workspace or default_agent_workspace(),
                                                 owner=_normalized_owner(owner)),)
                resource_operation = resolve_filesystem_operation(
                    ExactOperation.normalize(tool_name, content), roots=roots, workspace=workspace or "",
                    request_id=request_authority.request_id if request_authority is not None else "")
            except (ValueError, TypeError, OSError, RuntimeError):
                # An unresolved proposal may be displayed, but it cannot execute
                # after approval by reconstructing its targets at claim time.
                pass
        qualified_binding = None
        capability = _native_capability_for_approval(backend_operation)
        if capability is not None:
            if request_authority is None or not request_authority.bound_to(
                owner=owner, session_id=session_id, workspace=workspace,
            ):
                raise ValueError("Qualified approval requires matching originating scope")
            tool_name, content = operation.transport_tool, operation.input
            capabilities = capabilities_for_action(tool_name, content)
            qualified_binding = _qualified_approval_binding(
                capability, operation, request_authority, backend_operation, expires_at=expires_at,
            )
        effects = tuple(sorted(effect.value for effect in capabilities.effects))
        result_integrity = capabilities.result_integrity.value
        payload = _binding_payload(
            owner=owner,
            session_id=session_id,
            origin_run_id=origin_run_id,
            tool_name=tool_name,
            content=content,
            workspace=workspace,
            document_id=document_id,
            document_version=document_version,
            document_digest=document_digest,
            external_untrusted_context_seen=external_untrusted_context_seen,
            external_origin_seen=external_origin_seen,
            external_sources=external_sources,
            replayed_outside_text=replayed_outside_text,
            private_read_after_outside=private_read_after_outside,
            selected_tools=selected_tools,
            continuation_query=continuation_query,
            effects=effects,
            result_integrity=result_integrity,
            request_authority=request_authority,
            resource_operation=resource_operation,
            backend_operation=backend_operation,
            owned_operation=owned_operation,
            process_operation=process_operation,
            browser_operation=browser_operation,
            exact_only=exact_only,
            qualified_binding=qualified_binding,
            mailbox_message=mailbox_message,
        )
        pending = PendingToolApproval(
            approval_id=secrets.token_urlsafe(32),
            email_preview=email_preview(
                payload["tool_name"], payload["content"], payload["owner"], payload["session_id"],
            ),
            owner=payload["owner"],
            session_id=payload["session_id"],
            origin_run_id=payload["origin_run_id"],
            tool_name=payload["tool_name"],
            content=payload["content"],
            workspace=payload["workspace"],
            document_id=payload["document_id"],
            document_version=payload["document_version"],
            document_digest=payload["document_digest"],
            external_untrusted_context_seen=payload[
                "external_untrusted_context_seen"
            ],
            external_origin_seen=payload["external_origin_seen"],
            external_sources=tuple(payload["external_sources"]),
            replayed_outside_text=(
                bool(payload["replayed_outside_text"])
                if "replayed_outside_text" in payload
                else None
            ),
            private_read_after_outside=payload["private_read_after_outside"],
            effects=effects,
            result_integrity=result_integrity,
            digest=_canonical_digest(payload),
            created_at=now,
            expires_at=expires_at,
            selected_tools=tuple(payload["selected_tools"]),
            continuation_query=payload["continuation_query"],
            request_text=str(request_text or ""),
            request_authority=request_authority,
            resource_operation=resource_operation,
            backend_operation=backend_operation,
            owned_operation=owned_operation,
            process_operation=process_operation,
            browser_operation=browser_operation,
            exact_only=exact_only,
            qualified_binding=qualified_binding,
            mailbox_message=mailbox_message,
        )
        with self._lock:
            self._purge_expired_locked(now)
            # The chat UI exposes one pending card per session, so supersede an
            # older action there. Headless/manual-test callers use an empty
            # session id; keep independent origin runs separate so two skill
            # tests owned by the same user cannot invalidate each other.
            superseded = [
                approval_id
                for approval_id, existing in self._pending.items()
                if (
                    existing.owner == pending.owner
                    and existing.session_id == pending.session_id
                    and (
                        bool(pending.session_id)
                        or existing.origin_run_id == pending.origin_run_id
                    )
                )
            ]
            for approval_id in superseded:
                self._pending.pop(approval_id, None)
            while len(self._pending) >= self._max_pending:
                oldest_id = min(
                    self._pending,
                    key=lambda approval_id: self._pending[approval_id].created_at,
                )
                self._pending.pop(oldest_id, None)
            self._pending[pending.approval_id] = pending
        return pending

    def record_continuation(self, approval_id, *, authority, origin_run_id, continuation):
        """Attach provenance only while the matching proposal is still pending."""
        with self._lock:
            self._purge_expired_locked(time.time())
            pending = self._pending.get(approval_id)
            if (pending is not None and pending.exact_only
                    and pending.origin_run_id == origin_run_id
                    and pending.request_authority is not None
                    and pending.request_authority.request_id == authority.request_id
                    and pending.owner == authority.owner and pending.session_id == authority.session_id
                    and pending.workspace == authority.workspace
                    and pending.request_authority.project_id == authority.project_id
                    and pending.continuation is None):
                self._pending[approval_id] = replace(pending, continuation=continuation)

    def consume(
        self,
        approval_id: Any,
        *,
        decision: Any,
        owner: Any,
        session_id: Any,
        allow_continuation: bool = True,
    ) -> ExactToolApproval | None:
        """Consume a pending approval.

        ``allow_continuation`` is the caller's assertion that it owns a
        resumable conversation the granted scope can apply to. Callers without
        one (the skill tester, unattended audits) pass ``False`` and get the
        original one-use grant, so a button labelled "Allow once" cannot widen
        into a run-long bypass just because the chat card reuses the same wire
        value.
        """
        with self._lock:
            # Expiry is part of the decision's atomic transition. A consumer
            # may have waited for this lock past the pending deadline.
            now = time.time()
            self._purge_expired_locked(now)
            approval_key = str(approval_id or "")
            pending = self._pending.get(approval_key)
            if pending is None:
                return None
            if (
                pending.owner != _normalized_owner(owner)
                or pending.session_id != str(session_id or "")
            ):
                # Authentication is checked before destructive consumption so
                # a leaked/guessed opaque id cannot be used to invalidate
                # another owner's pending action.
                return None
            self._pending.pop(approval_key, None)
        normalized_decision = str(decision or "").strip().lower()
        scope = scope_for_decision(normalized_decision)
        if scope is None:
            return None
        if not allow_continuation or pending.exact_only:
            return ExactToolApproval(
                pending,
                scope=ToolApprovalScope.SINGLE_ACTION,
                allow_remaining_actions=False,
            )
        return ExactToolApproval(
            pending,
            scope=scope,
            allow_remaining_actions=True,
        )

    def peek(self, approval_id: Any) -> PendingToolApproval | None:
        now = time.time()
        with self._lock:
            self._purge_expired_locked(now)
            return self._pending.get(str(approval_id or ""))

    def retire_for_session(self, *, owner: Any, session_id: Any) -> bool:
        """Discard pending actions superseded by an ordinary user turn.

        Returns whether any retired action carried external provenance, so the
        caller can preserve that security state without treating the new user
        message as an approval continuation.
        """
        return self.retire_for_session_with_origin(owner=owner, session_id=session_id)[0]

    def retire_for_session_with_origin(self, *, owner: Any, session_id: Any) -> tuple[bool, bool]:
        """``retire_for_session``, also returning whether the carried taint
        came from outside the bound workspace (unknown counts as outside)."""
        return self.retire_for_session_with_sources(owner=owner, session_id=session_id)[:2]

    def retire_for_session_with_sources(
        self, *, owner: Any, session_id: Any,
    ) -> tuple[bool, bool, tuple[str, ...]]:
        """``retire_for_session_with_origin``, also returning the names of the
        untrusted text that the run behind the card had seen."""
        return self.retire_for_session_with_provenance(owner=owner, session_id=session_id)[:3]

    def retire_for_session_with_provenance(
        self, *, owner: Any, session_id: Any,
    ) -> tuple[bool, bool, tuple[str, ...], bool]:
        """``retire_for_session_with_sources``, also returning whether the
        retired run had read private data after outside text."""
        return self.retire_for_session_with_full_provenance(owner=owner, session_id=session_id)[:4]

    def retire_for_session_with_full_provenance(
        self, *, owner: Any, session_id: Any,
    ) -> tuple[bool, bool, tuple[str, ...], bool, Optional[bool]]:
        """``retire_for_session_with_provenance``, also returning whether a
        retired replayed turn carried outside text."""
        from src.tool_capabilities import _REPLAYED_TURN_SOURCE

        now = time.time()
        normalized_owner = _normalized_owner(owner)
        normalized_session = str(session_id or "")
        if not normalized_session:
            return False, False, (), False, None
        with self._lock:
            self._purge_expired_locked(now)
            retired = [
                pending
                for pending in self._pending.values()
                if (
                    pending.owner == normalized_owner
                    and pending.session_id == normalized_session
                )
            ]
            for pending in retired:
                self._pending.pop(pending.approval_id, None)
        tainted = [pending for pending in retired if pending.external_untrusted_context_seen]
        if not tainted:
            replayed_outside: Optional[bool] = None
        else:
            replayed_outside = any(
                pending.replayed_outside_text is True
                or (
                    pending.replayed_outside_text is None
                    and any(
                        str(src).strip().casefold() == _REPLAYED_TURN_SOURCE
                        for src in pending.external_sources
                    )
                )
                for pending in tainted
            )
        return (
            bool(tainted),
            any(pending.external_origin_seen for pending in tainted),
            tuple(source for pending in tainted for source in pending.external_sources),
            any(pending.private_read_after_outside for pending in tainted),
            replayed_outside,
        )


tool_approval_store = ToolApprovalStore()
