"""Production-path tests for SEC-5B explicit incognito lifecycle and cleanup integrity.

Uses real SQLite databases (no mocked DB sessions) and FastAPI TestClient to
qualify:
- Legacy schema migration adding `sessions.is_incognito` without inferring from
  historical `"Nobody"` / `"Incognito"` titles (plus PostgreSQL DDL verification).
- Explicit `POST /api/session` + `static/js/sessions.js` browser-to-backend
  contract for ordinary vs incognito sessions.
- Deceptive-name preservation (`"Nobody"` and `"Incognito"` with
  `is_incognito=False`) across startup purge, `GET /api/sessions`,
  `POST /api/sessions/auto-sort`, and `session_actions.run_auto_sort`.
- Strict owner isolation for sessions AND associated gallery images/blobs.
- Active-stream, active-run (`agent_runs.is_active`), `active_incognito_id`,
  and recent-activity protection.
- Concurrent cleanup thread safety (zero SQLite write-lock failures), bounded
  batching, Harness V2 `_session_deleted` observer hook, retry-safe idempotency,
  and content-free destructive-operation audit logging.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
import json
import logging
from pathlib import Path
import sqlite3
import threading
import uuid

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
from core.database import (
    Base,
    ChatMessage as DbChatMessage,
    Document as DbDocument,
    GalleryImage as DbGalleryImage,
    Session as DbSession,
    _migrate_add_session_is_incognito_column,
    utcnow_naive,
)
import core.session_manager as sm_mod
from core.session_manager import SessionManager
import routes.session_routes as session_routes_mod
import src.agent_runs as agent_runs_mod
import src.incognito_cleanup as inc_mod
import src.session_actions as session_actions_mod
import src.session_image_cleanup as img_cleanup_mod


def _make_real_db(tmp_path: Path, name: str = "incog.db"):
    db_path = tmp_path / name
    eng = create_engine(
        f"sqlite:///{db_path}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    Base.metadata.create_all(eng)
    SL = sessionmaker(bind=eng, autoflush=False, autocommit=False)
    return db_path, eng, SL


def _patch_session_locals(monkeypatch, SL):
    monkeypatch.setattr(cdb, "SessionLocal", SL)
    monkeypatch.setattr(sm_mod, "SessionLocal", SL)
    monkeypatch.setattr(session_routes_mod, "SessionLocal", SL)
    monkeypatch.setattr(inc_mod, "SessionLocal", SL)


def test_is_incognito_migration_preserves_legacy_nobody_and_incognito_titles(tmp_path):
    """Adding `is_incognito` MUST default all existing rows to False (never infer from name)."""
    db_path = tmp_path / "legacy_names.db"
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
                archived BOOLEAN DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        conn.execute(
            "INSERT INTO sessions (id, name, endpoint_url, model, owner) VALUES "
            "('leg-1', 'Nobody', '', '', 'alice'), ('leg-2', 'Incognito', '', '', 'bob')"
        )
        conn.commit()
    finally:
        conn.close()

    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False}, poolclass=NullPool)
    _migrate_add_session_is_incognito_column(eng)
    # Idempotent repeat run.
    _migrate_add_session_is_incognito_column(eng)

    conn = sqlite3.connect(db_path)
    try:
        rows = dict(conn.execute("SELECT id, is_incognito FROM sessions").fetchall())
        assert rows == {"leg-1": 0, "leg-2": 0}
    finally:
        conn.close()


def test_is_incognito_postgresql_migration_ddl(monkeypatch):
    executed = []

    class _FakeConn:
        dialect = type("D", (), {"name": "postgresql"})()

        def execute(self, stmt, *a, **k):
            executed.append(str(stmt))

    class _Ctx:
        def __enter__(self):
            return _FakeConn()

        def __exit__(self, *a):
            return False

    fake_engine = type("E", (), {"begin": lambda self: _Ctx()})()
    fake_schema = type(
        "S",
        (),
        {
            "has_table": lambda self, name: name == "sessions",
            "get_columns": lambda self, name: [{"name": "id"}, {"name": "name"}],
        },
    )()
    monkeypatch.setattr(cdb, "inspect", lambda conn: fake_schema)
    monkeypatch.setattr(
        next(idx for idx in DbSession.__table__.indexes if idx.name == "ix_sessions_is_incognito"),
        "create",
        lambda bind, checkfirst=True: None,
    )

    _migrate_add_session_is_incognito_column(fake_engine)
    assert any("ADD COLUMN is_incognito BOOLEAN NOT NULL DEFAULT FALSE" in s for s in executed)


def test_session_create_and_list_explicit_incognito_contract_and_frontend_payload(tmp_path, monkeypatch):
    _, _, SL = _make_real_db(tmp_path, "contract.db")
    _patch_session_locals(monkeypatch, SL)

    mgr = SessionManager.__new__(SessionManager)
    mgr.sessions = {}
    mgr.upload_handler = None

    app = FastAPI()
    from fastapi import APIRouter
    monkeypatch.setattr(session_routes_mod, "router", APIRouter(prefix="/api"))
    monkeypatch.setattr(session_routes_mod, "effective_user", lambda req: "alice")
    monkeypatch.setattr(session_routes_mod, "_auth_disabled", lambda: False)
    router = session_routes_mod.setup_session_routes(mgr, config={})
    app.include_router(router)
    client = TestClient(app)

    # 1. Ordinary session named "Nobody" WITHOUT incognito=true -> persisted as is_incognito=False and visible!
    r_ordinary = client.post(
        "/api/session",
        data={"name": "Nobody", "endpoint_url": "", "model": "m1", "skip_validation": "true"},
    )
    assert r_ordinary.status_code == 200
    ordinary_id = r_ordinary.json()["id"]
    assert r_ordinary.json()["is_incognito"] is False

    # 2. Explicit incognito session WITH incognito=true -> persisted as is_incognito=True and hidden from sidebar!
    r_incog = client.post(
        "/api/session",
        data={
            "name": "Nobody",
            "endpoint_url": "",
            "model": "m1",
            "skip_validation": "true",
            "incognito": "true",
        },
    )
    assert r_incog.status_code == 200
    incog_id = r_incog.json()["id"]
    assert r_incog.json()["is_incognito"] is True

    # Verify DB state directly.
    db = SL()
    try:
        assert db.query(DbSession).filter_by(id=ordinary_id).one().is_incognito is False
        assert db.query(DbSession).filter_by(id=incog_id).one().is_incognito is True
    finally:
        db.close()

    # GET /api/sessions returns ordinary "Nobody" chat and omits explicit incognito session.
    listed = client.get("/api/sessions")
    assert listed.status_code == 200
    listed_ids = {s["id"] for s in listed.json()}
    assert ordinary_id in listed_ids
    assert incog_id not in listed_ids

    # Verify browser frontend module sends explicit `incognito=true` and does not filter by name.
    js_src = (Path(__file__).resolve().parent.parent / "static" / "js" / "sessions.js").read_text(encoding="utf-8")
    assert "fd.append('incognito', 'true')" in js_src
    assert "!s.is_incognito" in js_src
    assert "(s.name || '').trim() !== 'Nobody'" not in js_src


def test_deceptive_name_retention_owner_isolation_and_image_boundaries(tmp_path, monkeypatch, caplog):
    _, _, SL = _make_real_db(tmp_path, "isolation.db")
    _patch_session_locals(monkeypatch, SL)

    image_dir = tmp_path / "generated_images"
    image_dir.mkdir()
    monkeypatch.setattr(img_cleanup_mod, "GENERATED_IMAGES_DIR", str(image_dir))

    alice_incog_img = image_dir / "alice_incog.png"
    bob_img = image_dir / "bob_private.png"
    alice_incog_img.write_bytes(b"alice-img")
    bob_img.write_bytes(b"bob-img")

    old = utcnow_naive() - timedelta(hours=2)
    fresh = utcnow_naive() - timedelta(minutes=1)

    db = SL()
    try:
        # Alice's OLD ordinary chats with deceptive names -> MUST SURVIVE ALL CLEANUPS.
        db.add(DbSession(id="a-nobody", name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old, last_message_at=old, message_count=1))
        db.add(DbChatMessage(id="m-an", session_id="a-nobody", role="user", content="SECRET_CONVERSATION_CONTENT_ALPHA", timestamp=old))

        db.add(DbSession(id="a-incog-title", name="Incognito", owner="alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old, last_message_at=old, message_count=1))
        db.add(DbChatMessage(id="m-ai", session_id="a-incog-title", role="user", content="Keep me", timestamp=old))

        # Alice's OLD real incognito session (with Alice image AND a forged reference to Bob's image!).
        db.add(DbSession(id="a-real-incog-old", name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old))
        db.add(DbChatMessage(
            id="m-ar",
            session_id="a-real-incog-old",
            role="assistant",
            content="PRIVATE_EPHEMERAL_BODY_DO_NOT_LOG",
            meta_data=json.dumps({
                "tool_events": [
                    {"image_id": "img-bob", "image_url": f"/api/generated-image/{bob_img.name}"},
                ]
            }),
            timestamp=old,
        ))
        db.add(DbGalleryImage(id="img-alice", filename=alice_incog_img.name, prompt="a", owner="alice", session_id="a-real-incog-old", is_active=True))
        db.add(DbDocument(id="doc-alice", title="note.txt", current_content="body", owner="alice", session_id="a-real-incog-old"))

        # Alice's FRESH real incognito session -> MUST SURVIVE lazy/auto-sort cleanup!
        db.add(DbSession(id="a-real-incog-fresh", name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=True, created_at=fresh, updated_at=fresh, last_accessed=fresh))

        # Alice's OLD real incognito session with active stream -> MUST SURVIVE!
        db.add(DbSession(id="a-real-incog-stream", name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old))

        # Alice's OLD real incognito session with active Harness V2 / agent run -> MUST SURVIVE!
        db.add(DbSession(id="a-real-incog-run", name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old))

        # Bob's OLD real incognito session + Bob's gallery image -> MUST SURVIVE Alice's cleanup!
        db.add(DbSession(id="b-real-incog-old", name="Nobody", owner="bob", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old))
        db.add(DbGalleryImage(id="img-bob", filename=bob_img.name, prompt="b", owner="bob", session_id="b-real-incog-old", is_active=True))
        db.commit()
    finally:
        db.close()

    monkeypatch.setattr(agent_runs_mod, "is_active", lambda sid: sid == "a-real-incog-run")
    import routes.chat_routes as chat_routes_mod
    monkeypatch.setattr(chat_routes_mod, "_active_streams", {"a-real-incog-stream": True})

    # Fail-closed when owner is None and single_user_mode=False.
    noop = inc_mod.purge_incognito_sessions(owner=None, single_user_mode=False, session_factory=SL)
    assert noop["deleted"] == 0

    # Alice lazy purge cleans ONLY a-real-incog-old and Alice's image.
    with caplog.at_level(logging.INFO):
        res = inc_mod.purge_incognito_sessions(
            owner="alice",
            single_user_mode=False,
            session_factory=SL,
        )
    assert res["deleted"] == 1
    assert res["deleted_images"] == 1
    assert res["skipped_active"] == 3  # fresh + active_stream + active_run
    assert not alice_incog_img.exists()
    assert bob_img.exists(), "cross-owner image file must NEVER be unlinked"

    # Audit log must NOT disclose chat content or titles.
    assert "PRIVATE_EPHEMERAL_BODY_DO_NOT_LOG" not in caplog.text
    assert "SECRET_CONVERSATION_CONTENT_ALPHA" not in caplog.text
    assert "incognito_cleanup:" in caplog.text

    db = SL()
    try:
        surviving = {r[0] for r in db.query(DbSession.id).all()}
        assert "a-real-incog-old" not in surviving
        assert {"a-nobody", "a-incog-title", "a-real-incog-fresh", "a-real-incog-stream", "a-real-incog-run", "b-real-incog-old"}.issubset(surviving)
        assert db.query(DbGalleryImage).filter_by(id="img-alice").one().is_active is False
        assert db.query(DbGalleryImage).filter_by(id="img-bob").one().is_active is True
        # Document detached rather than destroyed.
        assert db.query(DbDocument).filter_by(id="doc-alice").one().session_id is None
    finally:
        db.close()

    # run_auto_sort for Alice also preserves deceptive-name ordinary chats, fresh/active incognito, and Bob's sessions!
    out = asyncio.run(session_actions_mod.run_auto_sort("alice", skip_llm=True))
    assert "Cleaned 0 sessions" in out

    # Startup purge (process restart) deletes ONLY remaining explicit is_incognito=True sessions,
    # NEVER deleting ordinary chats named Nobody or Incognito!
    monkeypatch.setattr(agent_runs_mod, "is_active", lambda sid: False)
    startup_res = inc_mod.purge_incognito_sessions(
        startup_mode=True,
        session_factory=SL,
        active_streams=set(),
    )
    assert startup_res["deleted"] == 4  # a-fresh, a-stream, a-run, b-old
    db = SL()
    try:
        surviving_after_restart = {r[0] for r in db.query(DbSession.id).all()}
        assert surviving_after_restart == {"a-nobody", "a-incog-title"}
    finally:
        db.close()


def test_concurrent_incognito_cleanup_bounded_idempotent_and_observer_compatible(tmp_path, monkeypatch):
    _, _, SL = _make_real_db(tmp_path, "concurrent_incog.db")
    _patch_session_locals(monkeypatch, SL)
    image_dir = tmp_path / "generated_images"
    image_dir.mkdir()
    monkeypatch.setattr(img_cleanup_mod, "GENERATED_IMAGES_DIR", str(image_dir))

    old = utcnow_naive() - timedelta(hours=3)
    observed_deletes = []

    class _FakeManager:
        def __init__(self):
            self.sessions = {}

        def _session_deleted(self, owner, sid):
            observed_deletes.append((owner, sid))

    mgr = _FakeManager()

    db = SL()
    try:
        for i in range(10):
            sid = f"inc-{i:02d}"
            db.add(DbSession(id=sid, name="Nobody", owner="alice", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old))
            mgr.sessions[sid] = object()
            f = image_dir / f"img_{i:02d}.png"
            f.write_bytes(b"png")
            db.add(DbGalleryImage(id=f"g-{i:02d}", filename=f.name, prompt="p", owner="alice", session_id=sid, is_active=True))
        db.commit()
    finally:
        db.close()

    # Bounded candidate limit=3 deletes at most 3 per pass.
    first = inc_mod.purge_incognito_sessions(
        owner="alice", session_factory=SL, session_manager=mgr, limit=3, active_streams=set()
    )
    assert first["deleted"] == 3
    assert first["deleted_images"] == 3

    # Concurrent threads clean the remaining 7 with zero SQLite lock failures and exact-once semantics.
    barrier = threading.Barrier(4)
    results = []
    errors = []

    def worker():
        try:
            barrier.wait(timeout=5)
            results.append(
                inc_mod.purge_incognito_sessions(
                    owner="alice", session_factory=SL, session_manager=mgr, limit=10, active_streams=set()
                )
            )
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors
    assert sum(r["deleted"] for r in results) == 7
    assert sum(r["deleted_images"] for r in results) == 7
    assert len(observed_deletes) == 10
    assert len(set(observed_deletes)) == 10
    assert mgr.sessions == {}

    # Retry idempotency: running again deletes 0 without errors.
    again = inc_mod.purge_incognito_sessions(
        owner="alice", session_factory=SL, session_manager=mgr, limit=10, active_streams=set()
    )
    assert again == {"deleted": 0, "skipped_active": 0, "deleted_images": 0}


def test_auto_sort_endpoint_single_user_and_auth_enabled_owner_isolation(tmp_path, monkeypatch):
    """BLOCKER-5 regression: POST /api/sessions/auto-sort enforces strict owner
    isolation across Phase 1 cleanup and Phase 2 folder sorting in both
    single-user (AUTH_ENABLED=false) and auth-enabled modes, while preserving
    active, important, and recently active sessions."""
    from types import SimpleNamespace

    _, _, SL = _make_real_db(tmp_path, "autosort_isolation.db")
    _patch_session_locals(monkeypatch, SL)

    old = utcnow_naive() - timedelta(hours=2)
    recent = utcnow_naive() - timedelta(seconds=30)

    def _seed_sessions():
        db = SL()
        try:
            db.query(DbChatMessage).delete()
            db.query(DbSession).delete()
            rows = [
                # Ownerless (single-user) sessions
                DbSession(id="u-empty", name="Unowned Empty", owner=None, endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="u-incog", name="Unowned Incog", owner=None, endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="u-active", name="Unowned Active", owner=None, endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="u-imp", name="Unowned Important", owner=None, endpoint_url="", model="", is_incognito=False, is_important=True, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="u-recent", name="Unowned Recent", owner=None, endpoint_url="", model="", is_incognito=False, created_at=recent, updated_at=recent, last_accessed=recent),
                DbSession(id="u1-saved", name="Unowned Saved 1", owner=None, endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="u2-saved", name="Unowned Saved 2", owner=None, endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                # Named user alice (including mixed-case legacy owner)
                DbSession(id="a-empty", name="Alice Empty", owner="alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="a-incog", name="Alice Incog", owner="Alice", endpoint_url="", model="", is_incognito=True, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="a-active", name="Alice Active", owner="alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="a1-saved", name="Alice Saved 1", owner="alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="a2-saved", name="Alice Saved 2", owner="Alice", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                # Named user bob
                DbSession(id="b-empty", name="Bob Empty", owner="bob", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
                DbSession(id="b1-saved", name="Bob Saved 1", owner="bob", endpoint_url="", model="", is_incognito=False, created_at=old, updated_at=old, last_accessed=old),
            ]
            db.add_all(rows)
            db.add_all([
                DbChatMessage(id="m-u1", session_id="u1-saved", role="user", content="hi"),
                DbChatMessage(id="m-u2", session_id="u2-saved", role="user", content="hi"),
                DbChatMessage(id="m-a1", session_id="a1-saved", role="user", content="hi"),
                DbChatMessage(id="m-a2", session_id="a2-saved", role="user", content="hi"),
                DbChatMessage(id="m-b1", session_id="b1-saved", role="user", content="hi"),
            ])
            db.commit()
            return {
                r.id: SimpleNamespace(
                    id=r.id,
                    name=r.name,
                    owner=r.owner,
                    archived=False,
                    is_incognito=r.is_incognito,
                    updated_at=r.updated_at.isoformat(),
                    created_at=r.created_at.isoformat(),
                )
                for r in rows
            }
        finally:
            db.close()

    auth_state = {"user": None, "disabled": True}
    monkeypatch.setattr(session_routes_mod, "effective_user", lambda _req: auth_state["user"])
    monkeypatch.setattr(session_routes_mod, "_auth_disabled", lambda: auth_state["disabled"])
    monkeypatch.setattr(
        "routes.chat_routes._active_streams",
        {"u-active", "a-active"},
        raising=False,
    )
    monkeypatch.setattr(agent_runs_mod, "is_active", lambda _sid: False)

    seen_prompts: list[str] = []
    monkeypatch.setattr(
        "src.task_endpoint.resolve_task_endpoint",
        lambda owner=None: ("http://127.0.0.1:8080/v1/chat/completions", "test-model", {}),
    )
    monkeypatch.setattr(
        "src.task_endpoint.resolve_task_candidates",
        lambda **kwargs: [("http://127.0.0.1:8080/v1/chat/completions", "test-model", {})],
    )
    monkeypatch.setattr("src.utility_effort.effort_for_call", lambda *a, **k: None)

    def _fake_llm_call(_candidates, messages, **kwargs):
        seen_prompts.append(messages[0]["content"])
        # Return folder assignments attempting to include both ownerless and alice/bob IDs.
        return json.dumps({
            "folders": {
                "Sorted": [
                    "u1-saved", "u2-saved",
                    "a1-saved", "a2-saved",
                    "b1-saved",
                ]
            }
        })

    monkeypatch.setattr("src.llm_core.llm_call_with_fallback", _fake_llm_call)

    mgr = SessionManager.__new__(SessionManager)
    mgr.sessions = _seed_sessions()
    mgr.upload_handler = None

    from fastapi import APIRouter

    app = FastAPI()
    monkeypatch.setattr(session_routes_mod, "router", APIRouter(prefix="/api"))
    app.include_router(session_routes_mod.setup_session_routes(mgr, {}))
    client = TestClient(app)

    # 1. Single-user mode (AUTH_ENABLED=false): Phase 1 + Phase 2 affect ONLY owner IS NULL.
    resp_su = client.post("/api/sessions/auto-sort?skip_llm=false")
    assert resp_su.status_code == 200, resp_su.text
    body_su = resp_su.json()
    assert body_su["deleted_empty"] == 1
    assert body_su["deleted_throwaway"] == 1
    assert body_su["updated"] == 2
    # Prompt sent to LLM must never include named-user sessions in single-user mode.
    assert len(seen_prompts) == 1
    assert "Alice Saved" not in seen_prompts[0]
    assert "Bob Saved" not in seen_prompts[0]

    with SL() as db:
        remaining = {r.id: r for r in db.query(DbSession).all()}
        assert "u-empty" not in remaining
        assert "u-incog" not in remaining
        # Protected ownerless sessions survive.
        assert {"u-active", "u-imp", "u-recent", "u1-saved", "u2-saved"}.issubset(remaining)
        assert remaining["u1-saved"].folder == "Sorted"
        assert remaining["u2-saved"].folder == "Sorted"
        # Named-user sessions MUST be completely untouched (neither deleted nor sorted).
        assert {"a-empty", "a-incog", "a-active", "a1-saved", "a2-saved", "b-empty", "b1-saved"}.issubset(remaining)
        assert remaining["a1-saved"].folder is None
        assert remaining["a2-saved"].folder is None
        assert remaining["b1-saved"].folder is None

    # 2. Auth enabled, unauthenticated caller: fails closed (deletes 0, sorts 0).
    mgr.sessions = _seed_sessions()
    seen_prompts.clear()
    auth_state["disabled"] = False
    auth_state["user"] = None
    resp_unauth = client.post("/api/sessions/auto-sort?skip_llm=false")
    assert resp_unauth.status_code == 200
    assert resp_unauth.json()["status"] == "skipped"
    assert seen_prompts == []
    with SL() as db:
        assert db.query(DbSession).count() == 14

    # 3. Auth enabled, authenticated user 'alice': affects ONLY alice/Alice, preserving bob & owner IS NULL.
    auth_state["user"] = "alice"
    resp_alice = client.post("/api/sessions/auto-sort?skip_llm=false")
    assert resp_alice.status_code == 200, resp_alice.text
    body_alice = resp_alice.json()
    assert body_alice["deleted_empty"] == 1
    assert body_alice["deleted_throwaway"] == 1
    assert body_alice["updated"] == 2
    assert len(seen_prompts) == 1
    assert "Unowned Saved" not in seen_prompts[0]
    assert "Bob Saved" not in seen_prompts[0]

    with SL() as db:
        remaining = {r.id: r for r in db.query(DbSession).all()}
        assert "a-empty" not in remaining
        assert "a-incog" not in remaining
        assert "a-active" in remaining
        assert remaining["a1-saved"].folder == "Sorted"
        assert remaining["a2-saved"].folder == "Sorted"
        # Shared ownerless and bob rows are completely untouched.
        assert {"u-empty", "u-incog", "u1-saved", "u2-saved", "b-empty", "b1-saved"}.issubset(remaining)
        assert remaining["u1-saved"].folder is None
        assert remaining["b1-saved"].folder is None
