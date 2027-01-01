"""The PDF "Attach" (signed reply) draft must be addressed and quoted like a
normal Reply All: To = original sender, Cc = the other original recipients
minus the user's own addresses, the original message quoted below, and the
headers fetched by IMAP UID (not sequence number) from the source account.

All data here is synthetic.
"""
import contextlib
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from routes.document.document_routes import _source_email_reply_headers

_REPO = Path(__file__).resolve().parent.parent
_BUILDER = _REPO / "static" / "js" / "document" / "domain" / "signedReplyDraft.js"
_HAS_NODE = shutil.which("node") is not None

_RAW_HEADERS = (
    b"From: Alice Example <alice@example.com>\r\n"
    b"To: me@example.org\r\n"
    b"Cc: Bob Example <bob@example.net>, me@example.org\r\n"
    b"Date: Mon, 05 Jan 2026 10:00:00 +0000\r\n"
    b"Subject: Contract for review\r\n"
    b"Message-ID: <msg-2@example.com>\r\n"
    b"References: <msg-1@example.com>\r\n"
    b"\r\n"
)


class _FakeConn:
    def __init__(self):
        self.calls = []

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder, readonly))
        return "OK", [b"1"]

    def fetch(self, *args):  # sequence-number fetch must not be used
        raise AssertionError("fetch() by sequence number used for a UID")

    def uid(self, command, uid, spec):
        self.calls.append(("uid", command, uid, spec))
        return "OK", [(b"1 (UID 92001 BODY[HEADER] {300}", _RAW_HEADERS), b")"]


def _fake_imap_factory(conn, seen):
    @contextlib.contextmanager
    def _imap(account_id, owner=""):
        seen.append((account_id, owner))
        yield conn
    return _imap


def test_reply_headers_fetch_by_uid_from_source_account():
    conn, seen = _FakeConn(), []
    hdr = _source_email_reply_headers(
        _fake_imap_factory(conn, seen), lambda x: x or "", lambda x: x,
        account_id="acct-2", owner="user1", folder="INBOX", uid="92001",
    )
    assert seen == [("acct-2", "user1")]
    assert ("uid", "FETCH", "92001", "(BODY.PEEK[HEADER])") in conn.calls
    assert hdr["to"] == "alice@example.com"
    assert hdr["to_name"] == "Alice Example"
    assert "bob@example.net" in hdr["orig_cc"]
    assert hdr["orig_to"] == "me@example.org"
    assert hdr["subject"] == "Re: Contract for review"
    assert hdr["in_reply_to"] == "<msg-2@example.com>"
    assert hdr["references"] == "<msg-1@example.com> <msg-2@example.com>"


def test_reply_headers_fall_back_when_fetch_fails():
    @contextlib.contextmanager
    def _broken(account_id, owner=""):
        raise OSError("imap down")
        yield  # pragma: no cover

    hdr = _source_email_reply_headers(
        _broken, lambda x: x or "", lambda x: x,
        account_id=None, owner="u", folder="INBOX", uid="5",
        fallback_message_id="<fallback@example.com>",
    )
    assert hdr["to"] == ""
    assert hdr["in_reply_to"] == "<fallback@example.com>"


def _build(reply, original, mine):
    js = f"""
    import {{ _buildSignedReplyContent }} from '{_BUILDER.as_posix()}';
    console.log(JSON.stringify(_buildSignedReplyContent(
      {json.dumps(reply)}, {json.dumps(original)}, {json.dumps(mine)})));
    """
    proc = subprocess.run(
        ["node", "--input-type=module"],
        input=js, capture_output=True, text=True, cwd=str(_REPO), timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip())


_REPLY = {
    "to": "alice@example.com", "to_name": "Alice Example",
    "orig_to": "me@example.org", "orig_cc": "Bob Example <bob@example.net>",
    "subject": "Re: Contract for review",
    "in_reply_to": "<msg-2@example.com>",
    "references": "<msg-1@example.com> <msg-2@example.com>",
    "source_uid": "92001", "source_folder": "INBOX",
}

_ORIGINAL = {
    "from_name": "Alice Example", "from_address": "alice@example.com",
    "to": "me@example.org", "cc": "Bob Example <bob@example.net>, me@example.org",
    "subject": "Contract for review", "date": "2026-01-05T10:00:00+00:00",
    "message_id": "<msg-2@example.com>", "references": "<msg-1@example.com>",
    "body": "Hi,\nPlease sign the attached contract.\nThanks",
}


def _header(content):
    head, body = content.split("\n---\n", 1)
    fields = dict(line.split(": ", 1) for line in head.splitlines())
    return fields, body


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_signed_reply_draft_addresses_sender_and_keeps_cc():
    fields, body = _header(_build(_REPLY, _ORIGINAL, ["me@example.org"]))
    assert fields["To"] == "alice@example.com"
    assert fields["Cc"] == "Bob Example <bob@example.net>"
    assert fields["Subject"] == "Re: Contract for review"
    assert fields["In-Reply-To"] == "<msg-2@example.com>"
    assert fields["References"] == "<msg-1@example.com> <msg-2@example.com>"
    assert fields["X-Source-UID"] == "92001"
    assert body.startswith("<p>Hi Alice,</p>")
    assert "Please find the signed copy attached." in body
    assert "---------- Previous message ----------" in body
    assert "Alice Example <alice@example.com> wrote:" in body
    assert "> Please sign the attached contract." in body


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
def test_signed_reply_draft_uses_server_headers_when_read_fails():
    fields, body = _header(_build(_REPLY, None, ["me@example.org"]))
    assert fields["To"] == "alice@example.com"
    assert fields["Cc"] == "Bob Example <bob@example.net>"
    assert fields["Subject"] == "Re: Contract for review"
    assert "Previous message" not in body


@pytest.mark.skipif(not _HAS_NODE, reason="node binary not on PATH")
@pytest.mark.parametrize("original", [{**_ORIGINAL, "reply_to": "Contracts <contracts@example.com>"}, None])
def test_signed_reply_draft_goes_to_the_reply_to_address(original):
    reply = {**_REPLY, "reply_to": "Contracts <contracts@example.com>"}
    fields, _ = _header(_build(reply, original, ["me@example.org"]))
    assert fields["To"] == "Contracts <contracts@example.com>"
    assert fields["Cc"] == "Bob Example <bob@example.net>"
