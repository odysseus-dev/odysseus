"""Monthly inbox organization: category mapping, lazy folders, and tag moves."""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from email.message import EmailMessage
from pathlib import Path

import pytest


def _message(*, subject, date="Mon, 03 Nov 2026 10:00:00 +0000", **headers):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = "Sender <sender@example.com>"
    msg["To"] = "alice@example.com"
    msg["Date"] = date
    msg["Message-ID"] = headers.pop("message_id", f"<{abs(hash(subject))}@example.com>")
    for key, value in headers.items():
        msg[key.replace("_", "-")] = value
    return msg.as_bytes()


class FakeImap:
    def __init__(self, messages, folders=None):
        self.messages = dict(messages)
        self.folders = list(folders or ["INBOX", "Junk", "Archive"])
        self.created = []
        self.moved = []
        self.deleted = []
        self.commands = []

    def select(self, mailbox, readonly=False):
        self.commands.append(("SELECT", mailbox, readonly))
        return "OK", [b"1"]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "' + f.encode() + b'"' for f in self.folders]

    def create(self, name):
        self.created.append(name)
        clean = str(name).strip('"')
        if clean not in self.folders:
            self.folders.append(clean)
        return "OK", [b"CREATE completed"]

    def delete(self, name):
        clean = str(name).strip('"')
        self.deleted.append(clean)
        if clean in self.folders:
            self.folders.remove(clean)
        return "OK", [b"DELETE completed"]

    def expunge(self):
        return "OK", [b"1"]

    def uid(self, command, uid, *args):
        self.commands.append((command, uid, *args))
        uid_text = uid.decode() if isinstance(uid, bytes) else str(uid)
        if command == "SEARCH":
            if args and str(args[-1]).startswith("UID "):
                return "OK", [uid_text.encode()]
            return "OK", [b" ".join(
                (u.encode() if isinstance(u, str) else u) for u in sorted(self.messages)
            )]
        if command == "FETCH":
            query = str(args[0]) if args else ""
            if "BODY.PEEK[HEADER]" in query:
                parts = []
                for idx, one_uid in enumerate(uid_text.split(","), start=1):
                    raw = self.messages.get(one_uid, b"")
                    parts.append((
                        b"%d (UID %s BODY[HEADER] {%d}" % (idx, one_uid.encode(), len(raw)),
                        raw,
                    ))
                    parts.append(b")")
                return "OK", parts
            return "OK", [(b"1 (UID %s)" % uid_text.encode(), b"")]
        if command == "MOVE":
            self.moved.append((uid_text, args[0]))
            for one_uid in uid_text.split(","):
                self.messages.pop(one_uid, None)
            return "OK", [b"Moved"]
        return "OK", []


def _setup_db(monkeypatch, tmp_path):
    import routes.email_helpers as email_helpers
    import routes.email_routes as email_routes

    db_path = tmp_path / "email.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_routes, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()
    return email_routes, db_path


def _insert_tag(db_path, *, uid, message_id, tags, folder="INBOX", spam=0):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO email_tags "
            "(message_id, owner, account_id, uid, folder, subject, sender, tags, "
            " spam_verdict, spam_reason, moved_to, model_used, created_at) "
            "VALUES (?, 'alice', 'acct-a', ?, ?, 'Subject', 'Sender', ?, ?, '', '', '', 'now')",
            (message_id, uid, folder, json.dumps(tags), spam),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_index_row(db_path, *, uid, message_id, subject,
                       from_address="sender@example.com", folder="INBOX",
                       owner="alice", account_key="acct-a"):
    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT OR REPLACE INTO email_message_index "
            "(owner, account_key, folder, uid, message_id, subject, from_name, "
            " from_address, to_text, cc_text, date_iso, date_display, date_epoch, "
            " size, flags, has_attachments, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 'Sender', ?, 'alice@example.com', '', "
            " '2026-11-03T10:00:00+00:00', 'Nov 3', 1793700000, 10, '', 0, 'now')",
            (owner, account_key, folder, uid, message_id, subject, from_address),
        )
        conn.commit()
    finally:
        conn.close()


def _tag_rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT message_id, uid, folder, tags FROM email_tags ORDER BY message_id"
        ).fetchall()
    finally:
        conn.close()


def _install_fake_imap(monkeypatch, email_routes, messages, folders=None):
    conns = []

    @contextmanager
    def fake_imap(account_id=None, owner=""):
        conn = FakeImap(messages, folders)
        conns.append(conn)
        yield conn

    monkeypatch.setattr(email_routes, "_imap", fake_imap)
    monkeypatch.setattr(email_routes, "_assert_owns_account", lambda *args, **kwargs: None)
    monkeypatch.setattr(email_routes, "_email_tag_owner_aliases", lambda account_id, owner="": [owner or ""])
    return conns


def test_month_and_destination_mapping():
    email_routes = __import__("routes.email_routes", fromlist=["email_routes"])
    assert email_routes._email_organize_month("Mon, 03 Nov 2026 10:00:00 +0000") == "2026-11"
    assert email_routes._email_organize_month("") == datetime.utcnow().strftime("%Y-%m")

    newsletter = EmailMessage()
    newsletter["Subject"] = "Weekly digest"
    assert email_routes._email_organize_destination(
        ["newsletter"], newsletter,
    ) == ("Promotions", "tag newsletter")
    assert email_routes._email_organize_destination(
        ["urgent", "receipt"], newsletter,
    ) == ("", "action tag")
    assert email_routes._email_organize_destination(
        [], newsletter, spam_verdict=True,
    ) == ("Spam", "spam verdict")
    assert email_routes._email_organize_destination(
        ["promotions"], newsletter,
    ) == ("Promotions", "tag promotions")
    assert email_routes._email_organize_folder_name("Bills", "2026-11") == "Bills/2026-11"

    # Personal mail must not be misfiled by broad subject keywords.
    personal_deal = EmailMessage()
    personal_deal["Subject"] = "Can you deal with this today?"
    assert email_routes._email_organize_destination([], personal_deal) == ("", "no match")

    dinner_invite = EmailMessage()
    dinner_invite["Subject"] = "Dinner invitation"
    assert email_routes._email_organize_destination([], dinner_invite) == ("", "no match")

    cal_invite = EmailMessage()
    cal_invite["Subject"] = "Invitation: Q4 planning @ Tue Nov 3"
    assert email_routes._email_organize_destination([], cal_invite) == ("Calendar", "calendar subject")

    promo_deal = EmailMessage()
    promo_deal["Subject"] = "Flash deal: 40% off this weekend"
    assert email_routes._email_organize_destination([], promo_deal) == ("Promotions", "promo subject")


