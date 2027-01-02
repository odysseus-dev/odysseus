"""
contacts_routes.py

CardDAV contacts integration. Reads from local Radicale, supports
search and adding new contacts.
"""

import asyncio
import re
import logging
import threading
import uuid
import json
import csv
import io
import os
import inspect
import quopri
import httpx
from pathlib import Path
from datetime import datetime
from urllib.parse import urljoin, urlparse, urlunparse

from core.log_safety import redact_url
from fastapi import APIRouter, Query, Depends, Request, Response, HTTPException
from typing import List, Dict, Optional

from core.middleware import require_admin
from src.auth_helpers import effective_user
from src.url_safety import check_outbound_url

logger = logging.getLogger(__name__)

from src.constants import DATA_DIR as _DATA_DIR, SETTINGS_FILE as _SETTINGS_FILE, CONTACTS_FILE as _CONTACTS_FILE
DATA_DIR = Path(_DATA_DIR)
SETTINGS_FILE = Path(_SETTINGS_FILE)
LOCAL_CONTACTS_FILE = Path(_CONTACTS_FILE)


def _load_settings():
    from core.optional_json import read_optional_json
    return read_optional_json(SETTINGS_FILE, store="settings")


def _save_settings(settings):
    from core.optional_json import write_optional_json
    write_optional_json(SETTINGS_FILE, settings, store="settings", indent=2)


def _get_carddav_config():
    import os
    settings = _load_settings()
    password = settings.get("carddav_password", os.environ.get("CARDDAV_PASSWORD", ""))
    if password and "carddav_password" in settings:
        from src.secret_storage import decrypt
        password = decrypt(password)
    return {
        "url": settings.get("carddav_url", os.environ.get("CARDDAV_URL", "")),
        "username": settings.get("carddav_username", os.environ.get("CARDDAV_USERNAME", "")),
        "password": password,
    }


def _carddav_configured(cfg: Optional[Dict] = None) -> bool:
    cfg = cfg or _get_carddav_config()
    return bool((cfg.get("url") or "").strip())


def _validate_carddav_url(url: str) -> str:
    cleaned = (url if isinstance(url, str) else "").strip().rstrip("/")
    ok, reason = check_outbound_url(
        cleaned,
        block_private=os.getenv("CARDDAV_BLOCK_PRIVATE_IPS", "false").lower() == "true",
    )
    if not ok:
        raise ValueError(f"Rejected CardDAV URL: {reason}")
    return cleaned


def _carddav_base_url(cfg: Dict) -> str:
    return _validate_carddav_url(cfg.get("url") or "")


def _normalize_contact(contact: Dict) -> Dict:
    emails = []
    for e in contact.get("emails") or ([] if not contact.get("email") else [contact.get("email")]):
        e = str(e or "").strip()
        if e and e not in emails:
            emails.append(e)
    phones = []
    for p in contact.get("phones") or ([] if not contact.get("phone") else [contact.get("phone")]):
        p = str(p or "").strip()
        if p and p not in phones:
            phones.append(p)
    name = str(contact.get("name") or "").strip()
    if not name and emails:
        name = emails[0].split("@")[0]
    address = str(contact.get("address") or "").strip()
    out = {
        "uid": str(contact.get("uid") or uuid.uuid4()),
        "name": name,
        "emails": emails,
        "phones": phones,
        "address": address,
    }
    owner = str(contact.get("owner") or "").strip()
    if owner:
        out["owner"] = owner
    return out


def _contact_visible_to_owner(contact: Dict, owner: Optional[str]) -> bool:
    owner = str(owner or "").strip()
    row_owner = str(contact.get("owner") or "").strip()
    if owner:
        if row_owner:
            return row_owner == owner
        return not owner.startswith("sft_")
    return True


def _load_local_contacts(owner: Optional[str] = None) -> List[Dict]:
    try:
        if not LOCAL_CONTACTS_FILE.exists():
            return []
        data = json.loads(LOCAL_CONTACTS_FILE.read_text(encoding="utf-8"))
        rows = data.get("contacts", data) if isinstance(data, dict) else data
        contacts = [_normalize_contact(c) for c in (rows or []) if isinstance(c, dict)]
        return [c for c in contacts if _contact_visible_to_owner(c, owner)]
    except Exception as e:
        logger.error(f"Failed to load local contacts: {e}")
        return []


def _save_local_contacts(contacts: List[Dict]) -> None:
    from core.atomic_io import atomic_write_json
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    atomic_write_json(str(LOCAL_CONTACTS_FILE), {"contacts": [_normalize_contact(c) for c in contacts]}, indent=2)
    _contact_cache["contacts"] = [_normalize_contact(c) for c in contacts]
    _contact_cache["by_owner"] = {}
    _contact_cache["fetched_at"] = datetime.utcnow()
    _contact_cache["failed_at"] = None


# ── vCard parsing ──

def _vunesc(value: str) -> str:
    """Reverse _vesc() — turn escaped vCard text back into the raw value.
    Order matters: handle \\n/\\, /\\; first, backslash-unescape last."""
    if not value:
        return value
    out = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in (",", ";", "\\"):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _split_vcard_unescaped(raw: str, sep: str = ";") -> List[str]:
    """Split a structured vCard value on unescaped separators."""
    parts = []
    buf = []
    i = 0
    while i < len(raw):
        ch = raw[i]
        if ch == "\\" and i + 1 < len(raw):
            buf.append(ch)
            buf.append(raw[i + 1])
            i += 2
        elif ch == sep:
            parts.append("".join(buf))
            buf = []
            i += 1
        else:
            buf.append(ch)
            i += 1
    parts.append("".join(buf))
    return parts


# A vCard 2.1 property marked as quoted-printable, with the lines its value
# continues on: there a trailing "=" joins lines instead of a leading space.
_QP_PROPERTY_RE = re.compile(
    r"^([^:\n]*;(?:ENCODING=)?QUOTED-PRINTABLE(?:;[^:\n]*)?:)((?:.*=\r?\n)*.*)$",
    re.IGNORECASE | re.MULTILINE,
)


