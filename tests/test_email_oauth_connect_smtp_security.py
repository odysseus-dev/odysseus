"""Regression coverage for SMTP security saved before Google OAuth."""

from pathlib import Path


_REPO = Path(__file__).resolve().parents[1]


def test_oauth_connect_saves_the_whole_account_form_first():
    source = (_REPO / "static/js/settings/integrations/forms/email.js").read_text(encoding="utf-8")
    start = source.index("el('uf-oauth-btn').addEventListener")
    assert "const body = _collectBody();" in source[start:source.index("oauth/google/authorize", start)]
    start = source.index("const _collectBody = ")
    body = source[start:source.index("return body;", start)]
    assert "smtp_security: el('uf-smtp-security').value" in body
    assert "display_name: el('uf-display-name').value.trim()" in body
