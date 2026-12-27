"""Production-path tests for SEC-5B encrypted Session.headers persistence and migration.

Uses real SQLite databases (WAL mode, real `init_db` / migration execution,
real `Fernet` keys on disk) to qualify:
- Fresh DB creation and encrypted at-rest writes (zero plaintext residue).
- Legacy plaintext upgrade, mixed rows (plaintext + encrypted + empty + NULL),
  and repeated idempotent initialization / restarts.
- Interrupted migration resumption across bounded batches.
- Concurrent startup key generation and concurrent migration execution.
- Wrong key, missing key, rotated key, and malformed encrypted data (strict
  `SecretDecryptionError` / `SecretStorageError`, no silent credential loss,
  no ciphertext overwrite, no plaintext/secret logging).
- Backup snapshot (`0o600`), non-destructive verification, atomic key rotation,
  and explicit guard against silent plaintext rollback.
- PostgreSQL `JSON`/`JSONB` -> `TEXT` migration DDL path.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import core.session_manager as session_manager_mod
from core.database import Base, ChatMessage as DbChatMessage, Session as DbSession
from core.session_header_migration import (
    backup_sqlite_database,
    emergency_rollback_session_headers_to_plaintext,
    migrate_encrypt_session_headers,
    recover_quarantined_session_headers,
    rotate_session_headers_key,
    verify_session_headers_readable,
)
from core.session_manager import SessionManager
from src import secret_storage
from src.secret_storage import SecretDecryptionError, SecretStorageError

_QUARANTINE_KEY = "__odysseus_session_headers_quarantine_v1__"


def _setup_isolated_key(tmp_path: Path, monkeypatch, key_bytes: bytes | None = None) -> Path:
    key_path = tmp_path / ".app_key"
    monkeypatch.setattr(secret_storage, "_KEY_PATH", key_path)
    secret_storage.reset_cached_key()
    if key_bytes is not None:
        key_path.write_bytes(key_bytes)
        os.chmod(key_path, 0o600)
    return key_path


def _create_legacy_plaintext_db(db_path: Path, rows: list[tuple[str, str, str | None]]) -> object:
    """Create a real SQLite DB with legacy JSON column and raw plaintext rows."""
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            """
            CREATE TABLE sessions (
                id VARCHAR NOT NULL PRIMARY KEY,
                name VARCHAR NOT NULL,
                endpoint_url VARCHAR NOT NULL,
                model VARCHAR NOT NULL,
                owner VARCHAR,
                rag BOOLEAN,
                archived BOOLEAN,
                memory_extraction_enabled BOOLEAN,
                memory_injection_enabled BOOLEAN,
                skill_injection_enabled BOOLEAN,
                thinking_mode VARCHAR,
                temperature_override FLOAT,
                max_tokens_override INTEGER,
                folder VARCHAR,
                cwd VARCHAR,
                endpoint_id VARCHAR,
                headers JSON,
                last_accessed DATETIME,
                last_message_at DATETIME,
                note_scope_id VARCHAR,
                note_focus_task TEXT,
                is_important BOOLEAN,
                message_count INTEGER,
                total_input_tokens INTEGER,
                total_output_tokens INTEGER,
                total_cost_usd FLOAT,
                mode VARCHAR,
                crew_member_id VARCHAR,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        for sid, owner, raw_headers in rows:
            conn.execute(
                "INSERT INTO sessions (id, name, endpoint_url, model, owner, headers, archived) "
                "VALUES (?, ?, 'https://api.example/v1/chat/completions', 'gpt-test', ?, ?, 0)",
                (sid, f"Chat {sid}", owner, raw_headers),
            )
        conn.commit()
    finally:
        conn.close()
    return create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )


def _raw_headers(db_path: Path, sid: str) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("SELECT headers FROM sessions WHERE id = ?", (sid,)).fetchone()
        return row[0] if row else None
    finally:
        conn.close()


