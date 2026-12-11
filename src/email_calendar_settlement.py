"""Durable settlement of model-only email calendar proposals.

The scheduled-email SQLite store owns this ledger, not the application ORM.
Persist the allowlisted create payload before dispatch. Never hold a SQLite
transaction across inference, an await, or an application DB transaction.

Account lifecycle fence: settlement runs only inside an email poll pass that
is registered with ``core.account_operations`` for the owner. Account
deletion and rename drain those passes before they purge or move owner data,
so no step of an admitted pass can interleave with them. The pass captures
the owner's account generation (``created`` stamp, see
``core.auth.AuthManager.get_user_created_stamp``) at admission, before
inference, and persisting a proposal and every claim, dispatch and settle
step re-validate that the same account generation is active and still owns
the mailbox. A stale generation is refused before any write or effect, so
work admitted for a deleted or renamed account cannot persist, claim or
create events under a same-named account created later.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3
LEASE_SECONDS = 600
RETRY_SECONDS = 60
_ACTIVE = {"pending", "inflight", "reconcile", "reconciling"}
EMAIL_EVENT_UID_PREFIX = "odysseus-email-"


_UNSET = object()


class StaleSettlementOwner(RuntimeError):
    """The admitted owner generation or mailbox ownership no longer holds."""


def _auth_enforced(owner: str) -> bool:
    """Same policy as AuthManager.account_mutation_guard: no account fence
    without an owner, with auth disabled, or before first-run setup. A store
    that fails to load reports itself configured, so that case is enforced."""
    if not owner:
        return False
    from src.owner_identity import auth_disabled
    if auth_disabled():
        return False
    from core.auth import get_auth_manager
    return bool(get_auth_manager().is_configured)


def admitted_owner_generation(owner: str | None) -> float | None:
    """Capture the owner's account generation at poll admission.

    ``None`` means no account fence applies (no owner, or auth disabled).
    An owner that is not an active account cannot be admitted.
    """
    norm = str(owner or "").strip().lower()
    if not _auth_enforced(norm):
        return None
    from core.auth import get_auth_manager
    manager = get_auth_manager()
    stamp = manager.get_user_created_stamp(norm) if manager.is_user_active(norm) else None
    if stamp is None:
        raise StaleSettlementOwner("Mailbox owner is not an active account")
    return stamp


class CalendarSettlement:
    def __init__(self, path, owner: str | None, message_id: str, account_id: str | None,
                 generation=_UNSET):
        self.path = path
        self.owner = owner or ""
        self.message_id = message_id
        self.account_id = account_id or ""
        # Callers admit once per poll and pass the stamp; a direct
        # construction admits at construction time, before any work.
        self.generation = (admitted_owner_generation(self.owner)
                           if generation is _UNSET else generation)

    def validate_owner(self):
        """Raise StaleSettlementOwner unless the admitted owner still holds.

        Requires an admitted account operation for the owner (the drain that
        excludes deletion and rename), the same active account generation and
        explicit ownership of the mailbox.
        """
        norm = self.owner.strip().lower()
        if _auth_enforced(norm):
            from core.account_operations import active_operations
            from core.auth import get_auth_manager
            if active_operations(norm) <= 0:
                raise StaleSettlementOwner("Settlement must run inside an admitted account operation")
            if self.generation is None:
                raise StaleSettlementOwner("Settlement was not admitted for an account generation")
            manager = get_auth_manager()
            current = manager.get_user_created_stamp(norm) if manager.is_user_active(norm) else None
            if current is None or abs(current - self.generation) > 1e-4:
                raise StaleSettlementOwner("Mailbox owner account changed since admission")
            # Without enforced accounts, mailboxes are unscoped by design
            # (email_helpers._account_visible_to_owner).
            self._check_mailbox_owner(norm)

    def _check_mailbox_owner(self, norm: str):
        if not self.account_id:
            return
        from core.database import EmailAccount, SessionLocal
        with SessionLocal() as db:
            row = db.query(EmailAccount.owner).filter(EmailAccount.id == self.account_id).first()
        if row is None:
            raise StaleSettlementOwner("Mailbox no longer exists")
        row_owner = str(row[0] or "").strip().lower()
        if row_owner != norm:
            raise StaleSettlementOwner("Mailbox is no longer owned by the admitted account")

    @contextmanager
    def _transaction(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                yield conn

    def _row(self, conn):
        return conn.execute(
            "SELECT settlement_json, settlement_account_id FROM email_calendar_extractions "
            "WHERE message_id=? AND owner=?",
            (self.message_id, self.owner),
        ).fetchone()

    def exists(self) -> bool:
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            return self._row(conn) is not None

    def persist(self, payloads: list[dict], uid: str):
        """Record the proposal. Raises StaleSettlementOwner for a stale owner."""
        self.validate_owner()
        entries = [
            {"id": EMAIL_EVENT_UID_PREFIX + uuid.uuid4().hex,
             "payload": payload, "state": "pending", "attempts": 0,
             "reconcile_attempts": 0, "due": 0}
            for payload in payloads
        ]
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO email_calendar_extractions "
                "(message_id, owner, uid, event_uids, events_created, created_at, "
                "settlement_json, settlement_state, settlement_account_id) "
                "VALUES (?, ?, ?, '[]', 0, ?, ?, ?, ?) "
                "ON CONFLICT(message_id, owner) DO NOTHING",
                (self.message_id, self.owner, uid, datetime.now(timezone.utc).isoformat(),
                 json.dumps(entries), "pending" if entries else "settled", self.account_id),
            )

    def _save(self, conn, entries):
        active = any(entry["state"] in _ACTIVE for entry in entries)
        recovery = any(entry["state"] in {"terminal", "recovery_required"} for entry in entries)
        state = "pending" if active else ("recovery_required" if recovery else "settled")
        uids = list(dict.fromkeys(
            entry["event_uid"] for entry in entries if entry["state"] == "settled"
        ))
        conn.execute(
            "UPDATE email_calendar_extractions SET settlement_json=?, settlement_state=?, "
            "event_uids=?, events_created=? WHERE message_id=? AND owner=?",
            (json.dumps(entries), state, json.dumps(uids),
             sum(bool(entry.get("created")) for entry in entries),
             self.message_id, self.owner),
        )

    def claim(self):
        try:
            self.validate_owner()
        except StaleSettlementOwner as exc:
            logger.warning("Calendar settlement refused for a stale owner: %s", exc)
            return None
        now = time.time()
        with self._transaction() as conn:
            row = self._row(conn)
            if not row or row[0] is None or row[1] != self.account_id:  # Legacy or other account.
                return None
            entries = json.loads(row[0])
            changed = False
            for index, entry in enumerate(entries):
                if entry["state"] not in _ACTIVE or entry["due"] > now:
                    continue
                reconcile = entry["state"] != "pending"
                if reconcile and entry["reconcile_attempts"] >= MAX_ATTEMPTS:
                    entry.pop("token", None)
                    entry["state"] = "recovery_required"
                    changed = True
                    logger.warning("Calendar extraction %s exhausted reconciliation", entry["id"])
                    continue
                entry["state"] = "reconciling" if reconcile else "inflight"
                entry["token"] = uuid.uuid4().hex
                entry["due"] = now + LEASE_SECONDS
                key = "reconcile_attempts" if reconcile else "attempts"
                entry[key] += 1
                self._save(conn, entries)
                return index, dict(entry), reconcile
            if changed:
                self._save(conn, entries)
        return None

    def finish(self, index, claim, status, *, event_uid=None, created=False):
        try:
            self.validate_owner()
        except StaleSettlementOwner as exc:
            logger.warning("Calendar settlement refused for a stale owner: %s", exc)
            return False
        with self._transaction() as conn:
            row = self._row(conn)
            if not row or row[0] is None or row[1] != self.account_id:
                return False
            entries = json.loads(row[0])
            entry = entries[index]
            if entry.get("token") != claim["token"]:
                return False  # Stale lease; never overwrite another settlement.
            entry.pop("token")
            if status == "settled":
                entry.update(state="settled", event_uid=event_uid, created=created)
                entry.pop("payload", None)
            elif status == "retryable" and entry["attempts"] < MAX_ATTEMPTS:
                entry.update(state="pending", due=time.time() + RETRY_SECONDS * 2 ** (entry["attempts"] - 1))
            elif status == "ambiguous":
                entry.update(state="reconcile", due=time.time())
            elif status == "reconcile_failed" and entry["reconcile_attempts"] < MAX_ATTEMPTS:
                entry.update(state="reconcile", due=time.time() + RETRY_SECONDS * 2 ** (entry["reconcile_attempts"] - 1))
            else:
                entry["state"] = "terminal" if status == "terminal" else "recovery_required"
                logger.warning("Calendar extraction %s requires manual recovery (%s)", entry["id"], status)
            self._save(conn, entries)
            return True

    def status(self):
        with closing(sqlite3.connect(self.path, timeout=10)) as conn:
            row = self._row(conn)
            if not row:
                return False, 0
            if row[0] is None or row[1] != self.account_id:
                return True, 0
            entries = json.loads(row[0])
            return (not any(e["state"] in _ACTIVE for e in entries),
                    sum(e["state"] in {"terminal", "recovery_required"} for e in entries))

    def _reconcile(self, uid: str):
        # The local event is committed before CalDAV write-through. Its
        # durable UID and existing sync-pending state own remote recovery.
        from core.database import CalendarCal, CalendarEvent, SessionLocal
        from routes.calendar_routes import FALLBACK_OWNER
        with SessionLocal() as db:
            return db.query(CalendarEvent.uid).join(CalendarCal).filter(
                CalendarEvent.uid == uid,
                CalendarCal.owner == (self.owner or FALLBACK_OWNER),
            ).scalar()

    async def run(self, manage_calendar):
        created_count = 0
        while claimed := self.claim():
            index, entry, reconcile = claimed
            if reconcile:
                try:
                    uid = self._reconcile(entry["id"])
                except Exception:
                    self.finish(index, entry, "reconcile_failed")
                    continue
                # A missing row after an interrupted effect is ambiguous:
                # the user might have deleted it. Never recreate blindly.
                self.finish(index, entry, "settled" if uid else "recovery_required",
                            event_uid=uid, created=bool(uid))
                continue
            try:
                # Last check before the effect; the claim is already leased.
                self.validate_owner()
            except StaleSettlementOwner as exc:
                logger.warning("Calendar settlement stopped before dispatch: %s", exc)
                break
            try:
                from routes.calendar_routes import FALLBACK_OWNER
                result = await manage_calendar(
                    json.dumps(entry["payload"]), owner=self.owner or FALLBACK_OWNER,
                    repair_existing=False, settlement_event_uid=entry["id"],
                )
            except Exception:
                self.finish(index, entry, "ambiguous")
                continue
            uid = result.get("uid") if isinstance(result, dict) else None
            if isinstance(result, dict) and result.get("exit_code") == 0 and isinstance(uid, str) and uid:
                created = not result.get("duplicate", False)
                if self.finish(index, entry, "settled", event_uid=uid, created=created):
                    created_count += int(created)
            else:
                status = result.get("settlement_status", "ambiguous") if isinstance(result, dict) else "ambiguous"
                if status not in {"terminal", "retryable", "ambiguous"}:
                    status = "ambiguous"
                self.finish(index, entry, status)
        done, recovery = self.status()
        return created_count, done, recovery


def pending_messages(path, owner: str | None, account_id: str | None, limit: int = 3):
    """Select due work even when its original email is no longer in IMAP."""
    with closing(sqlite3.connect(path, timeout=10)) as conn:
        return [row[0] for row in conn.execute(
            "SELECT message_id FROM email_calendar_extractions "
            "WHERE owner=? AND settlement_account_id=? AND settlement_state='pending' "
            "AND EXISTS (SELECT 1 FROM json_each(settlement_json) "
            "WHERE json_extract(value, '$.state') IN ('pending','inflight','reconcile','reconciling') "
            "AND json_extract(value, '$.due') <= ?) ORDER BY created_at, message_id LIMIT ?",
            (owner or "", account_id or "", time.time(), limit),
        )]
