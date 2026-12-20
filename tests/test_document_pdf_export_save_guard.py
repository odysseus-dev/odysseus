"""Regression tests for aborting Filled PDF export when saving fails."""

from tests.helpers.document_source import function_body


def test_flush_pdf_pane_save_noop_reports_success():
    body = function_body("_flushPdfPaneSave")
    no_timer = body[body.index("if (!hadTimer)"):body.index("return await _savePdfPaneToMarkdown")]
    assert "if (!composed || !composed.changed) return true;" in no_timer


def test_save_before_export_propagates_save_failures():
    body = function_body("_saveActiveDocBeforeExport")
    assert "async function _saveActiveDocBeforeExport()" in body
    assert "if (!(await _flushPdfPaneSave(activeId)))" in body
    assert "return false;" in body
    assert "const ok = await _persistPdfDocument(activeId, live);" in body
    assert "if (!ok)" in body


def test_download_filled_pdf_aborts_before_fetch_when_save_fails():
    body = function_body("_downloadFilledPdf")
    save_at = body.index("const savedBeforeExport = await _saveActiveDocBeforeExport();")
    guard_at = body.index("if (!savedBeforeExport)")
    error_at = body.index("Export cancelled: save failed. Your changes were not exported.")
    return_at = body.index("return;", guard_at)
    fetch_at = body.index("fetch(")
    assert save_at < guard_at < error_at < return_at < fetch_at
    assert "_getUiModule()" in body
    assert "alert(msg)" in body
