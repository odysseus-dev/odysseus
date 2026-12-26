"""Dormant native create-document transaction for an exact persisted turn."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from uuid import uuid4

from src.agent_tools.document_tools import _DocumentDraft, _parse_document_creation, _stage_document_creation
from src.tool_approvals import document_content_digest
from src.upload_handler import extract_internal_upload_ids

from src.settings import held_native_authority_enabled
from .authority import RequestAuthority, active_request_authority
from .document_witness import DOCUMENT_CREATION, DocumentCreationWitness
from .durability.contracts import OperationReservation, ToolAuthorizationRevokedError, digest
from .durability.ownership import LocalDomainOwnership
from .durability.sources import SourceReferenceV1, resolve_source
from .effects import OperationRef, Postcondition, Predicate, resource_ref
from .journal import current_action_receipt, mark_operation_started
from .runtime_hooks import current_runtime_hook
from .owned_resources import BoundOwnedOperation, active_owned_operation
from .remote_resources import BoundBackendOperation, active_backend_operation
from .resources import NativeBackendResource, OwnedResource, ResourceIdentityError


_ACTIVE_CREATION: ContextVar[PreparedDocumentCreation | None] = ContextVar("prepared_document_creation", default=None)


class DocumentCommitUnknown(RuntimeError):
    """The producer cannot acknowledge the commit. Its effect may exist."""


@dataclass(frozen=True, repr=False)
class PreparedDocumentCreation:
    authority: RequestAuthority
    operation: BoundOwnedOperation
    backend: BoundBackendOperation
    ownership: LocalDomainOwnership
    task: asyncio.Task
    source: SourceReferenceV1
    resource: OwnedResource
    draft: _DocumentDraft
    policy_epoch: int | None = None
    capability_version: int | None = None
    capability_revision: str | None = None

    @property
    def target(self):
        return resource_ref(self.resource, "record")

    @property
    def postcondition(self) -> Postcondition:
        return Postcondition(self.target, Predicate.CONTENT_SHA256, document_content_digest(self.draft.content))

    @property
    def operation_ref(self) -> OperationRef:
        return OperationRef.from_exact(self.operation.operation, self.operation.execution_input,
                                       self.authority.request_id)

    def reservation(self, journal_id: str, action_id: str) -> OperationReservation:
        binding = {"source": self.source.content_digest, "message": self.source.message_id,
                   "target": self.target.to_dict(), "backend": self.backend.resource.to_dict(),
                   "session_incarnation": self.source.session_incarnation, "source_key": self.source_key}
        if self.policy_epoch is not None:
            binding["qualified_policy"] = {
                "epoch": self.policy_epoch,
                "execution_version": self.capability_version,
                "material_revision": self.capability_revision,
            }
        return OperationReservation(
            journal_id, action_id, action_id, digest(self.operation_ref.to_dict()),
            digest(binding), "required_claim", (DOCUMENT_CREATION, self.target.location_key),
            self.conflict_keys,
        )

    def require_policy_current(self, connection: sqlite3.Connection) -> None:
        if held_native_authority_enabled() != (self.policy_epoch is not None):
            raise ToolAuthorizationRevokedError(
                "create_document", self.policy_epoch, None, reason="held native authority mode changed",
            )
        if self.policy_epoch is not None:
            from src.agent_runtime.tool_policy_authority import check_tool_authorization_fence

            check_tool_authorization_fence(
                connection, "create_document", expected_epoch=self.policy_epoch,
                expected_version=self.capability_version, expected_revision=self.capability_revision,
            )

    @property
    def conflict_keys(self) -> tuple[str, str]:
        # A new target ID cannot bypass the existing source/input dedupe scope.
        # Use the raw source location here, including the historical ID alias.
        dedupe_key = digest([
            self.source.owner, self.source.session_id, self.source.message_id,
            self.operation_ref.input_sha256,
        ])
        return (self.target.location_key, "document-create:" + dedupe_key)

    @property
    def source_key(self) -> str:
        if self.source.message_incarnation is None:
            return self.source.message_id
        return digest({"message_id": self.source.message_id, "incarnation": self.source.message_incarnation})

    def require_uncommitted(self, connection) -> None:
        if connection.execute("""SELECT 1 FROM main.b2_document_creations
            WHERE owner=? AND session_id=? AND source_id IN (?,?) AND input_digest=?""",
            (self.source.owner, self.source.session_id, self.source_key, self.source.message_id,
             self.operation_ref.input_sha256)).fetchone() is not None:
            raise ResourceIdentityError("This exact document creation already committed for the persisted turn")

    def _require_scope(self) -> None:
        if (_ACTIVE_CREATION.get() is not self or asyncio.current_task() is not self.task
                or active_request_authority() is not self.authority
                or active_owned_operation() is not self.operation
                or active_backend_operation() is not self.backend):
            raise ResourceIdentityError("Exact live document dispatch binding required")
        self.backend.validate()

    def require_current(self, connection: sqlite3.Connection) -> None:
        """Recheck the exact turn and absence of the proposed IDs in one transaction."""
        self._require_scope()
        _require_local_domain(connection, self.ownership)
        if not connection.in_transaction:
            raise ResourceIdentityError("Document currentness requires a transaction snapshot")
        try:
            source = resolve_source(connection, self.authority, self.source.message_id, expected=self.source)
        except Exception:
            raise ResourceIdentityError("Persisted document source is no longer current") from None
        if source.role != "user":
            raise ResourceIdentityError("Persisted document source is no longer current")
        (stored_metadata,) = connection.execute("SELECT metadata FROM main.chat_messages WHERE id=?",
                                               (self.source.message_id,)).fetchone()
        metadata = json.loads(stored_metadata) if stored_metadata is not None else {}
        if (not isinstance(metadata, dict) or metadata.get("trusted") is False
                or metadata.get("tool_gate_untrusted")):
            raise ResourceIdentityError("Persisted turn is outside the qualified document scope")
        from .project_authority import session_project_id, verify_project_membership, Conflict as ProjectConflict
        bound_project = session_project_id(connection, self.authority.session_id)
        msg_project = metadata.get("project_id")
        if msg_project and bound_project and msg_project != bound_project:
            raise ResourceIdentityError("Persisted turn is outside the qualified document scope")
        effective_project = bound_project or msg_project
        auth_project = getattr(self.authority, "project_id", None)
        if auth_project != effective_project:
            raise ResourceIdentityError("Persisted turn is outside the qualified document scope")
        if effective_project:
            try:
                verify_project_membership(connection, self.authority.owner, effective_project, self.authority.session_id)
            except (ProjectConflict, Exception):
                raise ResourceIdentityError("Persisted turn is outside the qualified document scope")
        collision = connection.execute("""SELECT 1 FROM main.documents WHERE id=?
            UNION ALL SELECT 1 FROM main.document_versions WHERE id=?""",
            (self.resource.record_id, self.resource.revision)).fetchone()
        if collision is not None:
            raise ResourceIdentityError("Prepared document or version already exists")


@dataclass(frozen=True, repr=False)
class CommittedDocumentCreation:
    """The actual initial revision read in the transaction before acknowledged commit."""

    preparation: PreparedDocumentCreation
    content_sha256: str
    witness: DocumentCreationWitness | None = None


def _require_local_domain(connection: sqlite3.Connection, ownership: LocalDomainOwnership) -> None:
    ownership.check()
    if not isinstance(connection, sqlite3.Connection):
        raise ResourceIdentityError("Document creation requires the local SQLite domain")
    databases = {name: path for _, name, path in connection.execute("PRAGMA database_list")}
    if (not databases.get("main") or Path(databases["main"]) != ownership.database_path
            or databases.keys() - {"main", "temp"}
            or connection.execute("""SELECT 1 FROM sqlite_temp_master
                WHERE name COLLATE NOCASE IN ('sessions', 'chat_messages', 'documents', 'document_versions')
                OR lower(name) GLOB 'b2_*'
                """).fetchone() is not None
            or connection.execute("PRAGMA main.journal_mode").fetchone()[0].lower() != "wal"
            or connection.execute("PRAGMA main.synchronous").fetchone()[0] < 2
            or not connection.execute("PRAGMA foreign_keys").fetchone()[0]):
        raise ResourceIdentityError("Document creation requires the owned WAL/FULL and foreign-key domain")
    if not any(row[2:5] == ("sessions", "session_id", "id") and row[6] == "CASCADE"
               for row in connection.execute("PRAGMA main.foreign_key_list(chat_messages)")):
        raise ResourceIdentityError("Persisted source lacks the session delete cascade")


@contextmanager
def prepare_document_creation(
    connection: sqlite3.Connection, ownership: LocalDomainOwnership, source: SourceReferenceV1,
):
    """Qualify only an existing Gate08 native create binding and current persisted input."""
    authority = active_request_authority()
    operation = active_owned_operation()
    backend = active_backend_operation()
    task = asyncio.current_task()
    if (task is None or _ACTIVE_CREATION.get() is not None or not isinstance(ownership, LocalDomainOwnership)
            or authority is None or authority.inherited or operation is None
            or backend is None or backend.resource != NativeBackendResource("create_document")
            or backend.resource not in authority.backend_resources
            or operation.operation.tool != "create_document" or not authority.permits(operation.operation)
            or operation.execution_input != operation.operation.input
            or (authority.request_id, authority.owner, authority.session_id) != (
                operation.request_id, operation.owner, operation.thread_id)
            or (backend.request_id, backend.owner, backend.session_id, backend.transport_tool,
                backend.exact_input) != (authority.request_id, authority.owner, authority.session_id,
                                        operation.operation.transport_tool, operation.operation.input)
            or any(not any(scope.permits(resource) for scope in authority.owned_scopes)
                   for resource in operation.resources)
            or type(source) is not SourceReferenceV1
            or (source.owner, source.session_id) != (authority.owner, authority.session_id)):
        raise ResourceIdentityError("Exact owned native document creation required")

    operation.validate()
    draft = _parse_document_creation(operation.execution_input)
    if draft.language not in {"markdown", "text", "plain"} or extract_internal_upload_ids(draft.content):
        raise ResourceIdentityError("Only attachment-free text documents are qualified")
    target = OwnedResource("documents", authority.owner, authority.session_id, "documents",
                           str(uuid4()), str(uuid4()), authority.session_id)
    if not any(scope.permits(target) for scope in authority.owned_scopes):
        raise ResourceIdentityError("Prepared document exceeds the admitted resource scope")
    policy_epoch = capability_version = capability_revision = None
    if held_native_authority_enabled():
        from src.agent_runtime.tool_policy_authority import check_tool_authorization_fence
        from src.tool_capabilities import qualified_native_capability

        capability = qualified_native_capability("create_document")
        if capability is None:
            raise ToolAuthorizationRevokedError(
                "create_document", None, None, reason="qualified native capability is unavailable",
            )
        policy_epoch = check_tool_authorization_fence(connection, "create_document").global_policy_epoch
        capability_version = capability.execution_version
        capability_revision = capability.material_revision
    prepared = PreparedDocumentCreation(
        authority, operation, backend, ownership, task, source, target, draft,
        policy_epoch, capability_version, capability_revision,
    )
    token = _ACTIVE_CREATION.set(prepared)
    try:
        prepared.require_current(connection)
        yield prepared
    finally:
        _ACTIVE_CREATION.reset(token)


def commit_document_creation(prepared: PreparedDocumentCreation) -> CommittedDocumentCreation:
    """Write both native rows under a fresh SQLite writer lock and report the exact revision."""
    from src.database import SessionLocal

    prepared._require_scope()
    target = prepared.resource
    draft = prepared.draft
    action = current_action_receipt()
    hook = current_runtime_hook(None, role="DISPATCH", action_id=action.action_id if action is not None else None)
    witness = None
    with SessionLocal() as db:
        connection = db.connection()
        raw = connection.connection.driver_connection
        _require_local_domain(raw, prepared.ownership)
        connection.exec_driver_sql("BEGIN IMMEDIATE")
        prepared.require_policy_current(raw)
        prepared.require_current(raw)
        if hook is not None:
            prepared.require_uncommitted(raw)
            reservation, grant_seq = hook.authorize_document_commit(raw, prepared)
        mark_operation_started("native")
        _stage_document_creation(db, draft, owner=target.owner, session_id=target.thread_id,
                                 doc_id=target.record_id, ver_id=target.revision, summary="Created by AI")
        db.flush()
        row = raw.execute("""SELECT d.owner, d.session_id, d.title, d.language, d.current_content,
                             d.version_count, v.version_number, v.content, v.source
            FROM main.documents d JOIN main.document_versions v ON v.document_id=d.id
            WHERE d.id=? AND v.id=?""", (target.record_id, target.revision)).fetchone()
        if row != (target.owner, target.thread_id, draft.title, draft.language, draft.content,
                   1, 1, draft.content, "ai"):
            raise ResourceIdentityError("Persisted document differs from the prepared creation")
        content_sha256 = document_content_digest(row[7])
        if hook is not None:
            witness = DocumentCreationWitness(
                reservation.journal_invocation_id, reservation.action_id, action.execution_id,
                grant_seq, reservation.operation_digest, reservation.binding_digest,
                target.owner, target.thread_id, prepared.source_key, prepared.operation_ref.input_sha256,
                target.record_id, target.revision, content_sha256,
            )
            witness.insert(raw)
            if asyncio.current_task().cancelling():
                raise asyncio.CancelledError
        prepared.ownership.check()
        try:
            db.commit()
        except Exception as error:
            raise DocumentCommitUnknown("Document commit acknowledgment unavailable") from error

    from .journal import ResourceCommit, record_resource_commit

    record_resource_commit(ResourceCommit("document", target.owner, target.record_id,
                                          target.revision, draft.title, "create"))
    return CommittedDocumentCreation(prepared, content_sha256, witness)
