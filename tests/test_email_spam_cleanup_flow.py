import email.message
from pathlib import Path

from routes.email.email_routes import _spam_cleanup_candidate_from_msg


ROOT = Path(__file__).resolve().parents[1]
ROUTES = (ROOT / "routes/email/email_routes.py").read_text()
SETTINGS = (ROOT / "static/js/emailLibrary/settingsPage.js").read_text()
FLOW = (ROOT / "static/js/emailLibrary/unsubscribe.js").read_text()


def test_spam_candidate_keeps_sender_and_spam_folder():
    msg = email.message.EmailMessage()
    msg["From"] = "Spam Sender <spam@example.com>"
    msg["Subject"] = "A spam subject"
    msg["Message-ID"] = "<spam-1@example.com>"
    candidate = _spam_cleanup_candidate_from_msg(msg, "42", "Junk")
    assert candidate["uid"] == "42"
    assert candidate["folder"] == "Junk"
    assert candidate["from_address"] == "spam@example.com"
    assert candidate["subject"] == "A spam subject"
    assert candidate["spam_reason"] == "Spam folder"
    assert candidate["methods"] == []

    no_sender = email.message.EmailMessage()
    no_sender["Subject"] = "No sender"
    assert _spam_cleanup_candidate_from_msg(no_sender, "43", "Junk") is None


def test_spam_scan_endpoint_accepts_category_and_resolves_junk():
    assert 'category: str = Query("newsletters")' in ROUTES
    assert 'category not in {"newsletters", "spam"}' in ROUTES
    assert 'folder = _resolve_mail_folder(conn, "Junk", role="junk")' in ROUTES
    assert '_spam_cleanup_candidate_from_msg(msg, uid, folder)' in ROUTES
    assert '"category": category' in ROUTES


def test_cleanup_card_offers_newsletters_or_spam():
    assert 'id="email-cleanup-type"' in SETTINGS
    assert '<option value="spam">Spam</option>' in SETTINGS
    assert 'Spam is deleted directly; there is no unsubscribe step.' in SETTINGS
    assert 'forceRescan: true, category' in SETTINGS


def test_spam_flow_scans_deletes_and_skips_unsubscribe_agent():
    assert "cleanupCategory === 'spam' ? 'found-spam' : 'found'" in FLOW
    assert "['Scan', 'Delete', 'Done']" in FLOW
    assert "if (phase === 'found-spam')" in FLOW
    assert 'data-flow-action="delete-spam"' in FLOW
    assert '<span>Delete spam</span>' in FLOW
    assert "_startBackgroundCleanup(modal, toDelete, keptCount, modal._unsubFlowContext, 'spam')" in FLOW
    assert "No spam found" in FLOW
    assert "Could not scan ${category === 'spam' ? 'Spam' : 'your inbox'}" in FLOW
    assert "category: cleanupCategory" in FLOW
    assert "cleanupCategory === 'spam' ? deduped : _filterHandledUnsubscribeCandidates(deduped)" in FLOW
    assert "skipHandledMemory" in FLOW


def test_spam_flow_reports_all_remaining_selected_then_done():
    assert "const selected = new Set(allKeys);" in FLOW
    assert "Click a sender to keep their spam." in FLOW
    assert "selected for deletion." in FLOW
    assert "if (selected.has(key)) selected.delete(key); else selected.add(key);" in FLOW
    assert "const keptCount = candidates.reduce" in FLOW
    assert "spam email${deleted === 1 ? '' : 's'} deleted" in FLOW
