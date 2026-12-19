from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def test_document_library_export_submenu_honors_markdown_and_text_formats():
    actions_source = (ROOT / "static/js/document/ui/library/documentActions.js").read_text(encoding="utf-8")
    view_source = (ROOT / "static/js/document/ui/library/documentsView.js").read_text(encoding="utf-8")

    assert "export function documentExport(doc, extMap = DOCUMENT_EXPORT_EXT_MAP, format = 'original')" in actions_source
    assert "documentExport(full, DOCUMENT_EXPORT_EXT_MAP, format)" in actions_source
    assert "const exportDocumentFile = async (format = 'original')" in view_source
    assert "exportDocumentFile('markdown')" in view_source
    assert "exportDocumentFile('text')" in view_source
