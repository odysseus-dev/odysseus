"""Exercise commit-gated deletion facts at the direct session writers."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import event

from core.models import ChatMessage
from core.session_manager import SessionDeletionV1, SessionManager
from tests.helpers.database import isolated_session_database


@pytest.fixture
def deletions(tmp_path):
    with isolated_session_database(tmp_path) as (_, database):
        events = []

        def notice(deleted):
            # Read through another connection to check that actual deletion committed.
            with database.SessionLocal() as db:
                row = db.get(database.Session, deleted.session_id)
                events.append((deleted, row is None))

        manager = SessionManager(on_session_deleted=notice)
        for owner in ("alice", "bob"):
            manager.create_session(owner, "Ordinary conversation", "http://inert", "model", owner=owner)
            manager.add_message(owner, ChatMessage("user", "source"))
        yield manager, database, events


def test_deleting_all_chats_with_images_removes_previews(deletions, monkeypatch, tmp_path):
    from core import middleware
    from routes import session_routes
    from src import session_image_cleanup

    manager, database, _ = deletions
    monkeypatch.setattr(middleware, "require_admin", lambda _: None)
    monkeypatch.setattr(session_routes, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(session_routes, "GalleryImage", database.GalleryImage)
    monkeypatch.setattr(session_routes, "router", APIRouter(prefix="/api"))
    images = tmp_path / "images"
    preview = images / ".thumbs" / "aaaaaaaaaaaa_600.webp"
    preview.parent.mkdir(parents=True)
    preview.write_bytes(b"preview")
    original = images / "aaaaaaaaaaaa.png"
    original.write_bytes(b"image")
    monkeypatch.setattr(session_image_cleanup, "GENERATED_IMAGES_DIR", str(images))
    with database.SessionLocal() as db:
        db.add(database.GalleryImage(id="image", filename=original.name, owner="alice", session_id="alice", is_active=True))
        db.commit()

    router = session_routes.setup_session_routes(manager, {})
    handler = next(route.endpoint for route in router.routes if route.path.endswith("/sessions/all"))
    assert handler(request=Request({"type": "http"}), delete_images=True)["images_deleted"] == 1
    assert not original.exists()
    assert not preview.exists()


@pytest.mark.parametrize("endpoint", ["sessions-all", "admin-wipe"])
@pytest.mark.parametrize("commit", [True, False], ids=["commit", "rollback"])
def test_bulk_delete_notifies_the_exact_stored_owners_after_commit(deletions, monkeypatch, endpoint, commit):
    from core import middleware
    from routes import session_routes
    from routes.admin_wipe import admin_wipe_routes

    manager, database, events = deletions
    monkeypatch.setattr(middleware, "require_admin", lambda _: None)
    monkeypatch.setattr(admin_wipe_routes, "require_admin", lambda _: None)
    monkeypatch.setattr(session_routes, "SessionLocal", database.SessionLocal)
    monkeypatch.setattr(session_routes, "router", APIRouter(prefix="/api"))
    monkeypatch.setattr(admin_wipe_routes, "SessionLocal", database.SessionLocal)
    request = Request({"type": "http"})

    if endpoint == "sessions-all":
        router = session_routes.setup_session_routes(manager, {})
        handler = next(route.endpoint for route in router.routes if route.path.endswith("/sessions/all"))
        args = {"request": request}
    else:
        router = admin_wipe_routes.setup_admin_wipe_routes(manager)
        handler = next(route.endpoint for route in router.routes if route.path.endswith("/wipe/{kind}"))
        args = {"request": request, "kind": "chats"}

    def break_commit(_):
        raise RuntimeError("injected commit refusal")

    if commit:
        assert handler(**args)["count"] == 2
        assert set(events) == {(SessionDeletionV1("alice", "alice"), True),
                               (SessionDeletionV1("bob", "bob"), True)}
    else:
        event.listen(database.SessionLocal, "before_commit", break_commit)
        try:
            with pytest.raises(HTTPException) as refusal:
                handler(**args)
            assert refusal.value.status_code == 500
        finally:
            event.remove(database.SessionLocal, "before_commit", break_commit)
        assert events == []
        with database.SessionLocal() as db:
            assert db.query(database.Session).count() == db.query(database.ChatMessage).count() == 2


async def test_retention_notifies_only_the_owner_scoped_delete(deletions, monkeypatch):
    from src.cleanup_service import CleanupConfig, cleanup_old_sessions

    manager, database, events = deletions
    monkeypatch.setattr(CleanupConfig, "PRESERVE_RECENT_COUNT", 0)
    old = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=30)
    with database.SessionLocal() as db:
        for chat in db.query(database.Session):
            chat.archived = True
            chat.last_accessed = old
        db.commit()
    deleted, _ = await cleanup_old_sessions(manager, owner="alice")
    assert deleted == 1
    assert events == [(SessionDeletionV1("alice", "alice"), True)]
    with database.SessionLocal() as db:
        assert db.get(database.Session, "bob") is not None


@pytest.mark.parametrize("writer", ["lazy-incognito", "builtin-sort"])
async def test_selected_incognito_delete_reports_the_committed_row(deletions, monkeypatch, writer):
    from core import models
    from routes import session_routes
    from src.session_actions import run_auto_sort

    manager, database, events = deletions
    with database.SessionLocal() as db:
        chat = db.get(database.Session, "alice")
        chat.name = "Incognito"
        chat.is_incognito = True
        chat.created_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        chat.last_message_at = chat.last_accessed = chat.updated_at = chat.created_at
        db.commit()

    if writer == "builtin-sort":
        monkeypatch.setattr(models, "get_session_manager_instance", lambda: manager)
        await run_auto_sort("alice", skip_llm=True)
    else:
        from src import incognito_cleanup
        monkeypatch.setattr(session_routes, "effective_user", lambda _: "alice")
        monkeypatch.setattr(session_routes, "SessionLocal", database.SessionLocal)
        # The purge binds SessionLocal at import; an earlier import in this
        # process would otherwise point it at another test's database.
        monkeypatch.setattr(incognito_cleanup, "SessionLocal", database.SessionLocal)
        monkeypatch.setattr(session_routes, "router", APIRouter(prefix="/api"))
        router = session_routes.setup_session_routes(manager, {})
        handler = next(route.endpoint for route in router.routes
                       if route.path.endswith("/sessions") and "GET" in route.methods)
        handler(Request({"type": "http", "query_string": b""}))

    assert events == [(SessionDeletionV1("alice", "alice"), True)]
    with database.SessionLocal() as db:
        assert db.get(database.Session, "bob") is not None
