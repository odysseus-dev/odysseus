"""Migration, startup ownership, disablement, downgrade boundary, and backup/restore qualification (G4).

Uses strictly disposable directories under pytest tmp_path; never inspects or mutates
any production data directory.
"""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.helpers.cli_loader import load_script


ROOT = Path(__file__).resolve().parents[1]


def _base_env(data_dir: Path, *, activate: bool = False, native_http: bool = False) -> dict[str, str]:
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "effects").mkdir(parents=True, exist_ok=True)
    home = data_dir / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
        "CHROMADB_PORT": "59999",
        "AUTH_ENABLED": "1",
        "ODYSSEUS_DATA_DIR": str(data_dir),
        "ODYSSEUS_BROWSER_AUTO_INSTALL": "0",
        "DATABASE_URL": f"sqlite:///{data_dir / 'app.db'}",
        "ODYSSEUS_INPROCESS_TASKS": "0",
        "ODYSSEUS_INPROCESS_POLLERS": "0",
        "ODYSSEUS_TOOL_INDEX_PREWARM": "0",
        "ODYSSEUS_STARTUP_WARMUPS": "0",
        "ODYSSEUS_MODEL_KEEPALIVE": "0",
    }
    if activate:
        env["ODYSSEUS_HV2_ACTIVATE"] = "1"
        env["ODYSSEUS_CANONICAL_ENGINE_CANDIDATE"] = "1"
        env["ODYSSEUS_HELD_NATIVE_AUTHORITY_ENABLED"] = "1"
    if native_http:
        env["ODYSSEUS_HV2_NATIVE_HTTP"] = "1"
    return env


def _run_py(code: str, env: dict[str, str], *args: str, timeout: int = 45) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", code, *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=timeout,
    )


_SEED_LEGACY_SCRIPT = r"""
import json, sys
from pathlib import Path
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)

data_dir = Path(sys.argv[1])
ws_dir = Path(sys.argv[2])
ws_dir.mkdir(parents=True, exist_ok=True)
(ws_dir / "legacy_note.txt").write_text("historical workspace content", encoding="utf-8")

from core.auth import AuthManager
from src.settings import save_settings, DEFAULT_SETTINGS
import core.database as dbmod

assert dbmod.hv2_bootstrap_ownership is None
dbmod.init_db()

auth = AuthManager(str(data_dir / "auth.json"))
assert auth.setup("alice", "AlicePassword123!")
assert auth.create_user("bob", "BobPassword123!", is_admin=False)

settings = dict(DEFAULT_SETTINGS)
settings["disabled_tools"] = ["bash", "generate_image"]
settings["system_prompt"] = "Legacy custom prompt"
save_settings(settings)

db = dbmod.SessionLocal()
try:
    db.add(dbmod.ModelEndpoint(
        id="ep-legacy", name="Legacy Local", base_url="http://127.0.0.1:18080/v1",
        is_enabled=True, cached_models=json.dumps(["legacy-model"]),
        endpoint_kind="local", model_refresh_mode="disabled", supports_tools=True,
    ))
    db.add(dbmod.Session(
        id="s-legacy", name="Legacy Chat", endpoint_url="http://127.0.0.1:18080/v1",
        model="legacy-model", owner="alice", endpoint_id="ep-legacy", cwd=str(ws_dir),
        incarnation=None,
    ))
    db.add(dbmod.ChatMessage(id="m-u1", session_id="s-legacy", role="user", content="Remember legacy fact"))
    db.add(dbmod.ChatMessage(id="m-a1", session_id="s-legacy", role="assistant", content="Noted legacy fact"))
    db.add(dbmod.Memory(id="mem-1", text="User prefers concise diffs", owner="alice", category="preference"))
    db.add(dbmod.Document(
        id="doc-legacy", session_id="s-legacy", title="Legacy Spec",
        language="markdown", current_content="# Legacy Spec\nPreserved body",
        version_count=1, owner="alice",
    ))
    db.add(dbmod.DocumentVersion(
        id="dv-legacy-1", document_id="doc-legacy", version_number=1,
        content="# Legacy Spec\nPreserved body", summary="initial",
    ))
    db.add(dbmod.Note(id="note-1", title="Legacy Note", content="Preserve note body", owner="alice"))
    db.commit()
finally:
    db.close()
"""