def test_fresh_db_encrypts_session_headers_at_rest_and_roundtrips(tmp_path, monkeypatch):
    _setup_isolated_key(tmp_path, monkeypatch)
    db_path = tmp_path / "fresh.db"
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, poolclass=NullPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    monkeypatch.setattr(session_manager_mod, "SessionLocal", SL)

    secret_token = "sk-fresh-secret-999999"
    mgr = SessionManager.__new__(SessionManager)
    mgr.sessions = {}
    mgr.upload_handler = None
    mgr.create_session(
        session_id="s-fresh",
        name="Fresh Chat",
        endpoint_url="https://api.example/v1/chat/completions",
        model="m1",
        owner="alice",
        headers={"Authorization": f"Bearer {secret_token}", "X-Custom": "v1"},
    )

    # Raw SQLite column MUST contain enc: ciphertext and ZERO plaintext secret residue.
    raw = _raw_headers(db_path, "s-fresh")
    assert isinstance(raw, str) and raw.startswith("enc:")
    assert secret_token not in raw
    assert "Authorization" not in raw

    # Simulate process restart with fresh SessionManager and cleared in-memory cache.
    secret_storage.reset_cached_key()
    db = SL()
    try:
        row = db.query(DbSession).filter(DbSession.id == "s-fresh").one()
        restored = mgr._db_to_session_meta(row)
        assert restored.headers == {"Authorization": f"Bearer {secret_token}", "X-Custom": "v1"}
    finally:
        db.close()


def test_mixed_rows_migration_idempotency_and_post_migration_rw(tmp_path, monkeypatch):
    key = Fernet.generate_key()
    _setup_isolated_key(tmp_path, monkeypatch, key_bytes=key)
    pre_encrypted = secret_storage.encrypt_json({"Authorization": "Bearer sk-already-enc"})

    db_path = tmp_path / "legacy.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [
            ("s-plain-1", "alice", json.dumps({"Authorization": "Bearer sk-legacy-1"})),
            ("s-plain-2", "bob", json.dumps({"X-Api-Key": "sk-legacy-2"})),
            ("s-enc-3", "alice", pre_encrypted),
            ("s-empty-4", "alice", "{}"),
            ("s-null-5", "bob", None),
        ],
    )

    stats1 = migrate_encrypt_session_headers(eng, batch_size=2)
    cdb._migrate_add_session_is_incognito_column(eng)
    cdb._migrate_session_incarnation(eng)
    assert stats1["migrated"] == 2
    assert stats1["already_encrypted"] == 1
    assert stats1["empty"] == 2
    assert stats1["batches_committed"] >= 1

    # Verify zero plaintext residue in raw SQLite bytes.
    raw_1 = _raw_headers(db_path, "s-plain-1")
    raw_2 = _raw_headers(db_path, "s-plain-2")
    raw_3 = _raw_headers(db_path, "s-enc-3")
    assert raw_1.startswith("enc:") and "sk-legacy-1" not in raw_1
    assert raw_2.startswith("enc:") and "sk-legacy-2" not in raw_2
    assert raw_3 == pre_encrypted  # Not double-encrypted

    # Repeated initialization is idempotent.
    stats2 = migrate_encrypt_session_headers(eng, batch_size=2)
    assert stats2["migrated"] == 0
    assert stats2["already_encrypted"] == 3
    assert _raw_headers(db_path, "s-plain-1") == raw_1

    # ORM reads & writes after migration work transparently.
    SL = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    db = SL()
    try:
        assert db.query(DbSession).filter_by(id="s-plain-1").one().headers == {"Authorization": "Bearer sk-legacy-1"}
        assert db.query(DbSession).filter_by(id="s-plain-2").one().headers == {"X-Api-Key": "sk-legacy-2"}
        assert db.query(DbSession).filter_by(id="s-enc-3").one().headers == {"Authorization": "Bearer sk-already-enc"}
        assert db.query(DbSession).filter_by(id="s-empty-4").one().headers == {}
        assert db.query(DbSession).filter_by(id="s-null-5").one().headers == {}

        # Update headers post-migration -> encrypted on disk.
        s4 = db.query(DbSession).filter_by(id="s-empty-4").one()
        s4.headers = {"Authorization": "Bearer sk-post-mig-new"}
        db.commit()
    finally:
        db.close()

    raw_4 = _raw_headers(db_path, "s-empty-4")
    assert raw_4.startswith("enc:") and "sk-post-mig-new" not in raw_4


