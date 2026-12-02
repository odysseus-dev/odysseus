from pathlib import Path


def test_ai_reply_rewrites_existing_draft():
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/document/ui/email/aiReply.js").read_text(encoding="utf-8")
    assert "Reply already has text" not in src
    assert "isReplaceableDraft" not in src
    assert "Rewrite and improve the user's existing draft below." in src
    assert "user_hint: combinedHint" in src