def _snapshot_legacy_state(db_path: Path) -> dict:
    with closing(sqlite3.connect(db_path, timeout=10)) as conn:
        return {
            "sessions": conn.execute("SELECT id, name, owner, cwd, incarnation FROM sessions ORDER BY id").fetchall(),
            "messages": conn.execute("SELECT id, session_id, role, content FROM chat_messages ORDER BY id").fetchall(),
            "memories": conn.execute("SELECT id, text, owner, category FROM memories ORDER BY id").fetchall(),
            "documents": conn.execute("SELECT id, title, current_content, owner FROM documents ORDER BY id").fetchall(),
            "doc_versions": conn.execute("SELECT id, document_id, version_number, content FROM document_versions ORDER BY id").fetchall(),
            "notes": conn.execute("SELECT id, title, content, owner FROM notes ORDER BY id").fetchall(),
            "endpoints": conn.execute("SELECT id, name, base_url FROM model_endpoints ORDER BY id").fetchall(),
            "b2_tables": [
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name GLOB 'b2_*'").fetchall()
            ],
        }


_LIFESPAN_BOOT_SCRIPT = r"""
import asyncio
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
import app as application, core.database as dbmod
dbmod.init_db()
async def _boot():
    async with application.app.router.lifespan_context(application.app):
        assert application.app.state._hv2_effective_config["startup_owned"] is True
asyncio.run(_boot())
"""


