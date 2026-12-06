from pathlib import Path


def test_ai_reply_rewrites_existing_draft():
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/document/ui/email/aiReply.js").read_text(encoding="utf-8")
    assert "Reply already has text" not in src
    assert "isReplaceableDraft" not in src
    assert "Rewrite and improve the user's existing draft below." in src
    assert "user_hint: combinedHint" in src


def test_ai_reply_choice_is_speech_bubble():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/document/ui/email/aiReply.js").read_text(encoding="utf-8")
    mirror = (root / "frontend/src/features/documents/ui/email/aiReply.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    for text in (src, mirror):
        assert "placeBelow ? 'is-below' : 'is-above'" in text
        assert "--doc-ai-tail-left" in text
    assert ".doc-ai-reply-choice.is-below::before" in css
    assert ".doc-ai-reply-choice.is-above::before" in css
