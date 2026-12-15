from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SETTINGS_PAGE = (ROOT / "static/js/emailLibrary/settingsPage.js").read_text()
CHAT_CSS = (ROOT / "static/css/03-agent-chat.css").read_text()


def test_email_gallery_icons_are_centered_in_their_tiles():
    assert '<g transform="translate(8 8)" fill="none" stroke="var(--accent, var(--red))" stroke-width="2.2"' in SETTINGS_PAGE


def test_cleanup_scan_icon_is_lowered_two_pixels():
    assert 'vertical-align:1px;margin-right:2px;color:var(--accent,var(--red));position:relative;top:2px;' in SETTINGS_PAGE


def test_markdown_tables_have_polished_wrapper_styles():
    assert ".msg .md-table-wrap {" in CHAT_CSS
    assert ".msg table.md-table {" in CHAT_CSS
    assert ".msg .md-table thead th {" in CHAT_CSS
    assert ".msg .md-table tbody tr:hover {" in CHAT_CSS