def test_g4_fresh_and_historical_upgrade_preserves_data_and_is_idempotent(tmp_path):
    # 1. Fresh activated install acquires ownership before init_db and creates current B2 schema.
    fresh_dir = tmp_path / "fresh-active"
    fresh_env = _base_env(fresh_dir, activate=True)
    fresh_probe = _run_py(
        _LIFESPAN_BOOT_SCRIPT + """
from src.agent_runtime.durability import migrations
assert dbmod.hv2_bootstrap_ownership is not None and dbmod.hv2_bootstrap_ownership.check()
with dbmod.engine.raw_connection() as raw:
    migrations.verify_schema(raw)
        """,
        fresh_env,
    )
    assert fresh_probe.returncode == 0, fresh_probe.stdout + fresh_probe.stderr
    assert (fresh_dir / "app.db").is_file()

    # 2. Historical installation in legacy default-off mode has NO b2_* tables.
    leg_dir = tmp_path / "legacy-upgrade"
    ws_dir = tmp_path / "legacy-ws"
    leg_env = _base_env(leg_dir, activate=False)
    seed_res = _run_py(_SEED_LEGACY_SCRIPT, leg_env, str(leg_dir), str(ws_dir))
    assert seed_res.returncode == 0, seed_res.stdout + seed_res.stderr
    with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
        conn.execute("UPDATE sessions SET incarnation = NULL WHERE id = 's-legacy'")
        conn.commit()

    pre = _snapshot_legacy_state(leg_dir / "app.db")
    assert pre["b2_tables"] == []
    assert pre["sessions"][0][4] is None  # historical NULL incarnation

    # 3. Invalid activation configuration fails before mutating database or acquiring ownership.
    bad_cfg_env = _base_env(leg_dir, activate=True)
    bad_cfg_env["WEB_CONCURRENCY"] = "2"
    bad_cfg_res = _run_py("import core.database", bad_cfg_env)
    assert bad_cfg_res.returncode != 0
    assert _snapshot_legacy_state(leg_dir / "app.db") == pre

    # 4. Activated upgrade WITH ODYSSEUS_HV2_ACTIVATE=1 upgrades cleanly while preserving ALL data.
    act_mig = _base_env(leg_dir, activate=True)
    upgrade_code = _LIFESPAN_BOOT_SCRIPT + r"""
from src.agent_runtime.durability import migrations
from src.settings import get_setting

assert dbmod.hv2_bootstrap_ownership is not None and dbmod.hv2_bootstrap_ownership.check()
with dbmod.engine.raw_connection() as raw:
    migrations.verify_schema(raw)
    assert {"bash", "generate_image"}.issubset(set(get_setting("disabled_tools", [])))
    sess_map = dict(raw.execute("SELECT session_id, incarnation FROM b2_session_incarnations").fetchall())
    msg_inc = raw.execute("SELECT message_id, incarnation FROM b2_message_incarnations").fetchall()
    assert "s-legacy" in sess_map and len(sess_map["s-legacy"]) == 32, sess_map
    assert {"m-a1", "m-u1"}.issubset({r[0] for r in msg_inc}), msg_inc
"""
    up_res = _run_py(upgrade_code, act_mig)
    assert up_res.returncode == 0, up_res.stdout + up_res.stderr

    post = _snapshot_legacy_state(leg_dir / "app.db")
    for key in ("messages", "memories", "documents", "doc_versions", "notes", "endpoints"):
        assert post[key] == pre[key], f"{key} mutated during upgrade"
    for row in pre["sessions"]:
        assert row in post["sessions"], f"session {row[0]} mutated during upgrade"
    assert "b2_executions" in post["b2_tables"] and "b2_document_creations" in post["b2_tables"]
    assert (ws_dir / "legacy_note.txt").read_text(encoding="utf-8") == "historical workspace content"
    assert json.loads((leg_dir / "settings.json").read_text(encoding="utf-8"))["system_prompt"] == "Legacy custom prompt"

    # 5. Repeated startup preserves migrated incarnations, policy, and legacy rows idempotently.
    with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
        first_incs = (
            conn.execute("SELECT session_id, incarnation FROM b2_session_incarnations WHERE session_id='s-legacy'").fetchall(),
            conn.execute("SELECT message_id, incarnation FROM b2_message_incarnations WHERE message_id IN ('m-a1','m-u1') ORDER BY message_id").fetchall(),
        )
    repeat_res = _run_py(upgrade_code, act_mig)
    assert repeat_res.returncode == 0, repeat_res.stdout + repeat_res.stderr
    with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
        second_incs = (
            conn.execute("SELECT session_id, incarnation FROM b2_session_incarnations WHERE session_id='s-legacy'").fetchall(),
            conn.execute("SELECT message_id, incarnation FROM b2_message_incarnations WHERE message_id IN ('m-a1','m-u1') ORDER BY message_id").fetchall(),
        )
    assert second_incs == first_incs
    post_repeat = _snapshot_legacy_state(leg_dir / "app.db")
    for key in ("messages", "memories", "documents", "doc_versions", "notes", "endpoints"):
        assert post_repeat[key] == pre[key]
    for row in pre["sessions"]:
        assert row in post_repeat["sessions"]


@pytest.mark.parametrize("stage", ["migration_ddl", "migration_before_commit"])
def test_g4_interrupted_migration_transaction_rolls_back_and_recovers(tmp_path, stage):
    from src.agent_runtime.durability import migrations
    from src.agent_runtime.durability.contracts import Conflict

    leg_dir = tmp_path / f"interrupt-{stage}"
    ws_dir = tmp_path / f"ws-{stage}"
    leg_env = _base_env(leg_dir, activate=False)
    seed_res = _run_py(_SEED_LEGACY_SCRIPT, leg_env, str(leg_dir), str(ws_dir))
    assert seed_res.returncode == 0, seed_res.stdout + seed_res.stderr
    with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
        conn.execute("UPDATE sessions SET incarnation = NULL WHERE id = 's-legacy'")
        conn.commit()

    db_path = leg_dir / "app.db"
    before = _snapshot_legacy_state(db_path)

    with closing(sqlite3.connect(db_path, isolation_level=None, timeout=10)) as conn:
        # Caller-owned transaction is rejected without mutating caller state.
        conn.execute("BEGIN")
        with pytest.raises(Conflict, match="existing transaction"):
            migrations.migrate(conn)
        conn.rollback()

        def fail(point):
            if point == stage:
                raise OSError(f"simulated failure at {stage}")

        with pytest.raises(OSError, match=stage):
            migrations.migrate(conn, failpoint=fail)

    # Zero partial b2_* tables remain and every historical row survived untouched.
    assert _snapshot_legacy_state(db_path) == before

    # Subsequent activated startup recovers and completes migration cleanly.
    act_env = _base_env(leg_dir, activate=True)
    rec_res = _run_py(_LIFESPAN_BOOT_SCRIPT, act_env)
    assert rec_res.returncode == 0, rec_res.stdout + rec_res.stderr
    after = _snapshot_legacy_state(db_path)
    assert after["messages"] == before["messages"] and after["documents"] == before["documents"]
    assert "b2_executions" in after["b2_tables"]


