"""Dormant scoped migrations leave legacy application records untouched."""
import sqlite3

import pytest

from src.agent_runtime.durability import migrations
from src.agent_runtime.durability.contracts import Conflict, OutcomeUnknown


V1_CHECKSUM = "2b7cb51c999ea6c9d66ee15699f27ca481bc212129b8716e887527491350a65b"


@pytest.fixture
def db(tmp_path):
    connection = sqlite3.connect(tmp_path / "app.db", isolation_level=None)
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("CREATE TABLE legacy_messages (id TEXT PRIMARY KEY, body TEXT)")
    connection.execute("INSERT INTO legacy_messages VALUES ('old','preserved')")
    yield connection
    connection.close()


def test_fresh_upgrade_and_repeated_initialization(db):
    migrations.migrate(db)
    db.execute("""INSERT INTO b2_executions(logical_execution_id,owner,session_id,ingress_kind,
               submission_key,request_digest,current_attempt_id) VALUES ('e','o','s','i','k','d','a')""")
    row = db.execute("SELECT generation,row_revision,event_seq,state,cancel_requested,contract_version,schema_version FROM b2_executions").fetchone()
    assert row == (1, 0, 0, "admitted", 0, "1.0", 1)
    db.execute("UPDATE b2_executions SET row_revision=8,state='blocked'")
    migrations.migrate(db)
    assert db.execute("SELECT row_revision,state FROM b2_executions").fetchall() == [(8, "blocked")]
    assert db.execute("SELECT * FROM legacy_messages").fetchall() == [("old", "preserved")]
    migrations.verify_schema(db)


@pytest.mark.parametrize("stage", ["migration_ddl", "migration_before_commit"])
def test_failed_migration_rolls_back_ddl_and_ledger(db, stage):
    def fail(point):
        if stage == point:
            raise OSError("disk full")
    with pytest.raises(OSError):
        migrations.migrate(db, failpoint=fail)
    assert db.execute("SELECT name FROM sqlite_master WHERE name GLOB 'b2_*'").fetchall() == []
    assert db.execute("SELECT * FROM legacy_messages").fetchall() == [("old", "preserved")]
    migrations.migrate(db)


def test_migration_lost_commit_ack_inspects_same_ledger(db):
    def fail(stage):
        if stage == "migration_after_commit":
            raise OSError("lost acknowledgment")
    with pytest.raises(OutcomeUnknown):
        migrations.migrate(db, failpoint=fail)
    migrations.verify_schema(db)
    migrations.migrate(db)
    assert db.execute("SELECT version FROM b2_migrations ORDER BY version").fetchall() == [(1,), (2,), (3,), (4,), (5,)]


def test_unknown_future_and_partial_schema_fail_closed(db):
    db.execute("CREATE TABLE b2_partial (id TEXT)")
    with pytest.raises(Conflict, match="Partial"):
        migrations.migrate(db)
    db.execute("DROP TABLE b2_partial")
    migrations.migrate(db)
    db.execute("UPDATE b2_migrations SET version=99 WHERE version=2")
    with pytest.raises(Conflict):
        migrations.migrate(db)


def test_caller_owned_transaction_rejected(db):
    db.execute("BEGIN")
    with pytest.raises(Conflict, match="existing transaction"):
        migrations.migrate(db)
    assert db.in_transaction
    db.rollback()


def test_completed_ledger_does_not_hide_missing_append_only_guard(db):
    migrations.migrate(db)
    db.execute("DROP TRIGGER b2_events_no_delete")
    with pytest.raises(Conflict, match="differs"):
        migrations.migrate(db)


