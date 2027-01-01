"""WhatsApp accounts, one per user.

The caller passes the signed-in owner. Everything reachable from an ``Account``
belongs to that owner alone.
"""

from __future__ import annotations

import base64
import binascii
import logging
import mimetypes
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from src import constants
from src.owner_identity import auth_disabled
from src.settings import load_features
from src.whatsapp.bridge import BridgeProcess, node_command
from src.whatsapp.errors import WhatsAppError
from src.whatsapp.store import (
    Store, check_text, owner_directory, remove_owner_directory, require_owner, stored_owners,
)

logger = logging.getLogger(__name__)

# The bridge has given up in these states, so its process can end.
_FINAL_STATES = {"logged_out", "disconnected", "qr_expired", "replaced"}


_SIGN_IN_OFF = ("WhatsApp needs sign-in. It is not available while AUTH_ENABLED is false, because Odysseus "
                "cannot tell you apart from other programs on this server.")


def enabled() -> bool:
    """Without sign-in nothing proves that a request comes from the person, so the feature stays off."""
    return load_features().get("whatsapp") is True and not auth_disabled()


def read_upload(upload: dict) -> bytes:
    with open(upload["path"], "rb") as file:
        data = file.read(constants.WHATSAPP_MAX_FILE_BYTES + 1)
    if len(data) > constants.WHATSAPP_MAX_FILE_BYTES:
        raise WhatsAppError("This file is too large for WhatsApp.", status=413)
    return data


def upload_label(upload: dict) -> tuple[str, str]:
    """The file name and type the recipient gets."""
    name = Path(str(upload.get("name") or upload.get("original_name") or "file")).name
    return name, str(upload.get("mime") or "application/octet-stream").lower()


class Account:
    def __init__(self, owner: str):
        self.store = Store(owner)
        self._lock = threading.RLock()
        self._bridge: BridgeProcess | None = None
        self._state = "disconnected"
        self._qr: str | None = None
        self._closed = False

    def status(self) -> dict:
        with self._lock:
            return {"state": self._state, "qr": self._qr, "linked": self.store.linked(),
                    "account": {key: value for key, value in self.store.account().items() if key != "address"}}

    def connect(self) -> None:
        with self._lock:
            if self._closed or not enabled():
                raise WhatsAppError("WhatsApp is turned off.", status=403)
            if self._bridge:
                return
            login = self.store.load_auth()
            bridge = BridgeProcess(self._on_event, self._on_exit)
            self._bridge, self._state, self._qr = bridge, "connecting", None
            bridge.start()
            bridge.send({"id": 0, "command": "start", **login})

    def _on_event(self, bridge: BridgeProcess, event: dict) -> None:
        with self._lock:
            if self._bridge is not bridge:
                return
            kind = event.get("event")
            if kind == "auth":
                saved = False
                try:
                    self.store.save_auth(creds=event.get("creds"), keys=event.get("keys") or ())
                    saved = True
                finally:
                    bridge.send({"ack": event["seq"], "ok": saved})
            elif kind == "qr":
                self._state, self._qr = "qr", event["qr"]
            elif kind == "state":
                self._on_state(bridge, event)
            elif kind == "messages":
                self.store.save_messages(event["messages"], history=bool(event.get("history")))
            elif kind == "message_changed":
                self.store.change_message(event)
            elif kind == "chats":
                self.store.save_chats(event["chats"])
            elif kind == "contacts":
                self.store.save_contacts(event["contacts"])
            elif kind == "aliases":
                self.store.add_aliases(event["aliases"])

    def _on_state(self, bridge: BridgeProcess, event: dict) -> None:
        self._state, self._qr = event["state"], None
        if self._state == "connected":
            self.store.set_account(event.get("me") or {})
        if self._state in _FINAL_STATES:
            if self._state in {"logged_out", "disconnected"}:
                self.store.clear_auth()
            self._bridge = None
            threading.Thread(target=bridge.stop, daemon=True).start()

    def _on_exit(self, bridge: BridgeProcess) -> None:
        with self._lock:
            if self._bridge is bridge:
                self._bridge, self._state, self._qr = None, "failed", None

    def _connected(self) -> BridgeProcess:
        with self._lock:
            if not enabled():
                raise WhatsAppError("WhatsApp is turned off.", status=403)
            if not self._bridge or self._state != "connected":
                raise WhatsAppError("WhatsApp is not connected.", status=409)
            return self._bridge

    def send_text(self, chat_id: int, text: str) -> dict:
        text = check_text(text)
        address = self.store.chat_address(chat_id)
        return self._sent(self._connected().request("send_text", to=address, text=text))

    def send_file(self, chat_id: int, data: bytes, filename: str, mimetype: str, caption: str = "") -> dict:
        if caption:
            check_text(caption)
        if len(data) > constants.WHATSAPP_MAX_FILE_BYTES:
            raise WhatsAppError("This file is too large for WhatsApp.", status=413)
        address = self.store.chat_address(chat_id)
        family = mimetype.split("/", 1)[0]
        kind = family if family in {"image", "video", "audio"} and mimetype != "image/svg+xml" else "document"
        if kind == "audio" and caption:
            kind = "document"  # WhatsApp has no caption on audio, and would drop the text.
        return self._sent(self._connected().request(
            "send_media", timeout=180, to=address, kind=kind, mimetype=mimetype, filename=filename,
            caption=caption, data=base64.b64encode(data).decode("ascii")))

    def send_upload(self, chat_id: int, upload: dict, caption: str = "") -> dict:
        """Send a file that the upload checks already gave to this owner."""
        data = read_upload(upload)
        return self.send_file(chat_id, data, *upload_label(upload), caption)

    def _sent(self, result: dict) -> dict:
        message = result.get("message") or {}
        # The same message can arrive as an event first, so it is saved only once.
        if "chat" in message:
            self.store.save_messages([message])
        return {"sent": True}

    def media(self, message_id: int) -> tuple[Path, dict]:
        """The attachment of one message, downloaded the first time it is opened."""
        info = self.store.message(message_id)["media"]
        raw = self.store.raw_media(message_id)
        path = self.store.media_path(message_id)
        if not path.is_file():
            limit = constants.WHATSAPP_MAX_FILE_BYTES
            answer = self._connected().request("download", timeout=180, raw=raw, limit=limit)
            try:
                data = base64.b64decode(answer["data"], validate=True)
            except (KeyError, binascii.Error) as exc:
                raise WhatsAppError("WhatsApp could not download this file.", status=502) from exc
            path.parent.mkdir(mode=0o700, exist_ok=True)
            partial = path.with_name(path.name + ".part")
            partial.write_bytes(data)
            partial.chmod(0o600)
            partial.replace(path)
        mimetype = str(info["mimetype"] or "application/octet-stream").split(";", 1)[0].strip().lower()
        name = info["filename"] or f"whatsapp-{message_id}{mimetypes.guess_extension(mimetype) or ''}"
        return path, {**info, "mimetype": mimetype, "filename": name}

    def unlink(self) -> None:
        """Ask WhatsApp to remove Odysseus from the phone's linked devices."""
        with self._lock:
            bridge = self._bridge if self._state == "connected" else None
        if bridge:
            try:
                bridge.request("logout", timeout=5)
            except WhatsAppError:
                logger.warning("WhatsApp did not confirm the logout; removing the local login")

    def stop(self) -> None:
        with self._lock:
            bridge, self._bridge = self._bridge, None
            self._state, self._qr = "disconnected", None
        if bridge:
            bridge.stop()

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.stop()
        self.store.close()


