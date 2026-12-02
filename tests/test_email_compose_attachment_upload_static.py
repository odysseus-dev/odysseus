from tests.helpers.document_source import document_source

DOCUMENT = document_source()


def test_compose_file_picker_snapshots_files_before_clearing_input():
    assert "const files = Array.from(e.target.files || []);" in DOCUMENT
    assert "await _uploadComposeFiles(files);" in DOCUMENT


def test_markdown_image_picker_snapshots_files_before_clearing_input():
    assert "await _uploadMarkdownImages(files);" in DOCUMENT