@pytest.mark.parametrize("interrupt", [False, True])
def test_accepted_v1_upgrades_in_place_and_preserves_rows(db, interrupt):
    assert migrations.CHECKSUM == V1_CHECKSUM
    db.execute(migrations.LEDGER_DDL)
    for ddl in migrations.DDL:
        db.execute(ddl)
    db.execute("INSERT INTO b2_migrations VALUES (1,'b2-control-v1',?,1)", (V1_CHECKSUM,))
    migrations.verify_schema(db, require_current=False)
    with pytest.raises(Conflict, match="explicit migration"):
        migrations.verify_schema(db)
    db.execute("""INSERT INTO b2_executions(logical_execution_id,owner,session_id,ingress_kind,
        submission_key,request_digest,current_attempt_id) VALUES ('e','o','s','i','k','d','a')""")
    db.execute("""INSERT INTO b2_attempts(attempt_id,logical_execution_id,generation,owner_proof_ref,
        executor_pid,authority_ref,request_envelope) VALUES ('a','e',1,'p',1,'r','{}')""")
    db.execute("""INSERT INTO b2_journals(journal_invocation_id,logical_execution_id,attempt_id,
        generation,root_effect_log_id,owner_proof_ref,authority_ref) VALUES ('j','e','a',1,'root','p','r')""")
    db.execute("""INSERT INTO b2_operations(journal_invocation_id,action_id,logical_step_ref,
        operation_digest,binding_digest,evidence_disposition) VALUES ('j','act','step','op','bind','classified_read')""")
    old_operation = db.execute("SELECT * FROM b2_operations").fetchone()
    if interrupt:
        def fail(stage):
            if stage == "migration_ddl":
                raise OSError("v2 interrupted")
        with pytest.raises(OSError, match="v2 interrupted"):
            migrations.migrate(db, failpoint=fail)
        assert db.execute("SELECT version,checksum FROM b2_migrations").fetchall() == [(1, V1_CHECKSUM)]
        assert db.execute("SELECT * FROM b2_operations").fetchone() == old_operation

    migrations.migrate(db)
    migrations.verify_schema(db)
    assert db.execute("SELECT * FROM b2_operations").fetchone() == old_operation + (None, None, None)
    assert db.execute("SELECT version,checksum FROM b2_migrations ORDER BY version").fetchall() == [
        (1, V1_CHECKSUM), (2, migrations.V2_CHECKSUM), (3, migrations.V3_CHECKSUM), (4, migrations.V4_CHECKSUM),
        (5, migrations.V5_CHECKSUM)]
    assert db.execute("SELECT * FROM legacy_messages").fetchall() == [("old", "preserved")]
    assert db.execute("SELECT COUNT(*) FROM b2_events").fetchone() == (0,)
    db.execute("UPDATE b2_operations SET resource_keys='[]' WHERE action_id='act'")
    migrations.migrate(db)
    assert db.execute("SELECT * FROM b2_operations").fetchone() == old_operation + ("[]", None, None)


@pytest.mark.parametrize("tamper", ["future", "checksum", "altered_table"])
def test_completed_schema_never_accepts_unknown_ledger_or_physical_schema(db, tamper):
    migrations.migrate(db)
    if tamper == "future":
        db.execute("INSERT INTO b2_migrations VALUES(6,'unrecognized','checksum',1)")
    elif tamper == "checksum":
        db.execute("UPDATE b2_migrations SET checksum='modified' WHERE version=2")
    else:
        db.execute("ALTER TABLE b2_operations RENAME COLUMN resource_keys TO wrong_keys")
    with pytest.raises(Conflict):
        migrations.verify_schema(db)
    with pytest.raises(Conflict):
        migrations.migrate(db)


def test_v2_upgrades_atomically_to_native_document_witness(db):
    db.execute(migrations.LEDGER_DDL)
    for ddl in (*migrations.DDL, migrations.V2_DDL):
        db.execute(ddl)
    db.executemany("INSERT INTO b2_migrations VALUES(?,?,?,?)", (
        (1, "b2-control-v1", V1_CHECKSUM, 1), (2, "b2-resource-keys-v2", migrations.V2_CHECKSUM, 1),
    ))
    migrations.verify_schema(db, require_current=False)

    def interrupt(stage):
        if stage == "migration_before_commit":
            raise OSError("witness migration interrupted")

    with pytest.raises(OSError, match="interrupted"):
        migrations.migrate(db, failpoint=interrupt)
    assert db.execute("SELECT version FROM b2_migrations ORDER BY version").fetchall() == [(1,), (2,)]
    assert not db.execute("SELECT name FROM sqlite_master WHERE name='b2_document_creations'").fetchall()
    migrations.migrate(db)
    migrations.migrate(db)
    assert db.execute("SELECT * FROM b2_document_creations").fetchall() == []
    assert db.execute("SELECT * FROM legacy_messages").fetchall() == [("old", "preserved")]
    migrations.verify_schema(db)


