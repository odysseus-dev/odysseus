from pathlib import Path
from tests.helpers.document_source import document_source

ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = document_source()
CSS = (ROOT / "static" / "css" / "05-documents.css").read_text()
INDEX = (ROOT / "static" / "index.html").read_text()


def test_pdf_documents_get_a_text_and_pdf_tab_switch():
    assert 'id="doc-pdf-view-toggle"' in DOCUMENT
    assert 'data-pdfview="text"' in DOCUMENT
    assert 'data-pdfview="pdf"' in DOCUMENT
    assert '<span class="md-view-label">Text</span>' in DOCUMENT
    assert '<span class="md-view-label">PDF</span>' in DOCUMENT


def test_pdf_tabs_switch_the_visible_pane():
    assert "_setPdfViewActive(opt.dataset.pdfview === 'pdf')" in DOCUMENT
    assert "pdfToggle.style.display = isForm ? 'inline-flex' : 'none'" in DOCUMENT
    assert "pdfToggle.querySelector('[data-pdfview=\"pdf\"]')?.classList.toggle('active', active)" in DOCUMENT
    assert "pdfToggle.querySelector('[data-pdfview=\"text\"]')?.classList.toggle('active', !active)" in DOCUMENT


def test_pdf_tabs_use_the_same_tab_styling_as_other_document_types():
    assert ".doc-md-toolbar #doc-pdf-view-toggle {" in CSS
    assert ".doc-md-toolbar #doc-pdf-view-toggle .md-view-opt.active" in CSS


def test_document_module_version_bumped_for_the_pdf_tabs():
    assert "/static/js/document.js?v=20261127emailsendwait1" in INDEX
