"""One user's WhatsApp data: login keys, chats, messages and drafts.

Every user has a separate directory and database, so a missing filter in a query
cannot return somebody else's messages.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path

from src import constants
from src.owner_identity import is_request_sentinel_owner, owner_key
from src.secret_storage import decrypt_strict, encrypt
from src.whatsapp.errors import NotFound, WhatsAppError

logger = logging.getLogger(__name__)

DATABASE = "store.db"
MAX_ROWS = 200
_MAX_NAME_CHARS = 100
_MAX_INTEGER = 2 ** 53 - 1
# What one unusable item from WhatsApp can raise. A full or broken disk is not in this list.
_BAD_ITEM = (KeyError, TypeError, ValueError, OverflowError, sqlite3.InterfaceError, sqlite3.ProgrammingError)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS auth (
    type TEXT NOT NULL, id TEXT NOT NULL, value TEXT NOT NULL, PRIMARY KEY (type, id));
CREATE TABLE IF NOT EXISTS aliases (lid TEXT PRIMARY KEY, phone TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS contacts (address TEXT PRIMARY KEY, name TEXT, notify TEXT);
CREATE TABLE IF NOT EXISTS chats (
    id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT NOT NULL UNIQUE, name TEXT,
    unread INTEGER NOT NULL DEFAULT 0, last_at INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, wa_id TEXT NOT NULL,
    sender TEXT NOT NULL DEFAULT '', from_me INTEGER NOT NULL, name TEXT,
    at INTEGER NOT NULL, text TEXT NOT NULL DEFAULT '', kind TEXT, mimetype TEXT,
    filename TEXT, size INTEGER, raw TEXT, deleted INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, wa_id, sender, from_me));
CREATE INDEX IF NOT EXISTS messages_by_time ON messages (chat_id, at, id);
CREATE TABLE IF NOT EXISTS drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, text TEXT NOT NULL,
    by_agent INTEGER NOT NULL, updated_at INTEGER NOT NULL);
"""


def require_owner(owner: str | None) -> str:
    """The normalized account owner. Nobody and shared identities are refused."""
    key = owner_key(owner)
    if not key or is_request_sentinel_owner(key):
        raise WhatsAppError("Sign in to use WhatsApp.", status=401)
    return key


def owner_directory(owner: str) -> Path:
    digest = hashlib.sha256(require_owner(owner).encode("utf-8")).hexdigest()
    return Path(constants.WHATSAPP_DIR) / digest[:32]


def stored_owners() -> list[str]:
    """Owners with WhatsApp data on disk. Damaged directories are left alone."""
    owners = []
    for path in sorted(Path(constants.WHATSAPP_DIR).glob(f"*/{DATABASE}")):
        try:
            database = sqlite3.connect(path)
            try:
                row = database.execute("SELECT value FROM meta WHERE key='owner'").fetchone()
            finally:
                database.close()
        except sqlite3.Error:
            continue
        if row and owner_directory(row[0]) == path.parent:
            owners.append(row[0])
    return owners


def remove_owner_directory(owner: str) -> None:
    path = owner_directory(owner)
    if path.exists():
        shutil.rmtree(path)


def _bare(address: str | None) -> str:
    """Drop the device part: 123:4@host and 123@host are the same person."""
    user, at, host = str(address or "").partition("@")
    return f"{user.split(':', 1)[0]}@{host}" if at else ""


def phone_number(address: str) -> str | None:
    user, _, host = address.partition("@")
    return f"+{user}" if host == "s.whatsapp.net" and user.isdigit() else None


def _name(value: str | None) -> str | None:
    """A name on one line. Others choose it, so it must not look like another field."""
    if not value:
        return None
    # Control, format (such as text direction) and line separator characters. The joiner is part of emoji.
    visible = "".join(" " if unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"} and char != "\u200d" else char
                      for char in str(value))
    return " ".join(visible.split()) or None


def _contact_name(value: str | None) -> str | None:
    name = _name(value)
    return name[:_MAX_NAME_CHARS] if name else None


def _whole(value) -> int:
    """A number from a message. The sender can write any 64 bits there, and SQLite cannot store them all."""
    return max(0, min(int(value or 0), _MAX_INTEGER))


def _like(query: str) -> str:
    escaped = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _limit(value: int) -> int:
    return max(1, min(int(value), MAX_ROWS))


