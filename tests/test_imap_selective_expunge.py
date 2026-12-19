"""Odysseus must never issue a mailbox-wide IMAP EXPUNGE.

Plain EXPUNGE removes every message in the selected mailbox that carries
\\Deleted, including messages flagged by another mail client. Every removal
path goes through ``src.imap_expunge`` and removes only the UIDs it owns via
RFC 4315 ``UID EXPUNGE``; a refused expunge withdraws the flags it added.
"""

from __future__ import annotations

import re

import pytest

from src import imap_expunge


class Server:
    """A small stateful IMAP model: folders of {uid: flags}."""

    def __init__(self, *, move=True, uidplus=True, copy_ok=True):
        self.folders = {
            "INBOX": {"10": set(), "11": {"\\Deleted"}, "12": set()},
            "Trash": {},
            "Junk": {},
        }
        self.move = move
        self.uidplus = uidplus
        self.copy_ok = copy_ok
        self.selected = "INBOX"
        self.calls = []
        self.next_uid = 500

    # -- commands ---------------------------------------------------------
    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Trash) "/" "Trash"', b'(\\Junk) "/" "Junk"']

    def select(self, folder, readonly=False):
        self.calls.append(("select", folder))
        self.selected = folder.strip('"')
        return ("OK", [b"1"]) if self.selected in self.folders else ("NO", [])

    def _uids(self, raw):
        text = raw.decode() if isinstance(raw, bytes) else str(raw)
        return [u for u in text.split(",") if u]

    def uid(self, command, raw, *args):
        box = self.folders[self.selected]
        self.calls.append((command, raw.decode() if isinstance(raw, bytes) else raw, *args))
        if command == "FETCH":
            rows = []
            for u in self._uids(raw):
                if u in box:
                    flags = " ".join(sorted(box[u]))
                    rows.append(f"1 (UID {u} FLAGS ({flags}))".encode())
            return "OK", rows
        if command == "SEARCH":
            m = re.search(r"UID (\d+)", args[-1] if args else "")
            return "OK", [m.group(1).encode() if m and m.group(1) in box else b""]
        if command == "MOVE":
            if not self.move:
                return "BAD", [b"MOVE not supported"]
            dest = self.folders[args[0].strip('"')]
            for u in self._uids(raw):
                if u in box:
                    dest[str(self.next_uid)] = set(box.pop(u)) - {"\\Deleted"}
                    self.next_uid += 1
            return "OK", []
        if command == "COPY":
            if not self.copy_ok:
                return "NO", [b"quota"]
            dest = self.folders[args[0].strip('"')]
            for u in self._uids(raw):
                if u in box:
                    dest[str(self.next_uid)] = set(box[u]) - {"\\Deleted"}
                    self.next_uid += 1
            return "OK", []
        if command == "STORE":
            op, flag = args
            for u in self._uids(raw):
                if u in box:
                    (box[u].add if op == "+FLAGS" else box[u].discard)(flag)
            return "OK", [b"1 (FLAGS)"]
        if command == "EXPUNGE":
            if not self.uidplus:
                return "BAD", [b"UID EXPUNGE requires UIDPLUS"]
            for u in self._uids(raw):
                if u in box and "\\Deleted" in box[u]:
                    del box[u]
            return "OK", []
        raise AssertionError(f"unexpected UID command {command}")

    def expunge(self):
        self.calls.append(("MAILBOX-WIDE EXPUNGE",))
        box = self.folders[self.selected]
        for u in [u for u, f in box.items() if "\\Deleted" in f]:
            del box[u]
        return "OK", []

    def logout(self):
        pass

    def assert_never_mailbox_wide(self):
        assert ("MAILBOX-WIDE EXPUNGE",) not in self.calls


# -- helper contract --------------------------------------------------------

def test_delete_uids_removes_only_the_owned_uid():
    s = Server()
    assert imap_expunge.delete_uids(s, ["10"]) is True
    assert "10" not in s.folders["INBOX"]
    # 11 was flagged \Deleted by another client: it must survive.
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    assert "12" in s.folders["INBOX"]
    s.assert_never_mailbox_wide()


