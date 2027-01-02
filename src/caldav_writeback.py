"""CalDAV write-back: push local create/update/delete out to the remote (#800).

``src/caldav_sync.py`` is a one-way pull (remote → local). So events created,
edited, or deleted in Odysseus on a CalDAV-backed calendar only changed the local
SQLite copy and never reached the server (iCloud/Nextcloud/Radicale/Fastmail) —
they'd silently disappear on the next pull and never show on the user's phone.

This adds the missing write half. The remote calendar URL isn't stored locally
(the local calendar id is a one-way hash of it), so we re-discover the remote
calendar by matching that same hash, then PUT/DELETE the VEVENT by its UID via
the `caldav` lib. Writes are best-effort: the local DB stays the source of truth,
and a remote failure is reported, never fatal to the local operation.

The pure pieces (``build_event_ical``, ``find_remote_calendar``, ``push_event``)
take their inputs by argument so they unit-test against a fake client with no
network.
"""

import asyncio
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)


def _stable_cal_id(remote_url: str, owner: str = "", account_id: str = "") -> str:
    # Reuse the sync module's hashing so owner+account_id scoping stays consistent.
    from src.caldav_sync import _stable_cal_id as _sync_id
    return _sync_id(remote_url, owner=owner, account_id=account_id)


def _recurrence_zone(ev: dict):
    """Zone a UTC-stored repeating event recurs in.

    BYDAY and the local clock time only hold in the source zone, so a repeating
    event written in UTC moves to another weekday or drifts across DST.
    """
    if ev.get("rrule") and ev.get("tzid"):
        try:
            return ZoneInfo(ev["tzid"])
        except Exception:
            logger.debug("CalDAV write-back: unknown time zone %r", ev["tzid"])
    return timezone.utc


def _build_vevent(ev: dict):
    """Turn a local event dict into a VEVENT component.

    ``ev`` keys: uid, summary, description, location, dtstart (datetime),
    dtend (datetime), all_day (bool), is_utc (bool), rrule (str),
    tzid (str), recurrence_exdates (list[str]).
    Mirrors how the pull path interprets is_utc/all_day so a round-trip is stable.
    """
    from icalendar import Event as iEvent
    from icalendar.prop import vRecur

    ve = iEvent()
    ve.add("uid", ev["uid"])
    ve.add("summary", ev.get("summary") or "")
    if ev.get("description"):
        ve.add("description", ev["description"])
    if ev.get("location"):
        ve.add("location", ev["location"])

    dtstart = ev["dtstart"]
    dtend = ev["dtend"]
    zone = _recurrence_zone(ev)
    if ev.get("all_day"):
        ve.add("dtstart", dtstart.date())
        ve.add("dtend", dtend.date())
    elif ev.get("is_utc"):
        # Stored as naive-UTC instants — re-attach UTC so the server gets a Z time,
        # or the source zone when the event repeats in one.
        ve.add("dtstart", dtstart.replace(tzinfo=timezone.utc).astimezone(zone))
        ve.add("dtend", dtend.replace(tzinfo=timezone.utc).astimezone(zone))
    else:
        # Legacy naive-local ("floating") time — emit without a TZ.
        ve.add("dtstart", dtstart)
        ve.add("dtend", dtend)

    if ev.get("rrule"):
        try:
            ve.add("rrule", vRecur.from_ical(ev["rrule"]))
        except Exception:
            logger.debug("CalDAV write-back: skipping unparseable rrule %r", ev.get("rrule"))
    for exdate in ev.get("recurrence_exdates") or []:
        try:
            if ev.get("all_day"):
                ve.add("exdate", datetime.strptime(exdate[:10], "%Y-%m-%d").date())
            else:
                dt = datetime.strptime(exdate[:16], "%Y-%m-%dT%H:%M")
                ve.add("exdate", dt.replace(tzinfo=timezone.utc).astimezone(zone) if ev.get("is_utc") else dt)
        except Exception:
            logger.debug("CalDAV write-back: skipping unparseable exdate %r", exdate)

    return ve


def build_event_ical(ev: dict) -> str:
    """Serialize a local event dict to a VCALENDAR/VEVENT iCalendar string."""
    from icalendar import Calendar

    cal = Calendar()
    cal.add("prodid", "-//Odysseus//CalDAV write-back//EN")
    cal.add("version", "2.0")
    cal.add_component(_build_vevent(ev))
    cal.add_missing_timezones()
    return cal.to_ical().decode("utf-8")


