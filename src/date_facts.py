"""Turn dates and relative spans in a message into exact calendar facts."""
from __future__ import annotations

import calendar
import re
from datetime import date, timedelta

_FLAGS = re.IGNORECASE | re.ASCII
_WORDS = {word: n for n, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split()) if n} | {"a": 1, "an": 1}
_MONTHS = {name.lower(): n for n, name in enumerate(calendar.month_name) if n}
_MONTHS |= {name.lower(): n for n, name in enumerate(calendar.month_abbr) if n} | {"sept": 9}
_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + r")\b\.?"
_DAY = r"(?P<day>[0-3]?\d)(?:st|nd|rd|th)?\b(?![:\-\u2013\u2014]\d| [-\u2013\u2014] \d)"
_YEAR = r"(?:, ?(?P<year_comma>\d{4})\b(?!-\d\d-\d\d\b)| (?P<year_plain>(?:19|20)\d\d)\b(?!-\d\d-\d\d\b))?"
_NO_ADJACENT_ISO = r"(?!,? ?\d{4}-\d\d-\d\d\b)"
_NAMED = {
    "christmas eve": (12, 24),
    "christmas": (12, 25),
    "new year's eve": (12, 31),
    "new years eve": (12, 31),
    "new year's day": (1, 1),
    "new years day": (1, 1),
    "new year": (1, 1),
    "halloween": (10, 31),
    "valentine's day": (2, 14),
    "valentines day": (2, 14),
    "valentine": (2, 14),
}

_NUM_PREFIX = r"(?<![\w,./\-\u2013\u2014])(?<!\d:)"
_SPAN = re.compile(
    rf"{_NUM_PREFIX}(?P<before>in) (?P<n1>\d{{1,4}}|" + "|".join(_WORDS) + r") (?P<unit1>day|week|month|year)s?\b"
    r"(?! (?:(?:before|after|following|since|prior|of|per|ago)\b|from (?!now\b|today\b)))"
    rf"|{_NUM_PREFIX}(?P<n2>\d{{1,4}}|" + "|".join(_WORDS) + r") (?P<unit2>day|week|month|year)s? (?P<after>from (?:now|today)|ago)\b",
    _FLAGS,
)
_DATE = (
    re.compile(r"\b(?P<year>(?:19|20)\d\d)-(?P<month>\d\d)-(?P<day>\d\d)\b", re.ASCII),
    re.compile(rf"{_NUM_PREFIX}{_DAY} (?:of )?{_MONTH}{_YEAR}{_NO_ADJACENT_ISO}", _FLAGS),
    re.compile(rf"\b{_MONTH} (?:the )?{_DAY}{_YEAR}{_NO_ADJACENT_ISO}", _FLAGS),
)
_WEEKDAYS = [name.lower() for name in calendar.day_name]
_WEEKDAY_INDEX = {name: index for index, name in enumerate(_WEEKDAYS)}
_WEEKDAY = re.compile(
    r"\b(?:(?P<which>last|past|next) )?(?P<name>" + "|".join(_WEEKDAYS) + r")\b"
    r"(?!,? (?:the )?\d{1,2}(?:st|nd|rd|th)\b)",
    _FLAGS,
)
_WEEK_REF = re.compile(r"\b(next|last) week\b", _FLAGS)
_NEXT_WEEK_REF = re.compile(r"\bnext week\b", _FLAGS)
_NEAR_DAY = re.compile(r"\b(?:(day after )?tomorrow|yesterday)\b", _FLAGS)
_PLANS = re.compile(r"\b(?:calendar|agenda|schedule|appointments?|events?|reminders?)\b", _FLAGS)
_HOLIDAY = re.compile(
    r"\b(?P<holiday>" + "|".join(sorted(_NAMED, key=len, reverse=True)) + r")\b"
    rf"{_YEAR}{_NO_ADJACENT_ISO}",
    _FLAGS,
)

# When long text is truncated at the character cap, skip candidates near the
# cut point so a sliced trailing year, "ago", or "from <date>" cannot invert
# the sign or turn an explicit-year date into a nearest-year guess.
_TRUNCATION_TAIL_GUARD = 24


def _normalize_text(raw: str, max_chars: int = 2000) -> tuple[str, bool]:
    """Truncate on a whitespace boundary and collapse spaces while preserving line breaks."""
    text = str(raw or "")
    truncated = len(text) > max_chars
    near_cut = False
    if truncated:
        cut = text[:max_chars]
        if not text[max_chars].isspace():
            parts = cut.rsplit(None, 1)
            cut = parts[0] if len(parts) > 1 else ""
        near_cut = bool(cut.strip()) and (max_chars - len(cut.rstrip())) <= _TRUNCATION_TAIL_GUARD
        text = cut
    text = text.replace("’", "'")
    lines = [" ".join(line.split()) for line in text.splitlines()]
    return "\n".join(line for line in lines if line), near_cut


def _overlaps(span: tuple[int, int], occupied: list[tuple[int, int]]) -> bool:
    start, end = span
    return any(start < occ_end and occ_start < end for occ_start, occ_end in occupied)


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