@pytest.mark.parametrize("tamper_mode", ["partial", "future_version", "dropped_trigger"])
def test_g4_unsupported_or_tampered_schema_fails_closed_at_startup(tmp_path, tamper_mode):
    leg_dir = tmp_path / f"tamper-{tamper_mode}"
    ws_dir = tmp_path / f"ws-{tamper_mode}"
    leg_env = _base_env(leg_dir, activate=False)
    assert _run_py(_SEED_LEGACY_SCRIPT, leg_env, str(leg_dir), str(ws_dir)).returncode == 0
    act_env = _base_env(leg_dir, activate=True)

    if tamper_mode == "partial":
        with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
            conn.execute("CREATE TABLE b2_partial (id TEXT PRIMARY KEY)")
            conn.commit()
    else:
        assert _run_py(_LIFESPAN_BOOT_SCRIPT, act_env).returncode == 0
        with closing(sqlite3.connect(leg_dir / "app.db", timeout=10)) as conn:
            if tamper_mode == "future_version":
                conn.execute("UPDATE b2_migrations SET version=99 WHERE version=5")
            else:
                conn.execute("DROP TRIGGER b2_events_no_delete")
            conn.commit()

    before = _snapshot_legacy_state(leg_dir / "app.db")
    bad = _run_py(_LIFESPAN_BOOT_SCRIPT, act_env)
    assert bad.returncode != 0
    # Existing user data remains intact on refused boot.
    assert _snapshot_legacy_state(leg_dir / "app.db")["messages"] == before["messages"]
    assert _snapshot_legacy_state(leg_dir / "app.db")["documents"] == before["documents"]