def test_interrupted_migration_resumes_cleanly_without_data_loss(tmp_path, monkeypatch):
    _setup_isolated_key(tmp_path, monkeypatch)
    db_path = tmp_path / "interrupted.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [
            ("s-1", "alice", json.dumps({"Authorization": "Bearer sk-batch-1a"})),
            ("s-2", "alice", json.dumps({"Authorization": "Bearer sk-batch-1b"})),
            ("s-3", "bob", json.dumps({"Authorization": "Bearer sk-batch-2a"})),
            ("s-4", "bob", json.dumps({"Authorization": "Bearer sk-batch-2b"})),
        ],
    )

    real_encrypt = secret_storage.encrypt_json
    calls = {"n": 0}

    def flaky_encrypt(data):
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("simulated-power-loss-mid-batch-2")
        return real_encrypt(data)

    monkeypatch.setattr("core.session_header_migration.encrypt_json", flaky_encrypt)
    with pytest.raises(RuntimeError, match="simulated-power-loss"):
        migrate_encrypt_session_headers(eng, batch_size=2)

    # Batch 1 committed cleanly; batch 2 rolled back to intact plaintext.
    assert _raw_headers(db_path, "s-1").startswith("enc:")
    assert _raw_headers(db_path, "s-2").startswith("enc:")
    assert "sk-batch-2a" in _raw_headers(db_path, "s-3")
    assert "sk-batch-2b" in _raw_headers(db_path, "s-4")

    # Restore encrypt_json and resume migration cleanly.
    monkeypatch.setattr("core.session_header_migration.encrypt_json", real_encrypt)
    resumed = migrate_encrypt_session_headers(eng, batch_size=2)
    assert resumed["migrated"] == 2
    assert resumed["already_encrypted"] == 2

    report = verify_session_headers_readable(eng)
    assert report == {"total": 4, "encrypted": 4, "empty": 0, "plaintext": 0, "unreadable_ids": []}


