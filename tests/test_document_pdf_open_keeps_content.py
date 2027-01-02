"""Opening a PDF document runs text extraction, which must not change saved content."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from pypdf import PdfWriter
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
import routes.document_routes as droutes
import src.document_processor as document_processor
from core.database import Document, DocumentVersion
from src.pdf_form_doc import (
    parse_markdown_annotations,
    parse_markdown_to_values,
    render_form_as_markdown,
    render_plain_pdf_markdown,
)

UPLOAD_ID = "a" * 32 + ".pdf"
EXTRACTED = "[Page 1 text]:\nInvoice 42"
ANNOTATIONS = (
    "\n## Annotations\n\n"
    "- Checked by hand <!-- annotation id=ann-1 page=1 x=10.00 y=20.00 w=30.00 h=5.00 kind=text lh=1.30 fs=11.0 -->\n"
    "- signature:sig-1 <!-- annotation id=ann-2 page=1 x=10.00 y=80.00 w=30.00 h=5.00 kind=signature lh=1.30 fs=11.0 -->\n"
)
FIELDS = [
    {"name": "full_name", "label": "Full name", "type": "text", "value": "Example Person", "page": 1},
    {"name": "agree", "label": "I agree", "type": "checkbox", "value": True, "page": 2},
]


@pytest.fixture
def pdf_doc(tmp_path, monkeypatch):
    """Store a PDF-backed document, then open it through the extraction route."""
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'app.db').as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=NullPool,
    )
    cdb.Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(droutes, "SessionLocal", sessions)

    pdf_path = tmp_path / UPLOAD_ID
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(str(pdf_path))

    extractions = []

    def extract(path, owner=None):
        extractions.append(path)
        return f"\n\n[PDF content]:\n\n{EXTRACTED}"

    real_extract = document_processor._process_pdf
    monkeypatch.setattr(document_processor, "_process_pdf", extract)

    upload = {"id": UPLOAD_ID, "path": str(pdf_path), "owner": "tester"}
    handler = SimpleNamespace(
        upload_dir=str(tmp_path),
        get_upload_info=lambda upload_id: upload,
        resolve_upload=lambda upload_id, **_: upload,
        reserve_upload=lambda upload_id, **_: upload,
    )
    endpoint = next(
        route.endpoint
        for route in droutes.setup_document_routes(MagicMock(), handler).routes
        if route.path == "/api/document/{doc_id}/extract-pdf-text"
    )
    request = SimpleNamespace(
        state=SimpleNamespace(current_user="tester"),
        app=SimpleNamespace(state=SimpleNamespace(auth_manager=None)),
    )

    def store(content):
        with sessions() as db:
            db.add(Document(
                id="doc-1", title="Invoice", language="markdown", current_content=content,
                version_count=1, is_active=True, owner="tester",
            ))
            db.commit()

    async def open_document():
        result = await endpoint(request, "doc-1")
        with sessions() as db:
            doc = db.get(Document, "doc-1")
            versions = db.query(DocumentVersion).filter_by(document_id="doc-1").count()
            return SimpleNamespace(
                result=result, content=doc.current_content, version=doc.version_count, new_versions=versions,
            )

    yield SimpleNamespace(
        store=store,
        open=open_document,
        extractions=extractions,
        pdf_path=pdf_path,
        use_real_extractor=lambda: monkeypatch.setattr(document_processor, "_process_pdf", real_extract),
    )
    engine.dispose()


@pytest.mark.parametrize(
    "content",
    [
        render_plain_pdf_markdown(UPLOAD_ID, "Invoice", EXTRACTED),
        render_plain_pdf_markdown(UPLOAD_ID, "Invoice", EXTRACTED) + "\nMy own remark\n",
        render_plain_pdf_markdown(UPLOAD_ID, "Invoice", "Only my notes") + ANNOTATIONS,
        render_form_as_markdown(FIELDS, UPLOAD_ID, "Invoice", intro_text=EXTRACTED) + ANNOTATIONS,
        render_plain_pdf_markdown(UPLOAD_ID, "Invoice", EXTRACTED).replace("<", "&lt;").replace(">", "&gt;"),
        render_plain_pdf_markdown(
            UPLOAD_ID, "Invoice", "[PDF processed but no readable content found]\n\nTyped from the scan",
        ),
    ],
    ids=["imported", "remark", "notes-and-annotations", "filled-form", "escaped-marker", "typed-from-scan"],
)
async def test_opening_a_document_with_text_changes_nothing(pdf_doc, content):
    pdf_doc.store(content)

    for _ in range(2):
        opened = await pdf_doc.open()

    assert opened.result["extracted"] is False
    assert opened.content == content
    assert (opened.version, opened.new_versions) == (1, 0)
    assert pdf_doc.extractions == []


async def test_old_import_without_text_is_filled_once(pdf_doc):
    pdf_doc.store(render_plain_pdf_markdown(UPLOAD_ID, "Invoice"))

    first = await pdf_doc.open()
    second = await pdf_doc.open()

    assert first.result["extracted"] is True
    assert first.content == render_plain_pdf_markdown(UPLOAD_ID, "Invoice", EXTRACTED).rstrip() + "\n"
    assert second.content == first.content
    assert (second.version, second.new_versions) == (2, 1)
    assert len(pdf_doc.extractions) == 1


async def test_text_is_added_before_existing_annotations(pdf_doc):
    content = render_plain_pdf_markdown(UPLOAD_ID, "Invoice") + ANNOTATIONS
    pdf_doc.store(content)

    opened = await pdf_doc.open()

    assert parse_markdown_annotations(opened.content) == parse_markdown_annotations(content)
    assert opened.content.index("Invoice 42") < opened.content.index("## Annotations")


@pytest.mark.parametrize("intro_text", [None, "[PDF processed but no readable content found]"])
async def test_form_without_text_keeps_its_values(pdf_doc, intro_text):
    content = render_form_as_markdown(FIELDS, UPLOAD_ID, "Invoice", intro_text=intro_text) + ANNOTATIONS
    pdf_doc.store(content)

    opened = await pdf_doc.open()

    assert opened.result["extracted"] is True
    assert parse_markdown_to_values(opened.content) == {"full_name": "Example Person", "agree": True}
    assert parse_markdown_annotations(opened.content) == parse_markdown_annotations(content)
    assert opened.content.count("## Original form text") == 1
    assert "Invoice 42" in opened.content
    assert "no readable content" not in opened.content


@pytest.mark.parametrize("pdf_bytes", [None, b"not a pdf"], ids=["blank", "broken"])
async def test_unreadable_pdf_does_not_store_a_placeholder(pdf_doc, pdf_bytes):
    if pdf_bytes:
        pdf_doc.pdf_path.write_bytes(pdf_bytes)
    pdf_doc.use_real_extractor()
    content = render_plain_pdf_markdown(UPLOAD_ID, "Invoice")
    pdf_doc.store(content)

    opened = await pdf_doc.open()

    assert opened.result["extracted"] is False
    assert opened.content == content
    assert (opened.version, opened.new_versions) == (1, 0)
