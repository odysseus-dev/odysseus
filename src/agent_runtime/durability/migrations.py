"""Scoped additive schema. No import-time application DB initialization.

Run migrate on an exclusively owned SQLite DBAPI connection with no existing
transaction. DDL and ledger completion share one explicit transaction.
"""
from __future__ import annotations

import hashlib
import re
import sqlite3

from . import history_identity
from .contracts import Conflict, OutcomeUnknown

# The V1 DDL and checksum are the original on-disk format.
VERSION = 5
DDL = (
    """CREATE TABLE b2_executions (
        logical_execution_id TEXT PRIMARY KEY NOT NULL,
        owner TEXT NOT NULL CHECK(length(owner)>0), session_id TEXT NOT NULL,
        ingress_kind TEXT NOT NULL, submission_key TEXT NOT NULL, request_digest TEXT NOT NULL,
        contract_version TEXT NOT NULL DEFAULT '1.0', schema_version INTEGER NOT NULL DEFAULT 1,
        state TEXT NOT NULL DEFAULT 'admitted' CHECK(state IN ('admitted','attached','active','finalizing','closed','blocked','interrupted')),
        current_attempt_id TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1 CHECK(generation>0),
        row_revision INTEGER NOT NULL DEFAULT 0 CHECK(row_revision>=0),
        event_seq INTEGER NOT NULL DEFAULT 0 CHECK(event_seq>=0),
        cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
        created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
        UNIQUE(owner,ingress_kind,submission_key))""",
    """CREATE TABLE b2_attempts (
        attempt_id TEXT PRIMARY KEY NOT NULL, logical_execution_id TEXT NOT NULL REFERENCES b2_executions(logical_execution_id),
        generation INTEGER NOT NULL CHECK(generation>0), owner_proof_ref TEXT NOT NULL,
        executor_pid INTEGER NOT NULL, authority_ref TEXT NOT NULL, request_envelope TEXT NOT NULL,
        initial_journal_invocation_id TEXT UNIQUE, body_start_seq INTEGER,
        UNIQUE(logical_execution_id,generation), UNIQUE(logical_execution_id,attempt_id,generation))""",
    """CREATE TABLE b2_journals (
        journal_invocation_id TEXT PRIMARY KEY NOT NULL,
        logical_execution_id TEXT NOT NULL, attempt_id TEXT NOT NULL, generation INTEGER NOT NULL,
        parent_journal_invocation_id TEXT, root_effect_log_id TEXT NOT NULL,
        owner_proof_ref TEXT NOT NULL, authority_ref TEXT NOT NULL, contract_version TEXT NOT NULL DEFAULT '1.0',
        FOREIGN KEY(logical_execution_id,attempt_id,generation)
            REFERENCES b2_attempts(logical_execution_id,attempt_id,generation))""",
    """CREATE TABLE b2_operations (
        journal_invocation_id TEXT NOT NULL REFERENCES b2_journals(journal_invocation_id),
        action_id TEXT NOT NULL, logical_step_ref TEXT NOT NULL,
        operation_digest TEXT NOT NULL, binding_digest TEXT NOT NULL,
        evidence_disposition TEXT NOT NULL CHECK(evidence_disposition IN ('required_claim','classified_read')),
        grant_seq INTEGER, claim_ref TEXT, action_dispatch_id TEXT,
        evidence_refs TEXT, result_ref TEXT, read_receipt_ref TEXT,
        PRIMARY KEY(journal_invocation_id,action_id), UNIQUE(journal_invocation_id,logical_step_ref))""",
    """CREATE TABLE b2_events (
        logical_execution_id TEXT NOT NULL REFERENCES b2_executions(logical_execution_id),
        seq INTEGER NOT NULL CHECK(seq>0), event_key TEXT NOT NULL,
        attempt_id TEXT NOT NULL, generation INTEGER NOT NULL,
        kind TEXT NOT NULL, payload_version INTEGER NOT NULL DEFAULT 1,
        actor TEXT NOT NULL DEFAULT 'executor', payload TEXT NOT NULL,
        PRIMARY KEY(logical_execution_id,seq), UNIQUE(logical_execution_id,event_key),
        FOREIGN KEY(logical_execution_id,attempt_id,generation)
            REFERENCES b2_attempts(logical_execution_id,attempt_id,generation))""",
    """CREATE TABLE b2_result_saves (
        logical_execution_id TEXT PRIMARY KEY NOT NULL REFERENCES b2_executions(logical_execution_id),
        owner TEXT NOT NULL, session_id TEXT NOT NULL, result_key TEXT NOT NULL,
        payload_digest TEXT NOT NULL, committed_ref TEXT NOT NULL, event_seq INTEGER NOT NULL,
        UNIQUE(owner,session_id,result_key))""",
    """CREATE TRIGGER b2_events_no_update BEFORE UPDATE ON b2_events
        BEGIN SELECT RAISE(ABORT,'b2 events are append only'); END""",
    """CREATE TRIGGER b2_events_no_delete BEFORE DELETE ON b2_events
        BEGIN SELECT RAISE(ABORT,'b2 events are append only'); END""",
    """CREATE TRIGGER b2_journals_no_update BEFORE UPDATE ON b2_journals
        BEGIN SELECT RAISE(ABORT,'b2 journal associations are immutable'); END""",
    """CREATE TRIGGER b2_journals_no_delete BEFORE DELETE ON b2_journals
        BEGIN SELECT RAISE(ABORT,'b2 journal associations are immutable'); END""",
)
CHECKSUM = hashlib.sha256("\n".join(DDL).encode()).hexdigest()
V2_DDL = "ALTER TABLE b2_operations ADD COLUMN resource_keys TEXT"
V2_CHECKSUM = hashlib.sha256(V2_DDL.encode()).hexdigest()
V3_DDL = """CREATE TABLE b2_document_creations (
    journal_invocation_id TEXT NOT NULL, action_id TEXT NOT NULL, dispatch_id TEXT NOT NULL UNIQUE,
    grant_seq INTEGER NOT NULL CHECK(grant_seq>0), operation_digest TEXT NOT NULL, binding_digest TEXT NOT NULL,
    owner TEXT NOT NULL, session_id TEXT NOT NULL, source_id TEXT NOT NULL, input_digest TEXT NOT NULL,
    document_id TEXT NOT NULL UNIQUE, version_id TEXT NOT NULL UNIQUE, content_digest TEXT NOT NULL,
    PRIMARY KEY(journal_invocation_id,action_id),
    UNIQUE(owner,session_id,source_id,input_digest),
    FOREIGN KEY(journal_invocation_id,action_id) REFERENCES b2_operations(journal_invocation_id,action_id))"""
