"""When the calendar event is that a message names, as in "the evening before the car service"."""
from __future__ import annotations

import json
import re

_NAMED = re.compile(
    r"\b(?:before|after|until|till) (?:the|my|our) (?P<name>[^\W\d_][\w'’-]*(?: [^\W\d_][\w'’-]*){0,3})", re.I)
_SPAN = re.compile(
    r"\b(?P<count>half an|an?|one|two|three|\d{1,3}) (?P<unit>minute|min|hour|day|week)s? before\b", re.I)
_REMIND = re.compile(r"\bremind(?:er)?s?\b", re.I)


async def event_fact(text: str, owner: str | None) -> str:
    """One line with the next event of that name, or an empty string."""
    if not _REMIND.search(text):
        return ""
    match = _NAMED.search(" ".join(text.split()))
    if not match:
        return ""
    from src.date_facts import day_before_clock
    from src.tools.calendar import _user_clock, do_manage_calendar
    from src.user_time import now_user_local
    words = match["name"].split()
    for size in range(len(words), 0, -1):  # "car service please" still names the car service
        name = " ".join(words[:size])
        if len(name) < 4:
            break
        listed = await do_manage_calendar(json.dumps({"action": "list_events", "query": name}), owner=owner)
        now = now_user_local().replace(tzinfo=None).isoformat()
        events = [event for event in listed.get("events") or []
                  if name.lower() in event["summary"].lower() and _user_clock(event["dtstart"]) > now
                  and not _REMIND.search(event["summary"])]  # a reminder of the event is not the event
        if events:
            return _line(events[0], day_before_clock(text), _minutes_before(text))
    return ""


def _minutes_before(text):
    """60 for "an hour before", None without such a time."""
    match = _SPAN.search(text)
    if not match:
        return None
    count = match["count"].lower()
    number = {"a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "half an": 0.5}.get(count) or float(count)
    return int(number * {"minute": 1, "min": 1, "hour": 60, "day": 1440, "week": 10080}[match["unit"].lower()])


def _line(event, clock, minutes):
    from src.tools.calendar import _user_clock
    when = f"{event['dtstart'][:10]} (all day)" if event.get("all_day") else _user_clock(event["dtstart"])
    line = f'the next "{event["summary"]}" in the user\'s calendar = {when}, uid {event["uid"]}'
    reminder = f"reminder='the day before at {clock}'" if clock else f"reminder_minutes={minutes}" if minutes else ""
    if reminder:
        line += (f". To remind the user before it, set the reminder on that event: manage_calendar action=update_event "
                 f"uid={event['uid']} {reminder}. Make no new event or task")
    return line