def test_wrong_missing_key_and_malformed_ciphertext_fail_strictly_without_logging_secrets(
    tmp_path, monkeypatch, caplog
):
    orig_key = Fernet.generate_key()
    key_path = _setup_isolated_key(tmp_path, monkeypatch, key_bytes=orig_key)
    db_path = tmp_path / "keyloss.db"
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, poolclass=NullPool)
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    monkeypatch.setattr(session_manager_mod, "SessionLocal", SL)

    secret_val = "sk-do-not-leak-or-discard-777"
    db = SL()
    try:
        db.add(
            DbSession(
                id="s-enc",
                name="Encrypted",
                endpoint_url="https://api.example/v1/chat/completions",
                model="m1",
                owner="alice",
                headers={"Authorization": f"Bearer {secret_val}"},
                message_count=1,
            )
        )
        db.add(DbChatMessage(id="m1", session_id="s-enc", role="user", content="hi"))
        db.add(
            DbSession(
                id="s-good-empty",
                name="Empty Headers",
                endpoint_url="https://api.example/v1/chat/completions",
                model="m1",
                owner="alice",
                headers={},
                message_count=1,
            )
        )
        db.add(DbChatMessage(id="m2", session_id="s-good-empty", role="user", content="hello"))
        db.commit()
    finally:
        db.close()

    original_ct = _raw_headers(db_path, "s-enc")
    assert original_ct.startswith("enc:")

    # 1. Missing key: migration MUST refuse to auto-generate a mismatched key.
    key_path.unlink()
    secret_storage.reset_cached_key()
    with pytest.raises(SecretStorageError, match="missing"):
        migrate_encrypt_session_headers(eng)
    assert not key_path.exists(), "must not auto-generate a new key over encrypted DB"

    # Reading encrypted row with missing key raises SecretDecryptionError (NOT {}).
    db = SL()
    try:
        row = db.query(DbSession).filter_by(id="s-enc").one()
        with pytest.raises(SecretDecryptionError):
            _ = row.headers
        # Valid non-encrypted / empty row remains readable!
        assert db.query(DbSession).filter_by(id="s-good-empty").one().headers == {}
    finally:
        db.close()

    # 2. Wrong key: raises SecretDecryptionError, preserves ciphertext on disk,
    # startup hydration skips unreadable row while still loading valid sessions,
    # and logs contain zero plaintext/ciphertext secrets.
    wrong_key = Fernet.generate_key()
    key_path.write_bytes(wrong_key)
    os.chmod(key_path, 0o600)
    secret_storage.reset_cached_key()

    with caplog.at_level(logging.ERROR):
        mgr = SessionManager.__new__(SessionManager)
        mgr.sessions = {}
        mgr.upload_handler = None
        mgr.load_sessions()
        assert "s-good-empty" in mgr.sessions
        assert "s-enc" not in mgr.sessions

        with pytest.raises(SecretDecryptionError):
            mgr._load_session_from_db("s-enc")

    assert _raw_headers(db_path, "s-enc") == original_ct, "ciphertext must never be overwritten"
    assert secret_val not in caplog.text
    assert original_ct not in caplog.text

    # 3. Malformed encrypted token with valid key raises SecretDecryptionError.
    key_path.write_bytes(orig_key)
    secret_storage.reset_cached_key()
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("UPDATE sessions SET headers = 'enc:not-a-valid-fernet-token' WHERE id = 's-enc'")
        conn.commit()
    finally:
        conn.close()

    report = verify_session_headers_readable(eng)
    assert report["unreadable_ids"] == ["s-enc"]
    db = SL()
    try:
        with pytest.raises(SecretDecryptionError):
            _ = db.query(DbSession).filter_by(id="s-enc").one().headers
    finally:
        db.close()


def test_key_rotation_backup_and_no_silent_plaintext_rollback(tmp_path, monkeypatch):
    old_key = Fernet.generate_key()
    new_key = Fernet.generate_key()
    key_path = _setup_isolated_key(tmp_path, monkeypatch, key_bytes=old_key)
    db_path = tmp_path / "rotate.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [("s-1", "alice", json.dumps({"Authorization": "Bearer sk-rotate-me"}))],
    )
    migrate_encrypt_session_headers(eng)

    # Backup creates 0600 copy.
    backup_file = tmp_path / "backup_before_rotate.db"
    backup_sqlite_database(db_path, backup_file)
    assert backup_file.is_file()
    if os.name == "posix":
        assert (backup_file.stat().st_mode & 0o777) == 0o600

    # Key rotation re-encrypts atomically to new_key.
    res = rotate_session_headers_key(eng, old_key=old_key, new_key=new_key)
    assert res == {"rotated": 1, "skipped": 0}
    key_path.write_bytes(new_key)
    secret_storage.reset_cached_key()
    assert verify_session_headers_readable(eng)["encrypted"] == 1

    # Silent rollback MUST be refused.
    with pytest.raises(SecretStorageError, match="Refusing silent plaintext rollback"):
        emergency_rollback_session_headers_to_plaintext(eng)

    # Confirmed rollback without backup_path on SQLite MUST also be refused.
    with pytest.raises(SecretStorageError, match="explicit backup_path"):
        emergency_rollback_session_headers_to_plaintext(eng, confirm_plaintext_downgrade=True)

    # Explicit operator-confirmed emergency downgrade writes 0600 backup first and restores JSON.
    pre_rb_backup = tmp_path / "pre_rollback_enc.db"
    rb = emergency_rollback_session_headers_to_plaintext(
        eng, confirm_plaintext_downgrade=True, backup_path=pre_rb_backup
    )
    assert rb == {"restored_plaintext": 1, "skipped": 0}
    assert pre_rb_backup.is_file()
    assert _raw_headers(pre_rb_backup, "s-1").startswith("enc:")
    assert json.loads(_raw_headers(db_path, "s-1")) == {"Authorization": "Bearer sk-rotate-me"}