def test_refused_uid_expunge_withdraws_only_flags_we_added():
    s = Server(uidplus=False)
    s.folders["INBOX"]["12"].add("\\Deleted")
    assert imap_expunge.delete_uids(s, ["10", "12"]) is False
    assert s.folders["INBOX"]["10"] == set()
    # 12 carried \Deleted before the operation; it is left as found.
    assert s.folders["INBOX"]["12"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


def test_uid_expunge_exception_withdraws_flags():
    s = Server()

    def boom(command, raw, *args):
        if command == "EXPUNGE":
            raise OSError("socket reset")
        return Server.uid(s, command, raw, *args)

    s.uid = boom
    assert imap_expunge.delete_uids(s, ["10"]) is False
    assert s.folders["INBOX"]["10"] == set()


def test_unreadable_flags_refuse_deletion():
    s = Server()

    def no_fetch(command, raw, *args):
        if command == "FETCH":
            return "NO", []
        return Server.uid(s, command, raw, *args)

    s.uid = no_fetch
    assert imap_expunge.delete_uids(s, ["10"]) is False
    assert s.folders["INBOX"]["10"] == set()


@pytest.mark.parametrize("rows", [
    [], [None], [b"1 (UID 10)"], [b"1 (UID 11 FLAGS ())"],
    [b"1 (UID 10 FLAGS ())", b"1 (FLAGS (\\Deleted) UID 10)"],
])
def test_unconfirmed_flag_state_never_enters_store(rows):
    server = Server()
    calls = []

    def reply(command, *args):
        calls.append(command)
        return "OK", rows

    server.uid = reply
    assert imap_expunge.delete_uids(server, ["10"]) is False
    assert calls == ["FETCH"]


def test_system_flags_are_case_insensitive_complete_tokens():
    server = Server()
    server.uid = lambda *args: ("OK", [
        b"1 (flags (\\DELETED) uid 11)", b"2 (UID 10 FLAGS (\\DeletedLater))",
    ])
    assert imap_expunge.uids_with_deleted_flag(server, ["10", "11"]) == {"11"}


def test_failed_copy_never_flags_original():
    s = Server(copy_ok=False)
    assert imap_expunge.copy_then_delete_uids(s, ["10"], '"Trash"') is False
    assert s.folders["INBOX"]["10"] == set()
    assert not any(c[0] == "STORE" for c in s.calls)


@pytest.mark.parametrize("bad", ["", "1:*", "10 OR 11", "-1", "10,11", "0", "01", "4294967296", "١"])
def test_rejects_non_uid_input(bad):
    with pytest.raises(ValueError):
        imap_expunge.delete_uids(Server(), [bad])


def test_rejects_duplicate_uids():
    with pytest.raises(ValueError):
        imap_expunge.delete_uids(Server(), ["10", b"10"])


# -- routes/email ------------------------------------------------------------

@pytest.fixture
def routes():
    from routes.email import email_routes
    return email_routes


@pytest.mark.parametrize("uidplus", [True, False])
def test_route_move_fallback_preserves_unrelated_deleted(routes, uidplus):
    s = Server(move=False, uidplus=uidplus)
    assert routes._move_email_message(s, "10", "Trash", role="trash") is uidplus
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    assert ("10" not in s.folders["INBOX"]) is uidplus
    if not uidplus:
        assert s.folders["INBOX"]["10"] == set()
    s.assert_never_mailbox_wide()


def test_route_copy_and_delete_preserves_unrelated_deleted(routes):
    s = Server()
    assert routes._copy_and_delete_email_message(s, "10", "Junk", role="junk") is True
    assert len(s.folders["Junk"]) == 1
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


def test_no_mailbox_wide_expunge_left_in_mail_paths():
    from pathlib import Path

    for path in (
        "routes/email/email_routes.py",
        "routes/email/email_helpers.py",
        "routes/email/email_pollers.py",
        "mcp_servers/email_server.py",
    ):
        text = Path(path).read_text()
        assert re.search(r"\b(conn|imap|c)\.expunge\(\)", text) is None, path


# -- email_helpers._imap_move --------------------------------------------------

def test_helper_imap_move_fallback_is_selective(monkeypatch):
    from routes.email import email_helpers

    s = Server(move=False)
    monkeypatch.setattr(email_helpers, "_imap_connect", lambda *a, **k: s)
    assert email_helpers._imap_move("10", "Junk", src="INBOX") is True
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


# -- MCP email server ----------------------------------------------------------

@pytest.fixture
def mcp(monkeypatch):
    pytest.importorskip("mcp")
    import mcp_servers.email_server as es

    monkeypatch.setattr(es, "_fixture_email_enabled", lambda: False)
    monkeypatch.setattr(es, "_email_index_delete_uids", lambda *a, **k: None, raising=False)
    return es


def test_mcp_permanent_delete_is_selective(mcp, monkeypatch):
    s = Server()
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._set_flag("10", "INBOX", "\\Deleted", add=True) is True
    assert "10" not in s.folders["INBOX"]
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


def test_mcp_permanent_delete_without_uidplus_fails_closed(mcp, monkeypatch):
    s = Server(uidplus=False)
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._set_flag("10", "INBOX", "\\Deleted", add=True) is False
    assert s.folders["INBOX"]["10"] == set()
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}


