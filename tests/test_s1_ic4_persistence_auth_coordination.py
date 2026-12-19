"""Integration tests for S1-IC4: unified SEC-4 account deletion + SEC-5B persistence/incognito coordination."""

from __future__ import annotations

from datetime import timedelta
import json
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from core.auth import AuthManager
from core.database import (
    BackgroundToolJob,
    Base,
    CalendarCal,
    CalendarEvent,
    ChatMessage,
    Document,
    DocumentVersion,
    EmailAccountOwnerLock,
    GalleryAlbum,
    GalleryImage,
    ScheduledTask,
    Session as DbSession,
    TaskRun,
    UserTool,
    UserToolData,
    utcnow_naive,
)
from routes.auth_routes import setup_auth_routes
from src.incognito_cleanup import purge_incognito_sessions
from src.upload_handler import UploadHandler


def _make_isolated_db(tmp_path: Path, *, enforce_foreign_keys: bool = True):
    db_path = tmp_path / "s1_ic4.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    if enforce_foreign_keys:
        @event.listens_for(engine, "connect")
        def _set_sqlite_pragma(dbapi_conn, _connection_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _make_auth_client(tmp_path: Path, mgr: AuthManager, session_manager, upload_handler=None):
    from routes import auth_routes as auth_routes_mod

    app = FastAPI()
    app.state.auth_manager = mgr
    app.state.session_manager = session_manager
    app.state.upload_handler = upload_handler
    app.state.invalidate_token_cache = lambda: None
    app.include_router(auth_routes_mod.setup_auth_routes(mgr))
    client = TestClient(app)
    token = mgr.create_session_trusted("admin")
    assert token is not None
    client.cookies.set("odysseus_session", token)
    return client


def test_account_deletion_unifies_encrypted_sessions_incognito_and_post_commit_image_cleanup(
    tmp_path, monkeypatch
):
    from src import secret_storage

    monkeypatch.setattr(secret_storage, "_KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setattr(secret_storage, "_fernet", None)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)

    img_dir = tmp_path / "generated_images"
    img_dir.mkdir()
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(img_dir))
    monkeypatch.setattr("src.session_image_cleanup.GENERATED_IMAGES_DIR", str(img_dir))

    _engine, factory = _make_isolated_db(tmp_path)
    monkeypatch.setattr("core.database.SessionLocal", factory)

    alice_img = img_dir / "alice_secret.png"
    bob_img = img_dir / "bob_keep.png"
    shared_img = img_dir / "shared_keep.png"
    for p in (alice_img, bob_img, shared_img):
        p.write_bytes(b"PNG-DATA")

    with factory() as db:
        s_alice = DbSession(
            id="s-alice-norm",
            name="Alice Chat",
            endpoint_url="http://127.0.0.1:8080/v1/chat/completions",
            model="test-model",
            owner="alice",
            is_incognito=False,
            headers={"Authorization": "Bearer alice-secret-tok"},
        )
        s_alice_inc = DbSession(
            id="s-alice-inc",
            name="Incognito",
            endpoint_url="http://127.0.0.1:8080/v1/chat/completions",
            model="test-model",
            owner="Alice",  # mixed-case legacy owner
            is_incognito=True,
            headers={"X-Api-Key": "alice-inc-secret"},
        )
        s_bob = DbSession(
            id="s-bob-inc",
            name="Bob Incognito",
            endpoint_url="http://127.0.0.1:8080/v1/chat/completions",
            model="test-model",
            owner="bob",
            is_incognito=True,
            headers={"Authorization": "Bearer bob-tok"},
        )
        s_shared = DbSession(
            id="s-shared-null",
            name="Shared Template",
            endpoint_url="http://127.0.0.1:8080/v1/chat/completions",
            model="test-model",
            owner=None,
            is_incognito=False,
            headers={"X-Shared": "keep"},
        )
        db.add_all([s_alice, s_alice_inc, s_bob, s_shared])
        db.add_all([
            ChatMessage(id="m-a1", session_id="s-alice-norm", role="user", content="alice msg"),
            ChatMessage(id="m-a2", session_id="s-alice-inc", role="user", content="alice inc msg"),
            ChatMessage(id="m-b1", session_id="s-bob-inc", role="user", content="bob msg"),
            ChatMessage(id="m-s1", session_id="s-shared-null", role="user", content="shared msg"),
            GalleryImage(id="img-a", filename="alice_secret.png", session_id="s-alice-norm", owner="alice"),
            GalleryImage(id="img-b", filename="bob_keep.png", session_id="s-bob-inc", owner="bob"),
            GalleryImage(id="img-s", filename="shared_keep.png", session_id="s-shared-null", owner=None),
        ])
        db.commit()

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    mgr.create_user("bob", "BobPass12345!", is_admin=False)

    notified: list[tuple[str | None, str]] = []
    sm = SimpleNamespace(
        sessions={
            "s-alice-norm": SimpleNamespace(owner="alice"),
            "s-alice-inc": SimpleNamespace(owner="Alice"),
            "s-bob-inc": SimpleNamespace(owner="bob"),
            "s-shared-null": SimpleNamespace(owner=None),
        },
        _session_deleted=lambda owner, sid: notified.append((owner, sid)),
    )

    client = _make_auth_client(tmp_path, mgr, sm)
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 200
    assert resp.json()["ok"] is True

    # Alice's regular and incognito sessions, messages, and confined images are purged
    with factory() as db:
        remaining_ids = {r[0] for r in db.query(DbSession.id).all()}
        assert "s-alice-norm" not in remaining_ids
        assert "s-alice-inc" not in remaining_ids
        # Bob and owner IS NULL shared sessions are strictly preserved
        assert "s-bob-inc" in remaining_ids
        assert "s-shared-null" in remaining_ids
        assert db.query(ChatMessage).filter(ChatMessage.session_id.in_(["s-alice-norm", "s-alice-inc"])).count() == 0
        assert db.query(ChatMessage).filter(ChatMessage.session_id == "s-shared-null").count() == 1
        assert db.query(ChatMessage).filter(ChatMessage.session_id == "s-bob-inc").count() == 1

    assert not alice_img.exists()
    assert bob_img.exists()
    assert shared_img.exists()
    assert "s-alice-norm" not in sm.sessions
    assert "s-alice-inc" not in sm.sessions
    assert "s-bob-inc" in sm.sessions
    assert "s-shared-null" in sm.sessions
    assert {sid for _o, sid in notified} == {"s-alice-norm", "s-alice-inc"}

    # Username reuse: recreating 'alice' inherits zero prior sessions
    assert mgr.create_user("alice", "NewAlicePass12345!", is_admin=False) is True
    with factory() as db:
        assert db.query(DbSession).filter(DbSession.owner.ilike("alice")).count() == 0


def test_account_deletion_rollback_preserves_images_sessions_and_user(tmp_path, monkeypatch):
    img_dir = tmp_path / "generated_images"
    img_dir.mkdir()
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(img_dir))
    monkeypatch.setattr("src.session_image_cleanup.GENERATED_IMAGES_DIR", str(img_dir))

    _engine, factory = _make_isolated_db(tmp_path)

    alice_img = img_dir / "alice_rollback.png"
    alice_img.write_bytes(b"KEEP-ON-ROLLBACK")

    with factory() as db:
        db.add(DbSession(id="s-rb", name="Rollback Chat", endpoint_url="http://127.0.0.1:8080/v1/chat/completions", model="test-model", owner="alice", is_incognito=False))
        db.add(GalleryImage(id="img-rb", filename="alice_rollback.png", session_id="s-rb", owner="alice"))
        db.commit()

    commit_calls = {"count": 0}

    class FailingCommitSession:
        def __init__(self, real_db):
            self._db = real_db

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            self._db.rollback()
            self._db.close()

        def commit(self):
            commit_calls["count"] += 1
            # First commit is auth_manager.delete_user()'s token revocation;
            # fail the second commit (Stage 1 account data purge).
            if commit_calls["count"] >= 2:
                raise RuntimeError("simulated commit failure")
            return self._db.commit()

        def __getattr__(self, item):
            return getattr(self._db, item)

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    sm = SimpleNamespace(sessions={"s-rb": SimpleNamespace(owner="alice")})

    monkeypatch.setattr("core.database.SessionLocal", lambda: FailingCommitSession(factory()))

    client = _make_auth_client(tmp_path, mgr, sm)
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 500

    # Rollback preserved user account, DB session, in-memory cache, and confined image file
    assert "alice" in mgr.users
    assert alice_img.exists()
    assert "s-rb" in sm.sessions
    with factory() as db:
        assert db.query(DbSession).filter(DbSession.id == "s-rb").count() == 1