def test_rotate_session_headers_key_rejects_unused_batch_size():
    """batch_size was accepted and ignored; it must not look like a real knob."""
    with pytest.raises(TypeError):
        rotate_session_headers_key(None, old_key=b"a", new_key=b"b", batch_size=10)


def test_concurrent_startup_key_creation_and_migration(tmp_path, monkeypatch):
    key_path = _setup_isolated_key(tmp_path, monkeypatch)
    db_path = tmp_path / "concurrent.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [(f"s-{i}", "alice", json.dumps({"Authorization": f"Bearer sk-c-{i}"})) for i in range(12)],
    )

    barrier = threading.Barrier(4)
    keys_seen = []
    errors = []

    def startup_worker():
        try:
            barrier.wait(timeout=5)
            keys_seen.append(secret_storage.get_app_key_bytes())
            migrate_encrypt_session_headers(eng, batch_size=4)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=startup_worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    assert len(set(keys_seen)) == 1, "all concurrent startups must share one app key"
    assert key_path.is_file()
    if os.name == "posix":
        assert (key_path.stat().st_mode & 0o777) == 0o600
    report = verify_session_headers_readable(eng)
    assert report == {"total": 12, "encrypted": 12, "empty": 0, "plaintext": 0, "unreadable_ids": []}


def test_postgresql_json_column_migration_ddl(monkeypatch):
    """Verify PostgreSQL legacy JSON/JSONB columns emit ALTER COLUMN TYPE TEXT."""
    from core.session_header_migration import _ensure_postgresql_text_column

    executed_sql = []

    class _FakeConn:
        dialect = type("D", (), {"name": "postgresql"})()

        def execute(self, stmt, *a, **k):
            executed_sql.append(str(stmt))

    class _Ctx:
        def __enter__(self):
            return _FakeConn()

        def __exit__(self, *a):
            return False

    fake_engine = type("E", (), {"begin": lambda self: _Ctx()})()
    fake_inspector = type(
        "I",
        (),
        {
            "has_table": lambda self, name: name == "sessions",
            "get_columns": lambda self, name: [{"name": "headers", "type": "JSON"}],
        },
    )()
    monkeypatch.setattr("core.session_header_migration.sa_inspect", lambda conn: fake_inspector)

    changed = _ensure_postgresql_text_column(fake_engine)
    assert changed is True
    assert any("ALTER TABLE sessions ALTER COLUMN headers TYPE TEXT" in s for s in executed_sql)


