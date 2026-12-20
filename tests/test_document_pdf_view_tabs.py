from pathlib import Path

from tests.helpers.document_source import document_source

ROOT = Path(__file__).resolve().parents[1]
DOCUMENT = document_source()
CSS = (ROOT / "static" / "css" / "05-documents.css").read_text()
INDEX = (ROOT / "static" / "index.html").read_text()
LANGUAGE_PICKER = (
    ROOT / "static" / "js" / "document" / "ui" / "header" / "languagePicker.js"
).read_text()


def test_pdf_documents_use_an_action_button_and_pdf_pane():
    assert 'id="doc-pdf-view-btn"' in DOCUMENT
    assert 'title="Toggle PDF view"' in DOCUMENT
    assert '<span style="font-size:11px;">PDF</span>' in DOCUMENT
    assert 'id="doc-pdf-view"' in DOCUMENT


def test_pdf_toggle_switches_the_visible_pane():
    assert "async function _setPdfViewActive(active)" in DOCUMENT
    assert "wrap.style.display = 'none';" in DOCUMENT
    assert "pane.style.display = '';" in DOCUMENT
    assert "btn?.classList.add('active');" in DOCUMENT
    assert "btn?.classList.remove('active');" in DOCUMENT
    assert "const visible = pane && pane.style.display !== 'none';" in DOCUMENT
    assert "_setPdfViewActive(!visible);" in DOCUMENT


def test_pdf_language_select_routes_form_backed_documents_to_the_pdf_pane():
    assert "import { _isFormBackedDoc, _setPdfViewActive } from '../pdfTools.js';" in LANGUAGE_PICKER
    assert "_isFormBackedDoc(live)" in LANGUAGE_PICKER
    assert "_setPdfViewActive(val === 'pdf');" in LANGUAGE_PICKER


def test_pdf_toggle_reuses_the_action_button_styling():
    assert ".doc-action-icon-btn {" in CSS
    assert ".doc-action-icon-btn.active {" in CSS


def test_document_module_version_bumped_for_the_pdf_tabs():
    assert "/static/js/document.js?v=20261202recipientdraft2" in INDEX