def test_move_email_uses_imap_search_quote():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "routes/email/email_routes.py").read_text(encoding="utf-8")
    block = src.split("async def move_email(", 1)[1].split("@router.get(\"/blocked-senders\")", 1)[0]
    assert "_imap_search_quote(message_id)" in block
    assert "search_mid" not in block


def test_organize_files_categories_and_keeps_action_mail(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    messages = {
        "1": _message(
            subject="Weekly sale", message_id="<m1@example.com>",
            List_Unsubscribe="<mailto:unsubscribe@example.com>",
        ),
        "2": _message(subject="Your receipt for order 123", message_id="<m2@example.com>"),
        "3": _message(subject="Action needed: sign the contract", message_id="<m3@example.com>"),
        "4": _message(subject="Monthly bill", message_id="<m4@example.com>"),
        "5": _message(subject="Flight itinerary", message_id="<m5@example.com>"),
        "6": _message(subject="Random note", message_id="<m6@example.com>"),
    }
    for uid, subject in {
        "1": "Weekly sale", "2": "Your receipt for order 123",
        "3": "Action needed: sign the contract", "4": "Monthly bill",
        "5": "Flight itinerary", "6": "Random note",
    }.items():
        _insert_index_row(
            db_path, uid=uid, message_id=f"<m{uid}@example.com>", subject=subject,
            from_address="unsubscribe@example.com" if uid == "1" else "sender@example.com",
        )
    _insert_tag(db_path, uid="3", message_id="<m3@example.com>", tags=["urgent"])
    _insert_tag(db_path, uid="4", message_id="<m4@example.com>", tags=["bills"])
    conns = _install_fake_imap(monkeypatch, email_routes, messages)

    routes = email_routes.setup_email_routes().routes
    endpoint = next(
        route.endpoint for route in routes
        if route.path == "/api/email/organize" and "POST" in route.methods
    )
    result = endpoint(folder="INBOX", account_id="acct-a", limit=10, max_scan=100, dry_run=0, owner="alice")

    assert result["success"] is True
    assert result["filed"] == 4
    assert result["kept"] == 1
    moved = {uid: dest.strip('"') for uid, dest in conns[0].moved}
    assert moved["1"] == "Promotions/2026-11"
    assert moved["2"] == "Receipts/2026-11"
    assert moved["4"] == "Bills/2026-11"
    assert moved["5"] == "Calendar/2026-11"
    assert "3" not in moved
    assert "6" not in moved
    created = [name.strip('"') for name in conns[0].created]
    assert "Promotions" in created
    assert "Promotions/2026-11" in created
    assert "Receipts/2026-11" in created

    rows = {row[0]: row for row in _tag_rows(db_path)}
    assert rows["<m3@example.com>"][2] == "INBOX"
    assert rows["<m4@example.com>"][2] == "Bills/2026-11"
    assert rows["<m4@example.com>"][1] == ""


def test_organize_dry_run_does_not_move(monkeypatch, tmp_path):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    messages = {
        "1": _message(subject="Your receipt for order 9", message_id="<m1@example.com>"),
    }
    _insert_index_row(
        db_path, uid="1", message_id="<m1@example.com>",
        subject="Your receipt for order 9",
    )
    conns = _install_fake_imap(monkeypatch, email_routes, messages)
    routes = email_routes.setup_email_routes().routes
    endpoint = next(
        route.endpoint for route in routes
        if route.path == "/api/email/organize" and "POST" in route.methods
    )

    result = endpoint(folder="INBOX", account_id="acct-a", limit=10, max_scan=100, dry_run=1, owner="alice")

    assert result["success"] is True
    assert result["filed"] == 1
    assert conns == []
    assert result["folders"] == {"Receipts/2026-11": 1}


def test_email_library_exposes_organize_and_load_more_controls():
    from tests.helpers.js_modules import email_library_source, js_function_source

    source = email_library_source()
    assert 'id="email-lib-organize-btn"' not in source
    assert "/api/email/organize" in source
    assert 'id="email-lib-load-more-btn"' in source
    assert "offsetAtStart > 0" in js_function_source("_loadEmails", source)
    assert "state._libLoadMoreExhausted" in js_function_source("_loadEmails", source)
    assert "_syncLoadMore()" in js_function_source("_renderGrid", source)


def test_organize_button_opens_preview_dialog():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "function _openOrganizeDialog()" in source
    assert "email-organize-overlay" in source
    assert "dry_run', '1'" in source or 'dry_run", "1"' in source or "dry_run: 1" in source
    assert "document.addEventListener('click'" in source
    assert "'#email-lib-organize-btn'" in source


def test_organize_dialog_has_loading_whirlpool():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "function _mountOrganizeSpinner(host)" in source
    assert "createWhirlpool(28)" in source
    assert "email-organize-spinner" in source
    assert "Scanning this folder" in source
    assert "Moving messages into monthly folders" in source


def test_folder_picker_renders_tree_with_children():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "function _folderTree(folders, delimiter = '/')" in source
    assert "function _renderFolderTreeRows(" in source
    assert "email-folder-tree-row" in source
    assert "email-folder-toggle" in source
    assert "_libFolderCollapsed" in source
    assert "data-value=\"${esc(node.value)}\"" in source


class Mailbox:
    """A server that keeps each folder's mail, so a move really changes folders."""

    def __init__(self, folders):
        self.folders = {name: dict(mail) for name, mail in folders.items()}
        self.selected = None
        self.next_uid = 100

    def _name(self, name):
        return str(name).strip('"')

    def select(self, name, readonly=False):
        self.selected = self._name(name)
        return ("OK", [b"1"]) if self.selected in self.folders else ("NO", [])

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "' + n.encode() + b'"' for n in self.folders]

    def create(self, name):
        self.folders.setdefault(self._name(name), {})
        return "OK", []

    def delete(self, name):
        del self.folders[self._name(name)]
        return "OK", []

    def uid(self, command, uid, *args):
        mail = self.folders[self.selected]
        uids = (uid.decode() if isinstance(uid, bytes) else str(uid)).split(",")
        if command == "SEARCH":
            return "OK", [b" ".join(u.encode() for u in mail)]
        if command == "FETCH":
            return "OK", [(b"1 (UID %s BODY[HEADER] {1}" % u.encode(), mail[u]) for u in uids if u in mail]
        if command == "MOVE":
            # Like a real server: OK, also for a UID that is no longer there.
            for u in uids:
                if u in mail:
                    self.folders[self._name(args[0])][str(self.next_uid)] = mail.pop(u)
                    self.next_uid += 1
            return "OK", []
        return "NO", []


def _mailbox_endpoints(monkeypatch, tmp_path, folders):
    email_routes, db_path = _setup_db(monkeypatch, tmp_path)
    box = Mailbox(folders)

    @contextmanager
    def fake_imap(account_id=None, owner=""):
        yield box

    monkeypatch.setattr(email_routes, "_imap", fake_imap)
    monkeypatch.setattr(email_routes, "_assert_owns_account", lambda *a, **k: None)
    found = {
        route.path: route.endpoint for route in email_routes.setup_email_routes().routes
        if route.path.startswith("/api/email/organize")
    }

    def organize():
        return found["/api/email/organize"](
            folder="INBOX", account_id="acct-a", limit=10, max_scan=100, dry_run=0, owner="alice")

    def undo(owner="alice"):
        return found["/api/email/organize/undo"](account_id="acct-a", owner=owner)

    return box, db_path, organize, undo


def test_undo_leaves_a_folder_alone_that_organize_never_touched(monkeypatch, tmp_path):
    mine = _message(subject="Rent", message_id="<rent@example.com>")
    box, _db, _organize, undo = _mailbox_endpoints(
        monkeypatch, tmp_path, {"INBOX": {}, "Bills": {"1": mine}, "Receipts": {}})

    result = undo()

    assert (result["success"], result["moved"], result["folders_deleted"]) == (True, 0, 0)
    assert box.folders == {"INBOX": {}, "Bills": {"1": mine}, "Receipts": {}}


@pytest.mark.parametrize("opened_since", [False, True])
def test_undo_restores_what_organize_moved_and_nothing_else(monkeypatch, tmp_path, opened_since):
    mine = _message(subject="Rent", message_id="<rent@example.com>")
    bill = _message(subject="Monthly bill", message_id="<m4@example.com>")
    box, db_path, organize, undo = _mailbox_endpoints(
        monkeypatch, tmp_path, {"INBOX": {"4": bill}, "Bills": {"1": mine}})
    _insert_index_row(db_path, uid="4", message_id="<m4@example.com>", subject="Monthly bill")
    _insert_tag(db_path, uid="4", message_id="<m4@example.com>", tags=["bills"])

    assert organize()["filed"] == 1
    assert list(box.folders["Bills/2026-11"].values()) == [bill]
    if opened_since:
        _insert_index_row(db_path, uid="100", message_id="<m4@example.com>",
                          subject="Monthly bill", folder="Bills/2026-11")

    assert undo(owner="bob")["moved"] == 0
    result = undo()

    assert (result["moved"], result["folders_deleted"]) == (1, 1)
    assert list(box.folders["INBOX"].values()) == [bill]
    assert box.folders["Bills"] == {"1": mine}
    assert "Bills/2026-11" not in box.folders
    assert _tag_rows(db_path)[0][2] == "INBOX"
    assert undo()["moved"] == 0


def _twelve_bills(db_path):
    for n in range(1, 13):
        _insert_index_row(db_path, uid=str(n), message_id=f"<b{n}@example.com>", subject="Monthly bill")
    return {str(n): _message(subject="Monthly bill", message_id=f"<b{n}@example.com>") for n in range(1, 13)}


def test_organize_continues_with_the_next_mail_on_each_run(monkeypatch, tmp_path):
    box, db_path, organize, undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {}})
    box.folders["INBOX"] = _twelve_bills(db_path)

    runs = [(organize()["filed"], len(box.folders["INBOX"])) for _ in range(3)]

    assert runs == [(10, 2), (2, 0), (0, 0)]
    assert undo()["moved"] == 12
    assert len(box.folders["INBOX"]) == 12
    assert undo()["moved"] == 0


