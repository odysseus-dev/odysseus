"""The dates a message names, counted for the model. Small models miscount days and weekdays."""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_WORDS = {word: n for n, word in enumerate(
    "a one two three four five six seven eight nine ten eleven twelve".split())} | {"a": 1, "an": 1}
_MONTHS = {name.lower(): n for n, name in enumerate(calendar.month_name) if n}
_MONTHS |= {name.lower(): n for n, name in enumerate(calendar.month_abbr) if n} | {"sept": 9}
_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\b\.?"
_DAY = r"(?P<day>[0-3]?\d)(?:st|nd|rd|th)?\b(?!:\d)"
_YEAR = r"(?:,? (?P<year>(?:19|20)\d\d)\b)?"
_NAMED = {"christmas eve": (12, 24), "christmas": (12, 25), "new year's eve": (12, 31), "new years eve": (12, 31),
          "new year": (1, 1), "halloween": (10, 31), "valentine": (2, 14)}

_SPAN = re.compile(
    r"\b(?P<before>in|after) (?P<n1>\d{1,4}|" + "|".join(_WORDS) + r") (?P<unit1>day|week|month|year)s?\b(?! (?:before|a|per))"
    r"|\b(?P<n2>\d{1,4}|" + "|".join(_WORDS) + r") (?P<unit2>day|week|month|year)s? (?P<after>from (?:now|today)|ago)\b", re.I)
_DATE = re.compile(
    rf"\b{_MONTH} (?:the )?{_DAY}{_YEAR}", re.I), re.compile(rf"\b{_DAY} (?:of )?{_MONTH}{_YEAR}", re.I), re.compile(
    r"\b(?P<year>(?:19|20)\d\d)-(?P<month>\d\d)-(?P<day>\d\d)\b")
_WEEKDAYS = [name.lower() for name in calendar.day_name]
_WEEKDAY = re.compile(
    r"\b(?:(?P<which>last|past|next) )?(?P<name>" + "|".join(_WEEKDAYS) + r")\b"
    r"(?!,? (?:the )?\d{1,2}(?:st|nd|rd|th)\b)", re.I)
_PLANS = re.compile(r"\b(?:calendar|agenda|schedule|appointments?|events?|reminders?)\b", re.I)
_HOLIDAY = re.compile(r"\b(" + "|".join(sorted(_NAMED, key=len, reverse=True)) + r")\b", re.I)


def _moved(today: date, number: int, unit: str) -> date:
    if unit in ("day", "week"):
        return today + timedelta(days=number * (7 if unit == "week" else 1))
    months = today.year * 12 + today.month - 1 + number * (12 if unit == "year" else 1)
    year, month = divmod(months, 12)
    return date(year, month + 1, min(today.day, calendar.monthrange(year, month + 1)[1]))


def _nearest(today: date, month: int, day: int) -> list[date]:
    """The last and the next such day, as a date without a year can mean either."""
    found = []
    for step in (-1, 1):
        for year in range(today.year, today.year + 9 * step, step):  # 29 February can be eight years away
            try:
                near = date(year, month, day)
            except ValueError:
                continue
            if near == today:
                return [today]
            if (near - today).days * step > 0:
                found.append(near)
                break
    return found


def _distance(today: date, day: date) -> str:
    days = (day - today).days
    if not days:
        return "today"
    count = f"{abs(days)} day{'s' if abs(days) != 1 else ''}"
    return f"{count} from today" if days > 0 else f"{count} ago"


def _weekday_facts(text: str, today: date, dated: list[tuple[int, int]]) -> dict[str, list[date]]:
    """The weekdays named without a date, each with a label that says which one it is."""
    week = re.search(r"\b(next|last) week\b", text, re.I)
    monday = today - timedelta(days=today.weekday())
    found = {}
    for match in _WEEKDAY.finditer(text):
        if any(start - 6 <= match.end() and match.start() <= end + 3 for start, end in dated):
            continue  # "Friday, 15 January" already says which Friday
        index = _WEEKDAYS.index(match["name"].lower())
        name, which = calendar.day_name[index], (match["which"] or "").lower()
        if which in ("last", "past"):
            found[f"last {name}"] = [today - timedelta(days=(today.weekday() - index - 1) % 7 + 1)]
        elif which == "next" or week:
            step = -7 if week and not which and week[1].lower() == "last" else 7
            found[f"{name} {'next' if step > 0 else 'last'} week"] = [monday + timedelta(days=index + step)]
        else:
            ahead = (index - today.weekday()) % 7
            found[f"the coming {name}"] = [today + timedelta(days=days) for days in ([ahead] if ahead else [0, 7])]
    return found


def _clean(text: str) -> str:
    return " ".join(str(text or "")[:2000].replace("’", "'").split())


def _dates(text: str, today: date) -> tuple[dict[str, list[date]], dict[str, list[date]]]:
    """The dates in ``text``, and the weekdays that stand without one."""
    found: dict[str, list[date]] = {}
    dated = []
    for match in _SPAN.finditer(text):
        number = (match["n1"] or match["n2"]).lower()
        number = int(number) if number.isdigit() else _WORDS[number]
        try:
            found[match[0]] = [_moved(
                today, -number if (match["after"] or "").lower() == "ago" else number,
                (match["unit1"] or match["unit2"]).lower())]
        except (ValueError, OverflowError):
            pass
    for pattern in _DATE:
        for match in pattern.finditer(text):
            dated.append(match.span())
            month = match["month"].lower()
            month, day = _MONTHS.get(month) or int(month), int(match["day"])
            try:
                found[match[0]] = (
                    [date(int(match["year"]), month, day)] if match["year"] else _nearest(today, month, day))
            except ValueError:
                pass
    for match in _HOLIDAY.finditer(text):
        found[match[0]] = _nearest(today, *_NAMED[match[0].lower()])
    return {name: days for name, days in found.items() if days}, _weekday_facts(text, today, dated)


def named_day(text: str, today: date) -> date | None:
    """The first day ``text`` names, and the coming one where it could also be past."""
    text = _clean(text)
    near = re.search(r"\b(?:(day after )?tomorrow|yesterday)\b", text, re.I)
    if near:
        return today + timedelta(days=-1 if near[0].lower() == "yesterday" else 2 if near[1] else 1)
    dates, weekdays = _dates(text, today)
    return next((days[-1] for days in [*dates.values(), *weekdays.values()]), None)


def date_facts(text: str, today: date, limit: int = 4) -> str:
    """One line with the weekday and distance of each date in ``text``, or an empty string."""
    text = _clean(text)
    found, weekdays = _dates(text, today)
    facts = list(found.items())[:limit]
    if not weekdays and _PLANS.search(text):  # the weekdays may stand in a note, file or email it reads
        weekdays = _weekday_facts(" ".join(_WEEKDAYS) + (" next week" if re.search(r"\bnext week\b", text, re.I) else ""), today, [])
    facts += weekdays.items()
    return "; ".join(
        f"{name} = " + " or ".join(f"{day:%A} {day.isoformat()} ({_distance(today, day)})" for day in days)
        for name, days in facts)
