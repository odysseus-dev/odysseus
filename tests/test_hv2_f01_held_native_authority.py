"""Authoritative Held-Native Gate08 Policy and Revocation Fencing Tests (F-01).

Validates:
1. Qualified capability registration and immutable attributes.
2. Rejection of exact approval bypass tokens for held native capabilities.
3. SQLite authority migration from legacy JSON settings and idempotence.
4. Monotonic global and per-tool policy epochs.
5. Downstream projection to legacy settings.json.
6. Gate08 transactional writer fencing and zero durable side-effects on revocation.
7. Linearizable SQLite revocation ordering under contention.
8. Epoch mismatch rejection preventing resurrection after re-enablement.
9. Process restart and fresh connection policy durability.
"""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import threading
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine

from core.database import Base, SessionLocal, engine
import core.database
from src import database, settings
from src.agent_runtime.durability.contracts import Conflict
from src.agent_runtime.tool_policy_authority import (
    ToolAuthorizationRevokedError,
    ToolPolicyRecord,
    check_tool_authorization_fence,
    disable_tool_in_authority,
    enable_tool_in_authority,
    initialize_tool_policy,
    get_global_policy_epoch,
    get_tool_policy_record,
    list_disabled_tools_from_authority,
    migrate_tool_policy_from_settings,
    project_tool_policy_to_settings,
    set_tool_policy_state,
)
from src.agent_tools import admin_tools
from src.tool_capabilities import (
    QualifiedNativeCapability,
    qualified_native_capability,
)
from src.tool_execution import execute_tool_block
from src.tool_schemas import ToolBlock


@pytest.fixture
def isolated_db(tmp_path):
    """Provide a fresh isolated SQLite database with policy tables initialized."""
    db_file = tmp_path / "authority_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(eng)
    initialize_tool_policy(eng, settings_path=tmp_path / "missing-settings.json")
    yield eng, db_file
    eng.dispose()


def test_qualified_native_capability_registration_and_invariants():
    """Verify create_document registration as QualifiedNativeCapability with strict invariants."""
    cap = qualified_native_capability("create_document")
    assert cap is not None
    assert isinstance(cap, QualifiedNativeCapability)
    assert cap.identity == ("native", "odysseus", "create_document")
    assert cap.execution_version == 2
    assert cap.allows_exact_approval is False
    assert cap.policy_epoch == 1

    # Verify canonical input acceptance of valid line-based text
    valid_content = "My Title\nmarkdown\nDocument content goes here."
    normalized = cap.canonical_input(valid_content)
    assert normalized == valid_content

    # Verify rejection of missing title
    with pytest.raises(ValueError, match="requires a valid title"):
        cap.canonical_input("")

    # Verify rejection of non-string
    with pytest.raises(ValueError, match="bounded string"):
        cap.canonical_input(12345)

    # Verify rejection of disallowed language formats
    with pytest.raises(ValueError, match="attachment-free text"):
        cap.canonical_input("Title\npython\nprint('hello')")

    # Verify rejection of upload references
    with pytest.raises(ValueError, match="internal upload references"):
        cap.canonical_input("Title\nmarkdown\nHere is [doc](odysseus://attachment/0123456789abcdef0123456789abcdef)")


@pytest.mark.asyncio
async def test_exact_approval_bypass_tokens_rejected_for_held_native(monkeypatch):
    """Verify that exact approvals cannot bypass Gate08 for held-native tools."""
    from src.tool_execution import NO_TOOL_SECURITY_CONTEXT

    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    cap = qualified_native_capability("create_document")
    assert cap.allows_exact_approval is False

    hook = MagicMock()
    monkeypatch.setattr("src.agent_runtime.runtime_hooks.current_runtime_hook", lambda *_, **__: hook)
    block = ToolBlock("create_document", "Draft Title\nmarkdown\nBody")
    mock_grant = MagicMock()
    mock_grant.matches.return_value = True
    mock_grant.pending.exact_only = True
    mock_grant.pending.mailbox_message = None

    desc, result = await execute_tool_block(
        block,
        security_context=NO_TOOL_SECURITY_CONTEXT,
        exact_approval=mock_grant,
        owner="alice",
        session_id="s1",
    )
    assert result.get("blocked") is True
    assert result.get("failure_kind") == "request_authority_denied"
    mock_grant.matches.assert_not_called()


def test_sqlite_one_way_migration_and_idempotence(tmp_path):
    """Verify one-way atomic cutover from settings.json and restart idempotence."""
    db_file = tmp_path / "migration_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(eng)

    settings_dir = tmp_path / "data"
    settings_dir.mkdir(parents=True, exist_ok=True)
    settings_file = settings_dir / "settings.json"
    settings_file.write_text(json.dumps({"disabled_tools": ["create_document", "bash"]}))

    # First migration succeeds
    result = migrate_tool_policy_from_settings(eng, settings_path=settings_file)
    assert result is True

    with closing(eng.raw_connection()) as conn:
        doc_record = get_tool_policy_record(conn, "create_document")
        bash_record = get_tool_policy_record(conn, "bash")
        assert doc_record.is_disabled is True
        assert doc_record.policy_epoch == 1
        assert bash_record.is_disabled is True
        assert bash_record.policy_epoch == 1

        # Second migration is a no-op
        result2 = migrate_tool_policy_from_settings(eng, settings_path=settings_file)
        assert result2 is False

        # State remains unchanged
        assert get_tool_policy_record(conn, "create_document").is_disabled is True
        assert get_global_policy_epoch(conn) == 1