def test_mail_that_left_the_folder_takes_no_place_in_a_run(monkeypatch, tmp_path):
    box, db_path, organize, _undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {}})
    bills = _twelve_bills(db_path)
    # Ten were filed elsewhere, by another mail program.
    box.folders["INBOX"] = {uid: bills[uid] for uid in ("5", "12")}

    result = organize()

    assert (result["filed"], result["scanned"]) == (2, 2)
    assert box.folders["INBOX"] == {} and len(box.folders["Bills/2026-11"]) == 2


def test_an_unreadable_folder_is_an_error_and_keeps_the_index(monkeypatch, tmp_path):
    box, db_path, organize, _undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {}})
    box.folders["INBOX"] = _twelve_bills(db_path)
    monkeypatch.setattr(box, "uid", lambda *args: ("NO", []))

    assert organize()["success"] is False
    with sqlite3.connect(db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM email_message_index").fetchone()[0] == 12


def test_undo_records_follow_a_renamed_account(monkeypatch, tmp_path):
    from routes.email.email_helpers import OWNER_SCOPED_SCHEDULED_TABLES, rename_scheduled_email_owner

    bill = _message(subject="Monthly bill", message_id="<m4@example.com>")
    box, db_path, organize, undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {"4": bill}})
    _insert_index_row(db_path, uid="4", message_id="<m4@example.com>", subject="Monthly bill")
    organize()

    rename_scheduled_email_owner("alice", "carol", db_path)

    assert undo(owner="alice")["moved"] == 0
    assert undo(owner="carol")["moved"] == 1
    assert list(box.folders["INBOX"].values()) == [bill]
    # Deleting an account clears the same list of tables.
    assert {"email_organize_moves", "email_organize_folders"} <= set(OWNER_SCOPED_SCHEDULED_TABLES)


@pytest.mark.parametrize("capabilities, works", [(("IMAP4REV1", "UIDPLUS"), True), (("IMAP4REV1",), False)])
def test_organize_and_undo_on_a_server_without_move(monkeypatch, tmp_path, capabilities, works):
    import imaplib

    class OldMailbox(Mailbox):
        def uid(self, command, uid, *args):
            mail = self.folders[self.selected]
            uids = (uid.decode() if isinstance(uid, bytes) else str(uid)).split(",")
            if command == "MOVE":
                raise imaplib.IMAP4.error("UID command error: BAD [b'Unknown command']")
            if command == "FETCH" and "FLAGS" in args[0]:
                return "OK", [b"1 (UID %s FLAGS ())" % u.encode() for u in uids if u in mail]
            if command == "COPY":
                for u in uids:
                    self.folders[self._name(args[0])][str(self.next_uid)] = mail[u]
                    self.next_uid += 1
                return "OK", []
            if command == "STORE":
                return "OK", []
            if command == "EXPUNGE":
                for u in uids:
                    del mail[u]
                return "OK", []
            return super().uid(command, uid, *args)

    bill = _message(subject="Monthly bill", message_id="<m4@example.com>")
    box, db_path, organize, undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {"4": bill}})
    box.__class__ = OldMailbox
    box.capabilities = capabilities
    _insert_index_row(db_path, uid="4", message_id="<m4@example.com>", subject="Monthly bill")

    result = organize()

    assert result["success"] is works
    assert list(box.folders["Bills/2026-11"].values()) == ([bill] if works else [])
    assert list(box.folders["INBOX"].values()) == ([] if works else [bill])
    if works:
        assert undo()["moved"] == 1
        assert list(box.folders["INBOX"].values()) == [bill]


