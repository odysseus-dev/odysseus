"""Regression tests for Issue #2654 (compact/run history race) and Issue #2644 (duplicate compact route)."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import json
import threading
from types import SimpleNamespace
import uuid

import httpx
import pytest
from fastapi import APIRouter, FastAPI

from core.models import ChatMessage, set_session_manager_instance
from core.session_manager import HistoryConflictError, SessionManager
import routes.history_routes as history_routes
import routes.session_routes as session_routes
from src import agent_runs
from src.context_compactor import apply_compaction_state, maybe_compact
from tests.helpers.database import isolated_session_database


def _seed_session_with_messages(manager: SessionManager, db_module, count: int = 8, *, owner: str = "alice") -> str:
    sid = f"race-{uuid.uuid4().hex[:12]}"
    manager.create_session(
        sid,
        "Compact Race Session",
        "http://example.test/v1",
        "test-model",
        owner=owner,
    )
    now = datetime.now(timezone.utc)
    db = db_module.SessionLocal()
    try:
        for i in range(count):
            role = "user" if i % 2 == 0 else "assistant"
            msg_id = f"msg-{i}-{uuid.uuid4().hex[:8]}"
            db.add(
                db_module.ChatMessage(
                    id=msg_id,
                    session_id=sid,
                    role=role,
                    content=f"Turn {i} content",
                    meta_data=json.dumps({"index": i}),
                    timestamp=now - timedelta(seconds=count - i),
                )
            )
        db_sess = db.query(db_module.Session).filter(db_module.Session.id == sid).first()
        db_sess.message_count = count
        db.commit()
    finally:
        db.close()
    # Hydrate RAM cache cleanly from DB
    manager.sessions.pop(sid, None)
    manager.get_session(sid)
    return sid


def _db_message_contents(db_module, session_id: str) -> list[str]:
    from sqlalchemy import text

    db = db_module.SessionLocal()
    try:
        rows = (
            db.query(db_module.ChatMessage)
            .filter(db_module.ChatMessage.session_id == session_id)
            .order_by(db_module.ChatMessage.timestamp, text("rowid"))
            .all()
        )
        return [r.content for r in rows]
    finally:
        db.close()


def _build_app(monkeypatch, manager: SessionManager, db_module, *, include_history_first: bool = False) -> FastAPI:
    monkeypatch.setattr(session_routes, "router", APIRouter(prefix="/api", tags=["sessions"]))
    monkeypatch.setattr(session_routes, "SessionLocal", db_module.SessionLocal)
    monkeypatch.setattr(history_routes, "SessionLocal", db_module.SessionLocal)
    monkeypatch.setattr(session_routes, "_verify_session_owner", lambda request, sid, session_manager=None: ("alice", "inc-1"))
    monkeypatch.setattr(history_routes, "_verify_session_owner", lambda request, sid, session_manager=None: ("alice", "inc-1"))
    monkeypatch.setattr("src.auth_helpers.effective_user", lambda request: "alice")
    monkeypatch.setattr(session_routes, "effective_user", lambda request: "alice")
    monkeypatch.setattr(history_routes, "effective_user", lambda request: "alice")

    app = FastAPI()
    if include_history_first:
        app.include_router(history_routes.setup_history_routes(manager))
        app.include_router(session_routes.setup_session_routes(manager, {}))
    else:
        app.include_router(session_routes.setup_session_routes(manager, {}))
        app.include_router(history_routes.setup_history_routes(manager))
    return app


def _patch_llm_and_endpoint(monkeypatch, fake_llm):
    import src.endpoint_resolver as endpoint_resolver
    import src.llm_core as llm_core
    import src.utility_effort as utility_effort

    monkeypatch.setattr(
        endpoint_resolver,
        "resolve_endpoint",
        lambda kind, **kwargs: ("http://example.test/v1", "test-model", {}),
    )
    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm)
    monkeypatch.setattr(utility_effort, "effort_for_call", lambda *args, **kwargs: None)


# ---------------------------------------------------------------------------
# 1. SessionManager unit tests: capture_history_revision & expected_revision CAS
# ---------------------------------------------------------------------------


def test_replace_messages_expected_revision_succeeds_and_detects_conflicts(tmp_path):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=6)
        history = list(manager.get_session(sid).history)

        rev = manager.capture_history_revision(sid, history)
        assert isinstance(rev, str) and len(rev) == 64

        # Matching revision succeeds and updates both DB and cached RAM
        replacement = [
            ChatMessage("system", "[Conversation summary]\nCondensed", metadata={"compacted": True}),
            history[-2],
            history[-1],
        ]
        assert manager.replace_messages(sid, replacement, expected_revision=rev) is True
        assert len(manager.sessions[sid].history) == 3
        assert len(_db_message_contents(db_module, sid)) == 3

        # Reusing the now-stale revision raises HistoryConflictError and leaves DB & RAM untouched
        stale_attempt = [ChatMessage("system", "[Conversation summary]\nStale")]
        with pytest.raises(HistoryConflictError):
            manager.replace_messages(sid, stale_attempt, expected_revision=rev)

        assert len(manager.sessions[sid].history) == 3
        assert _db_message_contents(db_module, sid)[0] == "[Conversation summary]\nCondensed"


def test_replace_messages_expected_revision_detects_same_length_content_edit(tmp_path):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=6)
        rev = manager.capture_history_revision(sid, manager.sessions[sid].history)

        # Mutate one row in-place with identical length content (same row count!)
        db = db_module.SessionLocal()
        try:
            row = (
                db.query(db_module.ChatMessage)
                .filter(db_module.ChatMessage.session_id == sid)
                .order_by(db_module.ChatMessage.timestamp)
                .first()
            )
            row.content = "X" * len(row.content)
            db.commit()
        finally:
            db.close()

        with pytest.raises(HistoryConflictError):
            manager.replace_messages(
                sid,
                [ChatMessage("system", "should not commit")],
                expected_revision=rev,
            )

        contents = _db_message_contents(db_module, sid)
        assert len(contents) == 6
        assert contents[0] == "X" * len("Turn 0 content")


def test_replace_messages_none_revision_preserves_legacy_bool_contract(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=4)
        assert manager.replace_messages(sid, [ChatMessage("user", "only one")]) is True
        assert _db_message_contents(db_module, sid) == ["only one"]

        # Ghost in-memory session with missing DB row still returns False when expected_revision is None
        ghost_id = "ghost-session"
        manager.sessions[ghost_id] = manager.sessions[sid]
        assert manager.replace_messages(ghost_id, [ChatMessage("user", "x")]) is False
        # Whereas expected_revision raises KeyError on missing DB row
        with pytest.raises(KeyError):
            manager.replace_messages(ghost_id, [ChatMessage("user", "x")], expected_revision="abc")

        # Internal KeyError during legacy replace_messages(expected_revision=None) returns False
        import core.session_manager as sm_mod

        monkeypatch.setattr(
            sm_mod,
            "reserve_message_upload_references",
            lambda *args, **kwargs: (_ for _ in ()).throw(KeyError("internal")),
        )
        assert manager.replace_messages(sid, [ChatMessage("user", "fails internally")]) is False


def test_capture_history_revision_rejects_unseen_db_row(tmp_path):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=4)
        ram_snapshot = list(manager.sessions[sid].history)

        db = db_module.SessionLocal()
        try:
            db.add(
                db_module.ChatMessage(
                    id="bg-job-row-1",
                    session_id=sid,
                    role="assistant",
                    content="Background tool result",
                    meta_data=json.dumps({}),
                    timestamp=datetime.now(timezone.utc),
                )
            )
            db.commit()
        finally:
            db.close()

        with pytest.raises(HistoryConflictError):
            manager.capture_history_revision(sid, ram_snapshot)


def test_track_hv2_turn_is_thread_safe():
    sid = f"hv2-thread-{uuid.uuid4().hex[:8]}"
    errors: list[BaseException] = []

    def _worker():
        try:
            for _ in range(200):
                with agent_runs.track_hv2_turn(sid):
                    assert agent_runs.is_hv2_turn_active(sid)
        except BaseException as exc:  # pragma: no cover - assertion failure collector
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert not agent_runs.is_hv2_turn_active(sid)
    assert sid not in agent_runs._active_hv2_turns


# ---------------------------------------------------------------------------
# 2. Single compact route registration (#2644)
# ---------------------------------------------------------------------------


def _iter_registered_routes(routes):
    for route in routes:
        nested = getattr(route, "routes", None)
        if nested is not None:
            yield from _iter_registered_routes(nested)
            continue
        orig_router = getattr(route, "original_router", None)
        if orig_router is not None:
            yield from _iter_registered_routes(orig_router.routes)
            continue
        yield route


@pytest.mark.parametrize("history_first", [False, True])
def test_single_compact_route_registered_regardless_of_include_order(tmp_path, monkeypatch, history_first):
    with isolated_session_database(tmp_path) as (manager, db_module):
        app = _build_app(monkeypatch, manager, db_module, include_history_first=history_first)
        compact_routes = [
            route
            for route in _iter_registered_routes(app.routes)
            if getattr(route, "path", None) == "/api/session/{session_id}/compact"
            and "POST" in (getattr(route, "methods", None) or set())
        ]
        assert len(compact_routes) == 1

        # Also verify mounting history_routes alone exposes zero compact route (#2644)
        history_only = FastAPI()
        history_only.include_router(history_routes.setup_history_routes(manager))
        history_compact = [
            route
            for route in _iter_registered_routes(history_only.routes)
            if getattr(route, "path", None) == "/api/session/{session_id}/compact"
        ]
        assert history_compact == []


# ---------------------------------------------------------------------------
# 3. Manual compact preservation & race scenarios (#2654)
# ---------------------------------------------------------------------------


def test_manual_compact_preserves_multimodal_image_content_in_kept_messages(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=7)
        image_blocks = [
            {"type": "text", "text": "what is this?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        ]
        manager.add_message(sid, ChatMessage("user", list(image_blocks)))
        assert isinstance(manager.sessions[sid].history[-1].content, list)

        app = _build_app(monkeypatch, manager, db_module)

        async def fake_llm(*args, **kwargs):
            return "Summary of earlier turns"

        _patch_llm_and_endpoint(monkeypatch, fake_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post(f"/api/session/{sid}/compact")

        resp = asyncio.run(_scenario())
        assert resp.status_code == 200
        kept_last = manager.sessions[sid].history[-1]
        assert isinstance(kept_last.content, list)
        assert kept_last.content == image_blocks


def test_manual_compact_preserves_equal_timestamp_message_order(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = f"eq-ts-{uuid.uuid4().hex[:10]}"
        manager.create_session(sid, "Equal TS", "http://example.test/v1", "test-model", owner="alice")
        base_ts = datetime.now(timezone.utc)
        db = db_module.SessionLocal()
        try:
            for i in range(6):
                db.add(
                    db_module.ChatMessage(
                        id=f"early-{i}",
                        session_id=sid,
                        role="user" if i % 2 == 0 else "assistant",
                        content=f"Earlier {i}",
                        meta_data=json.dumps({}),
                        timestamp=base_ts - timedelta(seconds=10 - i),
                    )
                )
            # Same timestamp, with user UUID lexically GREATER than assistant UUID
            same_ts = base_ts
            db.add(
                db_module.ChatMessage(
                    id="zzzz-question",
                    session_id=sid,
                    role="user",
                    content="Question first",
                    meta_data=json.dumps({}),
                    timestamp=same_ts,
                )
            )
            db.add(
                db_module.ChatMessage(
                    id="aaaa-answer",
                    session_id=sid,
                    role="assistant",
                    content="Answer second",
                    meta_data=json.dumps({}),
                    timestamp=same_ts,
                )
            )
            db.query(db_module.Session).filter(db_module.Session.id == sid).first().message_count = 8
            db.commit()
        finally:
            db.close()

        manager.sessions.pop(sid, None)
        manager.get_session(sid)
        app = _build_app(monkeypatch, manager, db_module)

        async def fake_llm(*args, **kwargs):
            return "Summary"

        _patch_llm_and_endpoint(monkeypatch, fake_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.post(f"/api/session/{sid}/compact")

        resp = asyncio.run(_scenario())
        assert resp.status_code == 200
        assert [m.content for m in manager.sessions[sid].history[-2:]] == [
            "Question first",
            "Answer second",
        ]
        assert _db_message_contents(db_module, sid)[-2:] == [
            "Question first",
            "Answer second",
        ]


def test_manual_compact_vs_concurrent_append_returns_409_and_preserves_message(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        app = _build_app(monkeypatch, manager, db_module)

        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        async def paused_llm(*args, **kwargs):
            entered_llm.set()
            await release_llm.wait()
            return "Compact summary text"

        _patch_llm_and_endpoint(monkeypatch, paused_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                compact_task = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(entered_llm.wait(), timeout=5)

                append_resp = await client.post(
                    f"/api/session/{sid}/message",
                    json={"role": "user", "content": "Brand new concurrent message"},
                )
                assert append_resp.status_code == 200

                release_llm.set()
                compact_resp = await compact_task
                return compact_resp

        compact_resp = asyncio.run(_scenario())
        assert compact_resp.status_code == 409
        detail = compact_resp.json()["detail"]
        assert "changed" in detail.lower()
        assert "Brand new concurrent message" not in detail

        contents_db = _db_message_contents(db_module, sid)
        contents_ram = [m.content for m in manager.sessions[sid].history]
        assert len(contents_db) == 9
        assert contents_db[-1] == "Brand new concurrent message"
        assert contents_ram == contents_db


def test_manual_compact_vs_concurrent_add_stream_message_returns_409(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        db = db_module.SessionLocal()
        try:
            row = db.query(db_module.Session.owner, db_module.Session.incarnation).filter(
                db_module.Session.id == sid
            ).first()
            identity = (row.owner, row.incarnation)
        finally:
            db.close()

        app = _build_app(monkeypatch, manager, db_module)
        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        async def paused_llm(*args, **kwargs):
            entered_llm.set()
            await release_llm.wait()
            return "Stale summary"

        _patch_llm_and_endpoint(monkeypatch, paused_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                compact_task = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(entered_llm.wait(), timeout=5)

                saved = manager.add_stream_message(
                    manager.sessions[sid],
                    ChatMessage("assistant", "Streamed assistant reply"),
                    identity,
                )
                assert saved is True

                release_llm.set()
                return await compact_task

        compact_resp = asyncio.run(_scenario())
        assert compact_resp.status_code == 409
        contents_db = _db_message_contents(db_module, sid)
        assert len(contents_db) == 9
        assert contents_db[-1] == "Streamed assistant reply"
        assert [m.content for m in manager.sessions[sid].history] == contents_db


def test_manual_compact_vs_concurrent_same_count_edit_returns_409_and_preserves_edit(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        target_msg_id = manager.sessions[sid].history[0].metadata["_db_id"]
        app = _build_app(monkeypatch, manager, db_module)

        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        async def paused_llm(*args, **kwargs):
            entered_llm.set()
            await release_llm.wait()
            return "Stale summary"

        _patch_llm_and_endpoint(monkeypatch, paused_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                compact_task = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(entered_llm.wait(), timeout=5)

                edit_resp = await client.post(
                    f"/api/session/{sid}/edit-message",
                    json={"msg_id": target_msg_id, "content": "Turn 0 EDITED!"},
                )
                assert edit_resp.status_code == 200

                release_llm.set()
                return await compact_task

        compact_resp = asyncio.run(_scenario())
        assert compact_resp.status_code == 409
        contents_db = _db_message_contents(db_module, sid)
        assert len(contents_db) == 8
        assert contents_db[0] == "Turn 0 EDITED!"
        assert manager.sessions[sid].history[0].content == "Turn 0 EDITED!"


def test_manual_compact_vs_concurrent_truncate_returns_409_without_resurrection(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        app = _build_app(monkeypatch, manager, db_module)

        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        async def paused_llm(*args, **kwargs):
            entered_llm.set()
            await release_llm.wait()
            return "Stale summary"

        _patch_llm_and_endpoint(monkeypatch, paused_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                compact_task = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(entered_llm.wait(), timeout=5)

                trunc_resp = await client.post(
                    f"/api/session/{sid}/truncate",
                    json={"keep_count": 3},
                )
                assert trunc_resp.status_code == 200

                release_llm.set()
                return await compact_task

        compact_resp = asyncio.run(_scenario())
        assert compact_resp.status_code == 409
        assert len(_db_message_contents(db_module, sid)) == 3
        assert len(manager.sessions[sid].history) == 3


def test_manual_compact_vs_concurrent_delete_returns_404_with_zero_resurrected_rows(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        app = _build_app(monkeypatch, manager, db_module)

        entered_llm = asyncio.Event()
        release_llm = asyncio.Event()

        async def paused_llm(*args, **kwargs):
            entered_llm.set()
            await release_llm.wait()
            return "Summary for deleted session"

        _patch_llm_and_endpoint(monkeypatch, paused_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                compact_task = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(entered_llm.wait(), timeout=5)

                assert manager.delete_session(sid) is True

                release_llm.set()
                return await compact_task

        compact_resp = asyncio.run(_scenario())
        assert compact_resp.status_code == 404
        assert _db_message_contents(db_module, sid) == []
        assert sid not in manager.sessions


def test_two_concurrent_manual_compactions_produce_one_200_and_one_409(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        app = _build_app(monkeypatch, manager, db_module)

        both_in_llm = asyncio.Event()
        release_llm = asyncio.Event()
        in_llm_count = 0

        async def synchronized_llm(*args, **kwargs):
            nonlocal in_llm_count
            in_llm_count += 1
            if in_llm_count == 2:
                both_in_llm.set()
            await release_llm.wait()
            return f"Summary #{in_llm_count}"

        _patch_llm_and_endpoint(monkeypatch, synchronized_llm)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                t1 = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                t2 = asyncio.create_task(client.post(f"/api/session/{sid}/compact"))
                await asyncio.wait_for(both_in_llm.wait(), timeout=5)
                release_llm.set()
                return await asyncio.gather(t1, t2)

        r1, r2 = asyncio.run(_scenario())
        statuses = sorted([r1.status_code, r2.status_code])
        assert statuses == [200, 409]
        contents = _db_message_contents(db_module, sid)
        assert len(contents) == 5  # 1 summary + 4 kept recent messages
        assert contents[0].startswith("[Conversation summary]\n")


# ---------------------------------------------------------------------------
# 4. Active foreground HTTP stream & real HV2 turn rejection (409)
# ---------------------------------------------------------------------------


def test_manual_compact_rejects_foreground_http_stream_and_hv2_turn(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        app = _build_app(monkeypatch, manager, db_module)

        async def should_not_run(*args, **kwargs):
            raise AssertionError("LLM must not be invoked during active stream or HV2 turn")

        _patch_llm_and_endpoint(monkeypatch, should_not_run)

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Foreground HTTP stream active
                agent_runs.foreground_http_streams[sid] = {"started": 1}
                try:
                    resp_fg = await client.post(f"/api/session/{sid}/compact")
                finally:
                    agent_runs.foreground_http_streams.pop(sid, None)

                # 2. HV2 active turn active
                with agent_runs.track_hv2_turn(sid):
                    resp_hv2 = await client.post(f"/api/session/{sid}/compact")

                return resp_fg, resp_hv2

        resp_fg, resp_hv2 = asyncio.run(_scenario())
        assert resp_fg.status_code == 409
        assert resp_hv2.status_code == 409
        assert not agent_runs.is_hv2_turn_active(sid)


def test_actual_hv2_turns_invoke_track_hv2_turn_and_block_manual_compact(tmp_path, monkeypatch):
    """Both native_http_turn and stream_prepared_d13 must mark the session active and block /compact with 409."""
    from src.agent_runtime import active_http, live_d13

    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        session = manager.get_session(sid)
        db = db_module.SessionLocal()
        try:
            row = db.query(db_module.Session.owner, db_module.Session.incarnation).filter(
                db_module.Session.id == sid
            ).first()
            identity = (row.owner, row.incarnation)
        finally:
            db.close()

        app = _build_app(monkeypatch, manager, db_module)

        async def should_not_run(*args, **kwargs):
            raise AssertionError("LLM must not be invoked during active HV2 turn")

        _patch_llm_and_endpoint(monkeypatch, should_not_run)

        # --- Case A: native_http_turn ---
        entered_native = asyncio.Event()
        release_native = asyncio.Event()

        class _FakeConn:
            def execute(self, sql, params=()):
                if "FROM main.sessions" in sql:
                    return SimpleNamespace(
                        fetchone=lambda: (identity[0], identity[1], session.endpoint_url, session.model)
                    )
                return SimpleNamespace(fetchone=lambda: None)

        class _FakeStore:
            evidence = SimpleNamespace(directory=str(tmp_path))

            @contextmanager
            def inspect_snapshot(self):
                yield _FakeConn()

            def admit(self, *args, **kwargs):
                return SimpleNamespace()

        class _FakeAuthority:
            project_id = None
            workspace = ""

            def restrict(self, policy):
                return self

        class _FakeHolder:
            def __init__(self, *args, **kwargs):
                self.completion_decision = SimpleNamespace(can_complete=True)
                self.hazards = ()

            async def complete_and_finalize(self, **kwargs):
                return None

        @contextmanager
        def _noop_enroll(*args, **kwargs):
            yield

        import src.agent_runtime.canonical_adapter  # noqa: F401 - ensure module loads before patching gate

        def _fake_gate(fn, *, holder=None):
            async def _gated(**kwargs):
                entered_native.set()
                await release_native.wait()
                yield 'data: {"type":"final_response","content":"done"}\n\n'

            return _gated

        monkeypatch.setattr(manager, "add_d13_user_message", lambda *a, **kw: SimpleNamespace(
            message_id="src-1", message_incarnation="minc-1",
        ))
        monkeypatch.setattr("src.agent_runtime.project_authority.session_project_id", lambda *a, **kw: None)
        monkeypatch.setattr("src.agent_runtime.invocation_holder.ExecutionInvocationHolder", _FakeHolder)
        monkeypatch.setattr("src.agent_runtime.canonical_selection.enroll_native_application_invocation", _noop_enroll)
        monkeypatch.setattr("src.agent_runtime.completion.with_completion_gate", _fake_gate)
        monkeypatch.setattr("src.agent_runtime.active_http.asdict", lambda obj: vars(obj))

        class _InlineLifecycle:
            def stream(self, turn_fn):
                return turn_fn(SimpleNamespace(store=_FakeStore()))

        # --- Case B: stream_prepared_d13 ---
        entered_d13 = asyncio.Event()
        release_d13 = asyncio.Event()

        async def _fake_consume_live_d13(*args, **kwargs):
            entered_d13.set()
            await release_d13.wait()
            yield "data: [DONE]\n\n"

        monkeypatch.setattr(live_d13, "consume_live_d13", _fake_consume_live_d13)
        monkeypatch.setattr("src.agent_runtime.canonical_selection.candidate_configured", lambda: True)
        monkeypatch.setattr("src.agent_runtime.authority.request_authority_for_http", lambda *a, **kw: _FakeAuthority())
        monkeypatch.setattr(
            "src.tool_approvals.tool_approval_store.retire_for_session",
            lambda **kwargs: False,
        )
        monkeypatch.setattr(live_d13, "D13Request", lambda *a, **kw: SimpleNamespace(prepared=SimpleNamespace()))

        fake_cohort = SimpleNamespace(
            owner=identity[0],
            session_id=sid,
            store=_FakeStore(),
            turn_contract=SimpleNamespace(offered=(), selection_mode="direct"),
            provider=SimpleNamespace(
                url=session.endpoint_url,
                model=session.model,
                output_reserve=512,
                context_window=8192,
            ),
        )

        async def _scenario():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Drive native_http_turn
                native_gen = active_http.native_http_turn(
                    _InlineLifecycle(),
                    manager,
                    owner=identity[0],
                    session_id=sid,
                    identity=identity,
                    message="hello native",
                    endpoint_url=session.endpoint_url,
                    model=session.model,
                    authority=_FakeAuthority(),
                )

                async def _drain(gen):
                    chunks = []
                    async for chunk in gen:
                        chunks.append(chunk)
                    return chunks

                native_task = asyncio.create_task(_drain(native_gen))
                await asyncio.wait_for(entered_native.wait(), timeout=5)
                assert agent_runs.is_hv2_turn_active(sid)
                resp_native = await client.post(f"/api/session/{sid}/compact")
                release_native.set()
                await native_task
                assert not agent_runs.is_hv2_turn_active(sid)

                # 2. Drive stream_prepared_d13
                d13_gen = live_d13.stream_prepared_d13(
                    SimpleNamespace(),
                    fake_cohort,
                    manager,
                    session,
                    identity,
                    "hello d13",
                )
                d13_task = asyncio.create_task(_drain(d13_gen))
                await asyncio.wait_for(entered_d13.wait(), timeout=5)
                assert agent_runs.is_hv2_turn_active(sid)
                resp_d13 = await client.post(f"/api/session/{sid}/compact")
                release_d13.set()
                await d13_task
                assert not agent_runs.is_hv2_turn_active(sid)

                return resp_native, resp_d13

        resp_native, resp_d13 = asyncio.run(_scenario())
        assert resp_native.status_code == 409
        assert resp_d13.status_code == 409


# ---------------------------------------------------------------------------
# 5. Auto-compaction stale revision, RAM/DB mismatch, and fail-closed guards
# ---------------------------------------------------------------------------


def test_auto_compaction_aborts_when_db_has_unseen_row_missing_from_ram(tmp_path, monkeypatch):
    """A DB-only row inserted before auto-compaction (e.g. BackgroundToolJobs) must not be deleted."""
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        session = manager.get_session(sid)
        assert len(session.history) == 8

        # Insert a DB-only row directly without updating RAM (simulating BackgroundToolJobs.tick)
        db = db_module.SessionLocal()
        try:
            db.add(
                db_module.ChatMessage(
                    id=f"bg-research-{uuid.uuid4().hex[:8]}",
                    session_id=sid,
                    role="assistant",
                    content="Finished background research result",
                    meta_data=json.dumps({"background_job": True}),
                    timestamp=datetime.now(timezone.utc),
                )
            )
            db.commit()
        finally:
            db.close()

        set_session_manager_instance(manager)
        try:
            import src.context_compactor as compactor

            llm_called = False

            async def should_not_call(*args, **kwargs):
                nonlocal llm_called
                llm_called = True
                return "Summary"

            monkeypatch.setattr(compactor, "llm_call_async", should_not_call)
            monkeypatch.setattr(compactor, "resolve_endpoint", lambda *a, **kw: ("http://example.test/v1", "test-model", {}))
            monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 1)
            monkeypatch.setattr(compactor, "effort_for_call", lambda *a, **kw: None)

            prompt_msgs = [{"role": m.role, "content": m.content} for m in session.history]
            _msgs, _ctx_len, was_compacted = asyncio.run(
                maybe_compact(
                    session,
                    "http://example.test/v1",
                    "test-model",
                    prompt_msgs,
                    persist=True,
                    context_length=100,
                )
            )
            assert was_compacted is False
            assert llm_called is False
            contents_db = _db_message_contents(db_module, sid)
            assert len(contents_db) == 9
            assert contents_db[-1] == "Finished background research result"
            assert len(session.history) == 8
        finally:
            set_session_manager_instance(None)


@pytest.mark.parametrize("failure_mode", ["raise", "none"])
def test_auto_compaction_fails_closed_when_revision_capture_fails(tmp_path, monkeypatch, failure_mode):
    """Revision lookup errors or None results must abort compaction, never fall back to unguarded replace."""
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        session = manager.get_session(sid)

        if failure_mode == "raise":
            monkeypatch.setattr(
                manager,
                "capture_history_revision",
                lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("sqlite busy")),
            )
        else:
            monkeypatch.setattr(manager, "capture_history_revision", lambda *a, **kw: None)

        replace_called = False
        orig_replace = manager.replace_messages

        def _spy_replace(*args, **kwargs):
            nonlocal replace_called
            replace_called = True
            return orig_replace(*args, **kwargs)

        monkeypatch.setattr(manager, "replace_messages", _spy_replace)

        set_session_manager_instance(manager)
        try:
            import src.context_compactor as compactor

            async def fake_summary(*args, **kwargs):
                return "Should never persist"

            monkeypatch.setattr(compactor, "llm_call_async", fake_summary)
            monkeypatch.setattr(compactor, "resolve_endpoint", lambda *a, **kw: ("http://example.test/v1", "test-model", {}))
            monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 1)
            monkeypatch.setattr(compactor, "effort_for_call", lambda *a, **kw: None)

            prompt_msgs = [{"role": m.role, "content": m.content} for m in session.history]
            _msgs, _ctx_len, was_compacted = asyncio.run(
                maybe_compact(
                    session,
                    "http://example.test/v1",
                    "test-model",
                    prompt_msgs,
                    persist=True,
                    context_length=100,
                )
            )
            assert was_compacted is False
            assert replace_called is False
            assert len(session.history) == 8
            assert len(_db_message_contents(db_module, sid)) == 8
        finally:
            set_session_manager_instance(None)


def test_auto_compaction_aborts_stale_revision_without_clobbering_history(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        session = manager.get_session(sid)
        set_session_manager_instance(manager)
        try:
            import src.context_compactor as compactor

            async def fake_summary(*args, **kwargs):
                return "Auto summary"

            monkeypatch.setattr(compactor, "llm_call_async", fake_summary)
            monkeypatch.setattr(compactor, "resolve_endpoint", lambda *a, **kw: ("http://example.test/v1", "test-model", {}))
            monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 1)
            monkeypatch.setattr(compactor, "effort_for_call", lambda *a, **kw: None)

            prompt_msgs = [
                {"role": m.role, "content": m.content}
                for m in session.history
            ]
            state: dict = {}

            async def _plan():
                return await maybe_compact(
                    session,
                    "http://example.test/v1",
                    "test-model",
                    prompt_msgs,
                    persist=False,
                    compaction_state=state,
                    context_length=100,
                )

            _compacted, _ctx_len, was_compacted = asyncio.run(_plan())
            assert was_compacted is True
            assert isinstance(state.get("expected_revision"), str)

            # Mutate the DB directly (same row count & in-memory list untouched!) to simulate
            # an out-of-band DB writer that in-memory planned_state alone wouldn't see.
            db = db_module.SessionLocal()
            try:
                row = (
                    db.query(db_module.ChatMessage)
                    .filter(db_module.ChatMessage.session_id == sid)
                    .order_by(db_module.ChatMessage.timestamp)
                    .first()
                )
                row.content = "Out-of-band updated row"
                db.commit()
            finally:
                db.close()

            applied = apply_compaction_state(session, state)
            assert applied is False
            assert state.get("applied") is False
            assert len(session.history) == 8
            assert _db_message_contents(db_module, sid)[0] == "Out-of-band updated row"
        finally:
            set_session_manager_instance(None)


def test_immediate_auto_compaction_aborts_when_db_changes_during_summary(tmp_path, monkeypatch):
    with isolated_session_database(tmp_path) as (manager, db_module):
        sid = _seed_session_with_messages(manager, db_module, count=8)
        session = manager.get_session(sid)
        set_session_manager_instance(manager)
        try:
            import src.context_compactor as compactor

            async def mutating_summary(*args, **kwargs):
                # Concurrent DB write arrives during summary generation
                db = db_module.SessionLocal()
                try:
                    db.add(
                        db_module.ChatMessage(
                            id=f"concurrent-{uuid.uuid4().hex[:8]}",
                            session_id=sid,
                            role="user",
                            content="Arrived mid-auto-compact",
                            meta_data=json.dumps({}),
                            timestamp=datetime.now(timezone.utc),
                        )
                    )
                    db.commit()
                finally:
                    db.close()
                return "Auto summary"

            monkeypatch.setattr(compactor, "llm_call_async", mutating_summary)
            monkeypatch.setattr(compactor, "resolve_endpoint", lambda *a, **kw: ("http://example.test/v1", "test-model", {}))
            monkeypatch.setattr(compactor, "auto_compact_threshold_percent", lambda: 1)
            monkeypatch.setattr(compactor, "effort_for_call", lambda *a, **kw: None)

            prompt_msgs = [{"role": m.role, "content": m.content} for m in session.history]

            async def _run():
                return await maybe_compact(
                    session,
                    "http://example.test/v1",
                    "test-model",
                    prompt_msgs,
                    persist=True,
                    context_length=100,
                )

            _msgs, _ctx_len, was_compacted = asyncio.run(_run())
            assert was_compacted is False
            contents_db = _db_message_contents(db_module, sid)
            assert len(contents_db) == 9
            assert contents_db[-1] == "Arrived mid-auto-compact"
            assert len(session.history) == 8  # RAM untouched, not clobbered by stale summary
        finally:
            set_session_manager_instance(None)
