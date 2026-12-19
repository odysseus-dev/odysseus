"""Dormant SQLite control store, independent of startup and semantic engines.

All writer connections are caller-owned DBAPI leases (for example
SQLAlchemy Engine.raw_connection), with no surrounding transaction. No
transaction spans a provider/tool call. Recovery can allocate a new attempt
only when the departed attempt never received a body-start grant.
"""
from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
import asyncio
from collections.abc import Callable
import errno
import json
import os
import sqlite3
import threading
from uuid import uuid4
from weakref import WeakSet

from .contracts import (
    Admission, AttemptAttachmentV1, CONTRACT_VERSION, Conflict, Disabled,
    EvidenceError, ExecutionCursor, HEX_ID, OperationReservation, OutcomeUnknown,
    PreparedRequestV1, ResultSaveAcknowledgmentV1, SavedResultUnavailable, SHA256, StaleAttempt,
    canonical_json, digest, text,
)
from ..document_witness import DOCUMENT_CREATION, require_document_witness
from ..journal import dispatch_identity
from .history_identity import has_table, matches_attempt_session, session_incarnation
from .migrations import migrate, verify_schema
from .evidence import DurableEffectReferenceV1, PRESENT, SYNCED, RESULT_PREFIX, effect_result, effect_result_key, reference_dict
from .operation_fence import DispatchFence, entry_payload, grant_payload
from .ownership import LocalDomainOwnership
from .projection import reduce_control_events
from .transaction_guard import TransactionGuard