def test_undo_keeps_a_new_folder_that_holds_other_mail(monkeypatch, tmp_path):
    bill = _message(subject="Monthly bill", message_id="<m4@example.com>")
    other = _message(subject="Filed by hand", message_id="<own@example.com>")
    box, db_path, organize, undo = _mailbox_endpoints(monkeypatch, tmp_path, {"INBOX": {"4": bill}})
    _insert_index_row(db_path, uid="4", message_id="<m4@example.com>", subject="Monthly bill")
    organize()
    box.folders["Bills/2026-11"]["500"] = other

    result = undo()

    assert (result["moved"], result["folders_deleted"]) == (1, 0)
    assert box.folders["Bills/2026-11"] == {"500": other}


@pytest.mark.parametrize("subject, sender, folder", [
    ("Job offer", "ann@example.com", ""),
    ("Can I offer you a lift tomorrow?", "ann@example.com", ""),
    ("Is the car still for sale?", "ann@example.com", ""),
    ("Notes from our meeting", "ann@example.com", ""),
    ("Can you deal with this today?", "ann@example.com", ""),
    ("Dinner invitation", "ann@example.com", ""),
    ("Your receipt for order 123", "no-reply@example.com", "Receipts"),
    ("Your monthly bill is ready", "noreply@example.com", "Bills"),
    ("Your flight itinerary", "noreply@example.com", "Calendar"),
    ("Meeting invitation", "ann@example.com", "Calendar"),
    ("Summer sale: 20% off", "shop@example.com", "Promotions"),
    ("Something new", "newsletter@example.com", "Promotions"),
])
def test_untagged_mail_is_sorted_by_what_it_says(subject, sender, folder):
    import routes.email_routes as email_routes

    assert email_routes._email_organize_destination_parts([], subject, from_address=sender)[0] == folder


def test_organize_dialog_exposes_undo():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "/api/email/organize/undo" in source
    assert "function _bindOrganizeUndo(overlay)" in source
    assert "data-organize-undo" in source


def test_promotions_visible_tag_and_date_filter_control():
    import routes.email_routes as email_routes
    from tests.helpers.js_modules import email_library_source

    assert email_routes._sanitize_visible_email_tags(
        ["newsletter", "marketing", "promo", "bills"]
    ) == ["promotions", "bills"]
    source = email_library_source()
    assert 'value="tag:promotions"' in source
    assert 'data-email-exclude-tag="promotions"' in source
    assert "Hide tags" in source
    assert "_libExcludeTags" in source
    assert "email-lib-category-header" not in source
    assert "_renderCategoryHeader" not in source


def test_date_headers_expose_select_all_checkbox_in_select_mode():
    from tests.helpers.js_modules import email_library_source, js_function_source

    source = email_library_source()
    header = js_function_source("_createEmailDateHeader", source)
    assert "email-date-select-cb" in header
    assert "memory-select-cb" in header
    assert "state._selectedUids.add(em.uid)" in header
    assert "state._selectedUids.delete(em.uid)" in header
    assert "_updateBulkBar();" in header
    assert "email-date-section-label" in header
    grid = js_function_source("_renderGrid", source)
    assert "dateGroups.push" in grid
    assert "_createEmailDateHeader(group.label, timelineBreak, group.emails)" in grid


def test_date_header_click_toggles_whole_day():
    from tests.helpers.js_modules import email_library_source, js_function_source

    header = js_function_source("_createEmailDateHeader", email_library_source())
    assert "el.addEventListener('click'" in header
    assert "cb.checked = !cb.checked" in header
    assert "email-date-selectable" in header


def test_hide_tags_filter_control():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "data-email-exclude-tag=\"urgent\"" in source
    assert "data-email-exclude-tag=\"promotions\"" in source
    assert "excludedTags" in source
    assert "state._libExcludeTags = [...next]" in source
    assert "Hiding ${n} tag" in source

def test_card_menu_has_move_to_spam():
    from tests.helpers.js_modules import email_library_source, js_function_source

    source = email_library_source()
    card_menu = js_function_source("_showCardMenu", source)
    assert "label: 'Move to Spam'" in card_menu
    assert "function _askSpamTargets(em)" in source
    assert "function _moveItemsToSpam(items, card = null)" in source
    assert "_showEmailDeleteOverlay(card)" in source
    assert "busy?.remove?.()" in source
    assert "dest=Junk" in source
    assert "Move all ${items.length} to Spam?" in source
    assert "Failed to move email to Spam" in source


def test_inline_image_setting_controls_auto_load_and_dismiss_is_local():
    from tests.helpers.js_modules import email_library_source, js_function_source

    source = email_library_source()
    wire = js_function_source("_wireEmailInlineImages", source)
    assert "manualPlaceholders = autoLoadInlineImages ? [] : visiblePlaceholders" in wire
    assert "autoLoadInlineImages && (cid || src)" in wire
    assert "_disableInlineImages()" not in wire
    assert "Dismiss only clears this message" in wire
    assert "Show Inline Images" in source
    assert "cfg.viewInlineImages !== false ? 'checked'" in source
    assert "const enabled = !!ev.target.checked" in source


def test_email_search_tool_rows_expose_result_links():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    renderer = (root / "static/js/chatRenderer.js").read_text(encoding="utf-8")
    chat = (root / "static/js/chat.js").read_text(encoding="utf-8")
    # The live chat draws the links with the renderer's helpers, not its own copy.
    assert "function _emailSearchResults(args = {}, data = null)" in renderer
    assert "agent-thread-email-results" in renderer
    assert "UID ${uiModule.esc(result.uid)}" in renderer
    assert "toolDisplayInfo(json.tool, cmd, json)" in chat
    assert "function _toolHasEmailResults(tool, command, data = null)" in renderer
    assert "_emailAutoOpen = _toolHasEmailResults(json.tool, cmd, json)" in chat
    assert "_wasOpen || _emailAutoOpen ? ' open'" in chat
    assert "browser-preview-node" in renderer
    css = (root / "static/css/03-agent-chat.css").read_text(encoding="utf-8")
    assert ".agent-thread-email-results" in css


def test_assistant_email_reference_text_is_linkified():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    renderer = (root / "static/js/chatRenderer.js").read_text(encoding="utf-8")
    chat = (root / "static/js/chat.js").read_text(encoding="utf-8")
    assert "function _linkifyEmailReferencesInHtml(html)" in renderer
    assert "export function linkifyEmailReferences(html)" in renderer
    assert "email-inline-link" in renderer
    assert "linkifyEmailReferences(markdownModule" in chat