def test_monotonic_policy_epoch_progression(isolated_db):
    """Verify monotonic increment of global and per-tool policy epochs upon mutations."""
    eng, _ = isolated_db
    with closing(eng.raw_connection()) as conn:
        assert get_global_policy_epoch(conn) == 1
        rec1 = get_tool_policy_record(conn, "create_document")
        assert rec1.is_disabled is False
        assert rec1.policy_epoch == 1

        # Disable -> epoch becomes 2
        set_tool_policy_state(conn, "create_document", disabled=True, updated_by="admin")
        conn.commit()

        assert get_global_policy_epoch(conn) == 2
        rec2 = get_tool_policy_record(conn, "create_document")
        assert rec2.is_disabled is True
        assert rec2.policy_epoch == 2
        assert rec2.global_policy_epoch == 2
        assert rec2.disabled_by == "admin"

        # Enable -> epoch becomes 3
        set_tool_policy_state(conn, "create_document", disabled=False, updated_by="admin")
        conn.commit()

        assert get_global_policy_epoch(conn) == 3
        rec3 = get_tool_policy_record(conn, "create_document")
        assert rec3.is_disabled is False
        assert rec3.policy_epoch == 3

        # Mutate another tool -> global epoch becomes 4
        set_tool_policy_state(conn, "python", disabled=True, updated_by="security")
        conn.commit()

        assert get_global_policy_epoch(conn) == 4
        assert get_tool_policy_record(conn, "create_document").policy_epoch == 3
        assert get_tool_policy_record(conn, "create_document").global_policy_epoch == 4
        assert get_tool_policy_record(conn, "python").policy_epoch == 4


def test_downstream_projection_to_legacy_settings(tmp_path):
    """Verify changes in SQLite authority project to settings.json without letting JSON override."""
    db_file = tmp_path / "proj_test.db"
    eng = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(eng)

    settings_dir = tmp_path / "data"
    settings_dir.mkdir(parents=True, exist_ok=True)
    settings_file = settings_dir / "settings.json"
    settings_file.write_text(json.dumps({"disabled_tools": []}))

    with closing(eng.raw_connection()) as conn:
        initialize_tool_policy(conn, settings_path=settings_file)
        set_tool_policy_state(conn, "create_document", disabled=True)
        conn.commit()
        project_tool_policy_to_settings(conn, settings_path=settings_file)

    # settings.json has been updated
    saved = json.loads(settings_file.read_text())
    assert "create_document" in saved.get("disabled_tools", [])

    # Tamper with settings.json out-of-band to simulate external file edit
    settings_file.write_text(json.dumps({"disabled_tools": []}))

    # Verify SQLite authority remains unaffected
    with closing(eng.raw_connection()) as conn:
        assert get_tool_policy_record(conn, "create_document").is_disabled is True
        assert list_disabled_tools_from_authority(conn) == ["create_document"]


def test_gate08_transactional_fence_checks(isolated_db):
    """Verify check_tool_authorization_fence enforces enabled state and exact epoch."""
    eng, _ = isolated_db
    current = qualified_native_capability("create_document")
    historical = replace(current, execution_version=1,
                         normalization="held-native-document-creation-v1;attachment-free-text-only")
    assert current.material_revision != historical.material_revision
    with closing(eng.raw_connection()) as conn:
        # Enabled at epoch 1 passes
        check_tool_authorization_fence(conn, "create_document", expected_epoch=1,
                                       expected_version=2, expected_revision=current.material_revision)

        # An old incomplete operation cannot run under the changed parser.
        with pytest.raises(ToolAuthorizationRevokedError, match="material execution version mismatch"):
            check_tool_authorization_fence(conn, "create_document", expected_epoch=1,
                                           expected_version=1, expected_revision=historical.material_revision)

        # Epoch mismatch is rejected
        with pytest.raises(ToolAuthorizationRevokedError, match="policy epoch invalidated by administrative mutation"):
            check_tool_authorization_fence(conn, "create_document", expected_epoch=99, expected_version=2)

        # Disable tool
        set_tool_policy_state(conn, "create_document", disabled=True)
        conn.commit()

        # Disabled tool is rejected even if epoch matches current
        current_epoch = get_global_policy_epoch(conn)
        with pytest.raises(ToolAuthorizationRevokedError, match="administratively disabled"):
            check_tool_authorization_fence(
                conn, "create_document", expected_epoch=current_epoch, expected_version=2
            )