def _is_storage_health_error(error: BaseException) -> bool:
    """True if error represents storage corruption, disk I/O failure, or out of space."""
    if not isinstance(error, sqlite3.DatabaseError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        primary = code & 0xFF
        if primary in (10, 11, 13, 14, 26):
            return True
    msg = str(error).lower()
    return any(marker in msg for marker in (
        "disk i/o error", "ioerr", "malformed", "corrupt", "database or disk is full",
        "not a database", "cannot open", "readonly", "file is not a database",
    ))


def _is_contention_error(error: BaseException) -> bool:
    """True if error is transient lock contention (SQLITE_BUSY or SQLITE_LOCKED)."""
    if not isinstance(error, sqlite3.DatabaseError):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        primary = code & 0xFF
        if primary in (5, 6):
            return True
    msg = str(error).lower()
    return any(marker in msg for marker in ("database is locked", "busy", "locked"))


@dataclass(frozen=True)
class StorageSettings:
    """Explicit experiment configuration, not application deployment policy."""
    journal_mode: str
    synchronous: str
    busy_timeout_ms: int

    def configure(self, connection):
        if self.journal_mode not in ("WAL", "DELETE") or self.synchronous not in ("FULL", "EXTRA"):
            raise ValueError("Unsupported experiment storage settings")
        if type(self.busy_timeout_ms) is not int or not 0 <= self.busy_timeout_ms <= 30000:
            raise ValueError("Invalid bounded busy timeout")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={self.busy_timeout_ms}")
        mode = connection.execute(f"PRAGMA journal_mode={self.journal_mode}").fetchone()[0]
        connection.execute(f"PRAGMA synchronous={self.synchronous}")
        sync = connection.execute("PRAGMA synchronous").fetchone()[0]
        if (mode.upper() != self.journal_mode or sync != {"FULL": 2, "EXTRA": 3}[self.synchronous]
                or connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1):
            raise Conflict("Effective SQLite settings do not match explicit configuration")


@dataclass(frozen=True, eq=False)
class _Ticket:
    cursor: ExecutionCursor
    authority: object
    session_incarnation: str | None


@dataclass(frozen=True, eq=False)
class _Permit:
    cursor: ExecutionCursor
    ticket: _Ticket
    key: str
    task: asyncio.Task | None = None
    revalidate: Callable[[sqlite3.Connection], bool] | None = None


def principal(authority):
    # Type checks do not authenticate ingress. The actual sealed object must
    # be passed by the trusted caller, and retained by identity in _Ticket.
    from src.agent_runtime.authority import RequestAuthority
    if not isinstance(authority, RequestAuthority):
        raise Conflict("Actual sealed ingress authority required")
    owner = text(authority.owner, "authenticated owner").strip().casefold()
    session = text(authority.session_id, "persisted session")
    if not owner or authority.owner != owner:
        raise Conflict("Noncanonical authenticated owner")
    return owner, session, text(authority.request_id, "authority reference")


def _recovery_principal(request, authority):
    from ..authority import is_internal_tool_request
    from ..invocation import current_invocation

    owner, session, authority_ref = principal(authority)
    user = getattr(request.state, "current_user", None)
    if (is_internal_tool_request(request) or not isinstance(user, str) or user.strip().casefold() != owner
            or authority.inherited or current_invocation() is not None):
        raise Conflict("Explicit authenticated owner recovery request required")
    return owner, session, authority_ref


def _cursor(row):
    return ExecutionCursor(row["logical_execution_id"], row["current_attempt_id"], row["generation"], row["row_revision"])


def _attempt_event_key(key, generation):
    return key if generation == 1 else f"{key}:{generation}"


def _one(connection, sql, args=()):
    cursor = connection.execute(sql, args)
    row = cursor.fetchone()
    return dict(zip((d[0] for d in cursor.description), row)) if row is not None else None


def _retire_connection(lease, raw):
    """Retire an unsafe pool record, with driver close as the DBAPI fallback."""
    try:
        invalidate = getattr(lease, "invalidate", None)
        if invalidate is not None:
            invalidate()
            return
    except BaseException:
        pass
    try:
        raw.close()
    except BaseException:
        pass  # The writer stays poisoned and no acknowledgment can escape.


class ExecutionStore:
    """Explicitly enabled mechanism; importing/constructing makes no writes.

    session_binding(connection, owner, session) must verify the real history
    owner's persisted binding on the same transaction. Connection factories
    must return a fresh exclusive DBAPI lease for the ownership database.

    Trusted callbacks (session binding, revalidate, save write/verify, result
    verification) run inside the one store transaction and must not control it
    (commit, roll back, savepoint, replace). See ``transaction_guard``.
    """

    def __init__(self, connection_factory, *, settings=None, ownership=None,
                 session_binding=None, evidence=None, enabled=False, failpoint=lambda stage: None):
        self.factory, self.settings, self.ownership = connection_factory, settings, ownership
        self.session_binding, self.evidence = session_binding, evidence
        self.enabled, self.failpoint, self.poisoned = enabled, failpoint, False
        self._tickets, self._permits, self._locks = {}, {}, {}
        self._associations = {}
        self._registry_lock = threading.Lock()
        self._inflight = {}
        self._entered_dispatches = {}
        self._abandoned = WeakSet()
        self._guards = {}

    def _check_enabled(self):
        if not self.enabled:
            raise Disabled("B2 candidate is disabled by default")
        if self.poisoned:
            raise OutcomeUnknown("Writer instance blocked after persistence ambiguity; inspect using a new read-only view")
        if self.settings is None or self.ownership is None or self.session_binding is None:
            raise Disabled("Explicit storage, live ownership and session binding adapters required")
        if not isinstance(self.ownership, LocalDomainOwnership):
            raise Conflict("No supported held-domain ownership proof")
        self.ownership.check()

    def _lock(self, execution_id):
        # Every public operation that takes a store mutex reaches it through
        # here. A fork child inherits these mutexes in whatever state a vanished
        # parent thread left them, so process ownership must be rejected before
        # either the registry lock or a per-execution lock is touched. This is
        # a preflight only: transaction-time ownership checks remain, and no
        # lock is replaced or released on the child's behalf.
        self._check_enabled()
        with self._registry_lock:
            return self._locks.setdefault(execution_id, threading.RLock())

    @contextmanager
    def _connection(self):
        self._check_enabled()
        connection = self.factory()
        raw = None
        owned = False
        failed = False
        try:
            # SQLAlchemy raw_connection() returns a pool proxy. Do not accept
            # an ORM Session or a SQLAlchemy Connection with its own tx state.
            raw = getattr(connection, "driver_connection", connection)
            if not isinstance(raw, sqlite3.Connection) or raw.in_transaction:
                raise Conflict("Exclusive SQLite DBAPI connection without caller transaction required")
            mode = getattr(raw, "autocommit", None)
            isolation = raw.isolation_level
            if mode != getattr(sqlite3, "LEGACY_TRANSACTION_CONTROL", None):
                raise Conflict("SQLite legacy transaction control required")
            rows = raw.execute("PRAGMA database_list").fetchall()
            database = next((r[2] for r in rows if r[1] == "main"), "")
            if os.path.realpath(database) != str(self.ownership.database_path):
                raise Conflict("Connection is outside the held persistence domain")
            owned = True
            try:
                self.settings.configure(raw)
            except sqlite3.DatabaseError as error:
                if _is_contention_error(error):
                    failed = True
                    raise OutcomeUnknown("SQLite lock contention during configuration") from error
                if _is_storage_health_error(error):
                    self.poisoned = True
                failed = True
                raise
            yield raw
        except BaseException:
            failed = True
            raise
        finally:
            clean = True
            if owned:
                try:
                    raw.set_authorizer(None)
                    # Python rollback() is a no-op after a denied autocommit
                    # toggle. SQL ROLLBACK also works in PEP 249 mode without
                    # implicitly opening a replacement transaction.
                    if raw.in_transaction:
                        raw.execute("ROLLBACK")
                    # Restore only after rollback: setting isolation_level=None
                    # on an active transaction can itself commit it.
                    if getattr(raw, "autocommit", None) != mode:
                        raw.autocommit = mode
                    if raw.isolation_level != isolation:
                        raw.isolation_level = isolation
                    clean = (not raw.in_transaction
                             and getattr(raw, "autocommit", None) == mode
                             and raw.isolation_level == isolation)
                except BaseException as error:
                    clean = False
                    if _is_storage_health_error(error) or raw.in_transaction:
                        self.poisoned = True
                if not clean and raw.in_transaction:
                    self.poisoned = True
            if not clean:
                _retire_connection(connection, raw)
            try:
                connection.close()
            except BaseException:
                clean = False
                self.poisoned = True
                _retire_connection(connection, raw)
            if not clean and not failed:
                raise OutcomeUnknown("SQLite lease cleanup failed; writer blocked")

    @contextmanager
    def _transaction(self, *, check_evidence=None):
        self._check_enabled()
        with self._connection() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
            except sqlite3.DatabaseError as error:
                if _is_contention_error(error):
                    raise OutcomeUnknown("SQLite lock contention before transaction start; no permission issued") from error
                if _is_storage_health_error(error):
                    self.poisoned = True
                raise OutcomeUnknown("SQLite barrier failed; no permission issued") from error

            guard = None
            try:
                schema_version = connection.execute("PRAGMA schema_version").fetchone()[0]
                if schema_version != getattr(self, "_verified_schema_version", None):
                    verify_schema(connection)
                    self._verified_schema_version = schema_version
                guard = TransactionGuard(connection)
                self._guards[id(connection)] = guard
                yield connection
                # Never acknowledge a transaction that a trusted callback
                # ended, replaced or tried to control. The sentinel is
                # released here so COMMIT closes only this transaction.
                self._require_transaction(guard, keep_sentinel=False)
                self.failpoint("before_commit")
                self.ownership.check()
                if check_evidence is not None:
                    check_evidence()
            except BaseException as error:
                rollback_failed = False
                try:
                    if guard is not None:
                        guard.disarm()
                    if connection.in_transaction:
                        connection.execute("ROLLBACK")
                    if connection.in_transaction:
                        rollback_failed = True
                except BaseException:
                    rollback_failed = True

                if rollback_failed:
                    self.poisoned = True
                    raise

                if _is_storage_health_error(error):
                    self.poisoned = True
                    raise OutcomeUnknown("SQLite storage health failure; writer blocked") from error

                if _is_contention_error(error):
                    raise OutcomeUnknown("SQLite lock contention during transaction; cleanly rolled back") from error

                raise
            finally:
                self._guards.pop(id(connection), None)
                if guard is not None:
                    guard.disarm()
            try:
                connection.execute("COMMIT")
                if connection.in_transaction:
                    self.poisoned = True
                    raise OutcomeUnknown("SQLite COMMIT did not end transaction")
                self.failpoint("after_commit")
                if check_evidence is not None:
                    check_evidence()
            except asyncio.CancelledError:
                self.poisoned = True
                raise
            except BaseException as error:
                if connection.in_transaction and _is_contention_error(error):
                    try:
                        connection.execute("ROLLBACK")
                        if not connection.in_transaction:
                            raise OutcomeUnknown("SQLite lock contention on COMMIT; cleanly rolled back") from error
                    except OutcomeUnknown:
                        raise
                    except BaseException:
                        pass
                self.poisoned = True
                raise OutcomeUnknown("COMMIT acknowledgment unknown; no start permission issued") from error

    def _require_transaction(self, guard, *, keep_sentinel=True):
        problem = guard.problem(keep_sentinel=keep_sentinel)
        if problem is not None:
            self.poisoned = True
            raise OutcomeUnknown(problem)

    @contextmanager
    def _callback(self, connection):
        """Run one trusted callback inside the store-owned transaction.

        The callback may read and write through ``connection`` but must not
        commit, roll back, open savepoints, await, or start producers. A denied
        or successful violation poisons this writer and withholds every
        acknowledgment. Evaluated before the next store statement runs.
        """
        guard = self._guards[id(connection)]
        guard.arm()
        try:
            yield
        except BaseException as error:
            guard.disarm()
            problem = guard.problem()
            if problem is None:
                raise
            self.poisoned = True
            if isinstance(error, Exception):
                raise OutcomeUnknown(problem) from error
            raise
        guard.disarm()
        self._require_transaction(guard)

    def initialize(self):
        with self._connection() as connection:
            try:
                migrate(connection, failpoint=self.failpoint)
            except BaseException:
                self.poisoned = True
                raise

    def _session(self, connection, owner, session, *, unavailable=Conflict):
        with self._callback(connection):
            bound = self.session_binding(connection, owner, session)
        if bound is not True:
            raise unavailable("Session deleted, unavailable or bound to another owner")

    @staticmethod
    def session_is_current(connection, ticket):
        if ticket.session_incarnation is None:
            return True
        owner, session, _ = principal(ticket.authority)
        return session_incarnation(connection, owner, session) == ticket.session_incarnation

    def _current(self, connection, cursor, ticket, *, states=None, progression=False, check_session=False):
        if self._tickets.get(cursor.logical_execution_id) is not ticket or not isinstance(ticket, _Ticket):
            raise StaleAttempt("Live admission capability unavailable")
        if (cursor.logical_execution_id, cursor.attempt_id, cursor.generation) != (
                ticket.cursor.logical_execution_id, ticket.cursor.attempt_id, ticket.cursor.generation):
            raise StaleAttempt("Admission capability is bound to its original attempt")
        owner, session, authority_ref = principal(ticket.authority)
        row = _one(connection, "SELECT * FROM b2_executions WHERE logical_execution_id=?", (cursor.logical_execution_id,))
        if (row is None or _cursor(row) != cursor or row["owner"] != owner or row["session_id"] != session
                or row["contract_version"] != CONTRACT_VERSION or row["schema_version"] != 1):
            raise StaleAttempt("Execution/attempt/generation/revision binding changed")
        attempt = _one(connection, "SELECT * FROM b2_attempts WHERE attempt_id=?", (cursor.attempt_id,))
        if (attempt is None or attempt["logical_execution_id"] != cursor.logical_execution_id
                or attempt["generation"] != cursor.generation
                or attempt["owner_proof_ref"] != self.ownership.check()
                or attempt["executor_pid"] != os.getpid() or attempt["authority_ref"] != authority_ref):
            raise StaleAttempt("Attempt ownership or authority changed")
        if states is not None and row["state"] not in states:
            raise Conflict("Execution state does not admit this transition")
        if progression and row["cancel_requested"]:
            raise Conflict("Cancellation closes new starts")
        if progression or check_session:
            self._session(connection, owner, session, unavailable=SavedResultUnavailable)
            if not self.session_is_current(connection, ticket):
                raise SavedResultUnavailable("Durable session incarnation changed")
        return row

    def _event(self, connection, row, key, kind, payload, *, state=None, cancel=None, actor="executor",
               next_attempt=None):
        text(key, "event key")
        seq = row["event_seq"] + 1
        payload_json = canonical_json(payload)
        attempt_id, generation = row["current_attempt_id"], row["generation"]
        if next_attempt is not None:
            attempt_id, generation = next_attempt, generation + 1
        connection.execute("INSERT INTO b2_events(logical_execution_id,seq,event_key,attempt_id,generation,kind,actor,payload) VALUES (?,?,?,?,?,?,?,?)",
                           (row["logical_execution_id"], seq, key, attempt_id, generation, kind, actor, payload_json))
        changed = connection.execute("""UPDATE b2_executions SET event_seq=?,row_revision=row_revision+1,state=?,cancel_requested=?,
                   current_attempt_id=?,generation=?
                   WHERE logical_execution_id=? AND current_attempt_id=? AND generation=? AND row_revision=?""",
                   (seq, state or row["state"], row["cancel_requested"] if cancel is None else cancel,
                    attempt_id, generation,
                    row["logical_execution_id"], row["current_attempt_id"], row["generation"], row["row_revision"])).rowcount
        if changed != 1:
            raise StaleAttempt("Control event CAS lost")
        row.update(event_seq=seq, row_revision=row["row_revision"] + 1, state=state or row["state"],
                   current_attempt_id=attempt_id, generation=generation)
        return _cursor(row)

    def _require_departed_owner(self, attempt):
        """Require coherent proof and confirmed process exit before recovery.

        The current held lock proves quiescence only for its original inode.
        A replaced lock file can admit a second live executor, so a different
        opaque proof by itself never establishes predecessor termination.
        """
        envelope = self._stored_json(attempt["request_envelope"])
        if (not isinstance(envelope, dict)
                or envelope.get("owner_proof_ref") != attempt["owner_proof_ref"]
                or envelope.get("executor_pid") != attempt["executor_pid"]
                or envelope.get("owner_lock_identity") != list(self.ownership.identity)):
            raise Conflict("Prior executor ownership evidence is missing or inconsistent")
        pid = attempt["executor_pid"]
        if type(pid) is not int or pid <= 0:
            raise Conflict("Prior executor process identity is invalid")
        if pid == os.getpid():
            raise Conflict("Prior executor is still alive")
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        except PermissionError as error:
            raise Conflict("Prior executor liveness is uncertain") from error
        except OSError as error:
            if error.errno == errno.ESRCH:
                return
            raise Conflict("Prior executor liveness is uncertain") from error
        raise Conflict("Prior executor is still alive")

    def _require_domain_quiescence(self, connection):
        # A different opaque proof can also mean a replaced lock inode.
        proof = self.ownership.check()
        active = connection.execute("""
            SELECT a.owner_proof_ref, a.executor_pid, a.request_envelope
            FROM b2_executions e JOIN b2_attempts a ON a.attempt_id=e.current_attempt_id
            WHERE e.state NOT IN ('closed', 'interrupted')
            AND (a.owner_proof_ref != ? OR a.executor_pid != ?)
        """, (proof, os.getpid()))
        for prior_proof, pid, request_envelope in active:
            if prior_proof == proof:
                raise Conflict("Current executor ownership evidence is inconsistent")
            self._require_departed_owner({"owner_proof_ref": prior_proof,
                                           "executor_pid": pid,
                                           "request_envelope": request_envelope})

    def _check_projection(self, connection, row):
        events = connection.execute("""SELECT seq,kind,payload_version,payload FROM b2_events
            WHERE logical_execution_id=? ORDER BY seq""", (row["logical_execution_id"],))
        projection = reduce_control_events((seq, kind, version, self._stored_json(payload))
                                           for seq, kind, version, payload in events)
        if not projection.matches(row):
            raise Conflict("Stored execution differs from its control events")

    def _restart_interruption(self, connection, row):
        return self._event(connection, row, _attempt_event_key("restart_interruption", row["generation"]),
                           "interruption_recorded", {"hazard_ref": "prior_executor_exited", "reason": "restart"},
                           state="interrupted", actor="recovery")

    def admit(self, authority, submission_key, request: PreparedRequestV1, *, ingress_kind="prepared_foreground", contract_version=CONTRACT_VERSION):
        if contract_version != CONTRACT_VERSION:
            raise Conflict("Unsupported invocation contract")
        owner, session, authority_ref = principal(authority)
        text(submission_key, "submission key")
        text(ingress_kind, "ingress kind")
        envelope = {"owner": owner, "session_id": session, "ingress_kind": ingress_kind, "prepared": request.envelope()}
        request_digest = digest(envelope)
        created = False
        with self._transaction() as connection:
            self._session(connection, owner, session)
            incarnation = session_incarnation(connection, owner, session)
            if incarnation is None and has_table(connection, "sessions"):
                raise Conflict("Authoritative session incarnation unavailable")
            self._require_domain_quiescence(connection)
            # Reconcile unclosed executions only after predecessor death is
            # established. Missing evidence leaves the transaction unchanged.
            orphans = connection.execute("""
                SELECT e.logical_execution_id, e.event_seq, e.row_revision, e.state, e.cancel_requested,
                       e.current_attempt_id, e.generation, a.request_envelope
                FROM b2_executions e
                JOIN b2_attempts a ON a.attempt_id = e.current_attempt_id
                WHERE e.owner=? AND e.session_id=? AND e.state NOT IN ('closed', 'interrupted', 'blocked')
                AND a.owner_proof_ref != ?
                ORDER BY e.logical_execution_id
            """, (owner, session, self.ownership.check())).fetchall()
            for orphan in orphans:
                eid, eseq, erev, estate, ecancel, eatt, egen, request_envelope = orphan
                if not matches_attempt_session(connection, owner, session, request_envelope):
                    # Session ID reuse must neither recover the old turn nor
                    # prevent a fresh submission in the current incarnation.
                    continue
                orphan_row = {
                    "logical_execution_id": eid,
                    "event_seq": eseq,
                    "row_revision": erev,
                    "state": estate,
                    "cancel_requested": ecancel,
                    "current_attempt_id": eatt,
                    "generation": egen,
                }
                self._check_projection(connection, orphan_row)
                self._restart_interruption(connection, orphan_row)

            row = _one(connection, "SELECT * FROM b2_executions WHERE owner=? AND ingress_kind=? AND submission_key=?", (owner, ingress_kind, submission_key))
            if row is not None:
                if row["request_digest"] != request_digest or row["session_id"] != session:
                    raise Conflict("Submission key already binds a different request")
                attempt = _one(connection, "SELECT request_envelope FROM b2_attempts WHERE attempt_id=?",
                               (row["current_attempt_id"],))
                if attempt is None or not matches_attempt_session(connection, owner, session, attempt["request_envelope"]):
                    raise Conflict("Submission key belongs to a different session incarnation")
                cursor = _cursor(row)
            else:
                execution_id, attempt_id = uuid4().hex, uuid4().hex
                connection.execute("""INSERT INTO b2_executions(logical_execution_id,owner,session_id,ingress_kind,
                                   submission_key,request_digest,current_attempt_id) VALUES (?,?,?,?,?,?,?)""",
                                   (execution_id, owner, session, ingress_kind, submission_key, request_digest, attempt_id))
                connection.execute("""INSERT INTO b2_attempts(attempt_id,logical_execution_id,generation,owner_proof_ref,
                                   executor_pid,authority_ref,request_envelope) VALUES (?,?,1,?,?,?,?)""",
                                   (attempt_id, execution_id, self.ownership.check(), os.getpid(), authority_ref,
                                    canonical_json({**envelope, "session_incarnation": incarnation,
                                                    "owner_proof_ref": self.ownership.check(),
                                                    "executor_pid": os.getpid(),
                                                    "owner_lock_identity": list(self.ownership.identity)})))
                row = _one(connection, "SELECT * FROM b2_executions WHERE logical_execution_id=?", (execution_id,))
                self._event(connection, row, "admission", "execution_admitted", {"request_digest": request_digest})
                cursor = self._event(connection, row, "attempt:1", "attempt_allocated", {"attempt_id": attempt_id})
                created = True
        # Never issue an attach capability from duplicate or ambiguous commit.
        ticket = _Ticket(cursor, authority, incarnation) if created else None
        if created:
            self._tickets[cursor.logical_execution_id] = ticket
        return Admission(cursor, created, ticket)

    def attach_attempt(self, cursor, ticket, invocation, *, contract_version=CONTRACT_VERSION):
        if contract_version != CONTRACT_VERSION:
            raise Conflict("Unsupported attachment contract")
        if not isinstance(ticket, _Ticket) or invocation.authority is not ticket.authority:
            raise Conflict("Invocation must retain the actual admission authority")
        journal = invocation.journal
        if (journal.parent_run_id is not None or not HEX_ID.fullmatch(journal.run_id)
                or journal.effects is None or not HEX_ID.fullmatch(journal.effects.run_id)):
            raise Conflict("Only an explicit initial journal/lineage is supported")
        attachment = AttemptAttachmentV1(cursor.logical_execution_id, cursor.attempt_id, cursor.generation,
                        journal.run_id, journal.parent_run_id, journal.effects.run_id,
                        self.ownership.check(), ticket.authority.request_id)
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"admitted", "attached"}, progression=True)
            existing = _one(connection, "SELECT * FROM b2_journals WHERE journal_invocation_id=?", (journal.run_id,))
            if existing is not None:
                if existing != asdict(attachment):
                    raise Conflict("Immutable journal attachment conflict")
                updated = cursor
            else:
                attempt = _one(connection, "SELECT initial_journal_invocation_id FROM b2_attempts WHERE attempt_id=?", (cursor.attempt_id,))
                if attempt["initial_journal_invocation_id"] is not None:
                    raise Conflict("Initial journal already attached")
                self._require_fresh_recovery_root(connection, attachment)
                columns = tuple(asdict(attachment))
                connection.execute(f"INSERT INTO b2_journals({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", tuple(asdict(attachment).values()))
                connection.execute("UPDATE b2_attempts SET initial_journal_invocation_id=? WHERE attempt_id=?", (journal.run_id, cursor.attempt_id))
                updated = self._event(connection, row, _attempt_event_key("initial_attachment", cursor.generation),
                                      "invocation_attached", asdict(attachment), state="attached")
        self._associations[ticket] = attachment
        return updated, attachment

    @staticmethod
    def _require_fresh_recovery_root(connection, attachment):
        if attachment.generation > 1 and connection.execute(
                "SELECT 1 FROM b2_journals WHERE root_effect_log_id=? LIMIT 1",
                (attachment.root_effect_log_id,)).fetchone():
            raise Conflict("Recovery requires a fresh journal and effect root")

    def _attached(self, connection, cursor, ticket, attachment):
        if self._associations.get(ticket) is not attachment:
            raise Conflict("Attachment description is not this live association")
        stored = _one(connection, "SELECT * FROM b2_journals WHERE journal_invocation_id=?", (attachment.journal_invocation_id,))
        if stored != asdict(attachment) or (attachment.logical_execution_id, attachment.attempt_id, attachment.generation) != (cursor.logical_execution_id, cursor.attempt_id, cursor.generation):
            raise StaleAttempt("Attachment mismatch")

    @contextmanager
    def inspect_context_execution(self, cursor, ticket, attachment, prepared):
        """Read sources under the active, tracked, prepared execution fence."""
        with self.inspect_snapshot() as connection:
            # _current invokes the configured session binding via _callback.
            # Use its usual transaction-control fence on this read lease too.
            guard = TransactionGuard(connection)
            self._guards[id(connection)] = guard
            try:
                self._current(connection, cursor, ticket, states={"active"},
                              progression=True, check_session=True)
                self._require_transaction(guard, keep_sentinel=False)
            finally:
                self._guards.pop(id(connection))
                guard.disarm()
            self._attached(connection, cursor, ticket, attachment)
            if not ticket.session_incarnation:
                raise Conflict("Tracked execution incarnation required")
            attempt = _one(connection, """SELECT request_envelope FROM main.b2_attempts
                WHERE attempt_id=?""", (cursor.attempt_id,))
            envelope = self._stored_json(attempt["request_envelope"])
            if (not isinstance(envelope, dict) or envelope.get("ingress_kind") != "prepared_foreground"
                    or envelope.get("prepared") != prepared.envelope()
                    or envelope.get("session_incarnation") != ticket.session_incarnation):
                raise Conflict("Active execution does not bind the prepared request")
            yield connection

    def grant_invocation_start(self, cursor, ticket, attachment):
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"attached"}, progression=True)
            self._attached(connection, cursor, ticket, attachment)
            if _one(connection, "SELECT body_start_seq FROM b2_attempts WHERE attempt_id=?", (cursor.attempt_id,))["body_start_seq"] is not None:
                raise Conflict("Initial body start already granted")
            updated = self._event(connection, row, _attempt_event_key("initial_body_start", cursor.generation),
                                  "invocation_start_granted", {}, state="active")
            connection.execute("UPDATE b2_attempts SET body_start_seq=? WHERE attempt_id=?", (row["event_seq"], cursor.attempt_id))
        permit = _Permit(updated, ticket, "invocation")
        self._permits[id(permit)] = permit
        return updated, permit

    def attach_and_start(self, cursor, ticket, invocation, *, contract_version=CONTRACT_VERSION):
        """Coalesced commit for invocation attachment and start permit grant.

        Emits invocation_attached and invocation_start_granted in one SQLite transaction.
        """
        if contract_version != CONTRACT_VERSION:
            raise Conflict("Unsupported attachment contract")
        if not isinstance(ticket, _Ticket) or invocation.authority is not ticket.authority:
            raise Conflict("Invocation must retain the actual admission authority")
        journal = invocation.journal
        if (journal.parent_run_id is not None or not HEX_ID.fullmatch(journal.run_id)
                or journal.effects is None or not HEX_ID.fullmatch(journal.effects.run_id)):
            raise Conflict("Only an explicit initial journal/lineage is supported")
        attachment = AttemptAttachmentV1(cursor.logical_execution_id, cursor.attempt_id, cursor.generation,
                        journal.run_id, journal.parent_run_id, journal.effects.run_id,
                        self.ownership.check(), ticket.authority.request_id)
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"admitted", "attached"}, progression=True)
            existing = _one(connection, "SELECT * FROM b2_journals WHERE journal_invocation_id=?", (journal.run_id,))
            if existing is not None:
                if existing != asdict(attachment):
                    raise Conflict("Immutable journal attachment conflict")
            else:
                attempt = _one(connection, "SELECT initial_journal_invocation_id FROM b2_attempts WHERE attempt_id=?", (cursor.attempt_id,))
                if attempt["initial_journal_invocation_id"] is not None:
                    raise Conflict("Initial journal already attached")
                self._require_fresh_recovery_root(connection, attachment)
                columns = tuple(asdict(attachment))
                connection.execute(f"INSERT INTO b2_journals({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", tuple(asdict(attachment).values()))
                connection.execute("UPDATE b2_attempts SET initial_journal_invocation_id=? WHERE attempt_id=?", (journal.run_id, cursor.attempt_id))
                self._event(connection, row, _attempt_event_key("initial_attachment", cursor.generation),
                            "invocation_attached", asdict(attachment), state="attached")

            if _one(connection, "SELECT body_start_seq FROM b2_attempts WHERE attempt_id=?", (cursor.attempt_id,))["body_start_seq"] is not None:
                raise Conflict("Initial body start already granted")
            updated = self._event(connection, row, _attempt_event_key("initial_body_start", cursor.generation),
                                  "invocation_start_granted", {}, state="active")
            connection.execute("UPDATE b2_attempts SET body_start_seq=? WHERE attempt_id=?", (row["event_seq"], cursor.attempt_id))

        self._associations[ticket] = attachment
        permit = _Permit(updated, ticket, "invocation")
        self._permits[id(permit)] = permit
        return updated, attachment, permit

    @contextmanager
    def enter(self, permit):
        """Consume a newly acknowledged permit, register cleanup ownership.

        The real consuming task must keep this context through its own cleanup.
        Replayed or copied permit values never enter. No successor API exists.
        """
        if not isinstance(permit, _Permit):
            raise Conflict("One-use live start permit unavailable")
        execution_id = permit.cursor.logical_execution_id
        lock = self._lock(execution_id)
        with lock:
            if (self._permits.get(id(permit)) is not permit
                    or (permit.task is not None and self._dispatch_task() is not permit.task)):
                raise Conflict("One-use live start permit unavailable")
            entered_cursor = None
            with self._transaction() as connection:
                row = self._current(connection, permit.cursor, permit.ticket, states={"active"}, progression=True)
                if permit.key != "invocation":
                    attachment = self._associations.get(permit.ticket)
                    self._attached(connection, permit.cursor, permit.ticket, attachment)
                    operation = _one(connection, """SELECT * FROM b2_operations
                        WHERE journal_invocation_id=? AND action_id=?""",
                        (attachment.journal_invocation_id, permit.key))
                    if (operation is None or operation["grant_seq"] != permit.cursor.row_revision
                            or operation["evidence_refs"] is not None or operation["entry_seq"] is not None):
                        raise Conflict("Dispatch permit does not identify an unentered durable grant")
                    if (operation["dispatch_fence"] is None) != (permit.revalidate is None):
                        raise Conflict("Exact live native grant fence unavailable")
                    if permit.revalidate is not None:
                        self._require_fence_event(connection, attachment, operation, "grant")
                        with self._callback(connection):
                            admitted = permit.revalidate(connection)
                        if admitted is not True:
                            raise Conflict("Current exact operation/resource admission refused")
                        entered_cursor = self._event(
                            connection, row, "entry:" + permit.key, "dispatch_entered",
                            entry_payload(permit.key, operation["grant_seq"]),
                        )
                        connection.execute("""UPDATE b2_operations SET entry_seq=?
                            WHERE journal_invocation_id=? AND action_id=?""",
                            (row["event_seq"], attachment.journal_invocation_id, permit.key))
            del self._permits[id(permit)]
            self._inflight.setdefault(execution_id, set()).add(id(permit))
            if permit.key != "invocation":
                self._entered_dispatches[execution_id, permit.key] = permit
        try:
            yield entered_cursor
        finally:
            with lock:
                active = self._inflight[execution_id]
                active.remove(id(permit))
                if not active:
                    del self._inflight[execution_id]

    def prepare_operation(self, cursor, ticket, attachment, reservation: OperationReservation):
        if (reservation.journal_invocation_id != attachment.journal_invocation_id
                or reservation.logical_step_ref != reservation.action_id
                or not reservation.action_id.startswith(attachment.journal_invocation_id + ":action:")
                or not SHA256.fullmatch(reservation.operation_digest) or not SHA256.fullmatch(reservation.binding_digest)
                or reservation.evidence_disposition not in ("required_claim", "classified_read")):
            raise Conflict("Operation must reference exact server-owned action and admitted binding digests")
        native = DOCUMENT_CREATION in (reservation.resource_keys or ())
        if native != (reservation.conflict_keys is not None):
            raise Conflict("Qualified native dispatch requires exact write conflicts")
        if native and (len(reservation.conflict_keys) != 2
                       or reservation.resource_keys != (DOCUMENT_CREATION, reservation.conflict_keys[0])
                       or not reservation.conflict_keys[1].startswith("document-create:")):
            raise Conflict("Native document write conflicts are invalid")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"active"}, progression=True)
            self._attached(connection, cursor, ticket, attachment)
            prior = _one(connection, "SELECT * FROM b2_operations WHERE journal_invocation_id=? AND action_id=?",
                         (reservation.journal_invocation_id, reservation.action_id))
            if prior is not None:
                self._check_reservation(prior, reservation)
                self._require_prepared_conflicts(connection, cursor, reservation)
                return cursor
            if connection.execute("""SELECT 1 FROM b2_operations WHERE journal_invocation_id=?
                AND grant_seq IS NOT NULL AND evidence_refs IS NULL LIMIT 1""", (attachment.journal_invocation_id,)).fetchone():
                raise Conflict("Prior granted operation is unresolved; no blind progression/replay")
            columns = ["journal_invocation_id", "action_id", "logical_step_ref", "operation_digest", "binding_digest", "evidence_disposition"]
            values = [reservation.journal_invocation_id, reservation.action_id, reservation.logical_step_ref, reservation.operation_digest, reservation.binding_digest, reservation.evidence_disposition]
            if reservation.resource_keys is not None:
                columns.append("resource_keys")
                values.append(canonical_json(list(reservation.resource_keys)))
            connection.execute(f"INSERT INTO b2_operations({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})", tuple(values))
            payload = asdict(reservation)
            if reservation.conflict_keys is None:
                del payload["conflict_keys"]
            else:
                payload["conflict_keys"] = list(reservation.conflict_keys)
            if reservation.resource_keys is not None:
                payload["resource_keys"] = list(reservation.resource_keys)
            return self._event(connection, row, "prepare:" + reservation.action_id, "operation_prepared", payload)

    def _require_prepared_conflicts(self, connection, cursor, reservation):
        if reservation.conflict_keys is not None:
            prepared = _one(connection, """SELECT payload FROM b2_events
                WHERE logical_execution_id=? AND attempt_id=? AND generation=?
                AND event_key=? AND kind='operation_prepared'""",
                (cursor.logical_execution_id, cursor.attempt_id, cursor.generation,
                 "prepare:" + reservation.action_id))
            if (prepared is None or self._stored_json(prepared["payload"]).get("conflict_keys")
                    != list(reservation.conflict_keys)):
                raise Conflict("Exact prepared write conflicts unavailable")

    def _require_fence_event(self, connection, attachment, operation, phase):
        action_id, grant = operation["action_id"], operation["grant_seq"]
        if phase == "grant":
            kind, seq = "dispatch_granted", grant
            payload = grant_payload(action_id, self._stored_json(operation["claim_ref"]),
                                    operation["evidence_disposition"], operation["dispatch_fence"])
        else:
            kind, seq = "dispatch_entered", operation["entry_seq"]
            payload = entry_payload(action_id, grant)
            if type(seq) is not int or seq <= grant:
                raise Conflict("No durable operation entry")
        event = _one(connection, """SELECT payload FROM b2_events WHERE logical_execution_id=?
            AND attempt_id=? AND generation=? AND seq=? AND kind=? AND event_key=? AND actor='executor'""",
            (attachment.logical_execution_id, attachment.attempt_id, attachment.generation,
             seq, kind, phase + ":" + action_id))
        if event is None or event["payload"] != canonical_json(payload):
            raise EvidenceError("Durable operation fence differs from its control event")

    @staticmethod
    def _dispatch_task():
        try:
            task = asyncio.current_task()
        except RuntimeError:
            task = None
        if task is None:
            raise Conflict("Qualified dispatch requires its exact owning task")
        return task

    def _require_disjoint_fence(self, connection, fence):
        # BEGIN IMMEDIATE serializes this domain check with grant and resolution.
        # Interrupted and historical grants remain in the conflict inventory.
        unresolved = connection.execute("""SELECT o.dispatch_fence, e.payload FROM b2_operations o
            JOIN b2_journals j USING (journal_invocation_id)
            LEFT JOIN b2_events e ON e.logical_execution_id=j.logical_execution_id
              AND e.attempt_id=j.attempt_id AND e.generation=j.generation
              AND e.seq=o.grant_seq AND e.event_key='grant:' || o.action_id
              AND e.kind='dispatch_granted'
            WHERE o.grant_seq IS NOT NULL AND o.evidence_refs IS NULL""")
        requested = set(fence.conflict_keys)
        for encoded, payload in unresolved:
            if encoded is None:
                raise Conflict("Unresolved durable operation conflict with unknown scope")
            prior = DispatchFence.decode(encoded)
            if payload is None or self._stored_json(payload).get("fence") != self._stored_json(encoded):
                raise EvidenceError("Unresolved durable operation conflict evidence disagrees")
            if not requested.isdisjoint(prior.conflict_keys):
                raise Conflict("Unresolved durable operation conflict")

    def _operation(self, connection, reservation):
        operation = _one(connection, "SELECT * FROM b2_operations WHERE journal_invocation_id=? AND action_id=?",
                         (reservation.journal_invocation_id, reservation.action_id))
        self._check_reservation(operation, reservation)
        return operation

    @staticmethod
    def _check_reservation(operation, reservation):
        keys = (None if reservation.resource_keys is None
                else canonical_json(list(reservation.resource_keys)))
        if operation is None or operation["resource_keys"] != keys:
            raise Conflict("Exact operation reservation unavailable")
        for k in ("journal_invocation_id", "action_id", "logical_step_ref", "operation_digest", "binding_digest", "evidence_disposition"):
            if operation[k] != getattr(reservation, k):
                raise Conflict("Exact operation reservation unavailable")

    @staticmethod
    def _require_reference(reference, available):
        if reference.sync_disposition != SYNCED or replace(reference, sync_disposition=PRESENT) not in available:
            raise EvidenceError("Referenced prefix/record identity changed or disappeared")

    def _evidence_view(self, root_id, *, allow_missing=False):
        if self.evidence is None:
            return nullcontext((None, None))
        if self.evidence.directory != self.ownership.path.parent:
            raise EvidenceError("Evidence outside the held control domain")
        return self.evidence.locked_view(root_id, allow_missing=allow_missing)

    @staticmethod
    def _stored_reference(encoded):
        try:
            return DurableEffectReferenceV1(**encoded)
        except (ValueError, TypeError) as error:
            raise EvidenceError("Invalid persisted evidence reference") from error

    @staticmethod
    def _stored_json(encoded):
        try:
            return json.loads(encoded)
        except (ValueError, TypeError) as error:
            raise EvidenceError("Invalid persisted evidence reference encoding") from error

    def _check_settlement(self, view, claim, refs, attachment, action_id, dispatch_id):
        from src.agent_runtime.effects import ExecutionOutcome

        if (claim.root_effect_log_id, claim.claim_journal_invocation_id, claim.action_id, claim.record_kind) != (
                attachment.root_effect_log_id, attachment.journal_invocation_id, action_id, "claim"):
            raise EvidenceError("Persisted claim does not identify the granted operation")
        outcome = view.history.latest_outcome(claim.effect_id)
        if outcome is None:
            raise Conflict("Producer has no canonical terminal outcome")
        if (view.history.claim(claim.effect_id).external
                or outcome.execution not in (ExecutionOutcome.REPORTED_SUCCESS, ExecutionOutcome.FAILED)):
            raise Conflict("Entered effect outcome remains unresolved")
        outcomes = [ref for ref in refs if ref.record_kind == "outcome"]
        if (len(outcomes) != 1 or outcomes[0].effect_id != claim.effect_id
                or outcomes[0].sequence != outcome.sequence):
            raise Conflict("Settlement does not identify the exact granted effect outcome")
        if dispatch_id is not None and outcomes[0].action_dispatch_id != dispatch_id:
            raise Conflict("Actual dispatch identity mismatch")
        for ref in refs:
            if ref.record_kind == "observation":
                if ref.source_action_id != action_id or ref.action_dispatch_id != outcomes[0].action_dispatch_id:
                    raise Conflict("Observation does not identify the exact producer")
            elif ref.record_kind != "outcome":
                raise Conflict("Settlement requires outcomes/observations")

    def grant_dispatch(self, cursor, ticket, attachment, reservation, *, claim=None, revalidate):
        """One-use grant after real Gate08/claim barriers. Never consumes approval.

        revalidate is the exact producer owner's current-policy/resource check.
        The native document owner also receives the active writer transaction
        so it can check persisted source and target currentness under the lock.
        """
        if reservation.evidence_disposition == "required_claim":
            if claim is None or self.evidence is None:
                raise Conflict("Required durable claim acknowledgment unavailable")
            self.evidence.require_acknowledgment(claim)
            if (claim.root_effect_log_id, claim.claim_journal_invocation_id, claim.action_id, claim.record_kind) != (
                    attachment.root_effect_log_id, attachment.journal_invocation_id, reservation.action_id, "claim"):
                raise Conflict("Claim does not identify the exact reserved operation")
        elif claim is not None:
            raise Conflict("Classified read must use its explicit no-claim disposition")

        native = DOCUMENT_CREATION in (reservation.resource_keys or ())
        if native != (reservation.conflict_keys is not None):
            raise Conflict("Qualified native dispatch requires exact write conflicts")
        task = self._dispatch_task() if native else None

        def validate(connection):
            if native:
                return revalidate(reservation, connection)
            return revalidate(reservation)

        claim_payload = reference_dict(claim) if claim is not None else None
        lease = self._evidence_view(attachment.root_effect_log_id) if claim is not None else nullcontext((None, None))
        with self._lock(cursor.logical_execution_id), lease as (view, check):
            if claim is not None:
                self._require_reference(claim, view.references)
                if view.history.latest_outcome(claim.effect_id) is not None:
                    raise Conflict("Claim already has an outcome; producer entry refused")
                if reservation.resource_keys is not None:
                    operation_ref = view.history.claim(claim.effect_id).operation
                    if (operation_ref.request_id != attachment.authority_ref
                            or digest(operation_ref.to_dict()) != reservation.operation_digest):
                        raise Conflict("Claim differs from the exact admitted request and operation")
            with self._transaction(check_evidence=check) as connection:
                row = self._current(connection, cursor, ticket, states={"active"}, progression=True)
                self._attached(connection, cursor, ticket, attachment)
                operation = self._operation(connection, reservation)
                if operation["grant_seq"] is not None:
                    raise Conflict("Dispatch already granted; lookup cannot reissue a permit")
                if connection.execute("""SELECT 1 FROM b2_operations WHERE journal_invocation_id=?
                    AND grant_seq IS NOT NULL AND evidence_refs IS NULL LIMIT 1""", (attachment.journal_invocation_id,)).fetchone():
                    raise Conflict("Prior granted operation remains unresolved")
                with self._callback(connection):
                    admitted = validate(connection)
                if admitted is not True:
                    raise Conflict("Current exact operation/resource admission refused")
                encoded_fence = None
                if reservation.conflict_keys is not None:
                    self._require_prepared_conflicts(connection, cursor, reservation)
                    fence = DispatchFence(DOCUMENT_CREATION, ticket.authority.project_id, reservation.conflict_keys)
                    self._require_disjoint_fence(connection, fence)
                    encoded_fence = fence.encode()
                updated = self._event(
                    connection, row, "grant:" + reservation.action_id, "dispatch_granted",
                    grant_payload(reservation.action_id, claim_payload, reservation.evidence_disposition, encoded_fence),
                )
                connection.execute("""UPDATE b2_operations SET grant_seq=?,claim_ref=?,dispatch_fence=?
                    WHERE journal_invocation_id=? AND action_id=?""",
                    (row["event_seq"], canonical_json(claim_payload) if claim_payload else None, encoded_fence,
                     reservation.journal_invocation_id, reservation.action_id))
            permit = _Permit(updated, ticket, reservation.action_id, task, validate if native else None)
            self._permits[id(permit)] = permit
        return updated, permit

    def require_entered_dispatch(self, connection, cursor, ticket, attachment, reservation, permit, claim):
        """Check an entered grant inside the native resource owner's writer transaction."""
        self._check_enabled()
        execution_id = cursor.logical_execution_id
        if (not connection.in_transaction or permit is None
                or self._entered_dispatches.get((execution_id, reservation.action_id)) is not permit
                or id(permit) not in self._inflight.get(execution_id, ())
                or permit.ticket is not ticket or permit.task is not self._dispatch_task()
                or permit.key != reservation.action_id):
            raise Conflict("Exact entered dispatch grant required")
        # The native writer already holds BEGIN IMMEDIATE. Taking the store's
        # Python lock here would invert lock order with cancellation.
        row = self._current(connection, cursor, ticket, states={"active"})
        if row["cancel_requested"]:
            raise Conflict("Cancellation closes native producer entry")
        if not self.session_is_current(connection, ticket):
            raise Conflict("Durable session incarnation changed")
        self._attached(connection, cursor, ticket, attachment)
        operation = self._operation(connection, reservation)
        fence = DispatchFence(DOCUMENT_CREATION, ticket.authority.project_id, reservation.conflict_keys)
        if (operation["grant_seq"] != permit.cursor.row_revision or operation["evidence_refs"] is not None
                or operation["dispatch_fence"] != fence.encode()
                or operation["claim_ref"] != canonical_json(reference_dict(claim))):
            raise Conflict("Native producer grant is no longer current")
        self._require_fence_event(connection, attachment, operation, "grant")
        self._require_fence_event(connection, attachment, operation, "entry")
        return operation["grant_seq"]

    def link_evidence(self, cursor, ticket, attachment, reservation, *, references=(), result_ref,
                      read_receipt_ref=None, action_dispatch_id=None):
        """Link acknowledged canonical bytes/results; never turn a return into success."""
        text(result_ref, "usable operation result reference")
        if action_dispatch_id is not None:
            text(action_dispatch_id, "actual dispatch identity")
        refs = tuple(references)
        required_claim = reservation.evidence_disposition == "required_claim"
        if required_claim:
            if self.evidence is None:
                raise Conflict("Strict evidence adapter unavailable")
            for ref in refs:
                self.evidence.require_acknowledgment(ref)
        else:
            text(read_receipt_ref, "actual classified-read receipt")
            if refs:
                raise Conflict("No-claim read settlement must use actual read receipt")

        payload = {"action_id": reservation.action_id, "references": [reference_dict(r) for r in refs],
                   "result_ref": result_ref, "read_receipt_ref": read_receipt_ref,
                   "action_dispatch_id": action_dispatch_id}
        lease = self._evidence_view(attachment.root_effect_log_id) if required_claim else nullcontext((None, None))
        execution_id = cursor.logical_execution_id
        with self._lock(execution_id), lease as (view, check):
            available = set(view.references) if view is not None else ()
            for ref in refs:
                self._require_reference(ref, available)
            with self._transaction(check_evidence=check) as connection:
                row = self._current(connection, cursor, ticket, states={"active", "finalizing"})
                self._attached(connection, cursor, ticket, attachment)
                operation = self._operation(connection, reservation)
                if operation["grant_seq"] is None:
                    raise Conflict("No dispatched operation to settle")
                if operation["evidence_refs"] is not None:
                    old = _one(connection, "SELECT payload FROM b2_events WHERE logical_execution_id=? AND event_key=?",
                               (execution_id, "evidence:" + reservation.action_id))
                    if old is None:
                        raise Conflict("Operation is already resolved without a settlement")
                    if old["payload"] != canonical_json(payload):
                        raise Conflict("Immutable operation settlement changed")
                else:
                    entered = self._entered_dispatches.get((execution_id, reservation.action_id))
                    if entered is None:
                        raise Conflict("Dispatch permit has no acknowledged producer entry")
                    if id(entered) in self._inflight.get(execution_id, ()):
                        raise Conflict("Dispatch cleanup remains owned by its producer")

                if operation["dispatch_fence"] is not None:
                    self._require_fence_event(connection, attachment, operation, "grant")
                    self._require_fence_event(connection, attachment, operation, "entry")

                if action_dispatch_id != dispatch_identity(reservation.action_id):
                    raise Conflict("Exact actual dispatch identity required")
                if required_claim:
                    claim = self._stored_reference(self._stored_json(operation["claim_ref"]))
                    self._require_reference(claim, available)
                    self._check_settlement(view, claim, refs, attachment, reservation.action_id, action_dispatch_id)
                    if reservation.resource_keys is not None:
                        # Qualified operations need a result backed by the same canonical JSONL.
                        outcome = view.history.latest_outcome(claim.effect_id)
                        verified = effect_result(view, effect_id=claim.effect_id, action_id=reservation.action_id,
                                                 dispatch_id=action_dispatch_id, outcome_sequence=outcome.sequence)
                        if verified.result_ref != effect_result_key(refs):
                            raise Conflict("Exact verified effect result required")
                        if DOCUMENT_CREATION in reservation.resource_keys:
                            witness = require_document_witness(
                                connection, view, view.history.claim(claim.effect_id), refs, reservation.resource_keys)
                            expected_result = witness.reference
                        else:
                            expected_result = verified.result_ref
                        if expected_result != result_ref:
                            raise Conflict("Exact authoritative result reference required")
                elif reservation.resource_keys is not None:
                    raise Conflict("Authoritative classified-read result source unavailable")
                if operation["evidence_refs"] is not None:
                    return cursor

                connection.execute("UPDATE b2_operations SET evidence_refs=?,result_ref=?,read_receipt_ref=?,action_dispatch_id=? WHERE journal_invocation_id=? AND action_id=?",
                                   (canonical_json(payload["references"]), result_ref, read_receipt_ref, action_dispatch_id,
                                    reservation.journal_invocation_id, reservation.action_id))
                updated = self._event(connection, row, "evidence:" + reservation.action_id, "evidence_linked", payload)
            del self._entered_dispatches[execution_id, reservation.action_id]
        return updated

    def cancel(self, cursor, ticket, *, reason_ref):
        text(reason_ref, "cancellation reason reference")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"admitted", "attached", "active", "finalizing"})
            if row["cancel_requested"]:
                return cursor
            return self._event(connection, row, "cancel", "cancel_requested", {"reason_ref": reason_ref}, cancel=1)

    def milestone(self, cursor, ticket, kind, *, reference):
        if kind not in {"producer_finished", "stream_drained", "cleanup_settled"}:
            raise ValueError("Unsupported terminal milestone")
        text(reference, "milestone reference")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"active", "finalizing"})
            old = _one(connection, "SELECT payload FROM b2_events WHERE logical_execution_id=? AND event_key=?", (cursor.logical_execution_id, kind))
            payload = {"reference": reference}
            if old:
                if old["payload"] != canonical_json(payload):
                    raise Conflict("Milestone acknowledgment changed")
                return cursor
            if kind == "cleanup_settled" and self._inflight.get(cursor.logical_execution_id):
                raise Conflict("Cleanup remains owned by an active body")
            return self._event(connection, row, kind, kind, payload, state="finalizing")

    def save_in_transaction(self, cursor, ticket, *, result_key, payload_digest, write, verify):
        """History-owner callback, same SQLite transaction, no cache publication.

        write(conn, result_key) -> committed row/reference; verify(conn, ref,
        owner, session, digest) -> True verifies actual row/payload and uploads.
        The history owner must implement both. This is not a second history
        writer and never calls legacy add_message or accepts a caller ack.
        """
        text(result_key, "idempotent result key")
        if not SHA256.fullmatch(payload_digest):
            raise ValueError("Result payload requires exact digest")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"active", "finalizing"}, check_session=True)
            prior = _one(connection, "SELECT * FROM b2_result_saves WHERE logical_execution_id=?", (cursor.logical_execution_id,))
            if prior:
                if (prior["result_key"], prior["payload_digest"]) != (result_key, payload_digest):
                    raise Conflict("Idempotent save meaning changed")
                with self._callback(connection):
                    verified = verify(connection, prior["committed_ref"], row["owner"], row["session_id"], payload_digest)
                if verified is not True:
                    raise SavedResultUnavailable("Saved result unavailable or changed")
                ack = ResultSaveAcknowledgmentV1(**prior)
                updated = cursor
            else:
                with self._callback(connection):
                    written = write(connection, result_key)
                ref = text(written, "committed result reference")
                with self._callback(connection):
                    verified = verify(connection, ref, row["owner"], row["session_id"], payload_digest)
                if verified is not True:
                    raise Conflict("Save callback did not establish exact owned result")
                payload = {"result_key": result_key, "payload_digest": payload_digest, "committed_ref": ref}
                updated = self._event(connection, row, "result_save", "result_saved", payload, state="finalizing")
                ack = ResultSaveAcknowledgmentV1(cursor.logical_execution_id, row["owner"], row["session_id"], result_key, payload_digest, ref, row["event_seq"])
                connection.execute("INSERT INTO b2_result_saves VALUES (?,?,?,?,?,?,?)", tuple(asdict(ack).values()))
        return updated, ack

    def finalize(self, cursor, ticket, attachment, *, decision, decision_ref, verify_result):
        """Close control milestones, preserving the existing semantic decision.

        Closing truthfully permits semantic failure/unverified results. The
        existing CompletionDecision and JSONL reducers retain effect truth.
        """
        from src.agent_evidence import CompletionDecision
        if not isinstance(decision, CompletionDecision):
            raise Conflict("Canonical CompletionDecision required")
        text(decision_ref, "canonical decision reference")
        # Content-free event payload: decision status, can_complete flag, and digest only (excludes free text reason/paths)
        payload = {
            "decision_ref": decision_ref,
            "decision": {
                "status": decision.status.value,
                "can_complete": decision.can_complete,
            },
            "decision_digest": digest(decision.to_dict()),
        }

        execution_id = cursor.logical_execution_id
        # Parse and hash the root once outside BEGIN IMMEDIATE, then keep the
        # same descriptor shared-locked against journal writers through COMMIT.
        with self._lock(execution_id), self._evidence_view(
                attachment.root_effect_log_id, allow_missing=True) as (view, check):
            available = set(view.references) if view is not None else ()
            with self._transaction(check_evidence=check) as connection:
                row = self._current(connection, cursor, ticket, states={"finalizing", "closed"})
                if not self.session_is_current(connection, ticket):
                    # A failed historical result can still be recorded after
                    # deletion if its real history verifier can attest it.
                    # A replacement session cannot accept any old finalization.
                    exists = connection.execute("SELECT 1 FROM main.sessions WHERE id=?",
                                                (row["session_id"],)).fetchone()
                    if decision.can_complete or exists is not None:
                        raise SavedResultUnavailable("Durable session incarnation changed")
                self._attached(connection, cursor, ticket, attachment)
                events = dict(connection.execute("SELECT event_key,payload FROM b2_events WHERE logical_execution_id=?",
                                                 (execution_id,)))
                old = events.get("finalization")
                if old is not None and old != canonical_json(payload):
                    raise Conflict("Final semantic decision changed")
                if self._inflight.get(execution_id):
                    raise Conflict("Body/cleanup remains owned")
                if not {"producer_finished", "stream_drained", "cleanup_settled", "result_save"} <= events.keys():
                    raise Conflict("Required terminal milestones/save acknowledgment missing")
                save = _one(connection, "SELECT * FROM b2_result_saves WHERE logical_execution_id=?", (execution_id,))
                if save is None or (save["owner"], save["session_id"]) != (row["owner"], row["session_id"]):
                    raise SavedResultUnavailable("Required saved result unavailable")
                if events["result_save"] != canonical_json({
                        k: save[k] for k in ("result_key", "payload_digest", "committed_ref")}):
                    raise Conflict("Saved result differs from its acknowledged reference")
                with self._callback(connection):
                    verified = verify_result(connection, save["committed_ref"], row["owner"], row["session_id"], save["payload_digest"])
                if verified is not True:
                    raise SavedResultUnavailable("Required saved result unavailable")
                operations = connection.execute("""SELECT action_id,grant_seq,claim_ref,evidence_refs,result_ref,
                    evidence_disposition,action_dispatch_id,read_receipt_ref,resource_keys,dispatch_fence,entry_seq
                    FROM b2_operations WHERE journal_invocation_id=?""", (attachment.journal_invocation_id,))
                resolved_claims = set()
                for (action_id, grant, encoded_claim, encoded_refs, result, disposition, dispatch_id,
                     read_receipt, resource_keys, encoded_fence, entry_seq) in operations:
                    if grant is None or encoded_refs is None or result is None:
                        raise Conflict("Operation unresolved; finalization remains pending")
                    raw_refs = self._stored_json(encoded_refs)
                    if not isinstance(raw_refs, list):
                        raise EvidenceError("Invalid persisted settlement references")
                    refs = tuple(self._stored_reference(ref) for ref in raw_refs)
                    abandoned = events.get("abandon:" + action_id)
                    linked = events.get("evidence:" + action_id)
                    if (abandoned is None) == (linked is None) or (abandoned is not None and refs):
                        raise Conflict("Operation resolution is inconsistent")
                    if encoded_fence is not None:
                        if abandoned is not None and (entry_seq is not None or "entry:" + action_id in events):
                            raise Conflict("Entered durable grant cannot be abandoned")
                        if linked is not None:
                            self._require_fence_event(connection, attachment, {
                                "action_id": action_id, "grant_seq": grant, "entry_seq": entry_seq,
                            }, "entry")
                    if abandoned is not None:
                        reason = self._stored_json(abandoned)
                        if (not result.startswith("abandoned:") or reason != {
                                "action_id": action_id, "reason_ref": result.removeprefix("abandoned:")}):
                            raise Conflict("Operation differs from its acknowledged abandonment")
                    if linked is not None and linked != canonical_json({
                            "action_id": action_id, "references": raw_refs, "result_ref": result,
                            "read_receipt_ref": read_receipt, "action_dispatch_id": dispatch_id}):
                        raise Conflict("Operation settlement differs from its acknowledged evidence")
                    if disposition == "required_claim":
                        claim = self._stored_reference(self._stored_json(encoded_claim))
                        if (claim.claim_journal_invocation_id, claim.action_id, claim.record_kind) != (
                                attachment.journal_invocation_id, action_id, "claim"):
                            raise Conflict("Claim does not identify the acknowledged operation")
                        if events.get("grant:" + action_id) != canonical_json(
                                grant_payload(action_id, reference_dict(claim), disposition, encoded_fence)):
                            raise Conflict("Claim differs from its acknowledged dispatch grant")
                        self._require_reference(claim, available)
                        for ref in refs:
                            self._require_reference(ref, available)
                        if abandoned is None:
                            self._check_settlement(view, claim, refs, attachment, action_id, dispatch_id)
                            keys = self._stored_json(resource_keys) if resource_keys is not None else ()
                            if DOCUMENT_CREATION in keys or result.startswith(RESULT_PREFIX):
                                verified = effect_result(view, effect_id=claim.effect_id, action_id=action_id,
                                    dispatch_id=dispatch_id, outcome_sequence=view.history.latest_outcome(claim.effect_id).sequence,
                                    through_sequence=max(ref.sequence for ref in refs))
                                if verified.result_ref != effect_result_key(refs):
                                    raise Conflict("Persisted effect result differs from its verified evidence")
                                if DOCUMENT_CREATION in keys:
                                    witness = require_document_witness(
                                        connection, view, view.history.claim(claim.effect_id), refs, keys)
                                    expected_result = witness.reference
                                else:
                                    expected_result = verified.result_ref
                                if expected_result != result:
                                    raise Conflict("Persisted result differs from its authoritative reference")
                        elif view.history.latest_outcome(claim.effect_id) is not None:
                            raise Conflict("Abandonment contradicts canonical effect evidence")
                        resolved_claims.add(claim.effect_id)
                    elif encoded_claim is not None or refs or (abandoned is None and not read_receipt):
                        raise Conflict("Invalid classified-read settlement")
                if view is not None and len(resolved_claims) != len(view.history.claims):
                    raise Conflict("Canonical claim lacks an acknowledged operation resolution")

                if old is not None:
                    return cursor
                updated = self._event(connection, row, "finalization", "durable_finalized", payload, state="closed")

            if self.evidence is not None:
                self.evidence.prune(attachment.root_effect_log_id)
        return updated

    def abandon_grant(self, cursor, ticket, attachment, reservation, permit, *, reason_ref):
        """Resolve only an acknowledged dispatch whose registered permit never entered."""
        text(reason_ref, "abandonment reason reference")
        lineage = (cursor.logical_execution_id, cursor.attempt_id, cursor.generation)
        if (not isinstance(permit, _Permit) or permit.ticket is not ticket
                or (permit.task is not None and self._dispatch_task() is not permit.task)
                or permit.key != reservation.action_id or lineage != (
                    permit.cursor.logical_execution_id, permit.cursor.attempt_id, permit.cursor.generation)):
            raise Conflict("Exact dispatch permit required for abandonment")
        execution_id = cursor.logical_execution_id
        payload = {"action_id": reservation.action_id, "reason_ref": reason_ref}
        event_key = "abandon:" + reservation.action_id
        with self._lock(execution_id):
            duplicate = permit in self._abandoned
            if not duplicate and self._permits.get(id(permit)) is not permit:
                raise Conflict("Permit already entered or unavailable")
            with self._transaction() as connection:
                if duplicate:
                    current = _one(connection, "SELECT * FROM b2_executions WHERE logical_execution_id=?", (execution_id,))
                    if current is None:
                        raise StaleAttempt("Execution unavailable")
                    cursor = _cursor(current)
                row = self._current(connection, cursor, ticket, states=None if duplicate else {"active", "finalizing"})
                self._attached(connection, cursor, ticket, attachment)
                operation = self._operation(connection, reservation)
                if operation["grant_seq"] != permit.cursor.row_revision:
                    raise Conflict("Permit does not identify the exact durable grant")
                if duplicate:
                    old = _one(connection, "SELECT payload FROM b2_events WHERE logical_execution_id=? AND event_key=?",
                               (execution_id, event_key))
                    if (old is None or old["payload"] != canonical_json(payload)
                            or operation["evidence_refs"] != "[]" or operation["result_ref"] != "abandoned:" + reason_ref):
                        raise Conflict("Immutable grant abandonment changed")
                    return cursor
                if operation["evidence_refs"] is not None or operation["entry_seq"] is not None:
                    raise Conflict("Operation already entered or resolved; cannot abandon")
                if operation["dispatch_fence"] is not None:
                    self._require_fence_event(connection, attachment, operation, "grant")

                updated = self._event(connection, row, event_key, "dispatch_abandoned", payload)
                connection.execute("""UPDATE b2_operations SET evidence_refs='[]',
                    result_ref=? WHERE journal_invocation_id=? AND action_id=?""",
                    ("abandoned:" + reason_ref, reservation.journal_invocation_id, reservation.action_id))
            del self._permits[id(permit)]
            self._abandoned.add(permit)
        return updated

    def record_interruption(self, cursor, ticket, *, hazard_ref, reason="unresolved_hazard", actor="executor"):
        """Record an explicit unresolved hazard and move execution to interrupted state."""
        text(hazard_ref, "hazard reference")
        text(reason, "interruption reason")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"admitted", "attached", "active", "finalizing", "blocked"})
            if self._inflight.get(cursor.logical_execution_id):
                raise Conflict("Interruption requires owned body and dispatch cleanup to exit")
            payload = {"hazard_ref": hazard_ref, "reason": reason}
            key = _attempt_event_key("interruption:" + hazard_ref, cursor.generation)
            return self._event(connection, row, key, "interruption_recorded",
                               payload, state="interrupted", actor=actor)

    def _recovery_execution(self, connection, owner, session, execution_id):
        self._session(connection, owner, session)
        row = _one(connection, """SELECT * FROM b2_executions WHERE logical_execution_id=?
            AND owner=? AND session_id=?""", (execution_id, owner, session))
        if row is None:
            raise Conflict("Execution unavailable or bound to another owner")
        attempt = _one(connection, """SELECT * FROM b2_attempts WHERE logical_execution_id=?
            AND attempt_id=? AND generation=?""", (execution_id, row["current_attempt_id"], row["generation"]))
        if attempt is None or not matches_attempt_session(connection, owner, session, attempt["request_envelope"]):
            raise Conflict("Execution session incarnation unavailable")
        self._check_projection(connection, row)
        return row, attempt

    def reconcile_interrupted_execution(self, authority, logical_execution_id):
        """Record restart quiescence for a prior executor without issuing a live ticket."""
        owner, session, _ = principal(authority)
        text(logical_execution_id, "logical execution id")
        with self._lock(logical_execution_id), self._transaction() as connection:
            row, attempt = self._recovery_execution(connection, owner, session, logical_execution_id)
            if row["state"] in {"closed", "interrupted", "blocked"}:
                return _cursor(row)
            if attempt["owner_proof_ref"] == self.ownership.check():
                raise Conflict("Reconciliation requires a prior executor")
            self._require_departed_owner(attempt)
            # The departed owner still cannot prove what its producer did.
            # Keep all operation/result facts and any unresolved claims intact.
            return self._restart_interruption(connection, row)

    def reconcile_prior_executions(self, authority):
        """Record restart quiescence for any un-reconciled executions from departed executors."""
        owner, session, _ = principal(authority)
        with self._transaction() as connection:
            self._session(connection, owner, session)
            rows = connection.execute("""
                SELECT e.logical_execution_id, a.request_envelope FROM b2_executions e
                JOIN b2_attempts a ON a.attempt_id = e.current_attempt_id
                WHERE e.owner=? AND e.session_id=? AND e.state NOT IN ('closed', 'interrupted', 'blocked')
                AND a.owner_proof_ref != ?
                ORDER BY e.logical_execution_id
            """, (owner, session, self.ownership.check())).fetchall()
            execution_ids = [execution_id for execution_id, envelope in rows
                             if matches_attempt_session(connection, owner, session, envelope)]
        reconciled = []
        for execution_id in execution_ids:
            reconciled.append(self.reconcile_interrupted_execution(authority, execution_id))
        return tuple(reconciled)

    def resume_unstarted(self, authority, interrupted_cursor, prepared: PreparedRequestV1, *, request):
        """Allocate a successor for a departed, never-started foreground attempt.

        The authenticated ingress owner supplies explicit user intent, freshly
        sealed authority and the original prepared input after revalidation.
        There is no startup caller and duplicates cannot recover a live ticket.
        """
        owner, session, authority_ref = _recovery_principal(request, authority)
        if type(interrupted_cursor) is not ExecutionCursor:
            raise Conflict("Recovery requires the exact interrupted attempt cursor")
        execution_id = interrupted_cursor.logical_execution_id
        text(execution_id, "logical execution id")
        envelope = {"owner": owner, "session_id": session, "ingress_kind": "prepared_foreground",
                    "prepared": prepared.envelope()}
        with self._lock(execution_id), self._transaction() as connection:
            row, attempt = self._recovery_execution(connection, owner, session, execution_id)
            original = self._stored_json(attempt["request_envelope"])
            if (row["ingress_kind"] != "prepared_foreground" or row["request_digest"] != digest(envelope)
                    or not isinstance(original, dict)
                    or any(original.get(key) != value for key, value in envelope.items())):
                raise Conflict("Recovery requires the original prepared foreground request")
            generation = interrupted_cursor.generation + 1
            key = f"attempt:{generation}"
            if _cursor(row) != interrupted_cursor:
                prior = _one(connection, """SELECT a.authority_ref, e.seq, e.attempt_id, e.generation, e.kind
                    FROM b2_events e JOIN b2_attempts a USING (logical_execution_id,attempt_id,generation)
                    JOIN b2_events predecessor ON predecessor.logical_execution_id=e.logical_execution_id
                      AND predecessor.seq=e.seq-1 AND predecessor.kind='interruption_recorded'
                    WHERE e.logical_execution_id=? AND e.event_key=? AND predecessor.attempt_id=? AND e.actor='user'""",
                    (execution_id, key, interrupted_cursor.attempt_id))
                if (prior is not None and prior["kind"] == "attempt_resumed"
                        and prior["authority_ref"] == authority_ref and prior["generation"] == generation
                        and prior["attempt_id"] == row["current_attempt_id"]
                        and prior["seq"] == interrupted_cursor.row_revision + 1):
                    return Admission(_cursor(row), False, None)
                raise StaleAttempt("Recovery requires the exact interrupted attempt")
            if row["state"] != "interrupted" or row["cancel_requested"]:
                raise Conflict("Recovery requires an interrupted attempt without cancellation")
            self._require_departed_owner(attempt)
            self._require_domain_quiescence(connection)
            if connection.execute("SELECT 1 FROM b2_attempts WHERE logical_execution_id=? AND authority_ref=?",
                                  (execution_id, authority_ref)).fetchone():
                raise Conflict("Recovery requires fresh request authority")
            if attempt["body_start_seq"] is not None or connection.execute("""SELECT 1 FROM b2_events
                WHERE logical_execution_id=? AND kind NOT IN ('execution_admitted', 'attempt_allocated',
                'attempt_resumed', 'invocation_attached', 'interruption_recorded') LIMIT 1""",
                (execution_id,)).fetchone() or connection.execute("""SELECT 1 FROM b2_operations o
                JOIN b2_journals j USING(journal_invocation_id) WHERE j.logical_execution_id=? LIMIT 1""",
                (execution_id,)).fetchone() or connection.execute("""SELECT 1 FROM b2_result_saves
                WHERE logical_execution_id=?""", (execution_id,)).fetchone():
                raise Conflict("Recovery after a body-start grant is unavailable")
            attempt_id = uuid4().hex
            incarnation = original.get("session_incarnation")
            connection.execute("""INSERT INTO b2_attempts(attempt_id,logical_execution_id,generation,owner_proof_ref,
                executor_pid,authority_ref,request_envelope) VALUES (?,?,?,?,?,?,?)""",
                (attempt_id, execution_id, generation, self.ownership.check(), os.getpid(), authority_ref,
                 canonical_json({**envelope, "session_incarnation": incarnation,
                                 "owner_proof_ref": self.ownership.check(), "executor_pid": os.getpid(),
                                 "owner_lock_identity": list(self.ownership.identity)})))
            cursor = self._event(connection, row, key, "attempt_resumed",
                                 {"attempt_id": attempt_id, "generation": generation},
                                 state="admitted", actor="user", next_attempt=attempt_id)
        ticket = _Ticket(cursor, authority, incarnation)
        self._tickets[execution_id] = ticket
        return Admission(cursor, True, ticket)

    def acknowledge_interruption(self, authority, logical_execution_id, *, request, action_id, claim_ref):
        """Record the user's acknowledgment of an exact unresolved grant's effect ID."""
        owner, session, authority_ref = _recovery_principal(request, authority)
        text(logical_execution_id, "logical execution id")
        text(action_id, "action id")
        text(claim_ref, "claim reference")
        with self._lock(logical_execution_id), self._transaction() as connection:
            row, attempt = self._recovery_execution(connection, owner, session, logical_execution_id)
            if row["state"] != "interrupted" or authority_ref == attempt["authority_ref"]:
                raise Conflict("Acknowledgment requires an interrupted attempt and fresh request authority")
            self._require_departed_owner(attempt)
            operation = _one(connection, """SELECT o.*, j.root_effect_log_id, e.payload AS grant_payload
                FROM b2_operations o JOIN b2_journals j USING (journal_invocation_id)
                JOIN b2_events e ON e.logical_execution_id=j.logical_execution_id AND e.attempt_id=j.attempt_id
                  AND e.generation=j.generation AND e.seq=o.grant_seq AND e.kind='dispatch_granted'
                  AND e.event_key='grant:' || o.action_id
                WHERE j.logical_execution_id=? AND j.attempt_id=? AND j.generation=? AND o.action_id=?
                  AND o.evidence_disposition='required_claim' AND o.claim_ref IS NOT NULL
                  AND o.evidence_refs IS NULL AND o.result_ref IS NULL""",
                (logical_execution_id, attempt["attempt_id"], attempt["generation"], action_id))
            if operation is None:
                raise Conflict("Exact unresolved effect grant required")
            claim = self._stored_json(operation["claim_ref"])
            reference = self._stored_reference(claim)
            if (reference.effect_id != claim_ref or reference.action_id != action_id
                    or reference.record_kind != "claim" or reference.sync_disposition != SYNCED
                    or reference.claim_journal_invocation_id != operation["journal_invocation_id"]
                    or reference.root_effect_log_id != operation["root_effect_log_id"]
                    or self._stored_json(operation["grant_payload"]) != {
                        "action_id": action_id, "claim": claim, "evidence_disposition": "required_claim"}):
                raise Conflict("Acknowledgment must identify the exact unresolved claim")
            event_key = "ack_claim:" + action_id
            payload = {"action_id": action_id, "claim_ref": claim_ref, "grant_seq": operation["grant_seq"]}
            prior = _one(connection, "SELECT payload FROM b2_events WHERE logical_execution_id=? AND event_key=?",
                         (logical_execution_id, event_key))
            if prior is not None:
                if prior["payload"] != canonical_json(payload):
                    raise Conflict("Interruption acknowledgment changed")
                return _cursor(row)
            return self._event(connection, row, event_key, "interruption_acknowledged",
                               payload, state="interrupted", actor="user")

    def record_blocked(self, cursor, ticket, *, reason_ref):
        """Move execution to blocked state following persistent post-effect failure."""
        text(reason_ref, "blocked reason reference")
        with self._lock(cursor.logical_execution_id), self._transaction() as connection:
            row = self._current(connection, cursor, ticket, states={"active", "finalizing"})
            payload = {"reason_ref": reason_ref}
            return self._event(connection, row, "blocked:" + reason_ref, "execution_blocked",
                               payload, state="blocked")

    @contextmanager
    def inspect_snapshot(self):
        """In-owner read-only snapshot for WAL inspection without lock contention."""
        self._check_enabled()
        with self._connection() as connection:
            query_only = connection.execute("PRAGMA query_only").fetchone()[0]
            connection.execute("PRAGMA query_only=ON")
            try:
                connection.execute("BEGIN")
                yield connection
            finally:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                connection.execute(f"PRAGMA query_only={query_only}")