def _merge_into_series(remote_ical: str, ev: dict, uid: str, occurrence: str, delete: bool) -> str:
    """Change the series, or one moved occurrence of it, and keep everything else.

    The server stores them as separate VEVENTs in one object, so saving only the
    edited one would delete the others. Returns "" when no event is left.
    """
    from icalendar import Calendar
    from src.caldav_sync import occurrence_key

    cal = Calendar.from_ical(remote_ical)
    series, moved = None, {}
    for comp in cal.walk("VEVENT"):
        if comp.get("recurrence-id"):
            moved[occurrence_key(comp["recurrence-id"].dt)] = comp
        else:
            series = comp

    if not occurrence:
        exdates = [key for key in ev.get("recurrence_exdates") or [] if key not in moved]
        series = _build_vevent({**ev, "uid": uid, "recurrence_exdates": exdates})
    else:
        previous = moved.pop(occurrence, None)
        if previous is not None:
            original_start = previous["recurrence-id"].dt
        elif "T" in occurrence:
            original_start = datetime.strptime(occurrence, "%Y-%m-%dT%H:%M")
            zone = timezone.utc if series is None else getattr(series["dtstart"].dt, "tzinfo", None)
            if zone:
                original_start = original_start.replace(tzinfo=timezone.utc).astimezone(zone)
        else:
            original_start = datetime.strptime(occurrence, "%Y-%m-%d").date()
        if not delete:
            moved[occurrence] = _build_vevent({**ev, "uid": uid, "rrule": "", "recurrence_exdates": []})
            moved[occurrence].add("recurrence-id", original_start)
        elif series is not None:
            series.add("exdate", original_start)

    events = [*([series] if series is not None else []), *moved.values()]
    cal.subcomponents = [c for c in cal.subcomponents if c.name != "VEVENT"] + events
    cal.add_missing_timezones()
    return cal.to_ical().decode("utf-8") if events else ""


def find_remote_calendar(calendars, local_cal_id: str, owner: str = "", account_id: str = ""):
    """Find the remote calendar whose URL hashes to ``local_cal_id``, or None.

    ``owner`` and ``account_id`` must match what was used when the local calendar
    id was originally computed in ``_sync_blocking`` so the hash round-trips."""
    for cal in calendars:
        try:
            if _stable_cal_id(str(cal.url), owner=owner, account_id=account_id) == local_cal_id:
                return cal
        except Exception:
            continue
    return None


def _resource_href(obj) -> str:
    try:
        return str(getattr(obj, "url", "") or "")
    except Exception:
        return ""


def _resource_etag(obj) -> str:
    try:
        etag = getattr(obj, "etag", None)
        if callable(etag):
            etag = etag()
        return str(etag or "")
    except Exception:
        return ""


def push_event(calendars, local_cal_id: str, ev: dict, *, delete: bool = False,
               owner: str = "", account_id: str = "") -> dict:
    """Create/update (or delete) ``ev`` on the matching remote calendar.

    Returns ``{"ok": bool, ...}``. ``calendars`` is the discovered caldav
    calendar list (injected so this is unit-testable with fakes).
    ``owner`` and ``account_id`` are forwarded to ``find_remote_calendar``
    so the URL hash round-trips correctly (#2765).
    """
    uid = (ev or {}).get("uid") if isinstance(ev, dict) else None
    if not uid:
        return {"ok": False, "error": "event uid is required"}
    from src.caldav_sync import split_occurrence_uid
    uid, occurrence = split_occurrence_uid(uid)

    remote = find_remote_calendar(calendars, local_cal_id, owner=owner, account_id=account_id)
    if remote is None:
        return {"ok": False, "error": "remote calendar not found"}
    remote_url = str(getattr(remote, "url", "") or "")

    create_only = bool(ev.get("_create_only")) and not delete
    if create_only:
        from caldav.lib.error import NotFoundError

        # A transport/authentication failure does not prove absence. The
        # pending local event is retried by UID, not by a fresh model call.
        try:
            existing = remote.event_by_uid(uid)
        except NotFoundError:
            existing = None
        else:
            if existing is None:
                return {"ok": False, "error": "CalDAV UID lookup returned no result"}
            href = _resource_href(existing)
            if not href:
                return {"ok": False, "error": "CalDAV UID reconciliation lacks resource identity"}
            return {
                "ok": True, "reconciled": True, "calendar_url": remote_url,
                "remote_href": href, "remote_etag": _resource_etag(existing),
            }
    else:
        try:
            existing = remote.event_by_uid(uid)
        except Exception:
            existing = None

    if delete:
        if existing is None:
            return {"ok": True, "note": "already absent on remote", "calendar_url": remote_url}
        remaining = _merge_into_series(existing.data, ev, uid, occurrence, True) if occurrence else ""
        if remaining:
            existing.data = remaining
            existing.save()
        else:
            existing.delete()
        return {
            "ok": True,
            "calendar_url": remote_url,
            "remote_href": _resource_href(existing),
            "remote_etag": _resource_etag(existing),
        }

    if occurrence and existing is None:
        return {"ok": False, "error": "repeating event not found on remote"}
    if occurrence or (
        ev.get("rrule") and existing is not None and "RECURRENCE-ID" in str(existing.data or "")
    ):
        ical = _merge_into_series(existing.data, ev, uid, occurrence, False)
    else:
        ical = build_event_ical(ev)
    if existing is not None:
        existing.data = ical
        existing.save()
        return {
            "ok": True,
            "updated": True,
            "calendar_url": remote_url,
            "remote_href": _resource_href(existing),
            "remote_etag": _resource_etag(existing),
        }
    created = remote.save_event(ical, no_overwrite=True) if create_only else remote.save_event(ical)
    if create_only and not _resource_href(created):
        return {"ok": False, "error": "CalDAV create returned no resource identity"}
    return {
        "ok": True,
        "created": True,
        "calendar_url": remote_url,
        "remote_href": _resource_href(created),
        "remote_etag": _resource_etag(created),
    }