def test_incognito_cleanup_case_normalized_owner_protects_active_streams_and_shared_null(tmp_path):
    _engine, factory = _make_isolated_db(tmp_path)
    old_ts = utcnow_naive() - timedelta(hours=2)

    with factory() as db:
        db.add_all([
            DbSession(id="inc-idle", name="Incognito", endpoint_url="http://127.0.0.1:8080/v1/chat/completions", model="test-model", owner="Alice", is_incognito=True, created_at=old_ts, updated_at=old_ts, last_accessed=old_ts),
            DbSession(id="inc-live", name="Incognito", endpoint_url="http://127.0.0.1:8080/v1/chat/completions", model="test-model", owner="alice", is_incognito=True, created_at=old_ts, updated_at=old_ts, last_accessed=old_ts),
            DbSession(id="inc-shared", name="Incognito", endpoint_url="http://127.0.0.1:8080/v1/chat/completions", model="test-model", owner=None, is_incognito=True, created_at=old_ts, updated_at=old_ts, last_accessed=old_ts),
            DbSession(id="norm-nobody", name="Nobody", endpoint_url="http://127.0.0.1:8080/v1/chat/completions", model="test-model", owner="alice", is_incognito=False, created_at=old_ts, updated_at=old_ts, last_accessed=old_ts),
        ])
        db.commit()

    res = purge_incognito_sessions(
        owner="alice",
        session_factory=factory,
        active_streams={"inc-live"},
        grace_minutes=10,
    )
    assert res["deleted"] == 1
    assert res["skipped_active"] == 1

    with factory() as db:
        ids = {r[0] for r in db.query(DbSession.id).all()}
        assert "inc-idle" not in ids
        assert "inc-live" in ids
        assert "inc-shared" in ids
        assert "norm-nobody" in ids


