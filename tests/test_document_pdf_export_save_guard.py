"""Regression tests for aborting Filled PDF export when saving fails."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.helpers.document_source import function_body

ROOT = Path(__file__).resolve().parents[1]
_HAS_NODE = shutil.which("node") is not None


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


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_runtime_save_before_export_returns_false_and_skips_fetch_on_failure():
    script = r"""
    import { _saveActiveDocBeforeExport, configurePdfRuntimeDeps } from './frontend/src/features/documents/ui/pdf/persistence.js';
    import { _downloadFilledPdf } from './frontend/src/features/documents/ui/pdfTools.js';

    const doc = {
      id: 'doc-1',
      title: 'Form',
      content: '<!-- pdf_source upload_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" -->\n\nOriginal',
      _saveState: 'saved',
    };
    const errors = [];
    let fetchCalls = 0;

    globalThis.document = {
      getElementById(id) {
        if (id === 'doc-editor-textarea') return { value: doc.content + '\nEdited' };
        return null;
      },
      activeElement: null,
    };
    globalThis.fetch = async () => {
      fetchCalls += 1;
      throw new Error('fetch should not be called when save fails');
    };

    configurePdfRuntimeDeps({
      getActiveDocId: () => 'doc-1',
      getDoc: (id) => (id === 'doc-1' ? doc : null),
      getDocs: () => new Map([['doc-1', doc]]),
      getApiBase: () => '',
      getUiModule: () => ({ showError: (m) => errors.push(m) }),
      saveDocument: async () => false,
      markDocumentDirty: () => {},
      dismissDocKb: () => {},
    });

    const saved = await _saveActiveDocBeforeExport();
    await _downloadFilledPdf();
    console.log(JSON.stringify({ saved, fetchCalls, errors }));
    """
    proc = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    # Strip any console.warn lines printed before JSON output
    last_line = [ln for ln in proc.stdout.splitlines() if ln.strip()][-1]
    data = json.loads(last_line)
    assert data["saved"] is False
    assert data["fetchCalls"] == 0
    assert any("Export cancelled: save failed" in msg for msg in data["errors"])