def test_done_action_is_single_request_and_optimistic_state_survives_refresh():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    routes = (root / "routes/email/email_routes.py").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    menus = (root / "static/js/emailLibrary/menus.js").read_text(encoding="utf-8")
    assert '"(\\\\Answered \\\\Seen)"' in routes
    assert "function _rememberEmailOptimisticDone" in index
    assert "function _applyEmailOptimisticDone" in index
    assert "_applyEmailOptimisticDone(filtered)" in index
    assert "doneCheck.dataset.busy" in index
    assert "email-done-check-icon" in index
    assert "email-tag-done" in index
    assert "_requireSuccessfulEmailMutation(res" in index
    assert "async function _applyEmailDoneAction" in menus
    from tests.helpers.js_modules import js_function_source
    assert "/api/email/mark-read/" not in js_function_source("_applyEmailDoneAction", menus)


def test_other_email_mutations_check_server_and_cache():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    menus = (root / "static/js/emailLibrary/menus.js").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    for name in ("_applyEmailReadAction", "_applyEmailFlagAction", "_applyArchiveAction"):
        assert f"async function {name}" in menus
    assert "_rememberEmailOptimisticRead" in index
    assert "_rememberEmailOptimisticFlag" in index
    assert "_applyEmailOptimisticRead(filtered)" in index
    assert "_applyEmailOptimisticFlag(filtered)" in index
    assert "await _requireSuccessfulEmailMutation(res, 'Failed to archive email')" in menus


def test_opening_email_does_not_jump_list_to_the_top():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "card.scrollIntoView({ behavior: 'smooth', block: 'nearest' })" in index
    assert "card.scrollIntoView({ behavior: 'smooth', block: 'start' })" not in index


def test_awaiting_reply_followup_detection(monkeypatch, tmp_path):
    import sqlite3
    import time
    import routes.email_helpers as email_helpers
    import routes.email_routes as email_routes

    db_path = tmp_path / "email.db"
    monkeypatch.setattr(email_helpers, "SCHEDULED_DB", db_path)
    monkeypatch.setattr(email_routes, "SCHEDULED_DB", db_path)
    email_helpers._init_scheduled_db()
    now = time.time()
    conn = sqlite3.connect(db_path)
    try:
        def add(folder, uid, subject, from_address, to_text, epoch):
            conn.execute(
                "INSERT OR REPLACE INTO email_message_index "
                "(owner, account_key, folder, uid, message_id, subject, from_name, from_address, "
                " to_text, cc_text, date_iso, date_display, date_epoch, size, flags, has_attachments, updated_at) "
                "VALUES ('alice','acct-a',?,?,?,?, 'Name', ?, ?, '', '', '', ?, 10, '', 0, 'now')",
                (folder, uid, f"<{uid}@example.com>", subject, from_address, to_text, epoch),
            )
        add("Sent", "1", "Project update", "alice@example.com", "Bob <bob@example.com>", now - 4 * 86400)
        add("Sent", "2", "Invoice", "alice@example.com", "Carl <carl@example.com>", now - 5 * 86400)
        add("INBOX", "3", "Re: Invoice", "carl@example.com", "Alice <alice@example.com>", now - 2 * 86400)
        add("Sent", "4", "Recent ping", "alice@example.com", "Dan <dan@example.com>", now - 1 * 86400)
        conn.commit()
    finally:
        conn.close()

    rows, total = email_routes._email_followup_rows("alice", "acct-a", limit=50, offset=0, days=3)
    assert total == 1
    assert rows[0]["subject"] == "Project update"
    assert rows[0]["days_waiting"] >= 4
    assert rows[0]["folder"] == "Sent"


def test_awaiting_reply_filter_is_wired():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert 'value="awaiting_reply"' in source
    assert "Awaiting reply" in source
    assert "email-followup-chip" in source
    assert "filter_ == \"awaiting_reply\"" in (__import__("pathlib").Path("routes/email/email_routes.py").read_text(encoding="utf-8"))


def test_spam_tag_offers_to_hide_sender():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "data-email-hide-sender" in source
    assert "function _confirmHideSender" in source
    assert "/api/email/block-sender" in source
    assert "Hide all future emails from" in source


def test_monitor_email_view_opens_prefilled_task_draft():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    menus = (root / "static/js/emailLibrary/menus.js").read_text(encoding="utf-8")
    tasks = (root / "static/js/tasks.js").read_text(encoding="utf-8")
    assert "export async function _monitorEmailWithAgent" in index
    assert "Monitor this view" in index
    assert "Monitor sender with agent" not in menus
    assert "label: 'Summarize'" in menus
    assert "export function openTaskDraft" in tasks
    assert "_pendingTaskDraft" in tasks


def test_ai_reply_uses_email_reply_writing_style_setting():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    routes = (root / "routes/email/email_routes.py").read_text(encoding="utf-8")
    helpers = (root / "routes/email/email_helpers.py").read_text(encoding="utf-8")
    assert "_get_email_writing_style_for_account(settings, account_id, owner)" in routes
    assert "email_style_heading" in routes
    assert "EMAIL CONVENTIONS" in routes
    assert "_fetch_recipient_sent_context" not in helpers
    assert "_fetch_recipient_sent_context" not in routes


def test_extract_style_button_has_loading_state():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    assert "origExtractHtml" in src
    assert "Extracting…" in src
    assert "extractBtn.appendChild(wp.element)" in src


def test_done_pill_uses_delegated_toggle_and_text_checkmark():
    from tests.helpers.js_modules import email_library_source

    source = email_library_source()
    assert "async function _toggleEmailDonePill(doneCheck, em, cardFolder)" in source
    assert "email-done-check-icon" in source
    assert "polyline points=\"20 6 9 17 4 12\"" in source
    assert "pill.closest('#email-lib-grid')" in source


def test_email_settings_uses_account_chips_not_select():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    settings = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "email-settings-account-chips" in settings
    assert "data-acc-id" in settings
    assert "#email-settings-account-select" not in settings
    assert ".email-settings-account-chips .email-account-chip[data-acc-id]" in index


def test_email_settings_uses_header_back_and_no_section_back():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    settings = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "gallery-back-btn email-settings-back" not in settings
    assert "email-settings-inline-back" not in settings
    assert "export function _handleEmailSettingsHeaderBack" in settings
    assert "_handleEmailSettingsHeaderBack" in index


def test_cleanup_admin_integration_card_and_automation():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    assert "email-cleanup-integration" in src
    assert "Cleanup &amp; Admin" in src
    assert "email-cleanup-automate-btn" not in src
    assert "Automated email cleanup" not in src


