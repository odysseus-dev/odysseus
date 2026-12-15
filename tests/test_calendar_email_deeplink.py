from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CALENDAR = ROOT / "static" / "js" / "calendar.js"
INBOX = ROOT / "static" / "js" / "emailInbox.js"


def test_calendar_source_email_link_targets_exact_message():
    src = CALENDAR.read_text()
    assert "ev.source_email_account_id" in src
    assert "target=\"_blank\"" in src
    assert "rel=\"noopener noreferrer\"" in src
    assert "#email=${encodeURIComponent(ev.source_email_folder)}:${encodeURIComponent(ev.source_email_uid)}${account}" in src


def test_email_hash_opens_exact_message_through_library_resolver():
    src = INBOX.read_text()
    assert "openEmailFromTool" in src
    assert r"#email=([^:]+):(\d+)(?::([^:]+))?" in src
    assert "await openEmailFromTool({ folder, uid, account })" in src
    assert "if (!isLibOpen()) openEmailLibrary(" in src
