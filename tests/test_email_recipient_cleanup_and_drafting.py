from pathlib import Path

from tests.helpers.document_source import document_source, function_body


REPO = Path(__file__).resolve().parents[1]


def test_recipient_normalizer_strips_trailing_address_dots():
    src = (REPO / "static/js/document/ui/email/recipients.js").read_text(encoding="utf-8")
    assert "export function _normalizeRecipientField" in src
    assert "export function _normalizeComposeRecipientInputs" in src
    assert "replace(/[.,;:]+$/, '')" in src
    assert "'doc-email-to', 'doc-email-cc', 'doc-email-bcc'" in src


def test_send_normalizes_recipients_before_smtp():
    send = function_body("_sendEmail")
    assert send.index("_normalizeComposeRecipientInputs()") < send.index("const to = document.getElementById")
    assert send.index("_normalizeComposeRecipientInputs()") < send.index("/api/email/send")


def test_validation_failure_saves_a_mailbox_draft():
    send = function_body("_sendEmail")
    missing = send[send.index("if (!to || !body) {"):send.index("if (inReplyTo && !_emailReplyOwnText(body))")]
    assert "_saveDraft()" in missing
    assert "Draft saved to Drafts" in missing


def test_closing_composer_saves_unfinished_email_as_draft():
    discard = function_body("_discardEmail")
    assert "_composeHasContent(doc)" in discard
    assert "await _saveDraft()" in discard
    assert "_closeWithoutDeleting(saved)" in discard

    source = document_source()
    assert "odysseus:email-compose-closing" in source
    assert "_saveDraft();" in function_body("bindComposerWiring")