def test_cleanup_asks_before_deleting_mail():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/unsubscribe.js").read_text(encoding="utf-8")
    assert "Unsubscribed. Delete this email?" in src
    assert "Delete these email" in src
    assert "shouldDeleteAll" in src


def test_done_undo_keeps_check_visible_for_unpop_animation():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    js = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert ":not(.active):not(.just-unchecked) .email-done-check-icon" in css
    assert "just-unchecked" in js


def test_review_now_inline_status_and_section_back():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    unsub = (root / "static/js/emailLibrary/unsubscribe.js").read_text(encoding="utf-8")
    settings = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    assert "display:block;margin-top:10px" in unsub
    assert "modal.querySelector('.email-unsub-status')" in unsub
    assert "email-settings-inline-back" not in settings
    assert "picker.style.display = selected ? 'none' : ''" in settings


def test_unsubscribe_cards_use_title_actions_without_chevron():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/unsubscribe.js").read_text(encoding="utf-8")
    assert "email-unsub-card-toggle" not in src
    assert "email-unsub-done-btn" in src
    assert "email-unsub-ignore-btn" in src
    assert "email-unsub-card-details\" hidden" not in src


def test_unsubscribed_candidates_are_not_rediscovered():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/unsubscribe.js").read_text(encoding="utf-8")
    assert "_rememberUnsubscribeHandled(related.length ? related : [c])" in src
    assert "_rememberUnsubscribeHandled(related.length ? related : sentCandidates)" in src


def test_unsubscribe_marks_all_messages_from_same_sender():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/unsubscribe.js").read_text(encoding="utf-8")
    assert "const related = senderKey" in src
    assert "sentSenders" in src
    assert "_rememberUnsubscribeHandled(related.length ? related : [c])" in src


def test_recipient_popover_name_opens_sender_search():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert '<button type="button" class="recipient-chip-popover-name"' in src
    assert "querySelector('.recipient-chip-popover-name')" in src
    assert "_addSearchPill({ type: 'contact', name, email });" in src


def test_email_menus_offer_summarize_instead_of_monitor_sender():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    menus = (root / "static/js/emailLibrary/menus.js").read_text(encoding="utf-8")
    reader = (root / "static/js/emailLibrary/reader.js").read_text(encoding="utf-8")
    assert "Monitor sender with agent" not in menus
    assert "_MONITOR_ICON" not in menus
    assert menus.count("label: 'Summarize'") == 2
    assert "_summarizeEmail(reader, data" in menus
    assert "_openEmailAsTab(em, state._libFolder" in menus
    assert "return modal;" in reader


def test_auto_reply_enable_seeds_expired_dates_and_shows_truthful_state():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/settingsPage.js").read_text(encoding="utf-8")
    assert "Auto Reply dates set for the next 30 days" in src
    assert "_addLocalCalendarDays(today, 30)" in src
    assert "'Expired'" in src
    assert "'Scheduled'" in src


def test_email_bubbles_are_enabled_for_threads_and_single_messages():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "localStorage.getItem(_BUBBLES_DISABLED_KEY) === '1'" in src
    assert "const cachedTurns = Array.isArray(data && data.thread_turns) ? data.thread_turns : [];" in src
    assert "? cachedTurns" in src
    assert ": [{ level: 0, body_html: (data && data.body_html) || '', meta: null }];" in src
    assert "let ordered = turns.slice().filter(_bubbleTurnHasContent);" in src
    assert "latest message on top" in src


def test_email_bubbles_skip_empty_parser_turns_and_fall_back():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "filter(_bubbleTurnHasContent)" in src
    assert "if (ordered.length < 1) return '';" in src
    assert "const bubbleHtml = _renderTurnsAsBubbles" in src
    assert "if (bubbleHtml)" in src


def test_safe_email_body_render_never_returns_blank():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "function _emailBodyHasVisibleContent" in src
    assert "if (_emailBodyHasVisibleContent(html))" in src
    assert "This message has no text body." in src


def test_email_bubble_header_puts_date_right_and_rejects_bad_metadata():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    utils = (root / "static/js/emailLibrary/utils.js").read_text(encoding="utf-8")
    render = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert ".email-bubble-date {" in css
    assert "margin-left: auto" in css
    assert "date.length > 40" in utils
    assert "author.length > 80" in utils
    assert "are not real message bodies" in render


def test_email_bubbles_normalize_spacer_runs_and_constrain_tables():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    render = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "function _bubbleBodyHtml(html)" in render
    assert "_bubbleBodyHtml(t.body_html" in render
    assert "table-layout: fixed" in css
    assert ".email-bubble-body * {\n  white-space: normal !important;" in css


def test_email_reader_skeleton_matches_bubble_layout():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "email-reader-skeleton-bubbles" in js
    assert "email-skeleton-bubble-row theirs" in js
    assert "email-skeleton-bubble-row mine" in js
    assert ".email-skeleton-bubble-row.mine" in css
    assert ".email-skeleton-bubble {" in css


def test_email_bubble_signature_folds_inside_bubble():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "const bodyHtml = _foldBubbleSignoff(" in src
    assert "t.level === 0 ? (data && data.sender_signature || null) : null" in src
    assert "if (bubbleHtml) return bubbleHtml;" in src


def test_reply_caret_keeps_one_leading_empty_paragraph_and_tail_points_up():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/document/ui/email/emailBody.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "the first one so the caret starts on the top row" in js
    assert ".doc-ai-reply-choice.is-below::before {\n  top: -7px;" in css
    assert ".doc-ai-reply-choice.is-above::before {\n  bottom: -7px;" in css


def test_ai_reply_tail_uses_border_and_background_colors():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".doc-ai-reply-choice.is-below::before" in css
    assert "border-bottom: 7px solid var(--border, #333);" in css
    assert "border-bottom: 6px solid var(--bg, #111);" in css


def test_email_signature_folds_exclude_prose_quotes_and_tracking():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    sig = (root / "static/js/emailLibrary/signatureFold.js").read_text(encoding="utf-8")
    render = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "function _hasTrackingImage(html)" in sig
    assert "if (_hasTrackingImage(rest)) return html;" in sig
    assert "Require punctuation or a line break after the closing" in sig
    assert "function _stripBubbleSeparators(html)" in render
    assert "On\\s[\\s\\S]{0,300}?\\bwrote:" in render


def test_email_bubble_author_parses_angle_address_and_collapses():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    utils = (root / "static/js/emailLibrary/utils.js").read_text(encoding="utf-8")
    render = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "const angle = text.match" in utils
    assert "__emailBubbleCollapseBound" in render
    assert "email-bubble-collapsed" in render
    assert ".email-bubble-collapsed .email-bubble-body { display: none; }" in css


def test_email_bubble_author_is_prefixed_with_from():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert 'aria-expanded="true">From: ${_esc(author)}</span>' in src