def test_account_deletion_fk_integrity_calendar_user_tools_and_background_jobs(tmp_path, monkeypatch):
    """BLOCKER-1 regression: deleting an account with CalendarEvent, UserToolData,
    BackgroundToolJob, DocumentVersion, TaskRun, and GalleryAlbum succeeds with
    SQLite PRAGMA foreign_keys=ON while preserving bob and owner IS NULL rows."""
    from src import secret_storage

    monkeypatch.setattr(secret_storage, "_KEY_PATH", tmp_path / ".app_key")
    monkeypatch.setattr(secret_storage, "_fernet", None)
    monkeypatch.setattr(secret_storage, "_key_bytes", None)

    img_dir = tmp_path / "generated_images"
    img_dir.mkdir()
    monkeypatch.setattr("src.constants.GENERATED_IMAGES_DIR", str(img_dir))
    monkeypatch.setattr("src.session_image_cleanup.GENERATED_IMAGES_DIR", str(img_dir))
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(tmp_path / "deep_research"))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr("routes.prefs_routes.PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setattr("routes.email.email_helpers.SCHEDULED_DB", str(tmp_path / "scheduled.db"))

    _engine, factory = _make_isolated_db(tmp_path, enforce_foreign_keys=True)
    monkeypatch.setattr("core.database.SessionLocal", factory)

    now = utcnow_naive()
    with factory() as db:
        db.add_all([
            DbSession(id="s-alice", name="Alice", endpoint_url="http://x", model="m", owner="alice", headers={"Authorization": "Bearer secret"}),
            DbSession(id="s-bob", name="Bob", endpoint_url="http://x", model="m", owner="bob"),
            DbSession(id="s-null", name="Shared", endpoint_url="http://x", model="m", owner=None),
            CalendarCal(id="cal-alice", owner="Alice", name="Alice Cal"),
            CalendarCal(id="cal-bob", owner="bob", name="Bob Cal"),
            CalendarCal(id="cal-null", owner=None, name="Shared Cal"),
            UserTool(id="tool-alice", name="Alice Tool", html_content="<p>a</p>", scope="global", owner="alice", session_id="s-alice"),
            UserTool(id="tool-bob", name="Bob Tool", html_content="<p>b</p>", scope="global", owner="bob", session_id="s-bob"),
            UserTool(id="tool-null", name="Shared Tool", html_content="<p>s</p>", scope="global", owner=None, session_id="s-alice"),
            Document(id="doc-alice", title="Alice Doc", owner="alice", session_id="s-alice"),
            Document(id="doc-bob", title="Bob Doc", owner="bob", session_id="s-bob"),
            ScheduledTask(id="task-a2", name="Followup", schedule="once", prompt="p2", owner="alice"),
            ScheduledTask(id="task-a1", name="Primary", schedule="once", prompt="p1", owner="alice", session_id="s-alice", then_task_id="task-a2"),
            ScheduledTask(id="task-bob", name="Bob Task", schedule="once", prompt="pb", owner="bob"),
            GalleryAlbum(id="alb-alice", name="Alice Album", owner="alice"),
            GalleryAlbum(id="alb-bob", name="Bob Album", owner="bob"),
            EmailAccountOwnerLock(owner_key="alice"),
            EmailAccountOwnerLock(owner_key="bob"),
            EmailAccountOwnerLock(owner_key=""),
        ])
        db.flush()
        db.add_all([
            CalendarEvent(uid="ev-alice-1", calendar_id="cal-alice", summary="Alice Meeting", dtstart=now, dtend=now + timedelta(hours=1)),
            CalendarEvent(uid="ev-bob-1", calendar_id="cal-bob", summary="Bob Meeting", dtstart=now, dtend=now + timedelta(hours=1)),
            CalendarEvent(uid="ev-null-1", calendar_id="cal-null", summary="Shared Event", dtstart=now, dtend=now + timedelta(hours=1)),
            UserToolData(tool_id="tool-alice", key="secret", value="alice-val"),
            UserToolData(tool_id="tool-bob", key="keep", value="bob-val"),
            UserToolData(tool_id="tool-null", key="shared", value="shared-val"),
            BackgroundToolJob(id="bg-alice", session_id="s-alice", owner="alice", tool="shell", query="echo a", status="completed"),
            BackgroundToolJob(id="bg-bob", session_id="s-bob", owner="bob", tool="shell", query="echo b", status="completed"),
            DocumentVersion(id="dv-alice", document_id="doc-alice", version_number=1, content="v1"),
            DocumentVersion(id="dv-bob", document_id="doc-bob", version_number=1, content="v1"),
            TaskRun(id="tr-alice", task_id="task-a1", status="completed"),
            TaskRun(id="tr-bob", task_id="task-bob", status="completed"),
            GalleryImage(id="img-alice", filename="alice_a.png", session_id="s-alice", album_id="alb-alice", owner="alice"),
            GalleryImage(id="img-null", filename="shared_a.png", session_id=None, album_id="alb-alice", owner=None),
            GalleryImage(id="img-bob", filename="bob_a.png", session_id="s-bob", album_id="alb-bob", owner="bob"),
        ])
        db.commit()

    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    mgr.create_user("bob", "BobPass12345!", is_admin=False)

    client = _make_auth_client(tmp_path, mgr, SimpleNamespace(sessions={}))
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True

    with factory() as db:
        assert db.query(CalendarCal).filter(CalendarCal.id == "cal-alice").count() == 0
        assert db.query(CalendarEvent).filter(CalendarEvent.uid == "ev-alice-1").count() == 0
        assert db.query(CalendarEvent).filter(CalendarEvent.uid == "ev-bob-1").count() == 1
        assert db.query(CalendarEvent).filter(CalendarEvent.uid == "ev-null-1").count() == 1

        assert db.query(UserTool).filter(UserTool.id == "tool-alice").count() == 0
        assert db.query(UserToolData).filter(UserToolData.tool_id == "tool-alice").count() == 0
        assert db.query(UserToolData).filter(UserToolData.tool_id == "tool-bob").count() == 1
        shared_tool = db.query(UserTool).filter(UserTool.id == "tool-null").first()
        assert shared_tool is not None and shared_tool.session_id is None
        assert db.query(UserToolData).filter(UserToolData.tool_id == "tool-null").count() == 1

        assert db.query(BackgroundToolJob).filter(BackgroundToolJob.id == "bg-alice").count() == 0
        assert db.query(BackgroundToolJob).filter(BackgroundToolJob.id == "bg-bob").count() == 1

        assert db.query(DocumentVersion).filter(DocumentVersion.id == "dv-alice").count() == 0
        assert db.query(DocumentVersion).filter(DocumentVersion.id == "dv-bob").count() == 1
        assert db.query(TaskRun).filter(TaskRun.id == "tr-alice").count() == 0
        assert db.query(TaskRun).filter(TaskRun.id == "tr-bob").count() == 1
        assert db.query(ScheduledTask).filter(ScheduledTask.id.in_(["task-a1", "task-a2"])).count() == 0
        assert db.query(ScheduledTask).filter(ScheduledTask.id == "task-bob").count() == 1

        assert db.query(GalleryAlbum).filter(GalleryAlbum.id == "alb-alice").count() == 0
        assert db.query(GalleryAlbum).filter(GalleryAlbum.id == "alb-bob").count() == 1
        shared_img = db.query(GalleryImage).filter(GalleryImage.id == "img-null").first()
        assert shared_img is not None and shared_img.album_id is None

        lock_keys = {r[0] for r in db.query(EmailAccountOwnerLock.owner_key).all()}
        assert "alice" not in lock_keys
        assert {"bob", ""}.issubset(lock_keys)


def test_account_deletion_fails_closed_on_non_sql_error_preserves_tombstone_and_recovers_on_retry(
    tmp_path, monkeypatch
):
    """BLOCKER-2 regression: non-SQL cleanup failure keeps the deleting tombstone
    across restarts, blocks username reuse, and recovers cleanly on idempotent retry."""
    _engine, factory = _make_isolated_db(tmp_path, enforce_foreign_keys=True)
    monkeypatch.setattr("core.database.SessionLocal", factory)

    prefs_path = tmp_path / "prefs.json"
    prefs_path.write_text(json.dumps({
        "_users": {"alice": {"theme": "dark"}, "bob": {"theme": "light"}}
    }), encoding="utf-8")
    dr_dir = tmp_path / "deep_research"
    dr_dir.mkdir()
    (dr_dir / "alice_report.json").write_text(json.dumps({"owner": "alice", "q": "secret"}), encoding="utf-8")
    (dr_dir / "bob_report.json").write_text(json.dumps({"owner": "bob", "q": "keep"}), encoding="utf-8")
    mem_file = tmp_path / "memory.json"
    mem_file.write_text(json.dumps([
        {"owner": "alice", "text": "alice private"},
        {"owner": "bob", "text": "bob private"},
    ]), encoding="utf-8")

    sched_db = tmp_path / "scheduled.db"
    sconn = sqlite3.connect(sched_db)
    sconn.execute("CREATE TABLE email_summaries (id TEXT PRIMARY KEY, owner TEXT, body TEXT)")
    sconn.execute("INSERT INTO email_summaries VALUES ('s1', 'alice', 'alice secret summary')")
    sconn.execute("INSERT INTO email_summaries VALUES ('s2', 'bob', 'bob summary')")
    sconn.commit()
    sconn.close()

    monkeypatch.setattr("routes.prefs_routes.PREFS_FILE", str(prefs_path))
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(dr_dir))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(mem_file))
    monkeypatch.setattr("routes.email.email_helpers.SCHEDULED_DB", str(sched_db))

    auth_path = tmp_path / "auth.json"
    mgr = AuthManager(str(auth_path))
    mgr.setup("admin", "AdminPass12345!")
    mgr.signup_enabled = True
    mgr.create_user("alice", "AlicePass12345!", is_admin=False)
    mgr.create_user("bob", "BobPass12345!", is_admin=False)

    # Simulate a transient failure in prefs purge while other stores run.
    import routes.prefs_routes as prefs_routes_mod
    real_purge_prefs = prefs_routes_mod.purge_user_prefs
    fail_state = {"fail_prefs": True}

    def flaky_purge_prefs(target_owner: str) -> int:
        if fail_state["fail_prefs"]:
            raise OSError("simulated prefs I/O failure")
        return real_purge_prefs(target_owner)

    monkeypatch.setattr(prefs_routes_mod, "purge_user_prefs", flaky_purge_prefs)

    client = _make_auth_client(tmp_path, mgr, SimpleNamespace(sessions={}))
    resp = client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert resp.status_code == 500
    assert "prefs" in resp.json()["detail"].lower()

    # Tombstone MUST remain intact; username reuse MUST be blocked.
    assert "alice" not in mgr.users
    assert "alice" in mgr.deleting_users
    assert mgr.is_username_available("alice") is False
    assert mgr.create_user("alice", "NewAlicePass12345!", is_admin=False) is False

    # Independent stores already progressed cleanly without clobbering bob.
    assert not (dr_dir / "alice_report.json").exists()
    assert (dr_dir / "bob_report.json").exists()

    # Simulate full process restart: reload AuthManager from disk.
    restarted_mgr = AuthManager(str(auth_path))
    assert "alice" not in restarted_mgr.users
    assert "alice" in restarted_mgr.deleting_users
    assert restarted_mgr.is_username_available("alice") is False
    assert restarted_mgr.create_user("alice", "NewAlicePass12345!", is_admin=False) is False

    # Resolve the transient prefs failure and retry deletion after restart.
    fail_state["fail_prefs"] = False
    retry_client = _make_auth_client(tmp_path, restarted_mgr, SimpleNamespace(sessions={}))
    retry_resp = retry_client.request("DELETE", "/api/auth/users", json={"username": "alice"})
    assert retry_resp.status_code == 200, retry_resp.text
    assert retry_resp.json()["ok"] is True

    # Tombstone is now cleared, all stores are clean, bob is preserved, and reuse is safe.
    assert "alice" not in restarted_mgr.deleting_users
    assert restarted_mgr.is_username_available("alice") is True
    assert json.loads(prefs_path.read_text(encoding="utf-8")) == {"_users": {"bob": {"theme": "light"}}}
    assert json.loads(mem_file.read_text(encoding="utf-8")) == [{"owner": "bob", "text": "bob private"}]
    sconn = sqlite3.connect(sched_db)
    try:
        rows = sconn.execute("SELECT id, owner FROM email_summaries ORDER BY id").fetchall()
    finally:
        sconn.close()
    assert rows == [("s2", "bob")]
    assert restarted_mgr.create_user("alice", "FreshAlicePass12345!", is_admin=False) is True