def _weekday_facts(
    text: str,
    today: date,
    dated: list[tuple[int, int]],
    *,
    safe_end: int | None = None,
) -> dict[str, list[date]]:
    """The weekdays named without a date, each with a label that says which one it is."""
    week = _WEEK_REF.search(text)
    monday = today - timedelta(days=today.weekday())
    found = {}
    for match in _WEEKDAY.finditer(text):
        if safe_end is not None and match.end() > safe_end:
            continue
        if any(start - 6 <= match.end() and match.start() <= end + 3 for start, end in dated):
            continue  # "Friday, 15 January" already says which Friday
        index = _WEEKDAY_INDEX.get(match["name"].lower())
        if index is None:
            continue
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


def _dates(
    text: str,
    today: date,
    *,
    safe_end: int | None = None,
) -> tuple[dict[str, list[date]], dict[str, list[date]]]:
    """The dates in ``text``, and the weekdays that stand without one."""
    end_limit = len(text) if safe_end is None else safe_end
    found: dict[str, list[date]] = {}
    dated: list[tuple[int, int]] = []
    occupied: list[tuple[int, int]] = []

    for match in _DATE[0].finditer(text):
        span = match.span()
        if span[1] > end_limit or _overlaps(span, occupied):
            continue
        try:
            year, month, day = int(match["year"]), int(match["month"]), int(match["day"])
            resolved = [date(year, month, day)]
        except ValueError:
            continue
        dated.append(span)
        occupied.append(span)
        found[match[0]] = resolved

    for match in _SPAN.finditer(text):
        span = match.span()
        if span[1] > end_limit or _overlaps(span, occupied):
            continue
        token = (match["n1"] or match["n2"]).lower()
        if token.isascii() and token.isdigit():
            number = int(token)
        else:
            number = _WORDS.get(token)
            if number is None:
                continue
        unit = (match["unit1"] or match["unit2"]).lower()
        try:
            resolved = [_moved(today, -number if (match["after"] or "").lower() == "ago" else number, unit)]
        except (ValueError, OverflowError):
            continue
        occupied.append(span)
        found[match[0]] = resolved

    for pattern in _DATE[1:]:
        for match in pattern.finditer(text):
            span = match.span()
            if span[1] > end_limit or _overlaps(span, occupied):
                continue
            month_token = match["month"].lower()
            month = _MONTHS.get(month_token)
            if month is None:
                continue
            year_token = match["year_comma"] or match["year_plain"]
            try:
                day = int(match["day"])
                if year_token:
                    resolved = [date(int(year_token), month, day)]
                else:
                    resolved = _nearest(today, month, day)
            except ValueError:
                continue
            if not resolved:
                continue
            dated.append(span)
            occupied.append(span)
            found[match[0]] = resolved

    for match in _HOLIDAY.finditer(text):
        span = match.span()
        if span[1] > end_limit or _overlaps(span, occupied):
            continue
        coords = _NAMED.get(match["holiday"].lower())
        if coords is None:
            continue
        month, day = coords
        year_token = match["year_comma"] or match["year_plain"]
        try:
            if year_token:
                resolved = [date(int(year_token), month, day)]
            else:
                resolved = _nearest(today, month, day)
        except ValueError:
            continue
        if not resolved:
            continue
        dated.append(span)
        occupied.append(span)
        found[match[0]] = resolved

    return {name: days for name, days in found.items() if days}, _weekday_facts(text, today, dated, safe_end=end_limit)


def named_day(text: str, today: date) -> date | None:
    """The first day ``text`` names, and the coming one where it could also be past."""
    text, truncated = _normalize_text(text)
    if not text:
        return None
    safe_end = max(0, len(text) - _TRUNCATION_TAIL_GUARD) if truncated else len(text)
    near = _NEAR_DAY.search(text)
    if near and near.end() <= safe_end:
        return today + timedelta(days=-1 if near[0].lower() == "yesterday" else 2 if near[1] else 1)
    dates, weekdays = _dates(text, today, safe_end=safe_end)
    return next((days[-1] for days in [*dates.values(), *weekdays.values()]), None)


def date_facts(text: str, today: date, limit: int = 4) -> str:
    """One line with the weekday and distance of each date in ``text``, or an empty string."""
    text, truncated = _normalize_text(text)
    if not text:
        return ""
    safe_end = max(0, len(text) - _TRUNCATION_TAIL_GUARD) if truncated else len(text)
    found, weekdays = _dates(text, today, safe_end=safe_end)
    facts = list(found.items())[:limit]
    if not weekdays and _PLANS.search(text):  # the weekdays may stand in a note, file or email it reads
        weekdays = _weekday_facts(" ".join(_WEEKDAYS) + (" next week" if _NEXT_WEEK_REF.search(text) else ""), today, [])
    facts += weekdays.items()
    return "; ".join(
        f"{name} = " + " or ".join(f"{day:%A} {day.isoformat()} ({_distance(today, day)})" for day in days)
        for name, days in facts
    )