def test_email_card_click_ignores_text_selection():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "const selection = window.getSelection();" in src
    assert "card.contains(selection.anchorNode)" in src


def test_email_calendar_extraction_skips_vague_holds():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "routes/email/email_pollers.py").read_text(encoding="utf-8")
    assert "_VAGUE_CALENDAR_RE" in src
    assert "skipped vague create op" in src
    assert "away in December" in src


def test_email_bubble_header_has_collapse_chevron():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert 'class="email-bubble-chevron"' in src
    assert ".email-bubble-collapsed .email-bubble-chevron" in css


def test_top_posted_signature_is_labelled_header():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "_foldSummary('Header', _SIG_ICON)" in src
    assert "email-sig-header-fold" in src


def test_email_settings_hides_sidebar_resizer():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "#email-lib-modal.email-settings-mode .email-lib-sidebar-resizer" in css


def test_email_settings_hidden_sections_stay_hidden_in_sidebar_mode():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "#email-lib-modal .email-settings-role[hidden]" in css
    assert "#email-lib-modal.email-lib-sidebar.email-settings-mode .modal-body > .admin-card" in css


def test_sidebar_grid_only_targets_main_email_card():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "#email-lib-modal.email-lib-sidebar .modal-body > .admin-card {" in css
    assert "#email-lib-modal.email-lib-sidebar .admin-card {\n" not in css


def test_email_skeleton_has_ascii_overlay():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".email-reader-ascii" in css
    assert ".email-list-skeleton.ascii-ready .email-skeleton-line" in css
    assert "email-ascii-sheen" in css


def test_email_skeleton_uses_private_browser_style_ascii_field():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "const _EMAIL_ASCII_RAMP" in js
    assert "function _emailAsciiLum(cols, rows)" in js
    assert "export function _mountEmailReaderAscii(pre)" in js
    assert 'class="email-reader-ascii"' in js
    assert 'class="email-reader-ascii email-list-ascii"' in js
    assert "_mountEmailReaderAscii(wrap.querySelector('.email-list-ascii'))" in js
    assert ".email-reader-ascii.ready" in css


def test_email_bubbles_use_chat_theme_variables():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "var(--user-bubble-bg" in css
    assert "var(--bubble-border" in css
    assert "border-radius: 18px 18px 0 18px;" in css
    assert "border-radius: 18px 18px 18px 0;" in css


def test_email_bubble_rows_align_user_right_others_left():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".email-bubble-mine {\n  justify-content: flex-end;\n}" in css
    assert ".email-bubble-theirs {\n  justify-content: flex-start;\n}" in css
    assert "var(--user-bubble-bg" in css
    assert "var(--bubble-border" in css


def test_email_bubble_mine_detection_uses_account_names():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "function _meNameSet()" in src
    assert "_looksLikeMineName(p.author, mineNames)" in src


def test_outgoing_email_bubble_matches_chat_user_bubble():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "background: var(--user-bubble-bg, color-mix(in srgb, var(--fg) 8%, var(--bg)));" in css
    assert "border-color: var(--bubble-border, var(--border));" in css


def test_email_bubble_sides_use_header_and_signature_without_guess_fallback():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "function _bodySignatureMine(html, names)" in src
    assert "_bodySignatureMine(t.body_html, mineNames)" in src
    assert "sideForKey" not in src


def test_email_reader_shows_calendar_event_link():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    backend = (root / "routes/email/email_routes.py").read_text(encoding="utf-8")
    assert "function _emailCalendarLinkHtml(data)" in body
    assert "data-email-calendar-open" in body
    assert ".email-calendar-extracted-open" in css
    assert "_attach_calendar_event_links" in backend


def test_read_route_attaches_calendar_event_links(tmp_path, monkeypatch):
    import sqlite3
    from routes.email import email_routes as er

    db = tmp_path / "scheduled.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE email_calendar_extractions "
        "(owner TEXT, account_key TEXT, message_id TEXT, uid TEXT, folder TEXT, event_uids TEXT)"
    )
    conn.execute(
        "INSERT INTO email_calendar_extractions VALUES (?,?,?,?,?,?)",
        ("owner-a", "acct", "msg-1", "1", "INBOX", '["event-1"]'),
    )
    conn.commit()
    conn.close()
    monkeypatch.setattr(er, "SCHEDULED_DB", str(db))
    out = er._attach_calendar_event_links({"message_id": "msg-1"}, "owner-a")
    assert out["calendar_event_uids"] == ["event-1"]


def test_email_skeleton_ascii_clip_respects_rounded_fields():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "parseFloat(cs.borderTopLeftRadius)" in src
    assert "borderTopLeftRadius" in src


def test_email_bubble_author_name_is_highlighted():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".email-bubble-mine .email-bubble-author" in css
    assert "currentColor 22%" in css


def test_email_bubble_name_tint_uses_sender_color():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "background: color-mix(in srgb, currentColor 12%, transparent);" in css
    assert "background: color-mix(in srgb, currentColor 22%, transparent);" in css
    assert ".email-bubble-mine .email-bubble-author {\n  color: var(--red" not in css


def test_email_bubble_name_color_beats_body_color_reset():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "--sender-color:${color}" in body
    assert ".email-reader-body .email-bubble-author" in css
    assert "color: var(--sender-color, var(--fg)) !important;" in css


def test_email_bubble_name_highlight_survives_body_background_reset():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "background-color: color-mix(in srgb, currentColor 12%, transparent) !important;" in css
    assert ".email-reader-body .email-bubble-mine .email-bubble-author" in css


def test_email_bubbles_use_chat_bubble_backgrounds():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".email-reader-body .email-bubble {" in css
    assert "background-color: var(--user-bubble-bg" in css
    assert "background-color: var(--user-bubble-bg" in css
    assert "color-mix(in srgb, var(--red, #b6e05c) 16%" not in css


def test_all_email_bubbles_match_chat_user_bubble_style():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    block = css.rpartition(".email-bubble-theirs .email-bubble {")[2].split("}", 1)[0]
    assert "width: fit-content;" in block
    assert "background: var(--user-bubble-bg" in block
    assert ".email-reader-body .email-bubble {\n  background-color: var(--user-bubble-bg" in css


def test_outgoing_email_bubble_is_darker_accent_highlight():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "background-color: color-mix(in srgb, var(--red, #b6e05c) 20%, #000) !important;" in css
    assert "border-color: color-mix(in srgb, var(--red, #b6e05c) 42%" in css


def test_single_message_email_renders_without_thread_turns():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    block = src.split("const cachedTurns", 1)[1].split("if (bubbleHtml)", 1)[0]
    assert "cachedTurns.length" in block
    assert "level: 0, body_html" in block
    assert "if (!_bubblesDisabled() && bubbleTurns.length)" in block


