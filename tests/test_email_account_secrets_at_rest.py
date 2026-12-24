"""Mail passwords and OAuth tokens are encrypted by the model, whoever writes them."""
import pytest
from sqlalchemy import text

import core.database as cdb
from tests.helpers.database import disposable_database

SECRETS = ("imap_password", "smtp_password", "oauth_access_token", "oauth_refresh_token")


@pytest.fixture
def db(monkeypatch, tmp_path):
    with disposable_database(tmp_path) as factory:
        monkeypatch.setattr(cdb, "engine", factory.kw["bind"])
        yield factory


def _stored(factory):
    with factory() as session:
        return dict(session.execute(text(f"SELECT {', '.join(SECRETS)} FROM email_accounts")).mappings().one())


def _read(factory):
    with factory() as session:
        row = session.query(cdb.EmailAccount).one()
        return {name: getattr(row, name) for name in SECRETS}


@pytest.mark.parametrize("secret", ["hunter2", "enc:looks-encrypted"])
def test_a_plain_write_is_stored_encrypted_and_reads_back(db, secret):
    with db() as session:
        session.add(cdb.EmailAccount(id="a", name="Work", owner="alice", **dict.fromkeys(SECRETS, secret)))
        session.commit()
    assert all(value.startswith("enc:") and secret not in value for value in _stored(db).values())
    assert _read(db) == dict.fromkeys(SECRETS, secret)


def test_startup_encrypts_what_an_older_version_left_plain(db):
    with db() as session:
        session.add(cdb.EmailAccount(id="a", name="Work", owner="alice"))
        session.commit()
        session.execute(text("UPDATE email_accounts SET " + ", ".join(f"{name} = 'old-{name}'" for name in SECRETS)))
        session.commit()
    assert _read(db) == {name: f"old-{name}" for name in SECRETS}
    cdb._migrate_encrypt_email_passwords()
    first = _stored(db)
    assert all(value.startswith("enc:") for value in first.values())
    cdb._migrate_encrypt_email_passwords()
    assert _stored(db) == first
    assert _read(db) == {name: f"old-{name}" for name in SECRETS}


def test_a_key_change_still_covers_these_columns():
    assert {("email_accounts", name) for name in SECRETS} <= set(cdb._encrypted_columns())
