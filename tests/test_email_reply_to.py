"""Replies go to the Reply-To address when the sender set one.

Contact forms, mailing lists and help desks send from an address nobody reads.
"""
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")

import mcp_servers.email_server as email_server
import routes.email_helpers as email_helpers
import routes.email_routes as email_routes


def message(*headers):
    return ("\r\n".join(("From: Shop <noreply@shop.com>", *headers, "Subject: Order", "Message-ID: <m@shop.com>"))
            + "\r\n\r\nHello").encode()


class Mailbox:
    def __init__(self, raw):
        self.raw = raw

    def select(self, *_args, **_kwargs):
        return "OK", [b"1"]

    def logout(self):
        pass

    def uid(self, _command, *args):
        header, body = self.raw.split(b"\r\n\r\n", 1)
        if "[HEADER]" in str(args):
            return "OK", [(b"1 (UID 7 BODY[HEADER])", header + b"\r\n\r\n"), (b"1 (UID 7 BODY[TEXT]<0>)", body)]
        return "OK", [(b"1 (UID 7 BODY[])", self.raw)]


@pytest.fixture
def agent(monkeypatch):
    made = {}
    account = {"imap_user": "me@x.com", "from_address": "Me@work.com"}
    monkeypatch.setattr(email_server, "_load_config", lambda account_id=None: account)
    monkeypatch.setattr(email_server, "_send_email", lambda **fields: made.update(fields) or fields)
    monkeypatch.setattr(email_server, "_create_email_draft_document", lambda **fields: made.update(fields) or fields)

    def reply(action, *headers, **options):
        monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: Mailbox(message(*headers)))
        action(uid="7", body="Hi", **options)
        return made["to"], made["cc"]

    return SimpleNamespace(reply=reply)


@pytest.mark.parametrize("action", [email_server._reply_to_email, email_server._draft_reply_to_email])
@pytest.mark.parametrize("headers, options, expected", [
    (["Reply-To: Maria <maria@customer.com>"], {}, ("maria@customer.com", None)),
    (["Reply-To: me@x.com"], {}, ("noreply@shop.com", None)),
    ([], {}, ("noreply@shop.com", None)),
    # A list that answers to itself is not copied as well.
    (["To: list@x.com", "Reply-To: list@x.com"], {"reply_all": True}, ("list@x.com", None)),
    # Nobody twice, and not the user.
    (["To: me@x.com, Bob <bob@x.com>", "Cc: BOB@x.com, me@work.com, eve@x.com, NoReply@shop.com"],
     {"reply_all": True}, ("noreply@shop.com", "bob@x.com, eve@x.com")),
])
def test_the_agent_replies_to_the_right_people(agent, action, headers, options, expected):
    assert agent.reply(action, *headers, **options) == expected


@pytest.mark.parametrize("reply_to, shown", [
    ("Maria <maria@customer.com>", "Maria <maria@customer.com>"),
    ("noreply@shop.com", ""),
])
def test_the_agent_sees_a_different_reply_address(monkeypatch, reply_to, shown):
    monkeypatch.setattr(email_server, "_load_config", lambda account_id=None: {})
    monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: Mailbox(message(f"Reply-To: {reply_to}")))

    assert email_server._read_email(uid="7")["reply_to"] == shown


@pytest.mark.asyncio
async def test_the_opened_email_has_the_reply_address(monkeypatch, tmp_path):
    for module in (email_helpers, email_routes):
        monkeypatch.setattr(module, "SCHEDULED_DB", tmp_path / "email.db")
    email_helpers._init_scheduled_db()

    @contextmanager
    def mailbox(*_args, **_kwargs):
        yield Mailbox(message("To: me@x.com", "Reply-To: =?utf-8?Q?L=C3=B3pez=2C_Maria?= <maria@customer.com>"))

    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    monkeypatch.setattr(email_routes, "_imap", mailbox)
    read = next(
        route.endpoint for route in email_routes.setup_email_routes().routes if route.path == "/api/email/read/{uid}"
    )

    opened = await read("7", folder="INBOX", account_id="a", mark_seen=False, full=False, owner="alice")

    assert opened["reply_to"] == '"López, Maria" <maria@customer.com>'
    assert opened["from_address"] == "noreply@shop.com"