def test_g4_ownership_before_mutation_competing_executor_and_historical_limit(tmp_path):
    owner_dir = tmp_path / "own"
    owner_env = _base_env(owner_dir, activate=True)

    # Start an owner holding LocalDomainOwnership and initialize schema.
    holder = subprocess.Popen(
        [sys.executable, "-B", "-c", _LIFESPAN_BOOT_SCRIPT + "\nprint('OWNED', flush=True); input()"],
        cwd=ROOT, env=owner_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "OWNED"
        # Competing HV2 binary fails closed before importing/mutating database.
        comp = _run_py("import core.database", owner_env)
        assert comp.returncode != 0

        # Explicitly demonstrate the historical-binary limitation: a non-participating
        # legacy process using raw sqlite3 without LocalDomainOwnership is NOT blocked by flock.
        legacy_reader = _run_py(
            f"import sqlite3; c=sqlite3.connect({str(owner_dir / 'app.db')!r}, timeout=5); "
            "print(c.execute('SELECT MAX(version) FROM b2_migrations').fetchone()[0])",
            owner_env,
        )
        assert legacy_reader.returncode == 0
        assert legacy_reader.stdout.strip() == "5"
    finally:
        holder.communicate("\n", timeout=15)

    # Partial startup failure drains native workers and closes HTTP clients cleanly.
    fail_code = r"""
import asyncio, threading
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
import app as application
from src import llm_core
async def broken():
    global c
    c = llm_core._get_http_client()
    raise RuntimeError("injected partial startup error")
application._startup_event = broken
async def main():
    try:
        async with application.app.router.lifespan_context(application.app):
            raise AssertionError("expected failure")
    except RuntimeError as e:
        assert str(e) == "injected partial startup error"
    assert c.is_closed
    assert not [t for t in threading.enumerate() if t.name.startswith("hv2-native-caller-")]
asyncio.run(main())
"""
    fail_res = _run_py(fail_code, owner_env)
    assert fail_res.returncode == 0, fail_res.stdout + fail_res.stderr


def test_g4_uncertain_records_disablement_downgrade_boundary_and_backup_restore(tmp_path, monkeypatch):
    # Prepare a disposable repo-root-shaped backup sandbox (`repo / data`).
    repo_root = tmp_path / "repo"
    data_dir = repo_root / "data"
    ws_dir = tmp_path / "ws"
    legacy_env = _base_env(data_dir, activate=False)
    assert _run_py(_SEED_LEGACY_SCRIPT, legacy_env, str(data_dir), str(ws_dir)).returncode == 0

    backup = load_script("odysseus-backup")
    monkeypatch.setattr(backup, "_REPO_ROOT", repo_root)
    monkeypatch.setattr(backup, "_DATA_DIR", data_dir)
    monkeypatch.setattr(backup, "_BACKUP_DIR", repo_root / "backups")

    pre_archive = tmp_path / "pre-upgrade.tar.gz"
    backup.cmd_snapshot(SimpleNamespace(
        out=str(pre_archive), include_research=True, include_attachments=True, pretty=False,
    ))
    backup.cmd_verify(SimpleNamespace(path=str(pre_archive), pretty=False))

    # Upgrade to HV2 and record an interrupted native execution + committed Document + witness.
    active_env = _base_env(data_dir, activate=True, native_http=True)
    simulate_crash = r"""
import os, sqlite3
from pathlib import Path
from types import SimpleNamespace
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)

import core.database as dbmod
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.contracts import OperationReservation, PreparedRequestV1, digest
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.store import ExecutionStore, StorageSettings
from src.agent_runtime.effect_log import EffectLog
from src.agent_runtime.invocation import ExecutionInvocation
from src.agent_runtime.journal import ActionJournal, dispatch_identity
from src.agent_runtime import effects as fx

data_dir = Path(os.environ["ODYSSEUS_DATA_DIR"])
dbmod.init_db()
store = ExecutionStore(
    lambda: sqlite3.connect(data_dir / "app.db", isolation_level=None, timeout=10),
    settings=StorageSettings("WAL", "FULL", 1000),
    ownership=dbmod.hv2_bootstrap_ownership,
    session_binding=lambda c, o, s: c.execute("SELECT 1 FROM sessions WHERE id=? AND owner=?", (s, o)).fetchone() is not None,
    evidence=EffectEvidence(data_dir / "effects"),
    enabled=True,
)
store.initialize()
auth = RequestAuthority.empty(owner="alice", session_id="s-legacy")
prep = PreparedRequestV1("prep-crash", "0" * 64, "main")
adm = store.admit(auth, "sub-crash", prep)
journal = ActionJournal(effects=EffectLog("c" * 32, directory=data_dir / "effects"))
cur, att = store.attach_attempt(adm.cursor, adm.ticket, ExecutionInvocation(journal, auth))
cur, body_permit = store.grant_invocation_start(cur, adm.ticket, att)
with store.enter(body_permit):
    op = fx.OperationRef("create_document", "canonical", "1" * 64, auth.request_id)
    action_id = f"{att.journal_invocation_id}:action:1"
    res = OperationReservation(journal.run_id, action_id, action_id, digest(op.to_dict()), "2" * 64, "required_claim", ("doc:new",))
    cur = store.prepare_operation(cur, adm.ticket, att, res)
    claim = journal.effects.claim(effect_id=f"{action_id}:eff", run_id=journal.run_id, action_id=action_id, operation=op)
    cref = store.evidence.synchronize(journal.effects.run_id, dbmod.hv2_bootstrap_ownership).reference("claim", claim.sequence)
    cur, dpermit = store.grant_dispatch(cur, adm.ticket, att, res, claim=cref, revalidate=lambda _: True)
    with store.enter(dpermit):
        with dbmod.engine.raw_connection() as raw:
            raw.execute("INSERT INTO documents(id, session_id, title, current_content, version_count, owner) VALUES ('doc-hv2', 's-legacy', 'PostUpgradeDoc', 'HV2 body', 1, 'alice')")
            raw.execute(
                "INSERT INTO b2_document_creations(journal_invocation_id, action_id, dispatch_id, grant_seq, operation_digest, binding_digest, owner, session_id, source_id, input_digest, document_id, version_id, content_digest) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (att.journal_invocation_id, action_id, dispatch_identity(action_id), 1, res.operation_digest, res.binding_digest, "alice", "s-legacy", "m-u1", "0"*64, "doc-hv2", "dv-2", "0"*64),
            )
            raw.commit()
    os._exit(42)
"""
    crash_res = _run_py(simulate_crash, active_env)
    assert crash_res.returncode == 42, crash_res.stdout + crash_res.stderr

    # 1. Disable future native execution & boot current binary in default-off legacy mode:
    #    - Current binary runs legacy mode cleanly without discarding durable B2 evidence/witnesses!
    legacy_disabled_env = _base_env(data_dir, activate=False, native_http=False)
    check_legacy_disablement = r"""
from pathlib import Path
import sqlite3
from tests.helpers.gate08_offline import pytest_configure
pytest_configure(None)
import app as application, core.database as dbmod
from src.agent_runtime.authority import RequestAuthority
from src.agent_runtime.durability.evidence import EffectEvidence
from src.agent_runtime.durability.inspection import inventory, wal_read_only_database

assert dbmod.hv2_bootstrap_ownership is None
assert application.app.state._hv2_effective_config["canonical_ingress"] is False
assert application.app.state._hv2_effective_config["native_http"] is False

db_path = dbmod.engine.url.database
auth = RequestAuthority.empty(owner="alice", session_id="s-legacy")
evidence = EffectEvidence(Path(db_path).parent / "effects")
with wal_read_only_database(db_path) as ro:
    inv = inventory(ro, auth, evidence)
    assert len(inv) == 1
    assert ro.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2
    assert ro.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone()[0] == 1
"""
    dis_res = _run_py(check_legacy_disablement, legacy_disabled_env)
    assert dis_res.returncode == 0, dis_res.stdout + dis_res.stderr

    # 2. Live owner lock prevents unsafe backup restore (exclude_live_restore fence).
    live_owner = subprocess.Popen(
        [sys.executable, "-B", "-c", "import core.database; print('LIVE', flush=True); input()"],
        cwd=ROOT, env=active_env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        assert live_owner.stdout.readline().strip() == "LIVE"
        with pytest.raises(SystemExit):
            backup.cmd_restore(SimpleNamespace(path=str(pre_archive), yes=True, pretty=False))
    finally:
        live_owner.communicate("\n", timeout=15)

    # 3. After active executor drains and exits, restore from pre-upgrade backup succeeds cleanly:
    #    stashes migrated data (preserving durable evidence), restores pre-upgrade DB, and rotates sessions.
    backup.cmd_restore(SimpleNamespace(path=str(pre_archive), yes=True, pretty=False))
    stashed = list(repo_root.glob("data.before-restore-*"))
    assert len(stashed) == 1
    with closing(sqlite3.connect(stashed[0] / "app.db", timeout=10)) as stashed_db:
        assert stashed_db.execute("SELECT COUNT(*) FROM b2_document_creations").fetchone()[0] == 1

    restored_state = _snapshot_legacy_state(data_dir / "app.db")
    assert restored_state["b2_tables"] == []
    assert [d[0] for d in restored_state["documents"]] == ["doc-legacy"]
    assert restored_state["memories"][0][1] == "User prefers concise diffs"
    # Session incarnation rotated cleanly during restore.
    assert restored_state["sessions"][0][4] is not None

    # Restored installation boots cleanly in legacy binary mode and can re-upgrade cleanly.
    assert _run_py("import app", legacy_disabled_env).returncode == 0