def test_multiprocess_concurrent_first_boot_key_initialization(tmp_path):
    """BLOCKER-4 regression: competing OS processes starting simultaneously on an
    empty data directory must publish complete key material atomically and
    converge on one identical mode-0600 Fernet key with zero 0-byte reads."""
    import subprocess
    import sys
    import time

    repo_root = str(Path(__file__).resolve().parent.parent)
    worker_code = (
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "ready_dir = Path(sys.argv[1])\n"
        "go_file = Path(sys.argv[2])\n"
        "worker_id = sys.argv[3]\n"
        "from src import secret_storage\n"
        "(ready_dir / f'{worker_id}.ready').write_text('1', encoding='utf-8')\n"
        "deadline = time.monotonic() + 15.0\n"
        "while not go_file.exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise TimeoutError('go signal timeout')\n"
        "    time.sleep(0.002)\n"
        "key = secret_storage.get_app_key_bytes()\n"
        "tok = secret_storage.encrypt(f'payload-{worker_id}')\n"
        "print(json.dumps({'key': key.decode('ascii'), 'token': tok}))\n"
    )

    n_workers = 8
    for iteration in range(3):
        data_dir = tmp_path / f"run_{iteration}"
        ready_dir = data_dir / "ready"
        ready_dir.mkdir(parents=True)
        go_file = data_dir / "go"

        env = os.environ.copy()
        env["ODYSSEUS_DATA_DIR"] = str(data_dir)
        env["PYTHONPATH"] = repo_root

        procs = [
            subprocess.Popen(
                [sys.executable, "-c", worker_code, str(ready_dir), str(go_file), str(i)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env,
            )
            for i in range(n_workers)
        ]
        try:
            deadline = time.monotonic() + 15.0
            while len(list(ready_dir.glob("*.ready"))) < n_workers:
                assert time.monotonic() < deadline, "workers failed to reach barrier"
                time.sleep(0.01)
            go_file.write_text("go", encoding="utf-8")

            results = []
            for p in procs:
                stdout, stderr = p.communicate(timeout=15)
                assert p.returncode == 0, f"worker failed (rc={p.returncode}): {stderr}"
                results.append(json.loads(stdout.strip()))
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.wait(timeout=5)

        keys = {r["key"] for r in results}
        assert len(keys) == 1, f"expected 1 authoritative key, saw {len(keys)}"
        authoritative_key = next(iter(keys)).encode("ascii")
        fernet = Fernet(authoritative_key)
        for idx, res in enumerate(results):
            assert res["token"].startswith("enc:")
            assert fernet.decrypt(res["token"][4:].encode("ascii")).decode("utf-8") == f"payload-{idx}"

        key_file = data_dir / ".app_key"
        assert key_file.is_file()
        assert key_file.read_bytes().strip() == authoritative_key
        if os.name == "posix":
            assert (key_file.stat().st_mode & 0o777) == 0o600
        # No leftover temporary key files after publication.
        assert list(data_dir.glob("*.tmp")) == []


def test_key_init_fallback_when_os_link_unsupported_and_corrupt_key_fails_closed(tmp_path, monkeypatch):
    """BLOCKER-4 regression: lockfile fallback converges safely when os.link is
    unsupported, and genuinely corrupt or symlinked keys always fail closed."""
    import errno as _errno

    key_path = _setup_isolated_key(tmp_path, monkeypatch)

    def _unsupported_link(_src, _dst):
        raise OSError(_errno.EOPNOTSUPP, "hard links unsupported")

    monkeypatch.setattr(os, "link", _unsupported_link)

    barrier = threading.Barrier(4)
    keys: list[bytes] = []
    errors: list[Exception] = []

    def worker():
        try:
            barrier.wait(timeout=5)
            keys.append(secret_storage._create_key_exclusively())
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert not errors
    assert len(set(keys)) == 1
    assert key_path.read_bytes().strip() == keys[0]

    # Existing corrupt/empty key MUST fail closed and NEVER be regenerated.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    corrupt_key = _setup_isolated_key(corrupt_dir, monkeypatch)
    corrupt_key.write_bytes(b"")
    os.chmod(corrupt_key, 0o600)
    with pytest.raises(SecretStorageError, match="malformed or unreadable"):
        secret_storage.get_app_key_bytes()
    assert corrupt_key.read_bytes() == b""

    corrupt_key.write_bytes(b"corrupt-key-material")
    with pytest.raises(SecretStorageError, match="malformed or unreadable"):
        secret_storage._create_key_exclusively()
    assert corrupt_key.read_bytes() == b"corrupt-key-material"

    # Dangling symlink at .app_key MUST fail closed.
    if os.name == "posix":
        sym_dir = tmp_path / "sym"
        sym_dir.mkdir()
        sym_key = _setup_isolated_key(sym_dir, monkeypatch)
        sym_key.symlink_to(tmp_path / "nonexistent_target")
        with pytest.raises(SecretStorageError, match="symlink"):
            secret_storage.get_app_key_bytes()


def test_legacy_double_encoded_and_unusable_plaintext_rows_do_not_abort_migration(
    tmp_path, monkeypatch, caplog
):
    """A legacy plaintext row that is not a JSON object must not stop startup.

    Double-encoded rows (a JSON string holding the object, see the unwrap in
    routes/email/email_routes.py) are unwrapped and encrypted. Anything else
    that cannot be read as an object is encrypted in the same-row recovery
    column and logged by id only, so startup succeeds without losing
    the original value.
    """
    key = Fernet.generate_key()
    _setup_isolated_key(tmp_path, monkeypatch, key_bytes=key)
    secret = "sk-legacy-double-encoded-555"
    obj = {"Authorization": f"Bearer {secret}"}
    db_path = tmp_path / "legacy-odd.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [
            ("s-a-plain", "alice", json.dumps({"k": "v"})),
            ("s-b-double", "alice", json.dumps(json.dumps(obj))),
            ("s-c-triple", "alice", json.dumps(json.dumps(json.dumps({"x": "y"})))),
            ("s-d-list", "bob", json.dumps(["sk-in-list-should-not-log"])),
            ("s-e-scalar-str", "bob", json.dumps("sk-scalar-should-not-log")),
            ("s-f-malformed", "bob", "{sk-malformed-should-not-log"),
            ("s-g-number", "bob", "42"),
            ("s-h-too-deep", "bob", json.dumps(json.dumps(json.dumps(json.dumps({"z": "w"}))))),
        ],
    )

    with caplog.at_level(logging.WARNING, logger="core.session_header_migration"):
        stats = migrate_encrypt_session_headers(eng, batch_size=3)
    cdb._migrate_add_session_is_incognito_column(eng)
    cdb._migrate_session_incarnation(eng)

    assert stats["migrated"] == 3
    assert stats["quarantined"] == 5

    SL = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    db = SL()
    try:
        assert db.query(DbSession).filter_by(id="s-a-plain").one().headers == {"k": "v"}
        assert db.query(DbSession).filter_by(id="s-b-double").one().headers == obj
        assert db.query(DbSession).filter_by(id="s-c-triple").one().headers == {"x": "y"}
        for sid in ("s-d-list", "s-e-scalar-str", "s-f-malformed", "s-g-number", "s-h-too-deep"):
            assert db.query(DbSession).filter_by(id=sid).one().headers == {}, sid
    finally:
        db.close()

    raw_b = _raw_headers(db_path, "s-b-double")
    assert raw_b.startswith("enc:") and secret not in raw_b
    original_by_id = {
        "s-d-list": json.dumps(["sk-in-list-should-not-log"]),
        "s-e-scalar-str": json.dumps("sk-scalar-should-not-log"),
        "s-f-malformed": "{sk-malformed-should-not-log",
        "s-g-number": "42",
        "s-h-too-deep": json.dumps(json.dumps(json.dumps(json.dumps({"z": "w"})))),
    }
    quarantine_bytes = {}
    for sid, original in original_by_id.items():
        assert _raw_headers(db_path, sid) == "{}"
        with sqlite3.connect(db_path) as conn:
            raw = conn.execute("SELECT headers_quarantine FROM sessions WHERE id = ?", (sid,)).fetchone()[0]
        quarantine_bytes[sid] = raw
        assert raw.startswith("enc:"), sid
        recovered = secret_storage.decrypt_json_strict(raw, context=f"test[{sid}]")
        assert recovered == {
            _QUARANTINE_KEY: {
                "reason": "legacy value is not a JSON object",
                "original": original,
            }
        }
        assert recover_quarantined_session_headers(raw) == original
        assert sid in caplog.text
    assert "should-not-log" not in caplog.text
    assert secret not in caplog.text

    # Idempotent: a second run leaves everything as is.
    stats2 = migrate_encrypt_session_headers(eng, batch_size=3)
    assert stats2["migrated"] == 0
    assert stats2["quarantined"] == 0
    assert stats2["already_encrypted"] == 3
    assert stats2["empty"] == 5
    with sqlite3.connect(db_path) as conn:
        assert dict(conn.execute("SELECT id, headers_quarantine FROM sessions WHERE headers_quarantine IS NOT NULL")) == quarantine_bytes
    assert verify_session_headers_readable(eng)["unreadable_ids"] == []


