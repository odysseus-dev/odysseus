"""Tests for POST /api/document/{doc_id}/ai-fill-annotations."""

import json
import os
import sys
import tempfile
import types
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.document.document_routes as droutes
from core.database import Document


class _FakeUploadHandler:
    def __init__(self, upload_dir, owners=None):
        self.upload_dir = str(upload_dir)
        self.owners = dict(owners or {})

    def resolve_upload(self, upload_id, *, owner=None, auth_manager=None, allow_admin=False):
        path = os.path.join(self.upload_dir, f"{upload_id}.pdf")
        if not os.path.isfile(path):
            return None
        file_owner = self.owners.get(upload_id)
        if owner and file_owner and file_owner != owner:
            return None
        return {"id": upload_id, "path": path}


class _FakeRequest:
    def __init__(self, body=None, user="alice"):
        self._body = body if body is not None else {}
        self.headers = {"content-type": "application/json"}
        self.state = SimpleNamespace(current_user=user)
        self.app = SimpleNamespace(state=SimpleNamespace(auth_manager=None))

    async def json(self):
        return self._body


class _FakePixmap:
    def tobytes(self, fmt="png"):
        return b"\x89PNG\r\n\x1a\n"


class _FakePage:
    def get_pixmap(self, matrix=None, alpha=False):
        return _FakePixmap()


class _FakePdfDoc:
    page_count = 1

    def __getitem__(self, idx):
        return _FakePage()

    def close(self):
        pass


def _install_fake_fitz(monkeypatch):
    fake_fitz = types.ModuleType("fitz")
    fake_fitz.Matrix = lambda sx, sy: (sx, sy)
    fake_fitz.open = lambda path: _FakePdfDoc()
    monkeypatch.setitem(sys.modules, "fitz", fake_fitz)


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


def _endpoint(upload_handler):
    router = droutes.setup_document_routes(MagicMock(), upload_handler)
    for r in router.routes:
        if getattr(r, "path", None) == "/api/document/{doc_id}/ai-fill-annotations" and "POST" in getattr(r, "methods", set()):
            return r.endpoint
    raise RuntimeError("ai-fill-annotations route not found")


def _make_doc(db_session, content, owner="alice"):
    db = db_session()
    try:
        doc = Document(
            id=str(uuid.uuid4()),
            session_id=None,
            title="Form",
            language="markdown",
            current_content=content,
            version_count=1,
            is_active=True,
            owner=owner,
        )
        db.add(doc)
        db.commit()
        return doc.id
    finally:
        db.close()


@pytest.mark.asyncio
async def test_ai_fill_rejects_empty_instruction(tmp_path, test_db, monkeypatch):
    _install_fake_fitz(monkeypatch)
    ep = _endpoint(_FakeUploadHandler(tmp_path))
    with pytest.raises(HTTPException) as exc:
        await ep("doc-1", _FakeRequest({"instruction": "   "}, user="alice"))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_ai_fill_enforces_owner_isolation(tmp_path, test_db, monkeypatch):
    _install_fake_fitz(monkeypatch)
    uid = "a" * 32
    (tmp_path / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    doc_id = _make_doc(test_db, f'<!-- pdf_source upload_id="{uid}" -->\n\nBody', owner="alice")
    ep = _endpoint(_FakeUploadHandler(tmp_path, owners={uid: "alice"}))
    with pytest.raises(HTTPException) as exc:
        await ep(doc_id, _FakeRequest({"instruction": "Name: Bob"}, user="bob"))
    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_ai_fill_returns_clamped_annotations(tmp_path, test_db, monkeypatch):
    _install_fake_fitz(monkeypatch)
    uid = "b" * 32
    (tmp_path / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    doc_id = _make_doc(test_db, f'<!-- pdf_source upload_id="{uid}" -->\n\nBody', owner="alice")
    ep = _endpoint(_FakeUploadHandler(tmp_path, owners={uid: "alice"}))

    import src.document_processor as dp
    import src.llm_core as llm_core

    monkeypatch.setattr(dp, "_load_vl_settings", lambda: {"vision_model": "vl-test"})
    monkeypatch.setattr(dp, "_resolve_vl_model", lambda cfg, owner=None: ("http://vl", "vl-test", {}))

    async def fake_llm(url, model_id, messages, **kwargs):
        return json.dumps([
            {"x": -5, "y": 10, "w": 25, "h": 4, "value": "Jane Doe"},
            {"x": 10, "y": 20, "w": 0.1, "h": 4, "value": "too narrow"},
            {"x": 10, "y": 20, "w": 20, "h": 4, "value": "   "},
        ])

    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm)
    result = await ep(doc_id, _FakeRequest({"instruction": "Name is Jane Doe"}, user="alice"))
    assert result == {
        "annotations": [
            {"page": 1, "x": 0.0, "y": 10.0, "w": 25.0, "h": 4.0, "value": "Jane Doe"},
        ]
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("answer, status", [(RuntimeError("down"), 502), ("Sorry, I cannot.", 502), ("[]", None)])
async def test_ai_fill_tells_a_failure_from_nothing_to_fill(tmp_path, test_db, monkeypatch, answer, status):
    _install_fake_fitz(monkeypatch)
    uid = "c" * 32
    (tmp_path / f"{uid}.pdf").write_bytes(b"%PDF-1.4")
    doc_id = _make_doc(test_db, f'<!-- pdf_source upload_id="{uid}" -->\n\nBody', owner="alice")
    ep = _endpoint(_FakeUploadHandler(tmp_path, owners={uid: "alice"}))

    import src.document_processor as dp
    import src.llm_core as llm_core

    monkeypatch.setattr(dp, "_load_vl_settings", lambda: {"vision_model": "vl-test"})
    monkeypatch.setattr(dp, "_resolve_vl_model", lambda cfg, owner=None: ("http://vl", "vl-test", {}))

    async def fake_llm(url, model_id, messages, **kwargs):
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(llm_core, "llm_call_async", fake_llm)
    call = ep(doc_id, _FakeRequest({"instruction": "Name is Jane Doe"}, user="alice"))
    if status is None:
        assert await call == {"annotations": []}
        return
    with pytest.raises(HTTPException) as exc:
        await call
    assert exc.value.status_code == status