def test_account_deletion_upload_index_synchronization_concurrent_writes_and_backup_sync(
    tmp_path, monkeypatch
):
    """BLOCKER-2 regression: account deletion coordinates uploads.json purge with
    UploadHandler locking, syncs uploads.json.bak, preserves concurrent uploads
    from other users and ownerless rows, and fails closed on corrupt index."""
    _engine, factory = _make_isolated_db(tmp_path, enforce_foreign_keys=True)
    monkeypatch.setattr("core.database.SessionLocal", factory)
    monkeypatch.setattr("routes.prefs_routes.PREFS_FILE", str(tmp_path / "prefs.json"))
    monkeypatch.setattr("routes.auth_routes.DEEP_RESEARCH_DIR", str(tmp_path / "deep_research"))
    monkeypatch.setattr("routes.auth_routes.MEMORY_FILE", str(tmp_path / "memory.json"))
    monkeypatch.setattr("routes.email.email_helpers.SCHEDULED_DB", str(tmp_path / "scheduled.db"))

    base_dir = tmp_path / "base"
    upload_dir = tmp_path / "uploads"
    base_dir.mkdir()
    upload_dir.mkdir()
    handler = UploadHandler(base_dir=str(base_dir), upload_dir=str(upload_dir))
    uploads_db = upload_dir / "uploads.json"
    initial_index = {
        "alice:h1": {"id": "a1.txt", "owner": "alice", "hash": "h1"},
        "Alice:h2": {"id": "a2.txt", "owner": " Alice ", "hash": "h2"},
        "bob:h3": {"id": "b1.txt", "owner": "bob", "hash": "h3"},
        "h4": {"id": "shared.txt", "owner": None, "hash": "h4"},
    }
    handler._atomic_write_json(str(uploads_db), initial_index, sync_backup=True)

    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def concurrent_bob_inserts():
        try:
            barrier.wait(timeout=5)
            for idx in range(15):
                with handler._index_transaction():
                    cur = handler._load_upload_index(fail_on_error=True)
                    cur[f"bob:concurrent-{idx}"] = {
                        "id": f"bob-{idx}.txt",
                        "owner": "bob",
                        "hash": f"ch-{idx}",
                    }
                    handler._atomic_write_json(str(uploads_db), cur)
        except Exception as exc:
            errors.append(exc)

    t = threading.Thread(target=concurrent_bob_inserts)
    t.start()
    barrier.wait(timeout=5)
    removed = handler.purge_owner_entries("alice")
    t.join(timeout=10)

    assert not errors
    assert removed == 2

    live_idx = json.loads(uploads_db.read_text(encoding="utf-8"))
    bak_idx = json.loads((upload_dir / "uploads.json.bak").read_text(encoding="utf-8"))
    assert "alice:h1" not in live_idx
    assert "Alice:h2" not in live_idx
    assert "alice:h1" not in bak_idx
    assert "Alice:h2" not in bak_idx
    assert "bob:h3" in live_idx
    assert "h4" in live_idx
    for idx in range(15):
        assert f"bob:concurrent-{idx}" in live_idx

    # Corrupt live uploads.json must fail closed and retain tombstone on account deletion.
    uploads_db.write_text("{corrupt", encoding="utf-8")
    mgr = AuthManager(str(tmp_path / "auth.json"))
    mgr.setup("admin", "AdminPass12345!")
    mgr.create_user("carol", "CarolPass12345!", is_admin=False)
    client = _make_auth_client(tmp_path, mgr, SimpleNamespace(sessions={}), upload_handler=handler)
    resp = client.request("DELETE", "/api/auth/users", json={"username": "carol"})
    assert resp.status_code == 500
    assert "uploads" in resp.json()["detail"].lower()
    assert "carol" in mgr.deleting_users
    assert mgr.create_user("carol", "CarolPass12345!", is_admin=False) is False

    # Restore valid uploads.json and retry deletion -> succeeds and clears tombstone.
    handler._atomic_write_json(str(uploads_db), live_idx, sync_backup=True)
    retry = client.request("DELETE", "/api/auth/users", json={"username": "carol"})
    assert retry.status_code == 200
    assert "carol" not in mgr.deleting_users