def whatsapp_owner_check(auth_manager) -> Callable[[str], bool]:
    """Whether stored data belongs to an account that can still sign in."""
    return lambda owner: owner in auth_manager.users


class WhatsAppService:
    def __init__(self):
        self._lock = threading.Condition(threading.RLock())
        self._accounts: dict[str, Account] = {}
        self._busy: set[str] = set()

    @contextmanager
    def _taken(self, *owners: str):
        """Take accounts out of use while their files go away or move.

        The open window keeps asking for its account. Opening the database again
        here would leave files behind or keep a deleted one readable.
        """
        with self._lock:
            self._lock.wait_for(lambda: self._busy.isdisjoint(owners))
            self._busy.update(owners)
            accounts = [self._accounts.pop(owner, None) for owner in owners]
        try:
            yield accounts
        finally:
            with self._lock:
                self._busy.difference_update(owners)
                self._lock.notify_all()

    def account(self, owner: str | None) -> Account:
        owner = require_owner(owner)
        if auth_disabled():
            raise WhatsAppError(_SIGN_IN_OFF, status=403)
        if not enabled():
            raise WhatsAppError("WhatsApp is turned off. An administrator can turn it on in Settings.", status=403)
        with self._lock:
            if owner in self._busy:
                raise WhatsAppError("WhatsApp is being disconnected. Try again in a moment.", status=409)
            if owner not in self._accounts:
                self._accounts[owner] = Account(owner)
            return self._accounts[owner]

    def status(self, owner: str | None) -> dict:
        if auth_disabled():
            return {"state": "disconnected", "qr": None, "linked": False, "account": {}, "problem": _SIGN_IN_OFF}
        account = self.account(owner)
        problem = None
        try:
            node_command()
        except WhatsAppError as exc:
            problem = str(exc)
        return {**account.status(), "problem": problem}

    def remove(self, owner: str, *, unlink: bool = True) -> None:
        """Log out and delete everything stored for this owner. Works while the feature is off."""
        owner = require_owner(owner)
        with self._taken(owner) as (account,):
            if account:
                if unlink:
                    account.unlink()
                account.close()
            remove_owner_directory(owner)

    def rename(self, old: str, new: str) -> None:
        old, new = require_owner(old), require_owner(new)
        if old == new or not owner_directory(old).exists():
            return
        with self._taken(old, new) as accounts:
            for account in filter(None, accounts):
                account.close()
            remove_owner_directory(new)
            store = Store(old)
            linked = store.linked()
            store.rename_owner(new)
            store.close()
            owner_directory(old).rename(owner_directory(new))
        if linked and enabled():
            self.account(new).connect()

    def resume(self, is_known_owner: Callable[[str], bool]) -> None:
        """Reconnect linked accounts after a restart. Nothing starts while the feature is off."""
        if not enabled():
            return
        for owner in stored_owners():
            if not is_known_owner(owner):
                continue
            try:
                account = self.account(owner)
                if account.store.linked():
                    account.connect()
            except Exception as exc:
                logger.warning("A WhatsApp account could not reconnect: %s", type(exc).__name__)

    def stop_all(self) -> None:
        with self._lock:
            accounts, self._accounts = list(self._accounts.values()), {}
        for account in accounts:
            account.close()


service = WhatsAppService()
