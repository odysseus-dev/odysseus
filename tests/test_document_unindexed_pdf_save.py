"""Tests for saving documents that reference an unchanged unindexed PDF upload."""

import os
import tempfile
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.document_routes as droutes
from core.database import Document
from routes.document_helpers import DocumentUpdate
from src.pdf_form_doc import find_source_upload_id


class _FakeUploadHandler:
    def __init__(self, upload_dir, indexed=None, owners=None):
        self.upload_dir = str(upload_dir)
        self.indexed = set(indexed or [])
        self.owners = dict(owners or {})
        self.reserve_calls = []
        self._outside = {}

    def _find_upload_path(self, upload_id):
        if upload_id in self._outside:
            return self._outside[upload_id]
        path = f"{self.upload_dir}/{upload_id}.pdf"
        return path if os.path.isfile(path) else None

    def get_upload_info(self, upload_id):
        if upload_id in self.indexed:
            return {"id": upload_id, "owner": self.owners.get(upload_id, "tester")}
        return None

    def reserve_upload(self, upload_id, *, owner, auth_manager=None, allow_admin=False):
        self.reserve_calls.append(upload_id)
        if upload_id not in self.indexed:
            return None
        info = self.get_upload_info(upload_id)
        if owner and info.get("owner") and info["owner"] != owner:
            return None
        path = self._find_upload_path(upload_id)
        if not path:
            return None
        return {"id": upload_id, "path": path}

    def resolve_upload(self, upload_id, *, owner=None, auth_manager=None, allow_admin=False):
        return self.reserve_upload(
            upload_id,
            owner=owner,
            auth_manager=auth_manager,
            allow_admin=allow_admin,
        )


@pytest.fixture
def test_db(monkeypatch):
    tmpdb = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    tmpdb.close()
    engine = create_engine(
        f"sqlite:///{tmpdb.name}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    cdb.Base.metadata.create_all(engine)
    ts = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(droutes, "SessionLocal", ts)
    try:
        yield ts
    finally:
        engine.dispose()
        try:
            os.unlink(tmpdb.name)
        except OSError:
            pass


def _req(user="tester"):
    return SimpleNamespace(
        state=SimpleNamespace(current_user=user),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=None)),
    )


def _endpoint(method, path, upload_handler):
    router = droutes.setup_document_routes(MagicMock(), upload_handler)
    for r in router.routes:
        if getattr(r, "path", None) == path and method in getattr(r, "methods", set()):
            return r.endpoint
    raise RuntimeError(f"{method} {path} not found")


def _pdf_content(upload_id, body):
    return f'<!-- pdf_source upload_id="{upload_id}" -->\n\n{body}'


def _make_doc(db_session, upload_id, body="Original body", content=None, owner="tester"):
    db = db_session()
    try:
        doc = Document(
            id=str(uuid.uuid4()),
            session_id=None,
            title="Test PDF",
            language="markdown",
            current_content=content if content is not None else _pdf_content(upload_id, body),
            version_count=1,
            is_active=True,
            owner=owner,
        )
        db.add(doc)
        db.commit()
        return doc.id
    finally:
        db.close()


async def test_unchanged_unindexed_pdf_marker_can_save(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "a" * 32
    (upload_dir / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, uid)
    incoming = _pdf_content(uid, "Edited field value\n\n## Annotations\n- E2E FILL TEST")

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    result = await endpoint(
        request=_req(),
        doc_id=doc_id,
        req=DocumentUpdate(content=incoming, force_version=True),
    )

    assert result["current_content"] == incoming
    assert result["version_count"] == 2
    assert uid not in handler.reserve_calls
    with test_db() as db:
        saved = db.query(Document).filter(Document.id == doc_id).one()
        assert saved.current_content == incoming


async def test_html_escaped_pdf_front_matter_is_decoded_and_can_save(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "2" * 32
    (upload_dir / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    escaped_existing = f'&lt;!-- pdf_source upload_id=&quot;{uid}&quot; --&gt;\n\nOriginal'
    escaped_incoming = f'&lt;!-- pdf_source upload_id=&quot;{uid}&quot; --&gt;\n\nUpdated'
    assert find_source_upload_id(escaped_existing) == uid

    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, uid, content=escaped_existing)
    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    result = await endpoint(
        request=_req(),
        doc_id=doc_id,
        req=DocumentUpdate(content=escaped_incoming, force_version=True),
    )

    assert result["current_content"] == escaped_incoming
    assert result["version_count"] == 2
    assert uid not in handler.reserve_calls


async def test_changed_unindexed_pdf_marker_is_rejected(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    old_uid = "a" * 32
    new_uid = "b" * 32
    (upload_dir / f"{old_uid}.pdf").write_bytes(b"%PDF-1.4")
    (upload_dir / f"{new_uid}.pdf").write_bytes(b"%PDF-1.4")
    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, old_uid)

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            request=_req(),
            doc_id=doc_id,
            req=DocumentUpdate(content=_pdf_content(new_uid, "Changed")),
        )

    assert exc.value.status_code == 409
    assert new_uid in handler.reserve_calls


async def test_missing_unindexed_pdf_file_is_rejected(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "c" * 32
    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, uid)

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            request=_req(),
            doc_id=doc_id,
            req=DocumentUpdate(content=_pdf_content(uid, "Edited")),
        )

    assert exc.value.status_code == 409


async def test_outside_root_unindexed_pdf_file_is_rejected(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(b"%PDF-1.4")
    uid = "d" * 32
    handler = _FakeUploadHandler(upload_dir)
    handler._outside[uid] = str(outside)
    doc_id = _make_doc(test_db, uid)

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            request=_req(),
            doc_id=doc_id,
            req=DocumentUpdate(content=_pdf_content(uid, "Edited")),
        )

    assert exc.value.status_code == 409


async def test_other_unindexed_upload_reference_is_still_reserved(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "e" * 32
    other = "f" * 32
    (upload_dir / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, uid)
    incoming = _pdf_content(uid, f"Edited\n\n![image](/api/upload/{other})")

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    with pytest.raises(HTTPException) as exc:
        await endpoint(
            request=_req(),
            doc_id=doc_id,
            req=DocumentUpdate(content=incoming),
        )

    assert exc.value.status_code == 409
    assert other in handler.reserve_calls


async def test_identical_content_does_not_add_a_version(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "1" * 32
    (upload_dir / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    handler = _FakeUploadHandler(upload_dir)
    doc_id = _make_doc(test_db, uid)
    with test_db() as db:
        content = db.query(Document).filter(Document.id == doc_id).one().current_content

    endpoint = _endpoint("PUT", "/api/document/{doc_id}", handler)
    result = await endpoint(
        request=_req(),
        doc_id=doc_id,
        req=DocumentUpdate(content=content),
    )

    assert result["version_count"] == 1
    assert handler.reserve_calls == []


async def test_locate_upload_refuses_indexed_upload_owned_by_another_user(tmp_path, test_db):
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    uid = "3" * 32
    (upload_dir / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    handler = _FakeUploadHandler(upload_dir, indexed={uid}, owners={uid: "bob"})
    doc_id = _make_doc(test_db, uid, owner="alice")

    endpoint = _endpoint("GET", "/api/document/{doc_id}/render-pdf", handler)
    with pytest.raises(HTTPException) as exc:
        await endpoint(request=_req(user="alice"), doc_id=doc_id)

    assert exc.value.status_code == 404