V3_CHECKSUM = hashlib.sha256(V3_DDL.encode()).hexdigest()
V4_CHECKSUM = hashlib.sha256("\n".join(history_identity.SCHEMA).encode()).hexdigest()
V5_DDL = (
    "ALTER TABLE b2_operations ADD COLUMN dispatch_fence TEXT",
    "ALTER TABLE b2_operations ADD COLUMN entry_seq INTEGER",
)
V5_CHECKSUM = hashlib.sha256("\n".join(V5_DDL).encode()).hexdigest()
_LEDGER = ((1, "b2-control-v1", CHECKSUM, 1), (2, "b2-resource-keys-v2", V2_CHECKSUM, 1),
           (3, "b2-native-document-witness-v3", V3_CHECKSUM, 1),
           (4, "b2-history-incarnations-v4", V4_CHECKSUM, 1),
           (5, "b2-operation-fence-v5", V5_CHECKSUM, 1))
LEDGER_DDL = """CREATE TABLE b2_migrations (
    version INTEGER PRIMARY KEY NOT NULL, migration_id TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL, completed INTEGER NOT NULL CHECK(completed=1))"""


def _installed_version(connection):
    try:
        rows = connection.execute("SELECT version,migration_id,checksum,completed FROM b2_migrations ORDER BY version").fetchall()
    except sqlite3.DatabaseError as error:
        raise Conflict("B2 schema unavailable; explicit migration required") from error
    version = len(rows)
    if not 1 <= version <= VERSION or tuple(map(tuple, rows)) != _LEDGER[:version]:
        raise Conflict("Unsupported or incomplete B2 migration ledger")
    schema = (LEDGER_DDL, *DDL)
    if version >= 3:
        schema += (V3_DDL,)
    if version >= 4:
        schema += (*history_identity.DDL, *history_identity.application_triggers(connection))
    for statement in schema:
        name = re.match(r"CREATE (?:TABLE|TRIGGER) (\w+)", statement).group(1)
        if name == "b2_operations" and version >= 2:
            statement = statement.replace("read_receipt_ref TEXT,", "read_receipt_ref TEXT, resource_keys TEXT,")
        if name == "b2_operations" and version >= 5:
            statement = statement.replace("resource_keys TEXT,", "resource_keys TEXT, dispatch_fence TEXT, entry_seq INTEGER,")
        actual = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()
        if actual is None or actual[0] != statement:
            raise Conflict("B2 schema differs from its completed migration")
    return version


def verify_schema(connection, *, require_current=True):
    if _installed_version(connection) != VERSION and require_current:
        raise Conflict("B2 schema needs an explicit migration")


def migrate(connection, *, failpoint=lambda stage: None):
    if connection.in_transaction:
        raise Conflict("Migration cannot own an existing transaction")
    connection.execute("BEGIN IMMEDIATE")
    try:
        exists = connection.execute("SELECT 1 FROM sqlite_master WHERE name='b2_migrations'").fetchone()
        if exists:
            installed = _installed_version(connection)
        else:
            # Refuse generic create_all/partial schemas rather than blessing them.
            if connection.execute("SELECT 1 FROM sqlite_master WHERE name GLOB 'b2_*'").fetchone():
                raise Conflict("Partial B2 schema without a migration ledger")
            connection.execute(LEDGER_DDL)
            for statement in DDL:
                connection.execute(statement)
                failpoint("migration_ddl")
            connection.execute("INSERT INTO b2_migrations VALUES (?,?,?,?)", _LEDGER[0])
            installed = 1
        if installed == 1:
            connection.execute(V2_DDL)
            failpoint("migration_ddl")
            connection.execute("INSERT INTO b2_migrations VALUES (?,?,?,?)", _LEDGER[1])
        if installed < 3:
            connection.execute(V3_DDL)
            failpoint("migration_ddl")
            connection.execute("INSERT INTO b2_migrations VALUES (?,?,?,?)", _LEDGER[2])
        if installed < 4:
            history_identity.install(connection)
            failpoint("migration_ddl")
            connection.execute("INSERT INTO b2_migrations VALUES (?,?,?,?)", _LEDGER[3])
        if installed < 5:
            for statement in V5_DDL:
                connection.execute(statement)
                failpoint("migration_ddl")
            connection.execute("INSERT INTO b2_migrations VALUES (?,?,?,?)", _LEDGER[4])
        verify_schema(connection)
        failpoint("migration_before_commit")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise
    try:
        connection.execute("COMMIT")
        failpoint("migration_after_commit")
    except BaseException as error:
        raise OutcomeUnknown("Migration acknowledgment unknown; inspect ledger") from error
