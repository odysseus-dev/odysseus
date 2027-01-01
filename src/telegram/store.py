"""What the Telegram feature remembers, in one small file.

It holds the encrypted bot token, the position in Telegram's update list, and
which Telegram account belongs to which user. Link codes are kept as hashes.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import time
from dataclasses import dataclass

from core.atomic_io import atomic_write_json, store_transaction
from src import constants
from src.owner_identity import is_request_sentinel_owner, owner_key
from src.secret_storage import SecretStorageError, decrypt_strict, encrypt, is_encrypted
from src.telegram.errors import TelegramError

# After a week without updates Telegram restarts their numbers at a random
# value. An older position could then hide every new message.
_OFFSET_MAX_AGE = 6 * 24 * 3600

_transaction = store_transaction(lambda: constants.TELEGRAM_FILE)


@dataclass(frozen=True)
class Link:
    """One Telegram account that may talk to Odysseus as ``owner``."""

    telegram_id: str
    owner: str
    owner_created: float | None
    name: str
    linked_at: float
    session_id: str
    timezone: str


def require_owner(owner: str | None) -> str:
    """The normalized account name. Nobody and shared identities are refused."""
    key = owner_key(owner)
    if not key or is_request_sentinel_owner(key):
        raise TelegramError("Sign in to use Telegram.", status=401)
    return key


def _read() -> dict:
    try:
        with open(constants.TELEGRAM_FILE, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        raise TelegramError("The stored Telegram settings cannot be read.", status=500) from None
    if not isinstance(data, dict):
        raise TelegramError("The stored Telegram settings are damaged.", status=500)
    return data


def _write(data: dict) -> None:
    try:
        atomic_write_json(constants.TELEGRAM_FILE, data, indent=2, mode=0o600)
    except OSError:
        raise TelegramError("The Telegram settings cannot be saved.", status=500) from None


def _link(telegram_id: str, row: dict) -> Link:
    return Link(telegram_id=telegram_id, **{name: row.get(name) for name in Link.__annotations__ if name != "telegram_id"})


def settings() -> dict:
    """Whether the feature is on, and which bot it uses. Never the token."""
    data = _read()
    return {"enabled": data.get("enabled") is True, "has_token": bool(data.get("token")),
            "bot": (data.get("bot") or {}).get("username") or ""}


def token() -> str:
    """The bot token, or nothing. Text that is not encrypted is never used."""
    stored = _read().get("token") or ""
    if not stored:
        return ""
    if not is_encrypted(stored):
        raise TelegramError("The stored bot token cannot be used. Save it again.", kind="token")
    try:
        return decrypt_strict(stored, context="Telegram bot token")
    except SecretStorageError:
        raise TelegramError("The stored bot token cannot be decrypted. Save it again.", kind="token") from None


@_transaction
def save_bot(bot_token: str, bot_id: int, username: str) -> None:
    data = _read()
    if (data.get("bot") or {}).get("id") != bot_id:
        data.pop("offset", None)
        data.pop("codes", None)
    try:
        stored = encrypt(bot_token)
    except SecretStorageError:
        raise TelegramError("The bot token cannot be encrypted, so it was not saved.", status=500) from None
    data.update(token=stored, bot={"id": bot_id, "username": username})
    _write(data)


@_transaction
def set_enabled(enabled: bool) -> None:
    data = _read()
    if enabled and not data.get("token"):
        raise TelegramError("Add a bot token first.")
    _write({**data, "enabled": enabled})


@_transaction
def clear() -> None:
    """Forget the bot and every linked account."""
    _write({})


def offset() -> int | None:
    saved = _read().get("offset") or {}
    fresh = time.time() - float(saved.get("at") or 0) < _OFFSET_MAX_AGE
    return saved.get("next") if fresh else None


@_transaction
def advance(update_id: int) -> None:
    """Mark an update as handled. Done before answering, so no restart answers it twice."""
    data = _read()
    _write({**data, "offset": {"next": update_id + 1, "at": time.time()}})


def _hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


@_transaction
def create_code(owner: str, owner_created: float | None, timezone: str = "") -> tuple[str, float]:
    """A one-time code that links whoever sends it to the bot. It replaces an earlier one."""
    owner = require_owner(owner)
    data = _read()
    now = time.time()
    codes = {key: row for key, row in (data.get("codes") or {}).items()
             if row["expires"] > now and row["owner"] != owner}
    code = secrets.token_urlsafe(24)
    expires = now + constants.TELEGRAM_LINK_MINUTES * 60
    codes[_hash(code)] = {"owner": owner, "owner_created": owner_created, "timezone": timezone, "expires": expires}
    _write({**data, "codes": codes})
    return code, expires


@_transaction
def use_code(code: str, telegram_id: str, name: str) -> Link | None:
    """Link the sender to the account that made the code. A user has one Telegram account."""
    data = _read()
    codes = dict(data.get("codes") or {})
    row = codes.pop(_hash(code), None)
    if row is None:
        return None
    links = {key: link for key, link in (data.get("links") or {}).items() if link["owner"] != row["owner"]}
    valid = row["expires"] > time.time()
    if valid:
        links[telegram_id] = {"owner": row["owner"], "owner_created": row["owner_created"], "name": name,
                              "linked_at": time.time(), "session_id": "", "timezone": row["timezone"]}
        data["links"] = links
    _write({**data, "codes": codes})
    return _link(telegram_id, links[telegram_id]) if valid else None


def link_of(telegram_id: str) -> Link | None:
    row = (_read().get("links") or {}).get(telegram_id)
    return _link(telegram_id, row) if row else None


def link_for(owner: str) -> Link | None:
    return next((_link(key, row) for key, row in (_read().get("links") or {}).items() if row["owner"] == owner), None)


@_transaction
def set_session(link: Link, session_id: str) -> None:
    data = _read()
    row = (data.get("links") or {}).get(link.telegram_id)
    if row and row["owner"] == link.owner and row["linked_at"] == link.linked_at:
        row["session_id"] = session_id
        _write(data)


@_transaction
def remove_owner(owner: str) -> None:
    """Forget the link and the unused codes of one user."""
    data = _read()
    kept = {name: {key: row for key, row in (data.get(name) or {}).items() if row["owner"] != owner}
            for name in ("links", "codes")}
    if any(len(kept[name]) != len(data.get(name) or {}) for name in kept):
        _write({**data, **kept})


@_transaction
def rename_owner(old: str, new: str) -> None:
    data = _read()
    rows = [row for name in ("links", "codes") for row in (data.get(name) or {}).values() if row["owner"] == old]
    for row in rows:
        row["owner"] = new
    if rows:
        _write(data)