def _decode_quoted_printable(text: str) -> str:
    """Turn quoted-printable values into plain vCard text on one line.

    Android and other phones export names and addresses this way in vCard 2.1.
    Each ";" component is decoded on its own and escaped again, so an encoded
    separator or line break stays part of the value."""
    def decode(match: re.Match) -> str:
        params, value = match.groups()
        charset = re.search(r";CHARSET=\"?([\w.-]+)", params, re.IGNORECASE)
        parts = []
        for part in _split_vcard_unescaped(value):
            try:
                codec = charset.group(1) if charset else "utf-8"
                decoded = quopri.decodestring(part.encode(codec)).decode(codec)
            except (LookupError, UnicodeError):
                decoded = quopri.decodestring(part.encode("utf-8")).decode("utf-8", "replace")
            parts.append(_vesc(_vunesc(decoded)))
        return params + ";".join(parts)

    return _QP_PROPERTY_RE.sub(decode, text)


def _parse_vcards(text: str) -> List[Dict]:
    """Parse a stream of vCards into dicts with name, email, phone."""
    # Unfold RFC 6350 3.2 line folding first: a CRLF/LF followed by a single
    # space or tab is a continuation of the previous logical line. Real
    # CardDAV servers (Radicale, iCloud, Apple/Google) fold long EMAIL / FN /
    # PHOTO lines, and splitting on raw newlines without unfolding dropped the
    # continuation (e.g. "...@example\n .com" lost the ".com"), truncating the
    # email/name.
    text = _decode_quoted_printable(text or "")
    text = re.sub(r"\r\n[ \t]", "", text)
    text = re.sub(r"\n[ \t]", "", text)
    contacts = []
    for block in re.split(r"BEGIN:VCARD", text):
        if not block.strip():
            continue
        contact = {"name": "", "emails": [], "phones": [], "uid": "", "address": ""}
        for line in block.split("\n"):
            line = line.strip()
            # Strip an optional RFC 6350 group prefix (e.g. "item1.EMAIL;...")
            # that Apple Contacts / iCloud / many CardDAV servers emit by
            # default — without this the property-name checks below miss those
            # lines and silently drop the email / phone. The group token only
            # precedes the property name, so it is safe to strip for matching
            # and value extraction, and a no-op for non-grouped lines.
            name_part = re.sub(r"^[A-Za-z0-9-]+\.", "", line, count=1)
            if name_part.startswith("FN:") or name_part.startswith("FN;"):
                contact["name"] = _vunesc(name_part.split(":", 1)[1]) if ":" in name_part else ""
            elif name_part.startswith("EMAIL"):
                # Handle EMAIL:foo@bar OR EMAIL;TYPE=...:foo@bar OR EMAIL;PREF=1:foo@bar
                if ":" in name_part:
                    email_addr = _vunesc(name_part.split(":", 1)[1])
                    if email_addr and email_addr not in contact["emails"]:
                        contact["emails"].append(email_addr)
            elif name_part.startswith("TEL"):
                if ":" in name_part:
                    phone = _vunesc(name_part.split(":", 1)[1])
                    if phone and phone not in contact["phones"]:
                        contact["phones"].append(phone)
            elif name_part.startswith("ADR"):
                # vCard ADR is 7 semicolon-separated components:
                # post-office-box;extended-address;street;locality;region;postal-code;country.
                # Recover a human-readable string by joining non-empty
                # components with ", ".
                if ":" in name_part:
                    raw = name_part.split(":", 1)[1]
                    parts = [_vunesc(p).strip() for p in _split_vcard_unescaped(raw, ";")]
                    contact["address"] = ", ".join(p for p in parts if p)
            elif name_part.startswith("UID:"):
                contact["uid"] = _vunesc(name_part[4:])
        if contact["name"] or contact["emails"]:
            contacts.append(contact)
    return contacts


