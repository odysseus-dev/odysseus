"""Document session owner-scope regressions.

Route handlers are called directly, matching the pattern used by the existing
document route tests. This keeps coverage on the real closures without spinning
up middleware.
"""

import uuid
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from tests.helpers.database import disposable_database
from tests.helpers.import_state import clear_fake_database_modules

clear_fake_database_modules()

import routes.document_routes as droutes
from core.database import Document
from core.database import Session as DbSession
from routes.document_helpers import DocumentPatch
from routes.document_helpers import _owner_session_filter


@pytest.fixture(autouse=True)
def _document_database(tmp_path):
    with disposable_database(tmp_path) as factory:
        with pytest.MonkeyPatch.context() as patcher:
            patcher.setattr(sys.modules[__name__], "_TS", factory, raising=False)
            yield


def _req(user="alice"):
    return SimpleNamespace(state=SimpleNamespace(current_user=user))


def _endpoint(method, path):
    router = droutes.setup_document_routes(MagicMock(), None)
    for route in router.routes:
        if getattr(route, "path", None) == path and method in getattr(route, "methods", set()):
            return route.endpoint
    raise RuntimeError(f"{method} {path} not found")


def _bind_test_db():
    previous = droutes.SessionLocal
    droutes.SessionLocal = _TS
    return previous


def _seed():
    alice_session = "alice-" + uuid.uuid4().hex[:8]
    bob_session = "bob-" + uuid.uuid4().hex[:8]
    alice_doc = str(uuid.uuid4())
    bob_doc = str(uuid.uuid4())
    legacy_doc = str(uuid.uuid4())
    db = _TS()
    try:
        db.add(DbSession(id=alice_session, owner="alice", name="alice", model="m", endpoint_url="http://x"))
        db.add(DbSession(id=bob_session, owner="bob", name="bob", model="m", endpoint_url="http://x"))
        db.add(Document(
            id=alice_doc,
            session_id=alice_session,
            title="alice doc",
            language="markdown",
            current_content="alice body",
            version_count=1,
            is_active=True,
            owner="alice",
        ))
        db.add(Document(
            id=bob_doc,
            session_id=bob_session,
            title="bob doc",
            language="markdown",
            current_content="bob body",
            version_count=1,
            is_active=True,
            owner="bob",
        ))
        db.add(Document(
            id=legacy_doc,
            session_id=alice_session,
            title="legacy doc",
            language="markdown",
            current_content="legacy body",
            version_count=1,
            is_active=True,
            owner=None,
        ))
        db.commit()
        return alice_session, bob_session, alice_doc, bob_doc, legacy_doc
    finally:
        db.close()


@pytest.mark.asyncio
async def test_patch_document_rejects_cross_owner_session_link():
    previous_session_local = _bind_test_db()
    try:
        patch_document = _endpoint("PATCH", "/api/document/{doc_id}")
        alice_session, bob_session, _alice_doc, bob_doc, _legacy_doc = _seed()

        with pytest.raises(HTTPException) as exc:
            await patch_document(_req("bob"), bob_doc, DocumentPatch(session_id=alice_session))

        assert exc.value.status_code == 404
        db = _TS()
        try:
            assert db.query(Document).filter(Document.id == bob_doc).first().session_id == bob_session
        finally:
            db.close()
    finally:
        droutes.SessionLocal = previous_session_local


@pytest.mark.asyncio
async def test_list_documents_filters_foreign_docs_in_visible_session():
    previous_session_local = _bind_test_db()
    try:
        list_documents = _endpoint("GET", "/api/documents/{session_id}")
        alice_session, _bob_session, alice_doc, bob_doc, legacy_doc = _seed()
        db = _TS()
        try:
            db.query(Document).filter(Document.id == bob_doc).update({"session_id": alice_session})
            db.commit()
        finally:
            db.close()

        rows = await list_documents(_req("alice"), alice_session)
        ids = {row["id"] for row in rows}

        assert alice_doc in ids
        assert legacy_doc in ids
        assert bob_doc not in ids
    finally:
        droutes.SessionLocal = previous_session_local


def test_owner_session_filter_noops_for_auth_disabled_single_user(monkeypatch):
    monkeypatch.setenv("AUTH_ENABLED", "false")
    previous_session_local = _bind_test_db()
    try:
        _alice_session, _bob_session, alice_doc, _bob_doc, _legacy_doc = _seed()
        db = _TS()
        try:
            q = db.query(Document).filter(Document.id == alice_doc)
            assert _owner_session_filter(q, None).first().id == alice_doc
        finally:
            db.close()
    finally:
        droutes.SessionLocal = previous_session_local


@pytest.mark.asyncio
async def test_manual_document_update_coalesces_only_the_current_revision(monkeypatch):
    from core.database import DocumentVersion
    from routes.document_helpers import DocumentUpdate
    from src.agent_tools import document_tools

    monkeypatch.setattr(droutes, "SessionLocal", _TS)
    _, _, document_id, _, _ = _seed()
    update_document = _endpoint("PUT", "/api/document/{doc_id}")
    first = await update_document(_req(), document_id, DocumentUpdate(content="first save"))
    second = await update_document(_req(), document_id, DocumentUpdate(content="coalesced save"))
    assert first["version_count"] == second["version_count"] == 2

    update = document_tools.update_document_if_current

    def change_document_before_save(db, document, **proposed):
        with _TS() as other_db:
            other = other_db.get(Document, document_id)
            other.current_content = "newer save"
            other_db.commit()
        return update(db, document, **proposed)

    monkeypatch.setattr(document_tools, "update_document_if_current", change_document_before_save)
    with pytest.raises(HTTPException) as error:
        await update_document(_req(), document_id, DocumentUpdate(content="stale save"))

    assert error.value.status_code == 409
    with _TS() as db:
        assert db.get(Document, document_id).current_content == "newer save"
        revision = db.query(DocumentVersion).filter_by(document_id=document_id).one()
        assert revision.version_number == 2 and revision.content == "coalesced save"


@pytest.mark.parametrize('change', [None, 'session_id', 'doc_id', 'version', 'draft', 'digest', 'server_content'])
async def test_suggestion_save_requires_the_reviewed_and_visible_revision(monkeypatch, change):
    from core.database import DocumentVersion
    from routes.document_helpers import DocumentUpdate
    from src.tool_approvals import document_content_digest

    monkeypatch.setattr(droutes, "SessionLocal", _TS)
    session, _, doc_id, _, _ = _seed()
    update = _endpoint('PUT', '/api/document/{doc_id}')
    original = 'alice body'
    review = dict(doc_id=doc_id, session_id=session, version=1, digest=document_content_digest(original), draft=original)
    if change == 'server_content':
        with _TS.begin() as db:
            db.get(Document, doc_id).current_content += ' (coalesced edit)'
    elif change:
        review[change] = 2 if change == 'version' else 'different'
    request = DocumentUpdate(content='accepted', reviewed_revision=review, force_version=True)
    if not change:
        result = await update(_req(), doc_id, request)
        assert result['current_content'] == 'accepted'
        assert result['reviewed_revision'] == dict(doc_id=doc_id, session_id=session, version=2,
                                                  digest=document_content_digest('accepted'))
    with pytest.raises(HTTPException) as error:
        await update(_req(), doc_id, request)
    assert error.value.status_code == 409
    with _TS() as db:
        assert db.query(DocumentVersion).filter_by(document_id=doc_id).count() == int(not change)
