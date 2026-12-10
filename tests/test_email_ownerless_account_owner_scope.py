"""Cross-tenant access control for legacy owner-less email accounts.

Legacy ownerless email credentials must migrate deterministically to the first
configured admin. A newly registered username that happens to equal the stored
mailbox address is not proof of ownership and must never claim the row.
"""

from unittest import mock

import pytest
from fastapi import HTTPException


def _make_db():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from core.database import Base
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Factory = sessionmaker(bind=engine)
    return Factory


def _make_account(Factory, account_id, owner, imap_user, from_address="", is_default=False):
    from core.database import EmailAccount
    db = Factory()
    row = EmailAccount(
        id=account_id,
        owner=owner,
        name="Test",
        enabled=True,
        is_default=is_default,
        imap_host="imap.example.com",
        imap_port=993,
        imap_user=imap_user,
        smtp_host="smtp.example.com",
        smtp_port=587,
        smtp_user=imap_user,
        from_address=from_address or imap_user,
    )
    db.add(row)
    db.commit()
    db.close()


def test_assert_owns_account_rejects_ownerless_account_for_other_tenant():
    """The core regression: a legacy owner-less mailbox is NOT accessible to an
    authenticated caller whose own mailbox does not match it."""
    from routes.email_helpers import _assert_owns_account
    Factory = _make_db()
    # owner="" (created while auth was disabled); mailbox belongs to victim.
    _make_account(Factory, "acct-legacy", owner="", imap_user="victim@corp.com")

    with mock.patch("core.database.SessionLocal", Factory):
        with pytest.raises(HTTPException) as exc:
            _assert_owns_account("acct-legacy", "attacker")
    assert exc.value.status_code == 404


def test_assert_owns_account_allows_owned_account():
    from routes.email_helpers import _assert_owns_account
    Factory = _make_db()
    _make_account(Factory, "acct-bob", owner="bob", imap_user="bob@corp.com")
    with mock.patch("core.database.SessionLocal", Factory):
        _assert_owns_account("acct-bob", "bob")  # no raise


def test_assert_owns_account_rejects_ownerless_account_even_on_mailbox_match():
    from routes.email_helpers import _assert_owns_account
    Factory = _make_db()
    _make_account(Factory, "acct-legacy", owner="", imap_user="alice@corp.com")
    with mock.patch("core.database.SessionLocal", Factory):
        with pytest.raises(HTTPException) as exc:
            _assert_owns_account("acct-legacy", "alice@corp.com")
    assert exc.value.status_code == 404


def test_assert_owns_account_noop_for_single_user_mode():
    """owner == "" (unconfigured / single-user) accepts any account, unchanged."""
    from routes.email_helpers import _assert_owns_account
    Factory = _make_db()
    _make_account(Factory, "acct-legacy", owner="", imap_user="whoever@corp.com")
    with mock.patch("core.database.SessionLocal", Factory):
        _assert_owns_account("acct-legacy", "")  # no raise


def test_get_email_config_does_not_resolve_ownerless_account_for_other_tenant(monkeypatch):
    """`_get_email_config(account_id=..., owner=...)` must not serve an
    owner-less account (and its decrypted creds) to a non-matching tenant."""
    import routes.email_helpers as eh
    Factory = _make_db()
    _make_account(Factory, "acct-legacy", owner="", imap_user="victim@corp.com", is_default=True)

    # Make the settings.json / env fallback empty and deterministic.
    monkeypatch.setattr(eh, "_load_settings", lambda: {}, raising=False)
    for var in ("IMAP_HOST", "SMTP_HOST", "IMAP_USER", "SMTP_USER"):
        monkeypatch.delenv(var, raising=False)

    with mock.patch("core.database.SessionLocal", Factory):
        try:
            cfg = eh._get_email_config(account_id="acct-legacy", owner="attacker")
        except eh.EmailNotConfiguredError:
            return

    assert cfg.get("account_id") != "acct-legacy"


def test_get_email_config_rejects_ownerless_account_on_mailbox_match():
    import routes.email_helpers as eh
    Factory = _make_db()
    _make_account(Factory, "acct-legacy", owner="", imap_user="alice@corp.com")
    with mock.patch("core.database.SessionLocal", Factory):
        with pytest.raises(eh.EmailNotConfiguredError):
            eh._get_email_config(account_id="acct-legacy", owner="alice@corp.com")


def test_ownerless_email_accounts_migrate_to_primary_admin_without_default_collision(tmp_path):
    import json
    from core import database as cdb
    from core.database import EmailAccount

    Factory = _make_db()
    engine = Factory.kw["bind"]
    db = Factory()
    db.add_all([
        EmailAccount(id="admin-owned", owner="admin", name="Owned", enabled=True, is_default=True),
        EmailAccount(id="legacy-default", owner=None, name="Legacy", enabled=True, is_default=True),
        EmailAccount(id="legacy-extra", owner="", name="Legacy 2", enabled=True, is_default=False),
        EmailAccount(id="bob-owned", owner="bob", name="Bob", enabled=True, is_default=True),
    ])
    db.commit()
    db.close()
    auth_file = tmp_path / "auth.json"
    auth_file.write_text(
        json.dumps({
            "users": {
                "admin": {"is_admin": True},
                "alice@corp.com": {"is_admin": False},
            }
        }),
        encoding="utf-8",
    )

    assert cdb._migrate_assign_ownerless_email_accounts(engine, auth_file=auth_file) == 2
    assert cdb._migrate_assign_ownerless_email_accounts(engine, auth_file=auth_file) == 0

    db = Factory()
    try:
        rows = {row.id: row for row in db.query(EmailAccount).all()}
        assert rows["legacy-default"].owner == "admin"
        assert rows["legacy-extra"].owner == "admin"
        assert rows["legacy-default"].is_default is False
        assert rows["admin-owned"].is_default is True
        assert rows["bob-owned"].owner == "bob"
    finally:
        db.close()
