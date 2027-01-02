"""Whether the user is free at the times an email names. Ajax accepted times without looking in the calendar."""
from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta
from email.utils import parsedate_to_datetime

from src.date_facts import _DATE, _MONTHS, _WEEKDAYS

_LIMIT = 6
_CLOCK = re.compile(
    r"[\s,(–-]{0,3}(?:(?P<at>at|from|@)\s?)?(?P<hour>[01]?\d|2[0-3])(?:[:.](?P<minute>[0-5]\d))?\s?(?P<half>[ap]\.?m\b)?(?![\d:/%])"
    r"(?P<zone>\s?(?:\(?(?:UTC|GMT|CES?T|BST|E[SD]T|C[SD]T|M[SD]T|P[SD]T|[IJ]ST)\b|[+-]\d\d:?\d\d))?", re.I)
_DAY = re.compile(r"\b(?P<next>next )?(?P<name>" + "|".join(_WEEKDAYS) + r")\b(?!,? (?:the )?\d{1,2}(?:st|nd|rd|th)?\b(?!:))", re.I)


def proposed_times(text: str, sent: date, now: datetime) -> list[datetime]:
    """The moments after *now* that have both a day and a clock time. Times in a named zone are left out."""
    days = []
    for pattern in _DATE:
        for match in pattern.finditer(text):
            month = match["month"].lower()
            month, day = _MONTHS.get(month) or int(month), int(match["day"])
            try:
                found = date(int(match["year"] or sent.year), month, day)
                if not match["year"] and found < sent:
                    found = date(sent.year + 1, month, day)
            except ValueError:
                continue
            days.append((match.start(), match.end(), found))
    for match in _DAY.finditer(text):
        if not match["next"]:  # "next Friday" can be either of two
            ahead = (_WEEKDAYS.index(match["name"].lower()) - sent.weekday() - 1) % 7 + 1
            days.append((match.start(), match.end(), sent + timedelta(days=ahead)))
    times = []
    for _, end, day in sorted(days):
        clock = _CLOCK.match(text, end)
        if not clock or clock["zone"] or not (clock["at"] or clock["minute"] or clock["half"]):
            continue
        hour = int(clock["hour"])
        if clock["half"] and 1 <= hour <= 12:
            hour = hour % 12 + (12 if clock["half"].lower().startswith("p") else 0)
        moment = datetime.combine(day, datetime.min.time()).replace(hour=hour, minute=int(clock["minute"] or 0))
        if moment > now and moment not in times:
            times.append(moment)
    return times[:_LIMIT]


async def calendar_note(email: str, owner: str | None) -> str:
    """A line for the model that says which times in *email* are free, or an empty string."""
    from src.tools.calendar import do_manage_calendar
    from src.user_time import now_user_local
    head, _, body = email.partition("\n---\n")
    now = now_user_local().replace(tzinfo=None)
    written = re.search(r"^\*\*Date:\*\* (.+)$", head, re.M)
    try:
        sent = parsedate_to_datetime(written[1]).date()
    except (TypeError, ValueError):
        sent = now.date()
    answers = []
    for moment in proposed_times(body[:20000], sent, now):
        listed = await do_manage_calendar(json.dumps({
            "action": "list_events", "start": moment.isoformat(), "end": (moment + timedelta(hours=1)).isoformat()}), owner=owner)
        if "events" not in listed:
            return ""
        taken = any(not event.get("all_day") for event in listed["events"])
        answers.append(f"{moment:%A %Y-%m-%d %H:%M} = " + (
            "TAKEN" if taken else "free, with an all-day event on that day" if listed["events"] else "free"))
    if not answers:
        return ""
    return ("[Odysseus checked the user's calendar for the times in this email, one hour each: " + "; ".join(answers) +
            ". Accept only a free time. If all are taken, say so instead of accepting one.]\n\n")