def test_mcp_permanent_delete_missing_uid_touches_nothing(mcp, monkeypatch):
    s = Server()
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._set_flag("99", "INBOX", "\\Deleted", add=True) is False
    assert not any(c[0] in {"STORE", "EXPUNGE"} for c in s.calls)


def test_mcp_bulk_permanent_delete_is_selective(mcp, monkeypatch):
    s = Server()
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._bulk_set_flag(["10", "12", "77"], "INBOX", "\\Deleted", add=True) == 2
    assert set(s.folders["INBOX"]) == {"11"}
    s.assert_never_mailbox_wide()


def test_mcp_bulk_move_copy_fallback_is_selective(mcp, monkeypatch):
    s = Server(move=False)
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._bulk_move(["10", "12"], "INBOX", "Trash", role="trash") == 2
    assert set(s.folders["INBOX"]) == {"11"}
    assert len(s.folders["Trash"]) == 2
    s.assert_never_mailbox_wide()


@pytest.mark.parametrize("kind", ["move", "delete", "flag"])
def test_bulk_mutation_ignores_unsolicited_fetch_uids(mcp, monkeypatch, kind):
    server = Server(move=False)
    original = server.uid

    def uid(command, raw, *args):
        status, rows = original(command, raw, *args)
        if command == "FETCH":
            rows = [*rows, b"8 (UID 11 FLAGS ())"]
        return status, rows

    server.uid = uid
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: server)
    if kind == "move":
        count = mcp._bulk_move(["10"], "INBOX", "Trash")
    else:
        count = mcp._bulk_set_flag(["10"], "INBOX", "\\Deleted" if kind == "delete" else "\\Seen")
    assert count == 1
    assert server.folders["INBOX"]["11"] == {"\\Deleted"}


@pytest.mark.parametrize("uids", ["123", [0], ["1:*"], [1, "1"]])
def test_mcp_bulk_rejects_invalid_uid_collection_before_connection(mcp, monkeypatch, uids):
    monkeypatch.setattr(mcp, "_imap_connect", lambda *args: pytest.fail("unexpected connection"))
    with pytest.raises(ValueError):
        mcp._bulk_move(uids, "INBOX", "Trash")
    with pytest.raises(ValueError):
        mcp._bulk_set_flag(uids, "INBOX", "\\Deleted")