def _discover_calendars(client):
    """Discover the principal's calendars, falling back to the URL itself —
    same strategy as the pull path."""
    from caldav.lib.error import AuthorizationError, NotFoundError
    try:
        return client.principal().calendars()
    except (AuthorizationError, NotFoundError):
        raise
    except Exception:
        try:
            return [client.calendar(url=str(client.url))]
        except Exception:
            return []


def _writeback_blocking(local_cal_id, ev, delete, url, username, password,
                        owner="", account_id="") -> dict:
    from src.caldav_sync import _build_dav_client
    # Redirects disabled here too: the write-back path opens its own DAVClient,
    # so it needs the same SSRF-via-redirect protection as the pull path.
    client = _build_dav_client(url, username, password)
    try:
        calendars = _discover_calendars(client)
        if not calendars:
            return {"ok": False, "error": "no remote calendars discovered"}
        return push_event(calendars, local_cal_id, ev, delete=delete,
                          owner=owner, account_id=account_id)
    finally:
        client.close()


def _persist_writeback_result(owner: str, calendar_id: str, uid: str, result: dict, *, delete: bool) -> None:
    from core.database import CalendarCal, CalendarDeletedEvent, CalendarEvent, SessionLocal

    if not uid or not isinstance(result, dict):
        return

    db = SessionLocal()
    try:
        calendar = db.query(CalendarCal).filter(
            CalendarCal.id == calendar_id,
            CalendarCal.owner == owner,
        ).first()
        if calendar and result.get("calendar_url"):
            calendar.caldav_base_url = result.get("calendar_url")

        if delete:
            tombstone = db.query(CalendarDeletedEvent).filter(
                CalendarDeletedEvent.uid == uid,
                CalendarDeletedEvent.owner == owner,
            ).first()
            if result.get("ok"):
                if tombstone:
                    db.delete(tombstone)
            elif tombstone:
                tombstone.last_error = str(result.get("error") or result)[:500]
            db.commit()
            return

        event = (
            db.query(CalendarEvent)
            .join(CalendarCal)
            .filter(CalendarEvent.uid == uid, CalendarCal.owner == owner)
            .first()
        )
        if event and result.get("ok"):
            if result.get("remote_href"):
                event.remote_href = result.get("remote_href")
            if result.get("remote_etag"):
                event.remote_etag = result.get("remote_etag")
            event.caldav_sync_pending = None
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("CalDAV write-back metadata persistence failed")
    finally:
        db.close()


async def writeback_event(owner: str, calendar_source: str, calendar_id: str,
                          ev: dict, *, delete: bool = False) -> dict:
    """Best-effort push of a local change to the remote CalDAV server.

    No-ops (``{"skipped": ...}``) when the calendar isn't CalDAV-backed or no
    credentials are configured. Never raises — a remote failure is logged and
    returned, the local DB remaining the source of truth.
    """
    if calendar_source != "caldav":
        return {"skipped": "not a caldav calendar"}
    try:
        from src.caldav_sync import _load_caldav_accounts
        from src.secret_storage import decrypt
        from core.database import CalendarCal, SessionLocal

        accounts = _load_caldav_accounts(owner)
        if not accounts:
            return {"skipped": "caldav not configured"}

        # Find which account owns this calendar.
        acc = None
        if len(accounts) > 1:
            db = SessionLocal()
            try:
                cal_row = db.query(CalendarCal).filter(CalendarCal.id == calendar_id).first()
                cal_account_id = cal_row.account_id if cal_row else None
            finally:
                db.close()
            if cal_account_id:
                acc = next((a for a in accounts if a.get("id") == cal_account_id), None)
        # Fall back to first account (covers single-account and legacy rows with
        # no account_id stamped).
        if acc is None:
            acc = accounts[0]

        url = (acc.get("url") or "").strip()
        user = (acc.get("username") or "").strip()
        pw = decrypt(acc.get("password") or "")
        if not (url and user and pw):
            return {"skipped": "caldav account credentials incomplete"}
        from src.caldav_sync import validate_caldav_url
        try:
            url = validate_caldav_url(url)
        except ValueError as e:
            logger.warning("CalDAV write-back URL rejected: %s", e)
            return {"ok": False, "error": str(e)[:200]}
        acc_id = acc.get("id") or ""
        result = await asyncio.to_thread(
            _writeback_blocking, calendar_id, ev, delete, url, user, pw, owner, acc_id
        )
        _persist_writeback_result(owner, calendar_id, (ev or {}).get("uid", ""), result, delete=delete)
        if not result.get("ok"):
            logger.warning("CalDAV write-back did not apply: %s", result.get("error") or result)
        return result
    except Exception as e:
        logger.exception("CalDAV write-back raised")
        result = {"ok": False, "error": str(e)[:200]}
        _persist_writeback_result(owner, calendar_id, (ev or {}).get("uid", ""), result, delete=delete)
        return result
