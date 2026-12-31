from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CALENDAR = ROOT / "static" / "js" / "calendar.js"
INBOX = ROOT / "static" / "js" / "emailInbox.js"
EMAIL_LIBRARY = ROOT / "static" / "js" / "emailLibrary" / "index.js"
EMAIL_READER = ROOT / "static" / "js" / "emailLibrary" / "reader.js"


def test_calendar_source_email_link_targets_exact_message_in_app_tab():
    src = CALENDAR.read_text()
    assert "ev.source_email_account_id" in src
    assert "#email=${encodeURIComponent(ev.source_email_folder)}:${encodeURIComponent(ev.source_email_uid)}${account}" in src
    anchor = next(line for line in src.splitlines() if "cal-event-source-email" in line)
    assert 'target="_blank"' not in anchor


def test_email_hash_opens_exact_message_as_in_app_tab():
    src = INBOX.read_text()
    assert "openEmailFromTool" in src
    assert r"#email=([^:]+):(\d+)(?::([^:]+))?" in src
    assert "openTab: true" in src
    assert "openedAsTab" in src
    assert "if (!openedAsTab && !isLibOpen()) openEmailLibrary(" in src


def test_email_tool_resolver_can_open_message_as_dock_tab():
    src = EMAIL_LIBRARY.read_text()
    assert "export async function openEmailFromTool(target, isCurrent = () => true, options = {})" in src
    assert "_openEmailFromToolImpl(target, isCurrent, options)" in src
    assert "const openTab = options?.openTab === true;" in src
    assert "await _openEmailAsTab(em, folder);" in src


def test_email_tab_reader_uses_target_account():
    src = EMAIL_READER.read_text()
    assert src.count("const acctId = em?.account_id || state._libAccountId;") == 2
    assert "&account_id=${encodeURIComponent(acctId)}" in src
    assert src.count("_stampReaderContext(reader, data, useFolder, acctId);") == 1
    assert src.count("_stampReaderContext(bodyEl, { ...em, ...data }, useFolder, acctId);") == 1