def _vesc(value: str) -> str:
    """Escape a vCard property VALUE per RFC 6350 §3.4: backslash, comma,
    semicolon, and newlines. Without this, a name like 'Sekisui House,Ltd'
    or any value containing a newline produces a malformed vCard (broken
    N/FN fields) or could inject arbitrary properties."""
    return (
        (value or "")
        .replace("\\", "\\\\")
        .replace("\n", "\\n")
        .replace("\r", "")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _build_vcard(name: str, email: str, uid: Optional[str] = None,
                 emails: Optional[List[str]] = None,
                 phones: Optional[List[str]] = None,
                 address: Optional[str] = None) -> str:
    """Build a vCard 3.0 entry. Accepts either a single `email` (legacy callers)
    or full `emails`/`phones` lists (edit path). All values are RFC-escaped."""
    if not uid:
        uid = str(uuid.uuid4())
    # Normalize email lists — `email` arg is a convenience for single-email
    # creation; `emails` (if given) is authoritative.
    email_list = [e.strip() for e in (emails if emails is not None else ([email] if email else [])) if e and e.strip()]
    phone_list = [p.strip() for p in (phones or []) if p and p.strip()]
    # Try to split name into first/last
    parts = name.strip().split()
    if len(parts) >= 2:
        first = parts[0]
        last = " ".join(parts[1:])
    else:
        first = name
        last = ""
    # N field is structured (5 components separated by ';') — escape each
    # component individually so a comma in the name doesn't split it.
    n_field = f"{_vesc(last)};{_vesc(first)};;;"
    lines = [
        "BEGIN:VCARD",
        # iOS Contacts imports vCard 3.0 most reliably; 4.0 is accepted by
        # newer phones but some importers stop after the first card.
        "VERSION:3.0",
        f"UID:{_vesc(uid)}",
        f"FN:{_vesc(name)}",
        f"N:{n_field}",
    ]
    for em in email_list:
        lines.append(f"EMAIL;TYPE=INTERNET:{_vesc(em)}")
    for ph in phone_list:
        lines.append(f"TEL;TYPE=CELL:{_vesc(ph)}")
    # Address: stuff the whole human-readable string into the street
    # component of ADR. vCard ADR has 7 semicolon-separated components:
    # post-office-box;extended-address;street;locality;region;postal-code;country.
    addr = (address or "").strip()
    if addr:
        lines.append(f"ADR:;;{_vesc(addr)};;;;")
    lines.append("END:VCARD")
    return "\r\n".join(lines) + "\r\n"


# ── In-memory cache ──

_CONTACT_CACHE_TTL_SECONDS = 60
_CONTACT_FAILURE_BACKOFF_SECONDS = 120
_CONTACT_EXPORT_WAIT_TIMEOUT_SECONDS = 15.0
_CONTACT_EXPORT_RETRY_AFTER_SECONDS = 5
_CARDDAV_TIMEOUT = httpx.Timeout(5.0, connect=2.0)


class _ContactsExportUnavailableError(RuntimeError):
    """Raised when CardDAV contacts cannot be loaded freshly for an export."""

# CardDAV can be unavailable for a while. Keep the UI responsive by serving
# the last known result (or an empty list on first use) while a single worker
# attempts a refresh in the background.
_contact_cache = {
    "contacts": [],
    "fetched_at": None,
    "failed_at": None,
    "by_owner": {},
}
_contact_fetch_lock = threading.Lock()


def _cached_contacts(owner_key: str) -> List[Dict]:
    cached = (_contact_cache.get("by_owner") or {}).get(owner_key) or {}
    if owner_key and cached:
        return cached.get("contacts") or []
    return _contact_cache.get("contacts") or []


def _mark_contact_fetch_failure(owner_key: str) -> List[Dict]:
    now = datetime.utcnow()
    stale_contacts = _cached_contacts(owner_key)
    _contact_cache["failed_at"] = now
    if owner_key:
        _contact_cache.setdefault("by_owner", {})[owner_key] = {
            "contacts": stale_contacts,
            "fetched_at": now,
        }
    else:
        _contact_cache["fetched_at"] = now
    return stale_contacts


def _contact_sync_status() -> Dict[str, str]:
    """Return a safe, user-facing summary for contact autocomplete clients."""
    if not _carddav_configured():
        return {"state": "local", "message": "No contact sync is configured."}
    if _contact_fetch_lock.locked():
        return {"state": "syncing", "message": "Syncing contacts..."}
    failed_at = _contact_cache.get("failed_at")
    if failed_at:
        age = (datetime.utcnow() - failed_at).total_seconds()
        if age < _CONTACT_FAILURE_BACKOFF_SECONDS:
            return {
                "state": "unavailable",
                "message": "Contacts sync is unavailable. Try again later.",
            }
    return {"state": "ready", "message": ""}


def _abs_url(href: str) -> str:
    """Combine a multistatus <href> (an absolute path like
    /user/contacts/x.vcf) with the configured CardDAV server origin so we
    get a fully-qualified URL to PUT/DELETE. Absolute hrefs are accepted only
    for the configured origin; a cross-origin href is treated as a path on the
    configured server so a malicious CardDAV response cannot redirect later
    writes/deletes to cloud metadata or another host."""
    cfg = _get_carddav_config()
    base = _carddav_base_url(cfg)
    base_p = urlparse(base)
    joined = urljoin(base.rstrip("/") + "/", href or "")
    joined_p = urlparse(joined)
    if (joined_p.scheme, joined_p.netloc) != (base_p.scheme, base_p.netloc):
        joined = urlunparse((base_p.scheme, base_p.netloc, joined_p.path or "/", "", joined_p.query, ""))
    return _validate_carddav_url(joined)


# CardDAV REPORT body — pull every card's etag + raw vCard in ONE request,
# alongside the resource href. Lets us map each contact's UID to the real
# server resource path (which is NOT always <uid>.vcf for contacts created
# by other clients).
_ADDRESSBOOK_QUERY = (
    '<?xml version="1.0" encoding="utf-8"?>'
    '<C:addressbook-query xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:carddav">'
    '<D:prop><D:getetag/><C:address-data/></D:prop>'
    '<C:filter/>'
    '</C:addressbook-query>'
)


def _carddav_block_private() -> bool:
    return os.getenv("CARDDAV_BLOCK_PRIVATE_IPS", "false").lower() == "true"


def _fetch_via_report(cfg, auth):
    """Try a CardDAV REPORT addressbook-query — returns contacts WITH an
    `href` field, or None if the server doesn't support it / errors."""
    from defusedxml import ElementTree as ET
    from src.url_safety import safe_httpx_request
    try:
        r = safe_httpx_request(
            "REPORT",
            cfg["url"],
            block_private=_carddav_block_private(),
            follow_redirects=False,
            httpx_module=httpx,
            content=_ADDRESSBOOK_QUERY.encode("utf-8"),
            headers={"Content-Type": "application/xml; charset=utf-8", "Depth": "1"},
            auth=auth,
            timeout=_CARDDAV_TIMEOUT,
        )
        if r.status_code not in (207, 200):
            return None
        root = ET.fromstring(r.text)
        ns = {"D": "DAV:", "C": "urn:ietf:params:xml:ns:carddav"}
        out = []
        for resp in root.findall("D:response", ns):
            href_el = resp.find("D:href", ns)
            data_el = resp.find(".//C:address-data", ns)
            if href_el is None or data_el is None or not (data_el.text or "").strip():
                continue
            parsed = _parse_vcards(data_el.text)
            if not parsed:
                continue
            c = parsed[0]
            c["href"] = href_el.text.strip()
            out.append(c)
        # If the REPORT parsed to ZERO contacts, don't trust it — some
        # CardDAV servers treat an empty <filter/> as "match nothing" and
        # return a valid-but-empty 207. Return None so the caller falls
        # back to the plain GET (which lists everything). A genuinely empty
        # address book just costs one extra GET that also returns nothing.
        if not out:
            return None
        return out
    except Exception as e:
        logger.warning(f"CardDAV REPORT failed, falling back to GET: {e}")
        return None


def _fetch_contacts(force=False, owner: Optional[str] = None):
    """Fetch all contacts. Uses CardDAV when configured, otherwise local JSON."""
    owner_key = str(owner or "").strip()
    by_owner = _contact_cache.setdefault("by_owner", {})
    if owner_key and not force and owner_key in by_owner:
        cached = by_owner.get(owner_key) or {}
        fetched_at = cached.get("fetched_at")
        if fetched_at:
            age = (datetime.utcnow() - fetched_at).total_seconds()
            if age < _CONTACT_CACHE_TTL_SECONDS:
                return cached.get("contacts") or []

    # SFT users must not see the operator's personal/CardDAV contact book,
    # including during the two-minute backoff after a CardDAV failure.
    if owner_key.startswith("sft_"):
        contacts = _load_local_contacts(owner_key)
        by_owner[owner_key] = {"contacts": contacts, "fetched_at": datetime.utcnow()}
        return contacts

    if not owner_key and not force and _contact_cache["fetched_at"]:
        age = (datetime.utcnow() - _contact_cache["fetched_at"]).total_seconds()
        if age < _CONTACT_CACHE_TTL_SECONDS:
            return _contact_cache["contacts"]

    failed_at = _contact_cache.get("failed_at")
    if not force and failed_at:
        failure_age = (datetime.utcnow() - failed_at).total_seconds()
        if failure_age < _CONTACT_FAILURE_BACKOFF_SECONDS:
            return _cached_contacts(owner_key)

    cfg = _get_carddav_config()
    if not _carddav_configured(cfg):
        contacts = _load_local_contacts(owner_key or None)
        if owner_key:
            by_owner[owner_key] = {"contacts": contacts, "fetched_at": datetime.utcnow()}
        else:
            _contact_cache["contacts"] = contacts
            _contact_cache["fetched_at"] = datetime.utcnow()
        return contacts

    # Do not let a burst of typeahead requests start parallel CardDAV timeouts.
    # A caller that arrives during a refresh gets the most recent cache instead.
    if not _contact_fetch_lock.acquire(blocking=False):
        return _cached_contacts(owner_key)

    try:
        cfg["url"] = _carddav_base_url(cfg)
        auth = None
        if cfg["username"]:
            auth = (cfg["username"], cfg["password"])
        # Preferred path: REPORT gives us hrefs for reliable edit/delete.
        contacts = _fetch_via_report(cfg, auth)
        if contacts is None:
            # Fallback: plain GET, concatenated vCards, no hrefs.
            from src.url_safety import safe_httpx_request
            r = safe_httpx_request(
                "GET",
                cfg["url"],
                block_private=_carddav_block_private(),
                follow_redirects=False,
                httpx_module=httpx,
                auth=auth,
                timeout=_CARDDAV_TIMEOUT,
            )
            if r.status_code != 200:
                logger.warning(f"CardDAV returned {r.status_code}")
                return _mark_contact_fetch_failure(owner_key)
            contacts = _parse_vcards(r.text)
        fetched_at = datetime.utcnow()
        _contact_cache["contacts"] = contacts
        _contact_cache["fetched_at"] = fetched_at
        _contact_cache["failed_at"] = None
        if owner_key:
            by_owner[owner_key] = {"contacts": contacts, "fetched_at": fetched_at}
        return contacts
    except Exception as e:
        logger.error(f"Failed to fetch contacts: {e}")
        return _mark_contact_fetch_failure(owner_key)
    finally:
        _contact_fetch_lock.release()


def _fetch_contacts_for_export(owner: Optional[str] = None) -> List[Dict]:
    """Load a complete, fresh contact list for export.

    Local contacts and sft_* users read directly from local storage. When
    CardDAV is configured, wait for any running load to finish, read CardDAV
    settings after the wait, and load fresh contacts from CardDAV. Raises
    _ContactsExportUnavailableError on wait timeout or CardDAV failure so
    exports never return HTTP 200 with stale or missing contacts.
    """
    owner_key = str(owner or "").strip()
    by_owner = _contact_cache.setdefault("by_owner", {})
    if owner_key.startswith("sft_"):
        contacts = _load_local_contacts(owner_key)
        by_owner[owner_key] = {"contacts": contacts, "fetched_at": datetime.utcnow()}
        return contacts

    if not _carddav_configured():
        contacts = _load_local_contacts(owner_key or None)
        if owner_key:
            by_owner[owner_key] = {"contacts": contacts, "fetched_at": datetime.utcnow()}
        else:
            _contact_cache["contacts"] = contacts
            _contact_cache["fetched_at"] = datetime.utcnow()
        return contacts

    if not _contact_fetch_lock.acquire(timeout=_CONTACT_EXPORT_WAIT_TIMEOUT_SECONDS):
        raise _ContactsExportUnavailableError("Contacts sync is busy; please retry.")

    try:
        cfg = _get_carddav_config()
        if not _carddav_configured(cfg):
            contacts = _load_local_contacts(owner_key or None)
            if owner_key:
                by_owner[owner_key] = {"contacts": contacts, "fetched_at": datetime.utcnow()}
            else:
                _contact_cache["contacts"] = contacts
                _contact_cache["fetched_at"] = datetime.utcnow()
            return contacts

        cfg["url"] = _carddav_base_url(cfg)
        auth = (cfg["username"], cfg["password"]) if cfg["username"] else None
        contacts = _fetch_via_report(cfg, auth)
        if contacts is None:
            from src.url_safety import safe_httpx_request
            r = safe_httpx_request(
                "GET",
                cfg["url"],
                block_private=_carddav_block_private(),
                follow_redirects=False,
                httpx_module=httpx,
                auth=auth,
                timeout=_CARDDAV_TIMEOUT,
            )
            if r.status_code != 200:
                logger.warning(f"CardDAV export fetch returned {r.status_code}")
                _mark_contact_fetch_failure(owner_key)
                raise _ContactsExportUnavailableError("Contacts sync is unavailable; please retry.")
            contacts = _parse_vcards(r.text)
        fetched_at = datetime.utcnow()
        _contact_cache["contacts"] = contacts
        _contact_cache["fetched_at"] = fetched_at
        _contact_cache["failed_at"] = None
        if owner_key:
            by_owner[owner_key] = {"contacts": contacts, "fetched_at": fetched_at}
        return contacts
    except _ContactsExportUnavailableError:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch contacts for export: {e}")
        _mark_contact_fetch_failure(owner_key)
        raise _ContactsExportUnavailableError("Contacts sync is unavailable; please retry.") from e
    finally:
        _contact_fetch_lock.release()


def _resolve_resource_url(uid: str) -> str:
    """Map a contact UID to its real CardDAV resource URL. Uses the href
    captured during fetch when available (handles contacts whose filename
    != UID); falls back to the <uid>.vcf guess for app-created contacts or
    when no href is known."""
    def _lookup():
        for c in _contact_cache.get("contacts", []):
            if c.get("uid") == uid and c.get("href"):
                return _abs_url(c["href"])
        return None
    found = _lookup()
    if found:
        return found
    # Not in cache (or no href) — refresh once and retry before guessing.
    try:
        _fetch_contacts(force=True)
    except Exception:
        pass
    return _lookup() or _vcard_url(uid)


def _create_contact(name: str, email: str = "", address: str = "", phones: Optional[List[str]] = None, owner: Optional[str] = None) -> bool:
    """Add a new contact via CardDAV or local contacts."""
    email = (email or "").strip()
    phone_list = [str(p or "").strip() for p in (phones or []) if str(p or "").strip()]
    cfg = _get_carddav_config()
    owner_key = str(owner or "").strip()
    if owner_key.startswith("sft_") or not _carddav_configured(cfg):
        contacts = _load_local_contacts()
        email_l = email.lower()
        for c in contacts:
            if owner_key and not _contact_visible_to_owner(c, owner_key):
                continue
            if email_l and email_l in [e.lower() for e in c.get("emails", [])]:
                return True
            if phone_list and any(p in (c.get("phones") or []) for p in phone_list):
                return True
        row = {
            "name": name,
            "emails": [email] if email else [],
            "phones": phone_list,
            "address": address,
        }
        if owner_key:
            row["owner"] = owner_key
        contacts.append(_normalize_contact(row))
        _save_local_contacts(contacts)
        return True

    contact_uid = str(uuid.uuid4())
    vcard = _build_vcard(name, email, contact_uid, address=address, phones=phone_list)
    try:
        url = _carddav_base_url(cfg) + "/" + contact_uid + ".vcf"
        auth = None
        if cfg["username"]:
            auth = (cfg["username"], cfg["password"])
        from src.url_safety import safe_httpx_request
        r = safe_httpx_request(
            "PUT",
            url,
            block_private=_carddav_block_private(),
            follow_redirects=False,
            httpx_module=httpx,
            content=vcard.encode("utf-8"),
            headers={"Content-Type": "text/vcard; charset=utf-8"},
            auth=auth,
            timeout=10,
        )
        if r.status_code in (200, 201, 204):
            # Invalidate cache
            _contact_cache["fetched_at"] = None
            return True
        logger.warning(f"CardDAV PUT returned {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        logger.error(f"Failed to create contact: {e}")
        return False


def _vcard_url(uid: str) -> str:
    """The CardDAV resource URL for a given contact UID. The uid is URL-
    encoded so a value containing '/', '..' or other path chars can't
    escape the collection and target an arbitrary CardDAV resource."""
    from urllib.parse import quote
    cfg = _get_carddav_config()
    return _carddav_base_url(cfg) + "/" + quote(uid, safe="") + ".vcf"


def _import_vcards(text: str) -> Dict:
    """Import a (possibly multi-card) .vcf blob. Each card is PUT to the
    CardDAV server PRESERVING its full original content (ADR/ORG/photo/
    etc.) — we don't rebuild it, just ensure it has VERSION + UID and
    normalize line endings. Returns {imported, failed, total}."""
    from urllib.parse import quote
    cfg = _get_carddav_config()
    if not cfg.get("url"):
        parsed = _parse_vcards(text)
        contacts = _load_local_contacts()
        existing = {
            e.lower()
            for c in contacts
            for e in (c.get("emails") or [])
            if e
        }
        imported = 0
        for c in parsed:
            emails = [e for e in (c.get("emails") or []) if e]
            if emails and any(e.lower() in existing for e in emails):
                continue
            contacts.append(_normalize_contact(c))
            for e in emails:
                existing.add(e.lower())
            imported += 1
        if imported:
            _save_local_contacts(contacts)
        return {"imported": imported, "failed": 0, "total": len(parsed)}
    try:
        base_url = _carddav_base_url(cfg)
    except ValueError as e:
        logger.warning("CardDAV import URL rejected: %s", e)
        return {"imported": 0, "failed": 0, "total": 0, "error": "Invalid CardDAV URL configuration"}
    auth = (cfg["username"], cfg["password"]) if cfg["username"] else None
    # Split into individual cards. re.split drops the BEGIN line, so we
    # re-add it. Normalize CRLF.
    raw = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = []
    for chunk in raw.split("BEGIN:VCARD"):
        chunk = chunk.strip()
        if not chunk:
            continue
        # Trim anything after END:VCARD (defensive).
        end = chunk.upper().find("END:VCARD")
        body = chunk[: end + len("END:VCARD")] if end != -1 else chunk
        blocks.append("BEGIN:VCARD\n" + body)
    imported = 0
    failed = 0
    for block in blocks:
        # Extract or assign a UID.
        m = re.search(r"^UID:(.+)$", block, re.MULTILINE)
        uid = (m.group(1).strip() if m else "") or str(uuid.uuid4())
        if not m:
            # Inject a UID right after the VERSION line (or after BEGIN).
            if re.search(r"^VERSION:", block, re.MULTILINE):
                block = re.sub(r"(^VERSION:.*$)", r"\1\nUID:" + uid, block, count=1, flags=re.MULTILINE)
            else:
                block = block.replace("BEGIN:VCARD", f"BEGIN:VCARD\nVERSION:4.0\nUID:{uid}", 1)
        elif not re.search(r"^VERSION:", block, re.MULTILINE):
            block = block.replace("BEGIN:VCARD", "BEGIN:VCARD\nVERSION:4.0", 1)
        vcard = block.replace("\n", "\r\n") + "\r\n"
        url = base_url + "/" + quote(uid, safe="") + ".vcf"
        try:
            from src.url_safety import safe_httpx_request
            r = safe_httpx_request(
                "PUT",
                url,
                block_private=_carddav_block_private(),
                follow_redirects=False,
                httpx_module=httpx,
                content=vcard.encode("utf-8"),
                headers={"Content-Type": "text/vcard; charset=utf-8"},
                auth=auth,
                timeout=15,
            )
            if r.status_code in (200, 201, 204):
                imported += 1
            else:
                failed += 1
                logger.warning(f"Import PUT {uid} returned {r.status_code}: {r.text[:120]}")
        except Exception as e:
            failed += 1
            logger.error(f"Import PUT {uid} failed: {e}")
    if imported:
        _contact_cache["fetched_at"] = None
    return {"imported": imported, "failed": failed, "total": len(blocks)}


# Google writes "E-mail 1 - Value" and "Phone 1 - Value" (its import template
# says "Email 1 - Value"); Outlook writes "E-mail Address", "E-mail 2 Address",
# "Mobile Phone" and "Business Phone 2".
_CSV_EMAIL_HEADER = r"e-?mail( \d+)?([ _]address| - value)?"
_CSV_PHONE_HEADER = (
    r"((mobile|primary|home|business|other|car) )?phone( \d+)?( - value)?|telephone|tel"
)


def _csv_values(row: Dict[str, str], header: str) -> List[str]:
    """Distinct values of the matching columns. Google joins several values
    with the same label in one cell with " ::: "."""
    values = [
        value.strip()
        for key, cell in row.items()
        if re.fullmatch(header, key)
        for value in cell.split(":::")
    ]
    return list(dict.fromkeys(v for v in values if v))


def _import_csv_contacts(text: str) -> Dict:
    """Import contacts from CSV. Supports Google Contacts and Outlook exports
    and common headers: name/full_name/display_name, first/last name,
    email/email_address/e-mail, phone/tel.
    Falls back to first columns as name,email,phone when no headers exist."""
    raw = (text or "").strip()
    if not raw:
        return {"imported": 0, "failed": 0, "total": 0, "error": "No CSV data found"}

    try:
        sample = raw[:2048]
        dialect = csv.Sniffer().sniff(sample)
    except Exception:
        dialect = csv.excel

    stream = io.StringIO(raw)
    try:
        has_header = csv.Sniffer().has_header(raw[:2048])
    except Exception:
        has_header = True

    rows = []
    if has_header:
        reader = csv.DictReader(stream, dialect=dialect)
        for row in reader:
            lowered = {str(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
            name = (
                lowered.get("name") or lowered.get("full name") or lowered.get("full_name")
                or lowered.get("display name") or lowered.get("display_name")
                or lowered.get("fn")
                or " ".join(filter(None, (
                    lowered.get("first name") or lowered.get("first_name") or lowered.get("given name"),
                    lowered.get("middle name") or lowered.get("middle_name") or lowered.get("additional name"),
                    lowered.get("last name") or lowered.get("last_name") or lowered.get("family name"),
                )))
            )
            rows.append((
                name,
                _csv_values(lowered, _CSV_EMAIL_HEADER) or _csv_values(lowered, "mail"),
                _csv_values(lowered, _CSV_PHONE_HEADER),
            ))
    else:
        stream.seek(0)
        reader = csv.reader(stream, dialect=dialect)
        for row in reader:
            cols = [(c or "").strip() for c in row]
            if not any(cols):
                continue
            rows.append((
                cols[0],
                [c for c in cols[1:2] if c],
                [c for c in cols[2:3] if c],
            ))

    imported = 0
    failed = 0
    total = 0
    existing_emails = {
        e.lower()
        for c in _fetch_contacts()
        for e in (c.get("emails") or [])
        if e
    }
    for name, emails, phones in rows:
        if not emails:
            continue
        email = emails[0]
        name = name or email.split("@")[0]
        total += 1
        if any(e.lower() in existing_emails for e in emails):
            continue
        ok = _create_contact(name, email)
        if ok:
            imported += 1
            existing_emails.update(e.lower() for e in emails)
            # If the CSV had a phone number or more emails, rewrite the
            # just-created row through the richer update path so they land
            # in CardDAV too.
            if phones or len(emails) > 1:
                try:
                    contacts = _fetch_contacts(force=True)
                    created = next((c for c in contacts if email.lower() in [e.lower() for e in c.get("emails", [])]), None)
                    if created and created.get("uid"):
                        _update_contact(created["uid"], name, emails, phones)
                except Exception:
                    pass
        else:
            failed += 1

    if imported:
        _contact_cache["fetched_at"] = None
    return {"imported": imported, "failed": failed, "total": total}


def _contacts_to_vcf(contacts: List[Dict]) -> str:
    cards = []
    for c in contacts:
        cards.append(
            _build_vcard(
                c.get("name") or ((c.get("emails") or [""])[0].split("@")[0] if c.get("emails") else "Contact"),
                "",
                uid=c.get("uid") or str(uuid.uuid4()),
                emails=c.get("emails") or [],
                phones=c.get("phones") or [],
                address=c.get("address") or "",
            ).rstrip("\r\n")
        )
    # Concatenate cards directly: RFC 6350 does not put an empty line
    # between vCards, and Apple Contacts stops after the first card when it
    # encounters one. VERSION:3.0 above is the format iOS imports reliably.
    return "\r\n".join(cards) + "\r\n" if cards else ""


def _contacts_to_csv(contacts: List[Dict]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["name", "email", "phone"])
    for c in contacts:
        emails = c.get("emails") or [""]
        phones = c.get("phones") or [""]
        max_len = max(len(emails), len(phones), 1)
        for i in range(max_len):
            writer.writerow([
                c.get("name") or "",
                emails[i] if i < len(emails) else "",
                phones[i] if i < len(phones) else "",
            ])
    return out.getvalue()


def _update_contact(uid: str, name: str, emails: List[str], phones: List[str], address: str = "", owner: Optional[str] = None) -> bool:
    """Rewrite an existing contact via CardDAV or local contacts."""
    cfg = _get_carddav_config()
    owner_key = str(owner or "").strip()
    if owner_key.startswith("sft_") or not _carddav_configured(cfg):
        contacts = _load_local_contacts()
        found = False
        out = []
        for c in contacts:
            if c.get("uid") == uid:
                if owner_key and not _contact_visible_to_owner(c, owner_key):
                    out.append(c)
                    continue
                # Preserve existing address when caller passes "" (only
                # updating name/emails/phones, not touching address).
                addr = address if address else c.get("address", "")
                row = {"uid": uid, "name": name, "emails": emails, "phones": phones, "address": addr}
                if owner_key:
                    row["owner"] = owner_key
                out.append(_normalize_contact(row))
                found = True
            else:
                out.append(c)
        if not found:
            row = {"uid": uid, "name": name, "emails": emails, "phones": phones, "address": address}
            if owner_key:
                row["owner"] = owner_key
            out.append(_normalize_contact(row))
        _save_local_contacts(out)
        return True

    vcard = _build_vcard(name, "", uid=uid, emails=emails, phones=phones, address=address)
    # Use the real resource href (handles externally-created contacts whose
    # filename != UID); falls back to the <uid>.vcf guess.
    try:
        from src.url_safety import safe_httpx_request
        url = _resolve_resource_url(uid)
        auth = (cfg["username"], cfg["password"]) if cfg["username"] else None
        r = safe_httpx_request(
            "PUT",
            url,
            block_private=_carddav_block_private(),
            follow_redirects=False,
            httpx_module=httpx,
            content=vcard.encode("utf-8"),
            headers={"Content-Type": "text/vcard; charset=utf-8"},
            auth=auth,
            timeout=10,
        )
        if r.status_code in (200, 201, 204):
            _contact_cache["fetched_at"] = None
            return True
        logger.warning(f"CardDAV update PUT returned {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        logger.error(f"Failed to update contact: {e}")
        return False


def _delete_contact(uid: str, owner: Optional[str] = None) -> bool:
    """Delete a contact via CardDAV or local contacts."""
    cfg = _get_carddav_config()
    owner_key = str(owner or "").strip()
    if owner_key.startswith("sft_") or not _carddav_configured(cfg):
        contacts = _load_local_contacts()
        remaining = [
            c for c in contacts
            if c.get("uid") != uid or (owner_key and not _contact_visible_to_owner(c, owner_key))
        ]
        _save_local_contacts(remaining)
        return True

    try:
        from src.url_safety import safe_httpx_request
        url = _resolve_resource_url(uid)
        auth = (cfg["username"], cfg["password"]) if cfg["username"] else None
        r = safe_httpx_request(
            "DELETE",
            url,
            block_private=_carddav_block_private(),
            follow_redirects=False,
            httpx_module=httpx,
            auth=auth,
            timeout=10,
        )
        if r.status_code in (200, 204, 404):
            # Invalidate cache so the next fetch sees the server truth.
            _contact_cache["fetched_at"] = None
            # Verify: force a fresh fetch and check the UID is actually gone.
            # A 404 on the guessed URL ({uid}.vcf) can mean the contact
            # lives at a different resource URL — the DELETE missed it but
            # we'd silently report success. This check catches that.
            fresh = _fetch_contacts(force=True)
            still_there = any(c.get("uid") == uid for c in fresh)
            if still_there:
                logger.warning(
                    f"CardDAV DELETE reported success for {uid} "
                    f"but UID still present after re-fetch — "
                    f"resource URL may differ from {redact_url(url)}"
                )
                return False
            if r.status_code == 404:
                logger.info(f"CardDAV DELETE 404 for {uid} — already gone")
            return True
        logger.warning(f"CardDAV DELETE returned {r.status_code}: {r.text[:200]}")
        return False
    except Exception as e:
        logger.error(f"Failed to delete contact: {e}")
        return False


# ── Routes ──

def setup_contacts_routes():
    router = APIRouter(prefix="/api/contacts", tags=["contacts"])

    @router.get("/list")
    async def list_contacts(request: Request, _admin: str = Depends(require_admin)):
        """List all contacts."""
        contacts = await asyncio.to_thread(_fetch_contacts, owner=effective_user(request))
        return {"contacts": contacts, "count": len(contacts), "sync": _contact_sync_status()}

    @router.get("/search")
    async def search_contacts(request: Request, q: str = Query(""), _admin: str = Depends(require_admin)):
        """Search contacts by name or email. Returns up to 10 matches."""
        contacts = await asyncio.to_thread(_fetch_contacts, owner=effective_user(request))
        if not q:
            return {"results": [], "sync": _contact_sync_status()}
        q_lower = q.lower()
        results = []
        for c in contacts:
            if q_lower in c["name"].lower():
                results.append(c)
                continue
            for em in c["emails"]:
                if q_lower in em.lower():
                    results.append(c)
                    break
        return {"results": results[:10], "sync": _contact_sync_status()}

    @router.post("/add")
    async def add_contact(data: dict, request: Request, _admin: str = Depends(require_admin)):
        """Add a new contact."""
        owner = effective_user(request)
        name = (data.get("name") or "").strip()
        email = (data.get("email") or "").strip()
        phone = (data.get("phone") or "").strip()
        phones = [str(p or "").strip() for p in (data.get("phones") or []) if str(p or "").strip()]
        if phone and phone not in phones:
            phones.insert(0, phone)
        address = (data.get("address") or "").strip()
        if not name and email:
            name = email.split("@")[0]
        if not name and not email and not phones and not address:
            return {"success": False, "error": "Name, email, phone, or address required"}
        if not name:
            name = email.split("@")[0] if email else (phones[0] if phones else "Contact")
        contacts = _fetch_contacts(owner=owner)
        for c in contacts:
            if email and email.lower() in [e.lower() for e in c.get("emails", [])]:
                return {"success": True, "message": "Already exists", "contact": c}
            if phones and any(p in (c.get("phones") or []) for p in phones):
                return {"success": True, "message": "Already exists", "contact": c}
        create_params = inspect.signature(_create_contact).parameters
        if len(create_params) >= 3:
            create_kwargs = {}
            if "phones" in create_params:
                create_kwargs["phones"] = phones
            if "owner" in create_params:
                create_kwargs["owner"] = owner
            ok = _create_contact(name, email, address, **create_kwargs)
        else:
            ok = _create_contact(name, email)
        # If a phone was provided, do an immediate update to thread it
        # through (the simple _create_contact signature only takes name +
        # email + address; phones happen via update).
        if ok and phones and "phones" not in create_params:
            try:
                fresh = _fetch_contacts(force=True, owner=owner)
                created = next((c for c in fresh if name == c.get("name") and (not email or email in c.get("emails", []))), None)
                if created:
                    _update_contact(
                        created["uid"], name,
                        created.get("emails", []),
                        phones,
                        address,
                        owner=owner,
                    )
            except Exception:
                pass
        return {"success": ok}

    @router.post("/import")
    async def import_vcf(data: dict, _admin: str = Depends(require_admin)):
        """Import contacts from .vcf or CSV. Body: {"vcf": "..."} or {"csv": "..."}."""
        # Coerce defensively: a non-string vcf/text/csv (e.g. a number or list
        # in the JSON body) would otherwise reach .strip() and 500 with an
        # AttributeError instead of degrading to a clean "no data" response.
        text = str(data.get("vcf") or data.get("text") or "")
        csv_text = str(data.get("csv") or "")
        if text.strip():
            if "BEGIN:VCARD" not in text.upper():
                return {"success": False, "error": "No vCard data found"}
            result = _import_vcards(text)
        elif csv_text.strip():
            result = _import_csv_contacts(csv_text)
        else:
            return {"success": False, "error": "No contact data found"}
        result["success"] = result.get("imported", 0) > 0
        return result

    async def _load_export_contacts(request: Request) -> List[Dict]:
        try:
            return await asyncio.to_thread(
                _fetch_contacts_for_export,
                owner=effective_user(request),
            )
        except _ContactsExportUnavailableError as exc:
            raise HTTPException(
                status_code=503,
                detail=str(exc),
                headers={"Retry-After": str(_CONTACT_EXPORT_RETRY_AFTER_SECONDS)},
            ) from exc

    @router.get("/export")
    async def export_contacts(
        request: Request,
        format: str = Query("vcf", pattern="^(vcf|csv)$"),
        inline: bool = Query(False),
        _admin: str = Depends(require_admin),
    ):
        """Export all contacts as vCard or CSV."""
        contacts = await _load_export_contacts(request)
        stamp = datetime.utcnow().strftime("%Y%m%d-%H%M%S")
        if format == "csv":
            content = _contacts_to_csv(contacts)
            media_type = "text/csv; charset=utf-8"
            filename = f"odysseus-contacts-{stamp}.csv"
        else:
            content = _contacts_to_vcf(contacts)
            media_type = "text/vcard; charset=utf-8"
            filename = f"odysseus-contacts-{stamp}.vcf"
        # iOS Safari opens a text/vcard response inline in the Contacts
        # importer; an attachment disposition only saves the file. Desktop
        # keeps the normal download behaviour.
        disposition = "inline" if (inline and format == "vcf") else "attachment"
        return Response(
            content=content,
            media_type=media_type,
            headers={
                "Content-Disposition": f'{disposition}; filename="{filename}"',
                "Cache-Control": "no-store, max-age=0",
                # Avoid gzip for downloads. iOS Safari's Files preview/save
                # path is unreliable with a compressed attachment.
                "Content-Encoding": "identity",
            },
        )

    @router.get("/export.vcf")
    async def export_contacts_vcf(request: Request, _admin: str = Depends(require_admin)):
        """A real .vcf URL (not just a query parameter). iOS saves/imports
        this far more reliably than an API URL with no file extension."""
        contacts = await _load_export_contacts(request)
        # Serve as a binary download, not text/vcard. Safari's text/vcard
        # handler opens Quick Look and only shows/imports the first card;
        # a downloaded .vcf opened from Files goes through Contacts' full
        # importer (Add All Contacts).
        return Response(
            content=_contacts_to_vcf(contacts),
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": 'attachment; filename="odysseus-contacts.vcf"',
                "Cache-Control": "no-store, max-age=0",
                "Content-Encoding": "identity",
            },
        )

    @router.get("/config")
    async def get_config(_admin: str = Depends(require_admin)):
        cfg = _get_carddav_config()
        # Mask password
        if cfg["password"]:
            cfg["password"] = "***"
        return cfg

    @router.put("/config")
    async def update_config(data: dict, _admin: str = Depends(require_admin)):
        settings = _load_settings()
        for key in ("carddav_url", "carddav_username", "carddav_password"):
            if key in data:
                if key == "carddav_url" and str(data[key] or "").strip():
                    try:
                        settings[key] = _validate_carddav_url(data[key])
                    except ValueError as e:
                        raise HTTPException(400, str(e))
                else:
                    value = data[key]
                    if key == "carddav_password" and value:
                        from src.secret_storage import encrypt
                        value = encrypt(value)
                    settings[key] = value
        _save_settings(settings)
        # Force re-fetch
        _contact_cache["fetched_at"] = None
        _contact_cache["failed_at"] = None
        return {"success": True}

    @router.delete("/clear")
    async def clear_contacts(request: Request, _admin: str = Depends(require_admin)):
        """Clear all local contacts. If CardDAV is configured, only clears the local fallback cache."""
        owner = effective_user(request)
        if owner:
            remaining = [
                c for c in _load_local_contacts()
                if not _contact_visible_to_owner(c, owner)
            ]
            _save_local_contacts(remaining)
        else:
            _save_local_contacts([])
        return {"success": True}

    # NOTE: the /{uid} routes are declared LAST so the literal paths above
    # (/list, /search, /add, /config) win — otherwise PUT /config would
    # match PUT /{uid} with uid="config".
    @router.put("/{uid}")
    async def edit_contact(uid: str, data: dict, request: Request, _admin: str = Depends(require_admin)):
        """Edit an existing contact — name / emails / phones / address."""
        name = (data.get("name") or "").strip()
        emails = data.get("emails")
        phones = data.get("phones")
        if emails is None and data.get("email"):
            emails = [data["email"]]
        emails = [e.strip() for e in (emails or []) if e and e.strip()]
        phones = [p.strip() for p in (phones or []) if p and p.strip()]
        address = (data.get("address") or "").strip()
        if not name and not emails and not address:
            return {"success": False, "error": "Name, email, or address required"}
        if not name and emails:
            name = emails[0].split("@")[0]
        ok = _update_contact(uid, name, emails, phones, address, owner=effective_user(request))
        return {"success": ok}

    @router.delete("/{uid}")
    async def delete_contact(uid: str, request: Request, _admin: str = Depends(require_admin)):
        """Delete a contact by UID."""
        if not uid:
            return {"success": False, "error": "UID required"}
        ok = _delete_contact(uid, owner=effective_user(request))
        return {"success": ok}

    return router