def test_reenable_prevents_stale_preparation_resurrection(isolated_db):
    """Verify that disabling and re-enabling a tool prevents execution of stale preparations."""
    eng, _ = isolated_db
    with closing(eng.raw_connection()) as conn:
        # Preparation occurs at epoch 1
        prep_epoch = get_global_policy_epoch(conn)
        assert prep_epoch == 1

        # Admin disables tool (epoch -> 2)
        set_tool_policy_state(conn, "create_document", disabled=True)
        conn.commit()
        assert get_global_policy_epoch(conn) == 2

        # Admin re-enables tool (epoch -> 3)
        set_tool_policy_state(conn, "create_document", disabled=False)
        conn.commit()
        assert get_global_policy_epoch(conn) == 3

        # Stale preparation bound to epoch 1 attempts to commit
        with pytest.raises(ToolAuthorizationRevokedError, match="policy epoch invalidated by administrative mutation"):
            check_tool_authorization_fence(
                conn, "create_document", expected_epoch=prep_epoch, expected_version=2
            )


def test_linearizable_sqlite_revocation_under_contention(isolated_db):
    """Demonstrate serializable ordering between administrative revocation and native writer commits.

    When admin disables tool first (T_admin < T_native), native commit must be rejected with zero writes.
    """
    eng, _ = isolated_db

    native_ready = threading.Event()
    admin_done = threading.Event()
    native_error = []
    writes_observed = []

    def native_worker():
        with closing(eng.raw_connection()) as conn:
            from src.agent_runtime.tool_policy_authority import _get_raw_connection
            raw = _get_raw_connection(conn)
            raw.isolation_level = None
            prep_epoch = get_global_policy_epoch(raw)
            native_ready.set()
            admin_done.wait(timeout=5)

            raw.execute("BEGIN IMMEDIATE")
            try:
                check_tool_authorization_fence(
                    raw, "create_document", expected_epoch=prep_epoch, expected_version=2
                )
                raw.execute(
                    "INSERT INTO documents (id, owner, session_id, title) VALUES ('d1', 'alice', 's1', 'T')"
                )
                raw.execute("COMMIT")
                writes_observed.append("committed")
            except ToolAuthorizationRevokedError as e:
                raw.execute("ROLLBACK")
                native_error.append(e)

    t = threading.Thread(target=native_worker)
    t.start()

    native_ready.wait(timeout=5)
    # Admin disables tool while native is between preparation and commit
    with closing(eng.raw_connection()) as admin_conn:
        set_tool_policy_state(admin_conn, "create_document", disabled=True, updated_by="admin")
        admin_conn.commit()

    admin_done.set()
    t.join(timeout=5)

    assert len(native_error) == 1
    assert "policy epoch invalidated" in str(native_error[0]) or "disabled" in str(native_error[0])
    assert writes_observed == []

    # Verify zero durable writes occurred
    with closing(eng.raw_connection()) as verify_conn:
        cursor = verify_conn.execute("SELECT count(*) FROM documents WHERE id = 'd1'")
        assert cursor.fetchone()[0] == 0


@pytest.mark.asyncio
async def test_admin_tools_and_settings_integration(isolated_db, monkeypatch, tmp_path):
    """Verify admin_tools.do_manage_settings and settings.get_setting operate on SQLite authority."""
    import core.database
    import src.database
    eng, db_file = isolated_db
    monkeypatch.setenv("ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED", "1")
    monkeypatch.setattr(settings, "SETTINGS_FILE", str(tmp_path / "settings.json"))
    monkeypatch.setattr(core.database, "engine", eng)
    monkeypatch.setattr("src.database.engine", eng)
    orig_core_bind = core.database.SessionLocal.kw.get("bind")
    orig_src_bind = src.database.SessionLocal.kw.get("bind")
    core.database.SessionLocal.configure(bind=eng)
    src.database.SessionLocal.configure(bind=eng)
    try:
        # Initially enabled
        list_res = await admin_tools.do_manage_settings(json.dumps({"action": "list_tools"}))
        assert "create_document" not in list_res["disabled"]

        # Disable via admin_tools
        res = await admin_tools.do_manage_settings(json.dumps({"action": "disable_tool", "tool": "create_document"}))
        assert "create_document" in res["disabled"]

        # Verify settings.get_setting("disabled_tools") returns it from SQLite
        assert "create_document" in settings.get_setting("disabled_tools")

        # Re-enable via authority API
        enable_tool_in_authority(eng, "create_document")
        project_tool_policy_to_settings(eng)

        # Verify settings and admin_tools reflect re-enablement
        assert "create_document" not in settings.get_setting("disabled_tools")
        list_after = await admin_tools.do_manage_settings(json.dumps({"action": "list_tools"}))
        assert "create_document" not in list_after["disabled"]
    finally:
        core.database.SessionLocal.configure(bind=orig_core_bind)
        src.database.SessionLocal.configure(bind=orig_src_bind)