def test_email_thread_bubbles_show_latest_message_first():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    assert "turns.slice().filter(_bubbleTurnHasContent)" in src
    assert "turns.slice().reverse()" not in src


def test_latest_thread_bubble_is_labeled_latest():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "const latestTag = (i === 0 && ordered.length > 1)" in src
    assert '<span class="email-bubble-latest">(latest)</span>' in src
    assert ".email-bubble-latest {" in css


def test_bubble_quoted_tail_folds_as_earlier_thread():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    block = src.split("function _foldBubbleSignoff", 1)[1].split("if (typeof document", 1)[0]
    assert "const foldedQuote = tail" in block
    assert "'<details class=\"email-quote-fold\">'" in block
    assert "_foldSummary('Earlier thread', _QUOTE_ICON, _extractQuoteMeta(tail))" in block
    assert "+ tail + '</details>'" in block


def test_bubble_signature_fold_matches_communication_disclaimer():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/signatureFold.js").read_text(encoding="utf-8")
    assert "The information (?:contained )?in this (?:e-?mail|communication|message)" in src
    assert "(?:_{3,}" in src


def test_email_reader_has_long_message_scroll_bottom_button():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    reader = (root / "static/js/emailLibrary/reader.js").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "export function _emailScrollBottomButtonHtml" in body
    assert "export function _wireEmailScrollBottom" in body
    assert "scrollHeight > body.clientHeight + 10" in body
    assert "distanceToBottom() > 120" in body
    assert "${_emailScrollBottomButtonHtml()}" in reader
    assert "${_emailScrollBottomButtonHtml()}" in index
    assert "_wireEmailScrollBottom(reader)" in reader
    assert ".email-scroll-bottom-btn.show" in css


def test_recipient_popover_shows_name_then_email_without_duplicate():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    src = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "const detail = email || (full && full !== name ? full : '');" in src
    assert "${detail && detail !== name ? `<div class=\"recipient-chip-popover-detail\">" in src


def test_email_bubble_author_tooltip_includes_sender_email():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "const tipText = email ? `${fullNameText} \\u00b7 ${email}` : fullNameText;" in body
    assert 'data-tip="${tipAttr}"' in body
    assert "content: attr(data-tip);" in css


def test_cc_toggle_is_lifted_two_pixels():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert ".email-reader-meta-toggle.email-reader-cc-toggle {\n  position: relative;\n  top: -2px;" in css


def test_email_bubble_header_folds_but_sender_name_opens_contact_tip():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "const head = target.closest && target.closest('.email-bubble-head');" in body
    assert "toggleTip(author);" in body
    assert "toggleBubble(head);" in body
    assert ".email-bubble-head { cursor: pointer; }" in css
    assert ".email-bubble-author.show-tip::after" in css


def test_sender_name_colors_use_shared_fnv_hash():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    util = (root / "static/js/emailLibrary/utils.js").read_text(encoding="utf-8")
    inbox = (root / "static/js/emailInbox.js").read_text(encoding="utf-8")
    assert "let hash = 2166136261;" in util
    assert "hash = Math.imul(hash, 16777619);" in util
    assert "const hue = (hash >>> 0) % 360;" in util
    assert "function _senderColor(" not in inbox


def test_email_bubble_border_uses_sender_accent():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert 'style="--bubble-accent:${color}"' in body
    assert ".email-reader-body .email-bubble-theirs .email-bubble" in css
    assert "border-color: color-mix(in srgb, var(--bubble-accent, var(--border)) 62%, var(--bubble-border, var(--border))) !important;" in css
    assert ".email-reader-body .email-bubble-mine .email-bubble" in css


def test_email_reader_actions_never_wrap_to_two_rows():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    assert "flex-wrap: nowrap;\n  align-items: flex-start;\n  justify-content: flex-end;" in css
    assert "min-height: 96px" not in css
    assert "min-width: 156px;\n    max-width: 156px;" in css
    assert "width: 36px;\n    min-width: 36px;\n    max-width: 36px;" in css
    assert "padding-right: 166px;" in css


def test_email_sync_status_lives_in_modal_footer():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    notes = (root / "static/css/15-notes.css").read_text(encoding="utf-8")
    reader = (root / "static/css/email-calendar-notes-tasks.css").read_text(encoding="utf-8")
    footer_at = js.index('<div id="email-lib-footer"')
    sync_at = js.index('id="email-lib-sync-status"')
    assert footer_at < sync_at < footer_at + 300
    assert js.count('id="email-lib-sync-status"') == 1
    assert "#email-lib-modal .email-lib-footer {" in notes
    assert "#email-lib-modal .email-lib-footer #email-lib-sync-status {" in notes
    footer_sync = notes.split("#email-lib-modal .email-lib-footer #email-lib-sync-status {", 1)[1].split("}", 1)[0]
    assert "top: 6px;" in footer_sync
    assert "#email-lib-modal.email-settings-mode #email-lib-footer" in css
    assert "#email-lib-modal.email-reading .email-lib-footer" in reader
    assert "#email-lib-modal.email-lib-sidebar #email-lib-sync-status" not in css
    assert '"sync resizer reader"' not in css



def test_email_load_more_count_nudged_down():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    block = css.split(".email-lib-load-more #email-lib-load-more-count {", 1)[1].split("}", 1)[0]
    assert "position: relative;" in block
    assert "top: 4px;" in block


def test_email_load_more_button_resyncs_after_load_finishes():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    js = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")
    assert "state._libLoading = false;\n      _syncLoadMore();" in js


def test_email_sender_bubble_footer_offers_reply_actions():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    body = (root / "static/js/emailLibrary/bodyRender.js").read_text(encoding="utf-8")
    css = (root / "static/css/14-email.css").read_text(encoding="utf-8")
    reader = (root / "static/js/emailLibrary/reader.js").read_text(encoding="utf-8")
    index = (root / "static/js/emailLibrary/index.js").read_text(encoding="utf-8")

    assert 'class="email-bubble-actions"' in body
    assert "showBubbleActions = !isMine && !bubbleActionsAdded" in body
    footer = body.split('class="email-bubble-actions"', 1)[1]
    acts = [f'data-act="{act}"' for act in ("ai-reply", "reply", "reply-all", "forward")]
    assert [footer.index(act) for act in acts] == sorted(footer.index(act) for act in acts)
    assert ".email-bubble-actions {" in css
    assert "justify-content: flex-end;\n  gap: 2px;\n  margin: 6px -4px -4px;" in css
    assert ".email-bubble-action:focus-visible" in css
    assert """reader.querySelectorAll('[data-act="reply"]')""" in reader
    assert """reader.querySelectorAll('[data-act="reply"]')""" in index