def test_v3_application_history_gains_stable_incarnations_on_upgrade(db):
    db.executescript("""
        CREATE TABLE sessions(id TEXT PRIMARY KEY, owner TEXT);
        CREATE TABLE chat_messages(id TEXT PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, metadata TEXT);
        INSERT INTO sessions VALUES ('chat','alice');
        INSERT INTO chat_messages VALUES ('turn','chat','user','original',NULL);
    """)
    db.execute(migrations.LEDGER_DDL)
    for ddl in (*migrations.DDL, migrations.V2_DDL, migrations.V3_DDL):
        db.execute(ddl)
    db.executemany("INSERT INTO b2_migrations VALUES(?,?,?,?)", (
        (1, "b2-control-v1", V1_CHECKSUM, 1),
        (2, "b2-resource-keys-v2", migrations.V2_CHECKSUM, 1),
        (3, "b2-native-document-witness-v3", migrations.V3_CHECKSUM, 1),
    ))
    migrations.verify_schema(db, require_current=False)
    migrations.migrate(db)
    sessions = db.execute("SELECT session_id,incarnation FROM b2_session_incarnations").fetchall()
    messages = db.execute("SELECT message_id,incarnation FROM b2_message_incarnations").fetchall()
    assert sessions[0][0] == "chat" and len(sessions[0][1]) == 32
    assert messages[0][0] == "turn" and len(messages[0][1]) == 32
    migrations.migrate(db)
    assert db.execute("SELECT * FROM b2_session_incarnations").fetchall() == sessions
    assert db.execute("SELECT * FROM b2_message_incarnations").fetchall() == messages
    assert db.execute("SELECT content FROM chat_messages WHERE id='turn'").fetchone() == ("original",)
    db.execute("DROP TRIGGER b2_session_incarnation_insert")
    with pytest.raises(Conflict, match="differs"):
        migrations.verify_schema(db)


def test_cp025_v4_unresolved_grant_upgrades_without_assuming_entry(db):
    db.execute(migrations.LEDGER_DDL)
    for ddl in (*migrations.DDL, migrations.V2_DDL, migrations.V3_DDL):
        db.execute(ddl)
    migrations.history_identity.install(db)
    db.executemany("INSERT INTO b2_migrations VALUES(?,?,?,?)", (
        (1, "b2-control-v1", V1_CHECKSUM, 1),
        (2, "b2-resource-keys-v2", migrations.V2_CHECKSUM, 1),
        (3, "b2-native-document-witness-v3", migrations.V3_CHECKSUM, 1),
        (4, "b2-history-incarnations-v4", migrations.V4_CHECKSUM, 1),
    ))
    db.execute("""INSERT INTO b2_executions(logical_execution_id,owner,session_id,ingress_kind,
        submission_key,request_digest,current_attempt_id) VALUES ('e','o','s','i','k','d','a')""")
    db.execute("""INSERT INTO b2_attempts(attempt_id,logical_execution_id,generation,owner_proof_ref,
        executor_pid,authority_ref,request_envelope) VALUES ('a','e',1,'p',1,'r','{}')""")
    db.execute("""INSERT INTO b2_journals(journal_invocation_id,logical_execution_id,attempt_id,
        generation,root_effect_log_id,owner_proof_ref,authority_ref) VALUES ('j','e','a',1,'root','p','r')""")
    db.execute("""INSERT INTO b2_operations(journal_invocation_id,action_id,logical_step_ref,
        operation_digest,binding_digest,evidence_disposition,grant_seq,claim_ref)
        VALUES ('j','act','step','op','bind','required_claim',6,'prior-exact-claim')""")
    before = db.execute("SELECT * FROM b2_operations").fetchone()
    migrations.verify_schema(db, require_current=False)

    def fail(stage):
        if stage == "migration_ddl":
            raise OSError("interrupted fence migration")

    with pytest.raises(OSError, match="interrupted fence migration"):
        migrations.migrate(db, failpoint=fail)
    assert db.execute("SELECT * FROM b2_operations").fetchone() == before
    assert db.execute("SELECT MAX(version) FROM b2_migrations").fetchone() == (4,)

    migrations.migrate(db)
    migrations.migrate(db)
    assert db.execute("SELECT * FROM b2_operations").fetchone() == before + (None, None)
    assert db.execute("SELECT MAX(version) FROM b2_migrations").fetchone() == (5,)