def test_wrong_key_still_aborts_migration_alongside_unusable_plaintext_row(tmp_path, monkeypatch):
    """Quarantine is for unreadable plaintext only; a wrong key stays a hard stop."""
    _setup_isolated_key(tmp_path, monkeypatch, key_bytes=Fernet.generate_key())
    foreign_ct = secret_storage.encrypt_json({"Authorization": "Bearer sk-other-key"})
    key_path = _setup_isolated_key(tmp_path, monkeypatch, key_bytes=Fernet.generate_key())
    assert key_path.exists()
    db_path = tmp_path / "wrongkey.db"
    eng = _create_legacy_plaintext_db(
        db_path,
        [
            ("s-a-enc", "alice", foreign_ct),
            ("s-b-list", "alice", json.dumps([1, 2])),
        ],
    )
    with pytest.raises(SecretDecryptionError):
        migrate_encrypt_session_headers(eng)
    assert _raw_headers(db_path, "s-a-enc") == foreign_ct


def test_import_core_database_survives_double_encoded_legacy_session_headers(tmp_path):
    """Startup path: `import core.database` runs init_db() at import time."""
    import subprocess
    import sys

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    _create_legacy_plaintext_db(
        data_dir / "app.db",
        [
            ("a", "alice", json.dumps({"k": "v"})),
            ("b", "alice", json.dumps(json.dumps({"k": "v"}))),
            ("c", "alice", json.dumps([1, 2])),
        ],
    ).dispose()

    repo_root = str(Path(__file__).resolve().parent.parent)
    env = os.environ.copy()
    env["ODYSSEUS_DATA_DIR"] = str(data_dir)
    env["PYTHONPATH"] = os.pathsep.join(p for p in (repo_root, env.get("PYTHONPATH", "")) if p)
    env.pop("DATABASE_URL", None)
    code = (
        "import sqlite3, sys\n"
        "import core.database\n"
        "conn = sqlite3.connect(sys.argv[1])\n"
        "rows = dict(conn.execute('SELECT id, headers FROM sessions').fetchall())\n"
        "assert rows['a'].startswith('enc:'), rows['a']\n"
        "assert rows['b'].startswith('enc:'), rows['b']\n"
        "assert rows['c'] == '{}'\n"
        "from src.secret_storage import decrypt_json_strict\n"
        "raw_q = conn.execute(\"SELECT headers_quarantine FROM sessions WHERE id = 'c'\").fetchone()[0]\n"
        "q = decrypt_json_strict(raw_q, context='startup-test')\n"
        "assert q['__odysseus_session_headers_quarantine_v1__']['original'] == '[1, 2]'\n"
        "print('ok')\n"
    )
    for _ in range(2):  # second start must succeed too
        proc = subprocess.run(
            [sys.executable, "-c", code, str(data_dir / "app.db")],
            capture_output=True,
            text=True,
            env=env,
            cwd=repo_root,
            timeout=120,
        )
        assert proc.returncode == 0, proc.stderr[-2000:]
        assert proc.stdout.strip().endswith("ok")
