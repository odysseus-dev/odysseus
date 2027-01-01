"""A reply or reply draft belongs to the email the user means, in its own account."""
import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

import core.database as cdb
from core.database import Document
from mcp_servers import email_server

HOME = {"id": "acc-home", "name": "Home", "imap_user": "me@home.example", "from_address": "me@home.example",
        "is_default": True}
WORK = {"id": "acc-work", "name": "Work", "imap_user": "me@work.example", "from_address": "me@work.example",
        "is_default": False}
# Both inboxes use UID 5, for different people.
MAIL = {"acc-home": ("anna@friends.example", "Lunch on Friday"), "acc-work": ("carla@work.example", "Team lunch")}


class Imap:
    def __init__(self, account_id):
        sender, subject = MAIL[account_id]
        self.raw = (f"From: <{sender}>\r\nTo: me@example.com\r\nSubject: {subject}\r\n"
                    f"Message-ID: <{account_id}@example.com>\r\n\r\nShall we?\r\n").encode()

    def select(self, *args, **kwargs):
        return "OK", [b"1"]

    def uid(self, command, *args):
        return "OK", [(b"1 (UID 5 BODY[] {1}", self.raw), b")"] if command == "FETCH" else [b""]

    def logout(self):
        pass


@pytest.fixture
def mail(tmp_path, monkeypatch):
    """Returns the account rows, which a test may change, and the emails that were sent."""
    engine = create_engine(f"sqlite:///{(tmp_path / 'app.db').as_posix()}",
                           connect_args={"check_same_thread": False}, poolclass=NullPool)
    cdb.Base.metadata.create_all(engine)
    monkeypatch.setattr(cdb, "SessionLocal", sessionmaker(bind=engine, autoflush=False))
    rows, sent = [dict(HOME), dict(WORK)], []

    def config(account=None):
        row = email_server._resolve_account_from_rows(rows, account)
        if row is None:
            return {"account_id": None, "account_name": None}
        return {**row, "account_id": row["id"], "account_name": row["name"]}

    def send(**kwargs):
        sent.append((config(kwargs["account"])["account_name"], kwargs["to"]))
        return {"sent": True, "to": [kwargs["to"]], "subject": kwargs["subject"]}

    def generated(**kwargs):
        raise AssertionError("no reply may be generated before the account is known")

    monkeypatch.setattr(email_server, "_read_accounts_from_db", lambda: rows)
    monkeypatch.setattr(email_server, "_filter_accounts_for_owner", lambda found: found)
    monkeypatch.setattr(email_server, "_mcp_owner_required", lambda found=None: False)
    monkeypatch.setattr(email_server, "_current_owner", lambda: "alice")
    monkeypatch.setattr(email_server, "_fixture_email_enabled", lambda: False)
    monkeypatch.setattr(email_server, "_load_config", config)
    monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: Imap(config(account)["account_id"] or "acc-home"))
    monkeypatch.setattr(email_server, "_send_email", send)
    monkeypatch.setattr(email_server, "_read_email", generated)
    yield rows, sent
    engine.dispose()


def call(name, **args):
    return asyncio.run(email_server.call_tool(name, {"uid": "5", "body": "I'll be there.", **args}))[0].text


def drafts():
    """{account: recipient} of every stored draft."""
    with cdb.SessionLocal() as db:
        return [(d.source_email_account_id, d.current_content.splitlines()[0]) for d in
                db.query(Document).order_by(Document.created_at)]


def old_draft(account_id, to="anna@friends.example", minutes=5):
    with cdb.SessionLocal() as db:
        db.add(Document(
            id=f"old-{account_id}", title="Re: Lunch on Friday", language="email", version_count=1, is_active=True,
            owner="alice", current_content=f"To: {to}\nSubject: Re: Lunch on Friday\n---\nOld text",
            source_email_uid="5", source_email_folder="INBOX", source_email_account_id=account_id,
            created_at=datetime(2026, 1, 1), updated_at=datetime.utcnow() + timedelta(minutes=minutes)))
        db.commit()


@pytest.mark.parametrize("tool", ["reply_to_email", "draft_email_reply", "ai_draft_email_reply"])
def test_a_missing_account_writes_nothing_and_names_the_accounts(mail, tool):
    text = call(tool)
    assert text.startswith("Error:") and "Home <me@home.example>" in text and "Work <me@work.example>" in text
    assert drafts() == [] and mail[1] == []


@pytest.mark.parametrize("tool", ["reply_to_email", "draft_email_reply", "ai_draft_email_reply"])
def test_a_selector_that_fits_both_accounts_writes_nothing(mail, tool):
    assert call(tool, account="example").startswith("Error:")
    assert drafts() == [] and mail[1] == []


@pytest.mark.parametrize("account,stored,to", [
    ("Work", "acc-work", "carla@work.example"), ("me@home.example", "acc-home", "anna@friends.example")])
def test_a_draft_goes_to_the_sender_in_the_named_account(mail, account, stored, to):
    call("draft_email_reply", account=account)
    assert drafts() == [(stored, f"To: {to}")]


def test_a_reply_is_sent_from_the_named_account_to_its_sender(mail):
    call("reply_to_email", account="Work")
    assert mail[1] == [("Work", "carla@work.example")]


@pytest.mark.parametrize("stored", ["acc-home", None, ""])
def test_a_draft_of_another_or_unknown_account_is_not_reused(mail, stored):
    old_draft(stored)
    call("draft_email_reply", account="Work")
    assert drafts() == [(stored, "To: anna@friends.example"), ("acc-work", "To: carla@work.example")]


def test_the_draft_of_the_same_account_is_reused_past_a_newer_one(mail):
    call("draft_email_reply", account="Work")
    old_draft("acc-home")
    call("draft_email_reply", account="Work", body="Changed my mind.")
    with cdb.SessionLocal() as db:
        work = db.query(Document).filter(Document.source_email_account_id == "acc-work").one()
        assert "Changed my mind." in work.current_content and work.version_count == 2
        assert "Old text" in db.get(Document, "old-acc-home").current_content


@pytest.mark.parametrize("rows,stored", [([HOME], "acc-home"), ([], None)])
def test_with_one_account_it_can_be_left_out_and_the_draft_is_reused(mail, rows, stored):
    mail[0][:] = rows
    call("draft_email_reply")
    call("draft_email_reply", body="Changed my mind.")
    assert drafts() == [(stored, "To: anna@friends.example")]
    call("reply_to_email")
    assert len(mail[1]) == 1 and mail[1][0][1] == "anna@friends.example"