class Store:
    def __init__(self, owner: str):
        self.owner = require_owner(owner)
        self.directory = owner_directory(self.owner)
        self._lock = threading.RLock()
        try:
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            path = self.directory / DATABASE
            os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
            self._db = sqlite3.connect(path, check_same_thread=False)
        except (OSError, sqlite3.Error) as exc:
            raise WhatsAppError("WhatsApp data cannot be written on this server.", status=503) from exc
        self._db.row_factory = sqlite3.Row
        self._db.executescript(_SCHEMA)
        saved = self._meta("owner")
        if saved is None:
            self._set_meta("owner", self.owner)
        elif saved != self.owner:
            self._db.close()
            raise WhatsAppError("This WhatsApp data belongs to another account.", status=403)

    @contextmanager
    def _write(self):
        """One transaction. A nested write belongs to the outer one."""
        with self._lock:
            if self._db.in_transaction:
                yield self._db
                return
            with self._db:
                self._db.execute("BEGIN")
                yield self._db

    def _save_each(self, save, items: list[dict]) -> None:
        """Save a batch. An item that cannot be stored does not take the others with it."""
        with self._write() as db:
            for item in items:
                db.execute("SAVEPOINT item")
                try:
                    save(db, item)
                except _BAD_ITEM as exc:
                    db.execute("ROLLBACK TO item")
                    logger.warning("Skipped WhatsApp data that cannot be stored: %s", type(exc).__name__)
                db.execute("RELEASE item")

    def _rows(self, query: str, values=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(query, values).fetchall()

    def _meta(self, key: str) -> str | None:
        rows = self._rows("SELECT value FROM meta WHERE key=?", (key,))
        return rows[0][0] if rows else None

    def _set_meta(self, key: str, value: str) -> None:
        with self._write() as db:
            db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, value))

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def rename_owner(self, owner: str) -> None:
        self._set_meta("owner", require_owner(owner))

    # Login keys

    def save_auth(self, *, creds: str | None = None, keys=()) -> None:
        with self._write() as db:
            if creds is not None:
                db.execute("INSERT OR REPLACE INTO auth VALUES ('creds', '', ?)", (encrypt(creds),))
            for kind, key_id, value in keys:
                if value is None:
                    db.execute("DELETE FROM auth WHERE type=? AND id=?", (f"key:{kind}", key_id))
                else:
                    db.execute("INSERT OR REPLACE INTO auth VALUES (?, ?, ?)",
                               (f"key:{kind}", key_id, encrypt(value)))

    def load_auth(self) -> dict:
        creds, keys = None, []
        for row in self._rows("SELECT type, id, value FROM auth"):
            value = decrypt_strict(row["value"], context="WhatsApp login")
            if row["type"] == "creds":
                creds = value
            else:
                keys.append([row["type"].removeprefix("key:"), row["id"], value])
        return {"creds": creds, "keys": keys}

    def clear_auth(self) -> None:
        with self._write() as db:
            db.execute("DELETE FROM auth")
            db.execute("DELETE FROM meta WHERE key='linked'")

    def linked(self) -> bool:
        return self._meta("linked") == "1"

    def set_account(self, me: dict) -> None:
        """Record the connected account, and forget the chats of a different one."""
        address = _bare(me.get("id"))
        previous = self.account().get("address")
        if previous and address and previous != address:
            self.clear_content()
        if me.get("lid") and address:
            self.add_aliases([{"lid": me["lid"], "pn": address}])
        self._set_meta("account", json.dumps({"address": address, "name": me.get("name")}))
        self._set_meta("linked", "1")

    def account(self) -> dict:
        saved = json.loads(self._meta("account") or "{}")
        address = saved.get("address")
        return {"address": address, "name": saved.get("name"),
                "number": phone_number(address)} if address else {}

    def clear_content(self) -> None:
        with self._write() as db:
            for table in ("aliases", "contacts", "chats", "messages", "drafts"):
                db.execute(f"DELETE FROM {table}")
        shutil.rmtree(self.directory / "media", ignore_errors=True)

    # Incoming data

    def _canonical(self, address: str | None, other: str | None = None) -> str:
        """One address per person: WhatsApp uses a hidden id and a phone number."""
        address, other = _bare(address), _bare(other)
        if address.endswith("@lid"):
            if other.endswith("@s.whatsapp.net"):
                self.add_aliases([{"lid": address, "pn": other}])
                return other
            rows = self._rows("SELECT phone FROM aliases WHERE lid=?", (address,))
            return rows[0][0] if rows else address
        if address.endswith("@s.whatsapp.net") and other.endswith("@lid"):
            self.add_aliases([{"lid": other, "pn": address}])
        return address

    def add_aliases(self, aliases: list[dict]) -> None:
        for alias in aliases:
            lid, phone = _bare(alias.get("lid")), _bare(alias.get("pn"))
            if not lid.endswith("@lid") or not phone.endswith("@s.whatsapp.net"):
                continue
            with self._write() as db:
                known = db.execute("SELECT phone FROM aliases WHERE lid=?", (lid,)).fetchone()
                if known and known[0] == phone:
                    continue
                db.execute("INSERT OR REPLACE INTO aliases VALUES (?, ?)", (lid, phone))
                self._merge(db, lid, phone)

    def _merge(self, db, lid: str, phone: str) -> None:
        contact = db.execute("SELECT name, notify FROM contacts WHERE address=?", (lid,)).fetchone()
        if contact:
            self._save_contact(db, phone, contact["name"], contact["notify"])
            db.execute("DELETE FROM contacts WHERE address=?", (lid,))
        db.execute("UPDATE OR IGNORE messages SET sender=? WHERE sender=?", (phone, lid))
        old = db.execute("SELECT * FROM chats WHERE address=?", (lid,)).fetchone()
        if not old:
            return
        new = db.execute("SELECT id FROM chats WHERE address=?", (phone,)).fetchone()
        if not new:
            db.execute("UPDATE chats SET address=? WHERE id=?", (phone, old["id"]))
            return
        db.execute("UPDATE OR IGNORE messages SET chat_id=? WHERE chat_id=?", (new["id"], old["id"]))
        db.execute("DELETE FROM messages WHERE chat_id=?", (old["id"],))
        db.execute("UPDATE drafts SET chat_id=? WHERE chat_id=?", (new["id"], old["id"]))
        db.execute("UPDATE chats SET last_at=MAX(last_at, ?), unread=unread+? WHERE id=?",
                   (old["last_at"], old["unread"], new["id"]))
        db.execute("DELETE FROM chats WHERE id=?", (old["id"],))

    @staticmethod
    def _save_contact(db, address: str, name: str | None, notify: str | None) -> None:
        db.execute(
            "INSERT INTO contacts VALUES (?, ?, ?) ON CONFLICT (address) DO UPDATE SET "
            "name=COALESCE(excluded.name, name), notify=COALESCE(excluded.notify, notify)",
            (address, _contact_name(name), _contact_name(notify)))

    def save_contacts(self, contacts: list[dict]) -> None:
        def save(db, contact: dict) -> None:
            address = self._canonical(contact["id"], contact.get("phone") or contact.get("lid"))
            self._save_contact(db, address, contact.get("name"), contact.get("notify"))

        self._save_each(save, contacts)

    def _chat_id(self, db, address: str) -> int:
        db.execute("INSERT OR IGNORE INTO chats (address) VALUES (?)", (address,))
        return db.execute("SELECT id FROM chats WHERE address=?", (address,)).fetchone()[0]

    def save_chats(self, chats: list[dict]) -> None:
        def save(db, chat: dict) -> None:
            chat_id = self._chat_id(db, self._canonical(chat["id"]))
            unread = chat.get("unread")
            db.execute("UPDATE chats SET name=COALESCE(?, name), unread=COALESCE(?, unread) WHERE id=?",
                       (_contact_name(chat.get("name")), None if unread is None else _whole(unread), chat_id))

        self._save_each(save, chats)

    def save_messages(self, messages: list[dict], *, history: bool = False) -> None:
        def save(db, message: dict) -> None:
            address = self._canonical(message["chat"], message.get("chat_alt"))
            sender = self._canonical(message.get("sender"), message.get("sender_alt"))
            chat_id = self._chat_id(db, address)
            from_me = int(bool(message.get("from_me")))
            name = _contact_name(message.get("name"))
            media = message.get("media") or {}
            text = "View once message. Open it on your phone." if message.get("view_once") else message["text"]
            # A wrong clock must not keep a chat on top for years.
            at = min(_whole(message.get("timestamp")), int(time.time()) + 86400)
            cursor = db.execute(
                "INSERT OR IGNORE INTO messages (chat_id, wa_id, sender, from_me, name, at, text, kind, "
                "mimetype, filename, size, raw) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, message["id"], sender, from_me, name, at, text, media.get("kind"),
                 media.get("mimetype"), _name(media.get("filename")), _whole(media.get("size")), media.get("raw")))
            if not cursor.rowcount:
                return
            db.execute("UPDATE chats SET last_at=MAX(last_at, ?), unread=unread+? WHERE id=?",
                       (at, int(not from_me and not history), chat_id))
            if name and not from_me:
                self._save_contact(db, sender or address, None, name)

        self._save_each(save, messages)

    def change_message(self, change: dict) -> None:
        with self._write() as db:
            chat = db.execute("SELECT id FROM chats WHERE address=?", (self._canonical(change["chat"]),)).fetchone()
            if not chat:
                return
            row = db.execute(
                "SELECT id, filename FROM messages WHERE chat_id=? AND wa_id=? AND sender=? AND from_me=?",
                (chat["id"], change["id"], self._canonical(change.get("sender")),
                 int(bool(change.get("from_me"))))).fetchone()
            if not row:
                return
            if change.get("deleted"):
                db.execute("UPDATE messages SET deleted=1, text='', kind=NULL, mimetype=NULL, filename=NULL, "
                           "size=NULL, raw=NULL WHERE id=?", (row["id"],))
                self._media_file(row).unlink(missing_ok=True)
            else:
                db.execute("UPDATE messages SET text=? WHERE id=? AND deleted=0", (change["text"], row["id"]))

    # Reading

    _CHAT = ("SELECT chats.*, contacts.name AS saved_name, contacts.notify FROM chats "
             "LEFT JOIN contacts ON contacts.address = chats.address ")

    @staticmethod
    def _chat_view(row: sqlite3.Row) -> dict:
        number = phone_number(row["address"])
        name = row["name"] or row["saved_name"]
        return {
            "id": row["id"],
            "name": name or row["notify"] or number or "Unknown contact",
            # The contact chose this name. It is not in the user's address book.
            "name_by_contact": bool(row["notify"] and not name),
            "number": number,
            "group": row["address"].endswith("@g.us"),
            "unread": row["unread"],
            "last_at": row["last_at"],
        }

    def chat(self, chat_id: int) -> dict:
        return self._chat_view(self._chat_row(chat_id))

    def _chat_row(self, chat_id: int) -> sqlite3.Row:
        rows = self._rows(self._CHAT + "WHERE chats.id=?", (chat_id,))
        if not rows:
            raise NotFound("This WhatsApp chat does not exist.")
        return rows[0]

    def chat_address(self, chat_id: int) -> str:
        return self._chat_row(chat_id)["address"]

    def chats(self, *, query: str = "", limit: int = 50) -> list[dict]:
        rows = self._rows(
            self._CHAT + "WHERE ?='' OR chats.name LIKE ? ESCAPE '\\' OR contacts.name LIKE ? ESCAPE '\\' "
            "OR contacts.notify LIKE ? ESCAPE '\\' OR chats.address LIKE ? ESCAPE '\\' "
            "ORDER BY last_at DESC, chats.id LIMIT ?",
            (query, *[_like(query)] * 3, _like(query.lstrip("+")), _limit(limit)))
        chats = [self._chat_view(row) for row in rows]
        for chat in chats:
            last = self._rows("SELECT text, kind, deleted FROM messages WHERE chat_id=? ORDER BY at DESC, id DESC "
                              "LIMIT 1", (chat["id"],))
            chat["preview"] = (last[0]["text"] or last[0]["kind"] or "")[:120] if last else ""
        return chats

    def _message_view(self, row: sqlite3.Row) -> dict:
        media = None
        if row["kind"]:
            media = {"kind": row["kind"], "mimetype": row["mimetype"], "filename": row["filename"],
                     "size": row["size"]}
        return {"id": row["id"], "chat_id": row["chat_id"], "from_me": bool(row["from_me"]),
                "sender": None if row["from_me"] else row["contact"] or row["name"] or phone_number(row["sender"]),
                "at": row["at"], "text": row["text"], "deleted": bool(row["deleted"]), "media": media}

    _MESSAGE = ("SELECT messages.*, contacts.name AS contact FROM messages "
                "LEFT JOIN contacts ON contacts.address = messages.sender ")

    def messages(self, chat_id: int, *, before: int | None = None, limit: int = 50) -> list[dict]:
        """A page of a chat, oldest first. ``before`` is the id of a loaded message."""
        self._chat_row(chat_id)
        where, values = "WHERE chat_id=?", [chat_id]
        if before is not None:
            anchor = self._message_row(before)
            where += " AND (at, messages.id) < (?, ?)"
            values += [anchor["at"], anchor["id"]]
        rows = self._rows(self._MESSAGE + where + " ORDER BY at DESC, messages.id DESC LIMIT ?",
                          (*values, _limit(limit)))
        return [self._message_view(row) for row in reversed(rows)]

    def _message_row(self, message_id: int) -> sqlite3.Row:
        rows = self._rows(self._MESSAGE + "WHERE messages.id=?", (message_id,))
        if not rows:
            raise NotFound("This WhatsApp message does not exist.")
        return rows[0]

    def message(self, message_id: int) -> dict:
        return self._message_view(self._message_row(message_id))

    def raw_media(self, message_id: int) -> str:
        raw = self._message_row(message_id)["raw"]
        if not raw:
            raise NotFound("This message has no attachment.")
        return raw

    def media_path(self, message_id: int) -> Path:
        return self._media_file(self._message_row(message_id))

    def _media_file(self, row: sqlite3.Row) -> Path:
        # Only a plain extension of the sender's file name reaches the disk.
        extension = re.search(r"\.[A-Za-z0-9]{1,8}$", row["filename"] or "")
        return self.directory / "media" / f"{row['id']}{extension[0].lower() if extension else ''}"

    def search(self, query: str, *, chat_id: int | None = None, limit: int = 50) -> list[dict]:
        if not query.strip():
            return []
        where, values = "WHERE (text LIKE ? ESCAPE '\\' OR filename LIKE ? ESCAPE '\\')", [_like(query)] * 2
        if chat_id is not None:
            self._chat_row(chat_id)
            where += " AND chat_id=?"
            values.append(chat_id)
        rows = self._rows(self._MESSAGE + where + " ORDER BY at DESC, messages.id DESC LIMIT ?",
                          (*values, _limit(limit)))
        return [{**self._message_view(row), "chat": self.chat(row["chat_id"])["name"]} for row in rows]

    def mark_read(self, chat_id: int) -> None:
        self._chat_row(chat_id)
        with self._write() as db:
            db.execute("UPDATE chats SET unread=0 WHERE id=?", (chat_id,))

    # Drafts

    def drafts(self, chat_id: int | None = None) -> list[dict]:
        rows = self._rows("SELECT * FROM drafts WHERE ? IS NULL OR chat_id=? ORDER BY updated_at DESC, id DESC",
                          (chat_id, chat_id))
        return [{"id": row["id"], "chat_id": row["chat_id"], "chat": self.chat(row["chat_id"])["name"],
                 "text": row["text"], "by_agent": bool(row["by_agent"])} for row in rows]

    def save_draft(self, chat_id: int, text: str, *, by_agent: bool) -> dict:
        self._chat_row(chat_id)
        text = check_text(text)
        with self._write() as db:
            draft_id = db.execute("INSERT INTO drafts (chat_id, text, by_agent, updated_at) VALUES (?, ?, ?, ?)",
                                  (chat_id, text, int(by_agent), int(time.time()))).lastrowid
        return next(draft for draft in self.drafts(chat_id) if draft["id"] == draft_id)

    def delete_draft(self, draft_id: int) -> None:
        with self._write() as db:
            if not db.execute("DELETE FROM drafts WHERE id=?", (draft_id,)).rowcount:
                raise NotFound("This draft does not exist.")


def check_text(text: str) -> str:
    if not isinstance(text, str) or not text.strip():
        raise WhatsAppError("Write a message first.")
    if len(text) > constants.WHATSAPP_MAX_TEXT_CHARS:
        raise WhatsAppError(f"A message can have at most {constants.WHATSAPP_MAX_TEXT_CHARS} characters.")
    return text