def test_failed_final_move_lookup_preserves_index(mcp, monkeypatch):
    server = Server()
    original = server.uid

    def uid(command, raw, *args):
        if command == "FETCH" and "10" not in server.folders["INBOX"]:
            return "NO", []
        return original(command, raw, *args)

    server.uid = uid
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: server)
    monkeypatch.setattr(mcp, "_email_index_delete_uids", lambda *args: pytest.fail("unexpected index deletion"))
    assert mcp._bulk_move(["10"], "INBOX", "Trash") == 0


def test_mcp_move_message_without_uidplus_keeps_original(mcp, monkeypatch):
    s = Server(move=False, uidplus=False)
    monkeypatch.setattr(mcp, "_imap_connect", lambda account=None: s)
    assert mcp._move_message("10", "INBOX", "Trash", role="trash") is False
    assert s.folders["INBOX"]["10"] == set()
    s.assert_never_mailbox_wide()


# -- HTTP routes ---------------------------------------------------------------

@pytest.fixture
def client_for(monkeypatch, routes):
    from contextlib import contextmanager

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    def make(server):
        @contextmanager
        def imap(account_id=None, owner=""):
            yield server

        monkeypatch.setattr(routes, "_start_poller", lambda: None)
        monkeypatch.setattr(routes, "_POOL_HOOKS", {})
        monkeypatch.setattr(routes, "_imap", imap)
        monkeypatch.setattr(routes, "_email_index_delete", lambda *a, **k: None)
        monkeypatch.setattr(routes, "_get_email_config", lambda *a, **k: {"from_address": "me@example.test"})
        monkeypatch.setattr(routes, "_detect_sent_folder", lambda conn: "Sent")
        monkeypatch.setitem(routes._CACHE_HOOKS, "invalidate_list", lambda *a, **k: None)
        app = FastAPI()
        app.include_router(routes.setup_email_routes())
        app.dependency_overrides[routes.require_owner] = lambda: "alice"
        # dev requires a browser session for destructive mailbox routes.
        app.dependency_overrides[routes.require_email_browser_session_owner] = lambda: "alice"
        return TestClient(app)

    return make


@pytest.mark.parametrize("uidplus", [True, False])
def test_permanent_delete_route_is_selective(client_for, uidplus):
    s = Server(uidplus=uidplus)
    with client_for(s) as client:
        body = client.delete("/api/email/delete-permanent/10").json()
    assert body["success"] is uidplus
    assert ("10" in s.folders["INBOX"]) is not uidplus
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


def test_permanent_delete_route_missing_uid(client_for):
    s = Server()
    with client_for(s) as client:
        body = client.delete("/api/email/delete-permanent/99").json()
    assert body == {"success": False, "error": "Email not found"}
    assert not any(c[0] in {"STORE", "EXPUNGE"} for c in s.calls)


def _reminder_server(**kw):
    s = Server(**kw)
    s.folders["Sent"] = {}
    base = s.uid

    def uid(command, raw, *args):
        if command == "SEARCH" and raw is None and "Reminder" in (args[-1] if args else ""):
            s.calls.append(("SEARCH", None, *args))
            return "OK", [b"10" if s.selected == "INBOX" and "10" in s.folders["INBOX"] else b""]
        return base(command, raw, *args)

    s.uid = uid
    return s


def test_reminder_cleanup_never_destroys_when_trash_copy_fails(client_for):
    s = _reminder_server(move=False, copy_ok=False)
    with client_for(s) as client:
        body = client.delete("/api/email/odysseus/reminders").json()
    assert body["success"] is True and body["deleted"] == 0
    assert s.folders["INBOX"]["10"] == set()
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()


@pytest.mark.parametrize("permanent", [False, True])
def test_reminder_cleanup_is_selective(client_for, permanent):
    s = _reminder_server(move=False)
    with client_for(s) as client:
        body = client.delete(f"/api/email/odysseus/reminders?permanent={str(permanent).lower()}").json()
    assert body["deleted"] == 1
    assert "10" not in s.folders["INBOX"]
    assert len(s.folders["Trash"]) == (0 if permanent else 1)
    assert s.folders["INBOX"]["11"] == {"\\Deleted"}
    s.assert_never_mailbox_wide()
