"""Selective IMAP message removal.

A mailbox-wide ``EXPUNGE`` permanently removes *every* message in the
selected mailbox that carries ``\\Deleted``, including messages flagged by
another client, by the user in a different mail app, or by an earlier failed
Odysseus operation. Odysseus therefore never issues a plain ``EXPUNGE``.
Removal is limited to the exact UIDs an operation owns through RFC 4315
``UID EXPUNGE``. When the server refuses or cannot be reached, the
``\\Deleted`` flags this operation added are withdrawn so a later expunge by
any client cannot destroy the messages, and the caller reports failure.

Servers without UIDPLUS (rare; Gmail, Outlook, iCloud, Fastmail and Dovecot
support it, and nearly all also support ``MOVE``) therefore fail closed for
the copy-and-delete fallback and for permanent deletion instead of
risking unrelated messages.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable

logger = logging.getLogger(__name__)

_UID_RE = re.compile(r"[1-9][0-9]{0,9}")
# FETCH may return the requested attributes in either order.
_FLAG_ROWS = (
    re.compile(rb"[0-9]+ \(UID (?P<uid>[0-9]+) FLAGS \((?P<flags>[^()]*)\)\)", re.I),
    re.compile(rb"[0-9]+ \(FLAGS \((?P<flags>[^()]*)\) UID (?P<uid>[0-9]+)\)", re.I),
)


def _uid_text(uid: str | bytes | int) -> str:
    if isinstance(uid, bytes):
        return uid.decode("ascii", "strict").strip()
    return str(uid).strip()


def normalize_uids(uids: Iterable[str | bytes | int]) -> list[str]:
    if isinstance(uids, (str, bytes)):
        raise ValueError("Expected a collection of IMAP UIDs")
    out: list[str] = []
    for uid in uids:
        text = _uid_text(uid)
        if not _UID_RE.fullmatch(text) or int(text) > 0xFFFFFFFF or text in out:
            raise ValueError(f"invalid or duplicate IMAP UID: {text!r}")
        out.append(text)
    return out


def uids_with_deleted_flag(conn, uids: Iterable[str | bytes | int]) -> set[str]:
    """Return the subset of ``uids`` that already carry ``\\Deleted``.

    Raises when the server cannot report flags: callers must not guess,
    because guessing wrong either destroys or permanently mislabels mail.
    """
    wanted = normalize_uids(uids)
    if not wanted:
        return set()
    status, data = conn.uid("FETCH", ",".join(wanted).encode(), "(UID FLAGS)")
    if status != "OK":
        raise RuntimeError("IMAP flag lookup failed")
    expected = set(wanted)
    seen = set()
    flagged = set()
    for part in data or ():
        if not isinstance(part, bytes):
            continue
        for pattern in _FLAG_ROWS:
            row = pattern.fullmatch(part)
            if row:
                uid = row["uid"].decode("ascii")
                if uid in expected:
                    if uid in seen:
                        raise RuntimeError("Ambiguous IMAP flag lookup")
                    seen.add(uid)
                    if rb"\deleted" in row["flags"].lower().split():
                        flagged.add(uid)
                break
    if seen != expected:
        raise RuntimeError("Incomplete IMAP flag lookup")
    return flagged


def expunge_uids(conn, uids: Iterable[str | bytes | int], *, preexisting_deleted: Iterable[str] = ()) -> bool:
    """Permanently remove exactly ``uids`` (already flagged ``\\Deleted``).

    Returns True only when the server confirms ``UID EXPUNGE``. On any
    failure the ``\\Deleted`` flag is withdrawn from every UID that did not
    carry it before the operation, and False is returned.
    """
    wanted = normalize_uids(uids)
    if not wanted:
        return True
    keep_flag = {_uid_text(uid) for uid in preexisting_deleted}
    try:
        status, _ = conn.uid("EXPUNGE", ",".join(wanted).encode())
        if status == "OK":
            return True
        logger.warning("IMAP UID EXPUNGE refused (%s); restoring %d message(s)", status, len(wanted))
    except Exception:
        logger.warning("IMAP UID EXPUNGE failed; restoring %d message(s)", len(wanted), exc_info=True)
    _withdraw_deleted(conn, [uid for uid in wanted if uid not in keep_flag])
    return False


def _withdraw_deleted(conn, uids: list[str]) -> None:
    # One STORE per UID, so a single failure cannot leave the rest flagged.
    for uid in uids:
        try:
            conn.uid("STORE", uid.encode(), "-FLAGS", "\\Deleted")
        except Exception:
            logger.error("Could not withdraw \\Deleted from UID %s", uid, exc_info=True)


def mark_deleted_uids(conn, uids: Iterable[str | bytes | int]) -> set[str] | None:
    """Return the preexisting flags needed for rollback, or None on failure."""
    wanted = normalize_uids(uids)
    if not wanted:
        return set()
    try:
        preexisting = uids_with_deleted_flag(conn, wanted)
    except Exception:
        logger.warning("IMAP delete refused: could not read existing flags", exc_info=True)
        return None
    try:
        status, _ = conn.uid("STORE", ",".join(wanted).encode(), "+FLAGS", "\\Deleted")
    except Exception:
        status = "ERROR"
        logger.warning("IMAP STORE \\Deleted failed", exc_info=True)
    if status != "OK":
        # A partially applied STORE must not leave our flags behind.
        _withdraw_deleted(conn, [uid for uid in wanted if uid not in preexisting])
        return None
    return preexisting


def delete_uids(conn, uids: Iterable[str | bytes | int]) -> bool:
    """Flag ``uids`` ``\\Deleted`` and selectively expunge exactly them.

    The caller must already have selected the mailbox read-write and
    confirmed the UIDs exist. Nothing else in the mailbox is touched.
    """
    wanted = normalize_uids(uids)
    if not wanted:
        return True
    preexisting = mark_deleted_uids(conn, wanted)
    if preexisting is None:
        return False
    return expunge_uids(conn, wanted, preexisting_deleted=preexisting)


def copy_then_delete_uids(conn, uids: Iterable[str | bytes | int], dest_arg: str | bytes) -> bool:
    """Portable move fallback: ``UID COPY`` to ``dest_arg`` then selectively delete.

    The original is never flagged unless the copy succeeded, so a failure
    can at worst leave a recoverable duplicate in the destination.
    """
    wanted = normalize_uids(uids)
    if not wanted:
        return True
    status, _ = conn.uid("COPY", ",".join(wanted).encode(), dest_arg)
    if status != "OK":
        return False
    return delete_uids(conn, wanted)
