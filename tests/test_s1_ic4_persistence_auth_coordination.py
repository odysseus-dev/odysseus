"""Integration tests for S1-IC4: unified SEC-4 account deletion + SEC-5B persistence/incognito coordination."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from core.auth import AuthManager
from core.database import Base, ChatMessage, GalleryImage, Session as DbSession, utcnow_naive
from routes.auth_routes import setup_auth_routes
from src.incognito_cleanup import purge_incognito_sessions


def _make_isolated_db(tmp_path: Path):
    db_path = tmp_path / "s1_ic4.db"
    engine = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(bind=engine)
    factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return engine, factory


def _make_auth_client(tmp_path: Path, mgr: AuthManager, session_manager):
    app = FastAPI()
    app.state.auth_manager = mgr
    app.state.session_manager = session_manager
    app.state.invalidate_token_cache = lambda: None
    app.include_router(setup_auth_routes(mgr))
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
