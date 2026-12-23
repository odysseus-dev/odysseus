"""Read-only B4 inventory. Never constructs a writer or resumes an execution."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import sqlite3
import stat

from ..document_witness import DOCUMENT_CREATION, read_document_witness, require_document_witness
from .contracts import InspectionUnavailable, EvidenceError, Conflict, ResultSaveAcknowledgmentV1, text
from .evidence import DurableEffectReferenceV1, PRESENT, SYNCED, RESULT_PREFIX, effect_result, effect_result_key
from .history_identity import matches_attempt_session
from .migrations import verify_schema
from .operation_fence import entry_payload, grant_payload
from .store import principal, _one
from .projection import reduce_control_events

_WAL_BACKUP_LIMIT = 128 * 1024 * 1024


@dataclass(frozen=True)
class OperationInventory:
    journal_invocation_id: str
    action_id: str
    disposition: str
    claim: DurableEffectReferenceV1 | None = None
    result_ref: str | None = None
    evidence: tuple[DurableEffectReferenceV1, ...] = ()
    producer_commit_ref: str | None = None
    interruption_acknowledged: bool = False
    entry_seq: int | None = None
    start_evidence: str | None = None


@dataclass(frozen=True)
class ExecutionInventory:
    logical_execution_id: str
    attempt_id: str
    generation: int
    control_state: str
    event_kinds: tuple[str, ...]
    issues: tuple[str, ...]
    operation_count: int
    # Inventory never grants start, replay, probe or approval permission.
    resumable: bool = False
    failure_ref: str | None = None
    cancellation_ref: str | None = None
    progress_refs: tuple[tuple[str, str], ...] = ()
    operations: tuple[OperationInventory, ...] = ()
    body_start_granted: bool = False
    post_start_status: str | None = None


def _signature(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink


@contextmanager
def wal_read_only_database(path):
    """Inspect a live WAL database via read-only connection or online backup.

    Never uses immutable=1, preserving full access to committed WAL frames.
    Large snapshots use the source's bounded page cache in query_only mode.
    Both physical main-plus-WAL size and the pinned logical size bound backups.
    """
    path = Path(path).absolute()
    if path.resolve() != path:
        raise InspectionUnavailable("Aliased database path")
    try:
        st = os.stat(path, follow_symlinks=False)
    except OSError as error:
        raise InspectionUnavailable("Database file unavailable") from error
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise InspectionUnavailable("Invalid database file")

    conn = None
    mem = None
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5.0)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        # Pin the source snapshot before sizing or copying it. A concurrent WAL
        # commit cannot enlarge the page set subsequently copied by backup().
        pages = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise InspectionUnavailable("Snapshot integrity check failed")

        main = path.lstat()
        if (main.st_dev, main.st_ino, main.st_nlink) != (st.st_dev, st.st_ino, 1):
            raise InspectionUnavailable("Database replaced during inspection")
        wal_path = path.with_name(path.name + "-wal")
        try:
            wal = wal_path.lstat()
        except FileNotFoundError:
            wal_size = 0
        else:
            if not stat.S_ISREG(wal.st_mode) or wal.st_nlink != 1:
                raise InspectionUnavailable("Invalid WAL sidecar")
            wal_size = wal.st_size

        if max(main.st_size + wal_size, pages * page_size) <= _WAL_BACKUP_LIMIT:
            mem = sqlite3.connect(":memory:", isolation_level=None)
            conn.backup(mem)
            conn.close()
            conn = None
            mem.execute("PRAGMA query_only=ON")
            mem.execute("BEGIN")
            yield mem
        else:
            yield conn
    except (OSError, sqlite3.DatabaseError) as error:
        raise InspectionUnavailable("WAL database inspection unavailable") from error
    finally:
        if mem is not None:
            mem.close()
        if conn is not None:
            conn.close()


@contextmanager
def read_only_database(path, *, allow_wal=False):
    """Inspect a stable rollback-journal DB or a caller-owned SQLite backup.

    If allow_wal=True, delegates to wal_read_only_database.
    Offline SQL uses a private in-memory copy of captured rollback-format bytes.
    """
    if allow_wal:
        with wal_read_only_database(path) as conn:
            yield conn
        return

    path = Path(path).absolute()
    if path.resolve() != path:
        raise InspectionUnavailable("Aliased database path")
    sidecars = [Path(str(path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    fd = None
    memory = None
    try:
        if any(p.exists() for p in sidecars):
            raise InspectionUnavailable("Source sidecars present; consistent private SQLite backup required")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > 128 * 1024 * 1024:
            raise InspectionUnavailable("Invalid database file or inventory size limit exceeded")
        chunks, remaining = [], before.st_size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise InspectionUnavailable("Short database snapshot")
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        # A WAL-format source requires a qualified SQLite backup even if its
        # sidecar is absent. Do not patch headers or assume a checkpoint.
        if raw[:16] != b"SQLite format 3\x00" or raw[18:20] != b"\x01\x01":
            raise InspectionUnavailable("A rollback-format consistent SQLite backup is required")
        if (_signature(before) != _signature(os.fstat(fd))
                or _signature(before) != _signature(os.stat(path, follow_symlinks=False))
                or any(p.exists() for p in sidecars)):
            raise InspectionUnavailable("Source changed while taking inspection snapshot")
        memory = sqlite3.connect(":memory:", isolation_level=None)
        memory.deserialize(raw)
        memory.execute("PRAGMA query_only=ON")
        if memory.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise InspectionUnavailable("Snapshot integrity check failed")
        memory.execute("BEGIN")
        yield memory
    except (OSError, sqlite3.DatabaseError) as error:
        raise InspectionUnavailable("Database inspection unavailable") from error
    finally:
        if memory is not None:
            memory.close()
        if fd is not None:
            os.close(fd)


def _verified_body_start(connection, row, events, owner, session):
    attempt_id, generation = row["current_attempt_id"], row["generation"]
    attempt = _one(connection, """SELECT body_start_seq, request_envelope, owner_proof_ref, executor_pid
        FROM b2_attempts WHERE logical_execution_id=? AND attempt_id=? AND generation=?""",
        (row["logical_execution_id"], attempt_id, generation))
    if attempt is None:
        raise ValueError("Current attempt unavailable")
    raw = attempt["request_envelope"]
    envelope = json.loads(raw)
    if (not isinstance(envelope, dict) or envelope.get("owner") != owner
            or envelope.get("session_id") != session
            or envelope.get("owner_proof_ref") != attempt["owner_proof_ref"]
            or envelope.get("executor_pid") != attempt["executor_pid"]
            or not matches_attempt_session(connection, owner, session, raw)):
        raise ValueError("Current attempt evidence disagrees")
    starts = [(seq, payload, actor, event_attempt, event_generation)
              for seq, kind, _, payload, actor, event_attempt, event_generation in events
              if kind == "invocation_start_granted"]
    start_seq = attempt["body_start_seq"]
    if start_seq is None and not starts:
        return False
    if starts != [(start_seq, "{}", "executor", attempt_id, generation)]:
        raise ValueError("Body-start evidence disagrees")
    return True


def inventory(connection, authority, evidence, *, verify_result=None) -> tuple[ExecutionInventory, ...]:
    """Read-only transaction/snapshot supplied by inspection owner.

    Owner/session selection requires authenticated ingress authority, not a log
    filename. Unknown schemas/events fail explicitly; no model/tool/remote I/O.
    """
    if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        raise InspectionUnavailable("Inventory requires a query-only snapshot")
    verify_schema(connection, require_current=False)
    owner, session, _ = principal(authority)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(b2_operations)")}
    resource_keys_column = "resource_keys" if "resource_keys" in columns else "NULL"
    fence_columns = "dispatch_fence,entry_seq" if "dispatch_fence" in columns else "NULL,NULL"
    rows = connection.execute("SELECT logical_execution_id FROM b2_executions WHERE owner=? AND session_id=? ORDER BY logical_execution_id", (owner, session)).fetchall()
    result = []
    for (execution_id,) in rows:
        row = _one(connection, "SELECT * FROM b2_executions WHERE logical_execution_id=?", (execution_id,))
        events = connection.execute("""SELECT seq,kind,payload_version,payload,actor,attempt_id,generation
            FROM b2_events WHERE logical_execution_id=? ORDER BY seq""", (execution_id,)).fetchall()
        issues = []
        if row["state"] != "closed":
            issues.append("unfinished_execution_no_automatic_resume")
        if row["schema_version"] != 1 or row["contract_version"] != "1.0":
            issues.append("unsupported_execution_version")
        if ([e[0] for e in events] != list(range(1, row["event_seq"] + 1))
                or row["row_revision"] != row["event_seq"] or any(e[2] != 1 for e in events)):
            issues.append("control_event_integrity")
        try:
            decoded = [(seq, kind, version, json.loads(payload)) for seq, kind, version, payload, *_ in events]
            projection = reduce_control_events(decoded)
            if not projection.matches(row):
                issues.append("control_projection_mismatch")
        except (Conflict, ValueError, TypeError):
            issues.append("control_event_integrity")
        failure_ref = cancellation_ref = None
        progress = []
        operation_events = {}
        acknowledgments = {}
        if not {"control_event_integrity", "control_projection_mismatch", "unsupported_execution_version"}.intersection(issues):
            try:
                for (seq, kind, _, payload), (_, _, _, _, actor, *_) in zip(decoded, events):
                    if kind == "interruption_recorded":
                        failure_ref = text(payload["hazard_ref"], "hazard reference")
                    elif kind == "attempt_resumed":
                        failure_ref = None
                    elif kind == "execution_blocked":
                        failure_ref = text(payload["reason_ref"], "blocked reference")
                    elif kind == "cancel_requested":
                        cancellation_ref = text(payload["reason_ref"], "cancellation reference")
                    elif kind in {"producer_finished", "stream_drained", "cleanup_settled"}:
                        progress.append((kind, text(payload["reference"], "milestone reference")))
                    elif kind in {"dispatch_granted", "dispatch_entered", "dispatch_abandoned", "evidence_linked"}:
                        operation_events[(kind, payload["action_id"])] = (seq, payload)
                    elif kind == "interruption_acknowledged" and actor == "user" and "grant_seq" in payload:
                        acknowledgments[payload["action_id"]] = payload
            except (KeyError, TypeError, ValueError):
                failure_ref = cancellation_ref = None
                progress.clear()
                operation_events.clear()
                acknowledgments.clear()
                issues.append("control_event_integrity")
        body_start_granted = False
        if not {"control_event_integrity", "control_projection_mismatch", "unsupported_execution_version"}.intersection(issues):
            try:
                body_start_granted = _verified_body_start(connection, row, events, owner, session)
            except (ValueError, TypeError, RecursionError):
                issues.append("control_event_integrity")
        save = _one(connection, "SELECT * FROM b2_result_saves WHERE logical_execution_id=?", (execution_id,))
        if save is not None:
            if verify_result is None:
                issues.append("result_availability_unchecked")
            elif verify_result(connection, save["committed_ref"], owner, session, save["payload_digest"]) is not True:
                issues.append("saved_result_unavailable")
        elif row["state"] == "closed":
            issues.append("closed_without_saved_result")
        journals = connection.execute("""SELECT journal_invocation_id,root_effect_log_id,attempt_id,generation
            FROM b2_journals WHERE logical_execution_id=? ORDER BY journal_invocation_id""",
            (execution_id,)).fetchall()
        observed_operations = []
        for journal_id, root_id, attempt_id, generation in journals:
            operations = connection.execute(f"""SELECT action_id,grant_seq,claim_ref,evidence_refs,result_ref,
                evidence_disposition,action_dispatch_id,read_receipt_ref,{resource_keys_column},{fence_columns} FROM b2_operations
                WHERE journal_invocation_id=? ORDER BY action_id""", (journal_id,)).fetchall()
            unsettled = set()
            try:
                with evidence.locked_view(root_id, allow_missing=True) as (view, check):
                    available = set(view.references) if view is not None else ()
                    if view is not None:
                        from src.agent_runtime.effects import ExecutionOutcome
                        unsettled = {c.effect_id for c in view.history.claims
                                     if view.history.execution(c.effect_id) in (ExecutionOutcome.ATTEMPTED, ExecutionOutcome.RUNNING)}
                    check()
            except EvidenceError:
                available = ()
                issues.append("effect_lineage_integrity_failure")
            for (action_id, grant, claim, refs, result_ref, disposition, dispatch_id, read_ref, keys,
                 fence, entry_seq) in operations:
                exact_claim = None
                state = "prepared" if grant is None else "outcome_unknown"
                settled_ref = None
                proof = ()
                commit_ref = None
                start_evidence = None
                try:
                    resource_keys = json.loads(keys) if keys is not None else ()
                    native = DOCUMENT_CREATION in resource_keys
                    if native and grant is not None:
                        witness = read_document_witness(connection, journal_id, action_id)
                        if witness is not None:
                            commit_ref = witness.reference
                    if grant is not None and disposition == "required_claim" and claim is None:
                        raise ValueError("Missing required claim reference")
                    references = json.loads(refs) if refs is not None else []
                    if not isinstance(references, list):
                        raise ValueError("Invalid settlement reference list")
                    raw_claim = json.loads(claim) if claim is not None else None
                    decoded_refs = tuple(DurableEffectReferenceV1(**encoded) for encoded in references)
                    claim_ref = DurableEffectReferenceV1(**raw_claim) if raw_claim is not None else None
                    for reference in (*decoded_refs, *((claim_ref,) if claim_ref is not None else ())):
                        if reference.sync_disposition != SYNCED or replace(reference, sync_disposition=PRESENT) not in available:
                            raise ValueError("Referenced effect integrity failure")
                    if grant is not None:
                        if operation_events.get(("dispatch_granted", action_id)) != (
                                grant, grant_payload(action_id, raw_claim, disposition, fence)):
                            raise ValueError("Grant differs from control events")
                        if claim_ref is not None and (claim_ref.claim_journal_invocation_id, claim_ref.action_id,
                                claim_ref.record_kind) != (journal_id, action_id, "claim"):
                            raise ValueError("Claim differs from grant")
                        exact_claim = replace(claim_ref, sync_disposition=PRESENT) if claim_ref is not None else None
                        entry = operation_events.get(("dispatch_entered", action_id))
                        if fence is None:
                            if entry_seq is not None or entry is not None:
                                raise ValueError("Historical grant has unexpected entry evidence")
                            start_evidence = "legacy_unknown"
                        elif entry_seq is None:
                            if entry is not None or commit_ref is not None or (
                                    ("evidence_linked", action_id) in operation_events):
                                raise ValueError("Native outcome contradicts the unentered grant")
                            state = start_evidence = "unentered"
                            if exact_claim is not None:
                                if view.history.latest_outcome(exact_claim.effect_id) is not None:
                                    raise ValueError("Claim outcome contradicts the unentered grant")
                                unsettled.discard(exact_claim.effect_id)
                        else:
                            if (type(entry_seq) is not int or not grant < entry_seq <= len(events)
                                    or entry != (entry_seq, entry_payload(action_id, grant))
                                    or events[entry_seq - 1][4:] != ("executor", attempt_id, generation)
                                    or ("dispatch_abandoned", action_id) in operation_events):
                                raise ValueError("Operation entry differs from control events")
                            start_evidence = "entry_authorized"
                    if refs is not None:
                        abandoned = operation_events.get(("dispatch_abandoned", action_id))
                        linked = operation_events.get(("evidence_linked", action_id))
                        if grant is None or (abandoned is None) == (linked is None):
                            raise ValueError("Operation resolution unavailable")
                        if abandoned is not None:
                            reason = text(abandoned[1]["reason_ref"], "abandonment reference")
                            if (references or result_ref != "abandoned:" + reason or dispatch_id is not None
                                    or (exact_claim is not None and view.history.latest_outcome(exact_claim.effect_id) is not None)):
                                raise ValueError("Invalid abandonment")
                            state = "abandoned"
                            if exact_claim is not None:
                                unsettled.discard(exact_claim.effect_id)
                        elif linked[1] == {"action_id": action_id, "references": references,
                                           "result_ref": result_ref, "action_dispatch_id": dispatch_id,
                                           "read_receipt_ref": read_ref}:
                            state = "linked"
                            if native or (isinstance(result_ref, str) and result_ref.startswith(RESULT_PREFIX)):
                                if exact_claim is None or not decoded_refs:
                                    raise ValueError("Effect result does not bind exact evidence")
                                outcome_ref, = (ref for ref in decoded_refs if ref.record_kind == "outcome")
                                verified = effect_result(view, effect_id=exact_claim.effect_id, action_id=action_id,
                                    dispatch_id=dispatch_id, outcome_sequence=outcome_ref.sequence,
                                    through_sequence=max(ref.sequence for ref in decoded_refs))
                                if verified.result_ref != effect_result_key(decoded_refs):
                                    raise ValueError("Effect result is unavailable")
                                if native:
                                    witness = require_document_witness(
                                        connection, view, view.history.claim(exact_claim.effect_id),
                                        decoded_refs, resource_keys)
                                    expected_result = witness.reference
                                else:
                                    expected_result = verified.result_ref
                                if expected_result != result_ref:
                                    raise ValueError("Authoritative effect result is unavailable")
                                settled_ref = result_ref
                                proof = tuple(replace(ref, sync_disposition=PRESENT) for ref in decoded_refs)
                        else:
                            raise ValueError("Settlement differs from control events")
                except (EvidenceError, KeyError, ValueError, TypeError, sqlite3.DatabaseError):
                    issues.append("referenced_effect_integrity_failure")
                    state, exact_claim, settled_ref, start_evidence = "unavailable", None, None, None
                if (grant is not None and (refs is None or result_ref is None)
                        and start_evidence != "unentered"):
                    issues.append("granted_operation_outcome_unknown")
                acknowledged = (state == "outcome_unknown" and start_evidence != "unentered" and exact_claim is not None
                                and acknowledgments.get(action_id) == {
                                    "action_id": action_id, "claim_ref": exact_claim.effect_id, "grant_seq": grant})
                observed_operations.append(OperationInventory(
                    journal_id, action_id, state, exact_claim, settled_ref, proof, commit_ref, acknowledged,
                    entry_seq if start_evidence == "entry_authorized" else None, start_evidence))
            if unsettled:
                issues.append("canonical_effect_unsettled")
        result.append(ExecutionInventory(execution_id, row["current_attempt_id"], row["generation"], row["state"],
                      tuple(e[1] for e in events), tuple(sorted(set(issues))), len(observed_operations),
                      failure_ref=failure_ref, cancellation_ref=cancellation_ref, progress_refs=tuple(progress),
                      operations=tuple(observed_operations), body_start_granted=body_start_granted,
                      post_start_status="inspection_only" if body_start_granted else None))
    return tuple(result)


def lookup_result_ack(connection, authority, logical_execution_id, *, result_key, payload_digest, verify_result):
    """Resolve a lost save acknowledgment from the original key, without writes.

    Returns a description of the committed save, never a ticket/start permit.
    Deletion/changed payload/owner mismatch remains unavailable, not repaired.
    """
    if connection.execute("PRAGMA query_only").fetchone()[0] != 1:
        raise InspectionUnavailable("Save lookup requires a query-only snapshot")
    verify_schema(connection, require_current=False)
    owner, session, _ = principal(authority)
    row = _one(connection, """SELECT r.* FROM b2_result_saves r JOIN b2_executions e
        ON e.logical_execution_id=r.logical_execution_id WHERE r.logical_execution_id=?
        AND r.owner=? AND r.session_id=? AND e.owner=? AND e.session_id=?""",
        (logical_execution_id, owner, session, owner, session))
    attempt = connection.execute("""SELECT a.request_envelope FROM b2_attempts a
        JOIN b2_executions e ON e.current_attempt_id=a.attempt_id AND e.logical_execution_id=a.logical_execution_id
        WHERE e.logical_execution_id=? AND e.owner=? AND e.session_id=?""",
        (logical_execution_id, owner, session)).fetchone()
    if (row is None or row["result_key"] != result_key or row["payload_digest"] != payload_digest
            or attempt is None or not matches_attempt_session(connection, owner, session, attempt[0])
            or verify_result(connection, row["committed_ref"], owner, session, payload_digest) is not True):
        raise InspectionUnavailable("Exact committed result acknowledgment unavailable")
    return ResultSaveAcknowledgmentV1(**row)
