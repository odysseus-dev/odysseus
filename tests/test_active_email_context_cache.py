from pathlib import Path


def test_lookup_cached_email_for_context_is_fail_open(monkeypatch):
    from routes.email import email_routes

    monkeypatch.setattr(email_routes, "_ACTIVE_EMAIL_CACHE_LOOKUP", None)
    assert email_routes.lookup_cached_email_for_context(
        "account-1", "INBOX", "42", "alice"
    ) is None

    calls = []

    def lookup(account_id, folder, uid, owner):
        calls.append((account_id, folder, uid, owner))
        return {"subject": "Hello", "body": "Body"}

    monkeypatch.setattr(email_routes, "_ACTIVE_EMAIL_CACHE_LOOKUP", lookup)
    assert email_routes.lookup_cached_email_for_context(
        "account-1", "INBOX", "42", "alice"
    ) == {"subject": "Hello", "body": "Body"}
    assert calls == [("account-1", "INBOX", "42", "alice")]

    monkeypatch.setattr(
        email_routes, "_ACTIVE_EMAIL_CACHE_LOOKUP", lambda *args: "not a message"
    )
    assert email_routes.lookup_cached_email_for_context(
        "account-1", "INBOX", "42", "alice"
    ) is None

    def broken(*args):
        raise RuntimeError("cache unavailable")

    monkeypatch.setattr(email_routes, "_ACTIVE_EMAIL_CACHE_LOOKUP", broken)
    assert email_routes.lookup_cached_email_for_context(
        "account-1", "INBOX", "42", "alice"
    ) is None


def test_chat_uses_the_module_level_active_email_lookup():
    chat = Path("routes/chat_routes.py").read_text(encoding="utf-8")
    assert "from routes.email_routes import lookup_cached_email_for_context" in chat
    assert "lookup_cached_email_for_context(" in chat
    assert "from routes.email_routes import _read_cache_get" not in chat

    routes = Path("routes/email/email_routes.py").read_text(encoding="utf-8")
    assert "_ACTIVE_EMAIL_CACHE_LOOKUP = _lookup_active_email_context" in routes
    assert "base = _read_cache_key(" in routes
    assert "_email_preview_cache_get(owner, account_id or None, folder, uid)" in routes
