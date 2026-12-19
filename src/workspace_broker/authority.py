"""Pure patch binding checks and the trusted Gate08 admission adapter."""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
import time
from typing import TYPE_CHECKING
from uuid import uuid4

from .protocol import (
    PatchAdmission, Settlement, TargetReference, TargetSealQuery, TargetPoststate,
    TargetSealReply, seal_query_digest,
)

if TYPE_CHECKING:
    from .transactions import Mutation, WorkspaceTransactions


def _pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate patch argument")
        result[key] = value
    return result


def exact_patch_text(normalized_input: str) -> str:
    """Extract the patch bytes without accepting a second operation field."""
    if not isinstance(normalized_input, str):
        raise ValueError("Patch input must be text")
    if not normalized_input.lstrip().startswith("{"):
        return normalized_input
    value = json.loads(normalized_input, object_pairs_hook=_pairs)
    if not isinstance(value, dict):
        raise ValueError("Structured patch must be an object")
    keys = [name for name in ("patch_text", "patchText", "patch") if name in value]
    if len(keys) != 1 or set(value) != set(keys) or not isinstance(value[keys[0]], str):
        raise ValueError("Structured patch requires one string patch field")
    return value[keys[0]]


def parse_patch(text: str) -> tuple[dict, ...]:
    """Parse the supported Add, Update and Delete patch grammar exactly."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines or lines[0].strip() != "*** Begin Patch" or lines[-1].strip() != "*** End Patch":
        raise ValueError("Invalid patch boundaries")
    operations = []
    index = 1
    while index < len(lines) - 1:
        line = lines[index]
        if not line:
            index += 1
            continue
        kind = next((name for name in ("Add", "Update", "Delete") if line.startswith(f"*** {name} File: ")), None)
        if kind is None:
            raise ValueError("Unsupported patch operation")
        path = line[len(f"*** {kind} File: "):].strip()
        index += 1
        operation = {"kind": kind.lower(), "path": path}
        prefix = "*** Expected SHA256: "
        if index < len(lines) - 1 and lines[index].startswith(prefix):
            expected = lines[index][len(prefix):]
            if kind == "Add" or len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
                raise ValueError("Invalid protected patch preimage digest")
            operation["expected_sha256"] = expected
            index += 1
        if kind == "Delete":
            operations.append(operation)
            continue
        if kind == "Add":
            body = []
            while index < len(lines) - 1 and not lines[index].startswith("*** "):
                if not lines[index].startswith("+"):
                    raise ValueError("Invalid add line")
                body.append(lines[index][1:])
                index += 1
            operations.append({**operation, "content": "\n".join(body) + ("\n" if body else "")})
            continue
        if index < len(lines) - 1 and lines[index].startswith("*** Move to: "):
            raise ValueError("Move is not supported")
        hunks = []
        current = []
        while index < len(lines) - 1 and not lines[index].startswith("*** "):
            line = lines[index]
            if line.startswith("@@"):
                if current:
                    hunks.append(current)
                    current = []
            elif line.startswith((" ", "-", "+")):
                current.append(line)
            elif line == "":
                current.append(" ")
            else:
                raise ValueError("Invalid update line")
            index += 1
        if current:
            hunks.append(current)
        if not hunks:
            raise ValueError("Update requires a hunk")
        operations.append({**operation, "hunks": hunks})
    if not operations or len({op["path"] for op in operations}) != len(operations):
        raise ValueError("Empty or duplicate patch operation")
    return tuple(operations)


def _apply_hunks(original: str, hunks: list[list[str]], label: str) -> str:
    updated = original
    for index, hunk in enumerate(hunks, 1):
        old_lines = []
        new_lines = []
        for line in hunk:
            prefix, body = line[:1], line[1:]
            if prefix in (" ", "-"):
                old_lines.append(body)
            if prefix in (" ", "+"):
                new_lines.append(body)
        old_text = "\n".join(old_lines)
        new_text = "\n".join(new_lines)
        if old_text and old_text in updated:
            count = updated.count(old_text)
            if count != 1:
                raise ValueError(f"{label}: hunk {index} matched {count} times")
            updated = updated.replace(old_text, new_text, 1)
        elif old_text + "\n" in updated:
            count = updated.count(old_text + "\n")
            if count != 1:
                raise ValueError(f"{label}: hunk {index} matched {count} times")
            updated = updated.replace(old_text + "\n", new_text + "\n", 1)
        else:
            raise ValueError(f"{label}: hunk {index} context not found")
    return updated


def _read_existing(transactions: WorkspaceTransactions, path: str) -> bytes:
    from .transactions import TransactionError
    fd, leaf, _ = transactions._parent(path)
    try:
        identity = transactions._identity(fd, leaf)
        if identity is None:
            raise TransactionError("Patch target is absent")
        handle = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        try:
            observed = os.fstat(handle)
            if (observed.st_dev, observed.st_ino) != identity[:2]:
                raise TransactionError("Patch target changed during read")
            with os.fdopen(handle, "rb", closefd=False) as stream:
                data = stream.read()
            if hashlib.sha256(data).hexdigest() != identity[2]:
                raise TransactionError("Patch target changed during read")
            return data
        finally:
            os.close(handle)
    finally:
        os.close(fd)


def validate_patch_targets(admission: PatchAdmission, transactions: WorkspaceTransactions) -> tuple[Mutation, ...]:
    """Broker-side derivation of exact effects from its own protected view."""
    from .transactions import Mutation, TransactionError
    operations = parse_patch(exact_patch_text(admission.patch_text))
    if len(operations) != len(admission.targets):
        raise ValueError("Patch target count differs from operation")
    mutations = []
    for operation, target in zip(operations, admission.targets):
        protected_patch_path(operation["path"])
        if (operation["path"], operation["kind"]) != (target.path, target.role):
            raise ValueError("Patch target or role differs from operation")
        if target.role == "add":
            expected = operation["content"].encode("utf-8")
            if target.new_bytes != expected:
                raise ValueError("Added bytes differ from patch")
        else:
            old = _read_existing(transactions, target.path)
            if (hashlib.sha256(old).hexdigest() != target.expected_sha256
                    or operation.get("expected_sha256", target.expected_sha256) != target.expected_sha256):
                raise TransactionError("Existing target hash differs from admission")
            old_text = patch_preimage_text(old)
            if target.role == "update":
                expected = _apply_hunks(old_text, operation["hunks"], target.path).encode("utf-8")
                if target.new_bytes != expected:
                    raise ValueError("Updated bytes differ from patch")
        mutations.append(Mutation(target.path, target.role, target.expected_sha256, target.new_bytes))
    return tuple(mutations)


def patch_preimage_text(data: bytes) -> str:
    text = data.decode("utf-8")
    if "\r" in text or "\0" in text:
        raise ValueError("Protected patch preimages require UTF-8 text with LF line endings")
    return text


def protected_patch_path(value: str) -> str:
    from src.agent_runtime.path_policy import CODENAV_SKIP_DIRS, _is_sensitive_path
    from .protocol import _path

    path = _path(value, "patch target")
    if _is_sensitive_path(path) or set(path.split("/")) & CODENAV_SKIP_DIRS:
        raise ValueError("Protected patches cannot modify sensitive, VCS or cache paths")
    return path


@dataclass(frozen=True)
class WorkspaceScope:
    """Trusted mapping from the application workspace to one broker workspace."""

    app_path: str
    workspace_id: str
    owner: str
    project_id: str | None


def _live_patch_authority(*, authority, operation, action, invocation, scope, expires_at_ms, approval):
    from src.agent_runtime.authority import ExactOperation, RequestAuthority
    from src.agent_runtime.authority import active_request_authority
    from src.agent_runtime.journal import ActionReceipt, current_action_receipt
    from src.agent_runtime.invocation import ExecutionInvocation, current_invocation
    from src.tool_approvals import ExactToolApproval

    if (not isinstance(authority, RequestAuthority) or not isinstance(operation, ExactOperation)
            or operation.tool != "apply_patch" or not isinstance(action, ActionReceipt)
            or not isinstance(invocation, ExecutionInvocation) or not isinstance(scope, WorkspaceScope)):
        raise ValueError("Broker admission requires a live Gate08 patch dispatch")
    if (active_request_authority() is not authority or current_action_receipt() is not action
            or current_invocation() is not invocation):
        raise ValueError("Broker admission requires active server-owned bindings")
    if (not authority.bound_to(owner=scope.owner, session_id=authority.session_id, workspace=scope.app_path)
            or not authority.project_scope_known
            or authority.project_id != scope.project_id
            or authority.restricted(operation)
            or invocation.authority is None
            or (invocation.authority.request_id, invocation.authority.owner,
                invocation.authority.session_id, invocation.authority.workspace,
                invocation.authority.project_id) !=
               (authority.request_id, authority.owner, authority.session_id,
                authority.workspace, authority.project_id)
            or not any(x is action for x in invocation.journal.actions)
            or ExactOperation.normalize(action.tool, action.arguments) != operation
            or not action.execution_attempted or action.dispatch_id is None):
        raise ValueError("Broker scope or dispatch identity changed")
    if approval is None:
        if not authority.permits(operation):
            raise ValueError("RequestAuthority does not permit the patch")
        approval_id = None
    elif (not isinstance(approval, ExactToolApproval) or not approval._claimed
          or approval.pending.request_authority is None
          or approval.pending.request_authority.request_id != authority.request_id
          or not approval.pending.request_authority.bound_to(
              owner=authority.owner, session_id=authority.session_id, workspace=authority.workspace)
          or approval.pending.request_authority.project_id != authority.project_id
          or ExactOperation.normalize(approval.pending.tool_name, approval.pending.content) != operation
          or expires_at_ms > int(approval.pending.expires_at * 1000)):
        raise ValueError("Exact approval does not bind this patch")
    else:
        approval_id = approval.pending.approval_id
    if type(expires_at_ms) is not int or expires_at_ms <= int(time.time() * 1000):
        raise ValueError("Broker admission has expired")
    operations = parse_patch(exact_patch_text(operation.input))
    # Resolve only the logical root on the application side. The broker owns
    # target traversal, identity, and all access to the actual workspace files.
    from src.agent_runtime.resources import FilesystemScope

    # A root covers a target when the target lies strictly inside it, whether
    # the root is the workspace, a narrowed subdirectory or an enclosing grant.
    # Only covering roots are revalidated, so an unrelated stale root neither
    # authorizes nor blocks the patch. Path comparison is component-wise.
    workspace_roots = [root for root in authority.resource_roots if root.scope is FilesystemScope.WORKSPACE]
    validated = set()
    for op in operations:
        logical = os.path.join(scope.app_path, protected_patch_path(op["path"]))
        covering = [root for root in workspace_roots
                    if logical != root.path and os.path.commonpath((logical, root.path)) == root.path]
        if not covering:
            raise ValueError("Protected patch target is outside the authorized workspace roots")
        for root in covering:
            if root.path not in validated:
                root.validate()  # ResourceIdentityError (a ValueError) when stale or missing
                validated.add(root.path)
    return approval_id, operations


def admit_from_gate08(*, authority, operation, action, invocation, scope: WorkspaceScope,
                      targets: tuple[TargetReference, ...], policy_revision: str,
                      expires_at_ms: int, seal_query: TargetSealQuery,
                      seal_reply: TargetSealReply, approval=None) -> PatchAdmission:
    """Construct an envelope only for an entered, exact Gate08 patch dispatch.

    The producer calls this inside the bound server dispatch after its normal
    policy and approval gates. No model or client field is an authority input.
    """
    approval_id, _ = _live_patch_authority(authority=authority, operation=operation, action=action,
                                        invocation=invocation, scope=scope, expires_at_ms=expires_at_ms,
                                        approval=approval)
    if (not isinstance(seal_query, TargetSealQuery) or not isinstance(seal_reply, TargetSealReply)
            or seal_reply.query_id != seal_query.query_id
            or seal_reply.operation_digest != seal_query_digest(seal_query)
            or (seal_query.request_id, seal_query.invocation_id, seal_query.action_id,
                seal_query.dispatch_id, seal_query.owner, seal_query.session, seal_query.project,
                seal_query.workspace, seal_query.policy_revision, seal_query.normalized_input) !=
               (authority.request_id, str(invocation.journal_invocation_id), action.action_id,
                str(action.dispatch_id), authority.owner, authority.session_id,
                authority.project_id, scope.workspace_id, policy_revision, operation.input)
            or tuple(target.path for target in targets) != seal_query.paths
            or len(targets) != len(seal_reply.targets)
            or any(target.path != sealed.path or target.expected_sha256 != sealed.sha256
                   or (target.role == "add") != (not sealed.exists)
                   for target, sealed in zip(targets, seal_reply.targets))):
        raise ValueError("Broker resource seal differs from Gate08 operation")
    admission = PatchAdmission(
        operation_id=uuid4().hex, dispatch_id=str(action.dispatch_id),
        request_id=authority.request_id, invocation_id=str(invocation.journal_invocation_id),
        action_id=action.action_id, owner=authority.owner, session=authority.session_id,
        project=authority.project_id, workspace=scope.workspace_id,
        approval_id=approval_id, policy_revision=policy_revision,
        expires_at_ms=expires_at_ms, seal_id=seal_reply.seal_id,
        namespace_generation=seal_reply.namespace_generation,
        patch_text=operation.input, targets=targets,
    )
    if hasattr(action, "_broker_admission_digest"):
        raise ValueError("Broker dispatch was already admitted")
    capture = invocation.journal._dispatches.get(action.action_id)
    if capture is None or capture.claim is None or invocation.journal.effects is None:
        raise ValueError("Broker admission requires an entered durable claim")
    invocation.journal.effects.reserve_patch(capture.claim, admission)
    action._broker_admission_digest = admission.digest
    return admission


@dataclass(frozen=True)
class ValidatedBrokerOutcome:
    kind: str
    transaction_id: str
    operation_digest: str
    dispatch_id: str
    request_id: str
    invocation_id: str
    action_id: str
    owner: str
    session: str
    project: str | None
    workspace: str
    approval_id: str | None
    policy_revision: str
    seal_id: str
    namespace_generation: str
    normalized_input: str
    mutation_attempted: bool
    bound_targets: tuple[tuple[str, str, str | None, str | None], ...]
    post_state: tuple[TargetPoststate, ...]

    def to_dict(self) -> dict:
        return {"kind": self.kind, "transaction_id": self.transaction_id,
                "operation_digest": self.operation_digest, "dispatch_id": self.dispatch_id,
                "request_id": self.request_id, "invocation_id": self.invocation_id,
                "action_id": self.action_id, "owner": self.owner, "session": self.session,
                "project": self.project, "workspace": self.workspace,
                "approval_id": self.approval_id, "policy_revision": self.policy_revision,
                "seal_id": self.seal_id, "namespace_generation": self.namespace_generation,
                "normalized_input_sha256": hashlib.sha256(self.normalized_input.encode("utf-8")).hexdigest(),
                "mutation_attempted": self.mutation_attempted,
                "bound_targets": [{"path": path, "role": role, "expected_sha256": prior,
                                   "new_sha256": after}
                                  for path, role, prior, after in self.bound_targets],
                "post_state": [{"path": item.path, "exists": item.exists, "sha256": item.sha256}
                               for item in self.post_state]}


def record_broker_outcome(*, admission: PatchAdmission, settlement: Settlement,
                          authority, operation, action, invocation) -> ValidatedBrokerOutcome:
    """Bind every broker disposition to the active server-owned dispatch."""
    from src.agent_runtime.authority import active_request_authority
    from src.agent_runtime.journal import current_action_receipt
    from src.agent_runtime.invocation import current_invocation

    if (active_request_authority() is not authority or current_action_receipt() is not action
            or current_invocation() is not invocation
            or getattr(action, "_broker_admission_digest", None) != admission.digest
            or getattr(action, "_broker_outcome", None) is not None
            or operation.tool != "apply_patch" or admission.patch_text != operation.input
            or admission.request_id != authority.request_id
            or (admission.owner, admission.session, admission.project) !=
               (authority.owner, authority.session_id, authority.project_id)
            or (admission.action_id, admission.dispatch_id, admission.invocation_id) !=
               (action.action_id, str(action.dispatch_id), str(invocation.journal_invocation_id))):
        raise ValueError("Broker settlement differs from entered Gate08 dispatch")
    if (not isinstance(settlement, Settlement)
            or (settlement.transaction_id, settlement.dispatch_id, settlement.operation_digest) !=
               (admission.operation_id, admission.dispatch_id, admission.digest)
            or settlement.kind in {"verified_commit", "verified_rollback"}
               and len(settlement.witness) != len(admission.targets)
            or settlement.kind in {"refused_before_entry", "uncertain_partial"}
               and settlement.witness):
        raise ValueError("Broker settlement has no matching verified disposition")
    if settlement.kind in {"verified_commit", "verified_rollback"}:
        for target, witness in zip(admission.targets, settlement.witness):
            if settlement.kind == "verified_commit":
                expected = hashlib.sha256(target.new_bytes).hexdigest() if target.new_bytes is not None else None
                exists = target.role != "delete"
            else:
                expected = target.expected_sha256
                exists = target.role != "add"
            if (witness.path != target.path or witness.exists != exists
                    or witness.sha256 != expected):
                raise ValueError("Broker post-state witness differs from authorized target")
    bound = tuple((target.path, target.role, target.expected_sha256,
                   hashlib.sha256(target.new_bytes).hexdigest() if target.new_bytes is not None else None)
                  for target in admission.targets)
    outcome = ValidatedBrokerOutcome(
        settlement.kind, settlement.transaction_id, settlement.operation_digest,
        settlement.dispatch_id, admission.request_id, admission.invocation_id,
        admission.action_id, admission.owner, admission.session, admission.project,
        admission.workspace, admission.approval_id, admission.policy_revision,
        admission.seal_id, admission.namespace_generation, admission.patch_text,
        settlement.mutation_attempted, bound, settlement.witness,
    )
    action._broker_outcome = outcome
    return outcome


def record_verified_broker_commit(*, admission: PatchAdmission, settlement: Settlement,
                                  authority, operation, action, invocation) -> ValidatedBrokerOutcome:
    """Compatibility wrapper for an entered verified broker commit."""
    if settlement.kind != "verified_commit" or not settlement.mutation_attempted:
        raise ValueError("Broker settlement has no matching verified commit")
    return record_broker_outcome(admission=admission, settlement=settlement,
                                 authority=authority, operation=operation,
                                 action=action, invocation=invocation)


def broker_outcome(action) -> ValidatedBrokerOutcome | None:
    value = getattr(action, "_broker_outcome", None)
    return value if isinstance(value, ValidatedBrokerOutcome) else None


def has_verified_broker_commit(*, action, operation) -> bool:
    """Only a typed witness recorded under the live action can grant credit."""
    if action is None or operation.tool != "apply_patch":
        return False
    proof = broker_outcome(action)
    return (proof is not None and proof.kind == "verified_commit"
            and proof.dispatch_id == str(action.dispatch_id)
            and proof.normalized_input == operation.input)
