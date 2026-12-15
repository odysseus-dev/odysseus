"""Mobile AI-reply drafts must open above the email sheet."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_mobile_reply_draft_is_forced_above_the_email_sheet():
    js = (ROOT / "static/js/emailInbox.js").read_text(encoding="utf-8")
    css = (ROOT / "static/css/05-documents.css").read_text(encoding="utf-8")

    assert "function _forceEmailReplyDraftFrontOnMobile()" in js
    assert "modal.style.removeProperty('z-index')" in js
    assert "docPane.style.setProperty('z-index', '10050', 'important')" in js
    assert "requestAnimationFrame(_forceEmailReplyDraftFrontOnMobile)" in js
    assert "setTimeout(_forceEmailReplyDraftFrontOnMobile, 120)" in js
    assert "body.doc-view:not(.email-front) .doc-editor-pane { z-index: 10050 !important; }" in css
    assert 'body.doc-view:not(.email-front) #email-lib-modal' in css
    assert 'z-index: 9000 !important;' in css
