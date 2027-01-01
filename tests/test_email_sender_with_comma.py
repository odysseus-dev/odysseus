"""A sender whose encoded name holds a comma keeps its name and address.

Many mail programs write "Müller, Jan" as `=?utf-8?Q?M=C3=BCller=2C_Jan?= <jan@example.com>`.
Once decoded, the comma read as a second address and the sender came out empty.
"""
import email
import email.utils
from contextlib import contextmanager

import pytest

pytest.importorskip("mcp")

import mcp_servers.email_server as email_server
import routes.email_helpers as email_helpers
import routes.email_routes as email_routes

MULLER = "=?utf-8?Q?M=C3=BCller=2C_Jan?= <jan@example.com>"
SATO = "=?utf-8?B?5L2Q6JekLCDlpKrpg44=?= <taro@example.jp>"
MESSAGE = (
    f"From: {MULLER}\r\n"
    f"To: {SATO}, alice@example.com\r\n"
    "Subject: Offer\r\nMessage-ID: <offer@example.com>\r\n"
    "Date: Fri, 01 Jan 2027 09:00:00 +0000\r\n\r\nHello"
).encode()

decoders = pytest.mark.parametrize(
    "decode", [email_helpers._decode_address_header, email_server._decode_address_header], ids=["web", "agent"]
)


@decoders
@pytest.mark.parametrize("raw, people", [
    (MULLER, [("Müller, Jan", "jan@example.com")]),
    (f"{SATO}, alice@example.com, {MULLER}",
     [("佐藤, 太郎", "taro@example.jp"), ("", "alice@example.com"), ("Müller, Jan", "jan@example.com")]),
    ("=?utf-8?Q?B=C3=BCro_=3Coffice=40example=2Ecom=3E?= <jan@example.com>",
     [("Büro <office@example.com>", "jan@example.com")]),
    ("=?utf-8?Q?=22J=C3=A4n=22=2C_Sales?= <jan@example.com>", [('"Jän", Sales', "jan@example.com")]),
    ("=?utf-8?Q?M=C3=BCller=2C?=\r\n =?utf-8?Q?_Jan?= <jan@example.com>", [("Müller, Jan", "jan@example.com")]),
])
def test_an_encoded_name_keeps_its_address(decode, raw, people):
    assert email.utils.getaddresses([decode(raw)]) == people


@decoders
@pytest.mark.parametrize("raw, shown", [
    ("jan@example.com", "jan@example.com"),
    ("Jan Muller <jan@example.com>", "Jan Muller <jan@example.com>"),
    ('"Smith, John" <john@example.com>', '"Smith, John" <john@example.com>'),
    ("Dr. Who <who@example.com>", "Dr. Who <who@example.com>"),
    ("=?utf-8?Q?Jan_M=C3=BCller?= <jan@example.com>", "Jan Müller <jan@example.com>"),
    ("undisclosed-recipients:;", "undisclosed-recipients:;"),
    ("unknown", "unknown"),
    ("", ""),
    (None, ""),
])
def test_other_headers_stay_as_they_were(decode, raw, shown):
    assert decode(raw) == shown


class Mailbox:
    def select(self, *_args, **_kwargs):
        return "OK", [b"1"]

    def logout(self):
        pass

    def uid(self, command, *args):
        header, body = MESSAGE.split(b"\r\n\r\n", 1)
        if "[HEADER]" in str(args):
            return "OK", [(b"1 (UID 7 BODY[HEADER])", header + b"\r\n\r\n"), (b"1 (UID 7 BODY[TEXT]<0>)", body)]
        return "OK", [(b"1 (UID 7 BODY[])", MESSAGE)]


@pytest.mark.asyncio
async def test_the_opened_email_names_its_sender(monkeypatch, tmp_path):
    for module in (email_helpers, email_routes):
        monkeypatch.setattr(module, "SCHEDULED_DB", tmp_path / "email.db")
    email_helpers._init_scheduled_db()

    @contextmanager
    def mailbox(*_args, **_kwargs):
        yield Mailbox()

    monkeypatch.setattr(email_routes, "_start_poller", lambda: None)
    monkeypatch.setattr(email_routes, "_imap", mailbox)
    read = next(
        route.endpoint for route in email_routes.setup_email_routes().routes if route.path == "/api/email/read/{uid}"
    )

    opened = await read("7", folder="INBOX", account_id="a", mark_seen=False, full=False, owner="alice")

    assert (opened["from_name"], opened["from_address"]) == ("Müller, Jan", "jan@example.com")
    assert opened["to"] == '"佐藤, 太郎" <taro@example.jp>, alice@example.com'


def test_the_agent_replies_to_the_sender(monkeypatch):
    sent = {}
    monkeypatch.setattr(email_server, "_load_config", lambda account=None: {})
    monkeypatch.setattr(email_server, "_imap_connect", lambda account=None: Mailbox())
    monkeypatch.setattr(email_server, "_send_email", lambda **message: sent.update(message) or message)

    email_server._reply_to_email(uid="7", body="Yes", account="a")

    assert sent["to"] == "jan@example.com"
