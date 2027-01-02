"""The time in each place a message names, worked out for the model. Small models miss summer time and the change of day."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from src.date_facts import named_day

_AREAS = ("Africa/", "America/", "Asia/", "Atlantic/", "Australia/", "Europe/", "Indian/", "Pacific/")
_WORDS = {"center", "easter", "wake", "reunion", "west", "east", "south", "north", "nome", "victoria"}  # also everyday words
_MORE = {
    "nyc": "America/New_York", "washington": "America/New_York", "boston": "America/New_York",
    "miami": "America/New_York", "la": "America/Los_Angeles", "san francisco": "America/Los_Angeles",
    "seattle": "America/Los_Angeles", "california": "America/Los_Angeles", "las vegas": "America/Los_Angeles",
    "texas": "America/Chicago", "houston": "America/Chicago", "dallas": "America/Chicago",
    "beijing": "Asia/Shanghai", "china": "Asia/Shanghai", "mumbai": "Asia/Kolkata", "delhi": "Asia/Kolkata",
    "new delhi": "Asia/Kolkata", "bangalore": "Asia/Kolkata", "india": "Asia/Kolkata", "osaka": "Asia/Tokyo",
    "kyoto": "Asia/Tokyo", "japan": "Asia/Tokyo", "korea": "Asia/Seoul", "south korea": "Asia/Seoul",
    "hanoi": "Asia/Bangkok", "vietnam": "Asia/Ho_Chi_Minh", "thailand": "Asia/Bangkok",
    "philippines": "Asia/Manila", "pakistan": "Asia/Karachi", "israel": "Asia/Jerusalem", "abu dhabi": "Asia/Dubai",
    "uk": "Europe/London", "england": "Europe/London", "scotland": "Europe/London", "ireland": "Europe/Dublin",
    "france": "Europe/Paris", "germany": "Europe/Berlin", "munich": "Europe/Berlin", "hamburg": "Europe/Berlin",
    "barcelona": "Europe/Madrid", "milan": "Europe/Rome", "italy": "Europe/Rome", "netherlands": "Europe/Amsterdam",
    "belgium": "Europe/Brussels", "switzerland": "Europe/Zurich", "geneva": "Europe/Zurich",
    "austria": "Europe/Vienna", "sweden": "Europe/Stockholm", "norway": "Europe/Oslo", "denmark": "Europe/Copenhagen",
    "finland": "Europe/Helsinki", "poland": "Europe/Warsaw", "greece": "Europe/Athens", "turkey": "Europe/Istanbul",
    "ukraine": "Europe/Kyiv", "egypt": "Africa/Cairo", "luxor": "Africa/Cairo", "morocco": "Africa/Casablanca",
    "nigeria": "Africa/Lagos", "kenya": "Africa/Nairobi", "south africa": "Africa/Johannesburg",
    "cape town": "Africa/Johannesburg", "rio de janeiro": "America/Sao_Paulo", "são paulo": "America/Sao_Paulo",
    "buenos aires": "America/Argentina/Buenos_Aires", "argentina": "America/Argentina/Buenos_Aires",
    "new zealand": "Pacific/Auckland", "hawaii": "Pacific/Honolulu", "iceland": "Atlantic/Reykjavik",
}
# Only as capitals: "et" and "pt" are words in other languages.
_SHORT = {"UTC": "UTC", "GMT": "UTC", "ET": "America/New_York", "EST": "America/New_York", "EDT": "America/New_York",
          "PT": "America/Los_Angeles", "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
          "CET": "Europe/Paris", "CEST": "Europe/Paris", "JST": "Asia/Tokyo"}
_CLOCK = r"(?<![\d:.$€£])(?:(?P<hour>\d{1,2})(?::(?P<minute>[0-5]\d))?\s?(?P<half>[ap])\.?m\b\.?|(?P<hour24>\d{1,2}):(?P<minute24>[0-5]\d)(?![:\d])|(?P<word>noon|midnight)\b)"
_ASKS = re.compile(r"\b(?:times?|clock|how long|when (?:is|does|do|will))\b", re.I)
_ASKS_TO_CONVERT = re.compile(r"\b(?:what|which) (?:\w+ )?time|\bconvert\b", re.I)
_USERS_OWN = re.compile(r"(?:(?:over )?here|(?:my|our) (?:local )?time|for (?:me|us))\b", re.I)


@lru_cache(maxsize=1)
def _places() -> tuple[dict[str, str], re.Pattern]:
    places = {zone.rsplit("/", 1)[1].replace("_", " ").lower(): zone
              for zone in sorted(available_timezones()) if zone.startswith(_AREAS)}
    places = {name: zone for name, zone in places.items() if name not in _WORDS} | _MORE
    names = "|".join(re.escape(name) for name in sorted(places, key=len, reverse=True))
    return places, re.compile(rf"(?<![\w/])(?:(?i:(?P<place>{names}))|(?P<short>{'|'.join(_SHORT)}))(?![\w/])")


def _zone(match: re.Match) -> tuple[str, tzinfo] | None:
    name = _SHORT.get(match["short"] or "") or _places()[0][match["place"].lower()]
    try:
        zone = timezone.utc if name == "UTC" else ZoneInfo(name)
    except (KeyError, ValueError, OSError):
        return None
    return match["short"] or match["place"].title() if match["short"] or len(match["place"]) > 3 else match["place"].upper(), zone


def _offset(moment: datetime) -> str:
    minutes = int(moment.utcoffset().total_seconds() // 60)
    hours, rest = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{hours}" + (f":{rest:02d}" if rest else "")


def _moment(match: re.Match, day: date, zone: tzinfo) -> datetime | None:
    if match["word"]:
        hour, minute = (12 if match["word"].lower() == "noon" else 0), 0
    elif match["hour24"]:
        hour, minute = int(match["hour24"]), int(match["minute24"])
    else:
        hour, minute = int(match["hour"]), int(match["minute"] or 0)
        if not 1 <= hour <= 12:
            return None
        hour = hour % 12 + (12 if match["half"].lower() == "p" else 0)
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone) if hour < 24 else None


def time_zone_facts(text: str, now: datetime, limit: int = 3) -> str:
    """One line with the time in the places ``text`` names, or an empty string. ``now`` is the user's clock."""
    text = " ".join(str(text or "")[:2000].split())
    clocks = list(re.finditer(_CLOCK, text, re.I))
    if not _ASKS.search(text):  # "dinner at 8pm in Rome" is a plan, not a question about the time
        return ""
    pattern = _places()[1]
    found = {}
    for match in pattern.finditer(text):
        place = _zone(match)
        if place:
            found.setdefault(*place)
    if not found or len(found) > 8:
        return ""
    day = named_day(text, now.date())
    here = "where the user is"
    facts = []
    for match in clocks[:limit]:
        source = re.compile(r",?\s*(?:local time )?(?:(?:in|at)\s)?\s*").match(text, match.end())
        near = pattern.match(text, source.end())
        stated = near and _zone(near)
        if not stated and not _USERS_OWN.match(text, source.end()) and not _ASKS_TO_CONVERT.search(text):
            continue  # nothing says whose clock it means
        name, zone = stated or (here, now.tzinfo)
        moment = _moment(match, day or now.date(), zone)
        if moment is None:
            continue
        others = {here: now.tzinfo, **found} if name != here else found
        times = []
        for other, other_zone in others.items():
            there = moment.astimezone(other_zone)
            if other != name and not (other == here and there.utcoffset() == moment.utcoffset()):
                times.append(f"{there:%H:%M} on {there:%A} {there.date().isoformat()} {other if other == here else 'in ' + other}")
        if times:
            facts.append(f"{moment:%H:%M} {name if name == here else 'in ' + name} on {moment:%A} {moment.date().isoformat()}"
                         f" = {', '.join(times)}")
    if not facts:
        for name, zone in found.items():
            there = now.astimezone(zone)
            fact = f"in {name} it is now {there:%H:%M} on {there:%A} {there.date().isoformat()} ({_offset(there)})"
            if day and day != now.date():
                fact += f", and {_offset(datetime(day.year, day.month, day.day, 12, tzinfo=zone))} on {day.isoformat()}"
            facts.append(fact)
        return "; ".join(facts)
    return "the conversion asked for, already worked out with summer time: " + "; ".join(facts)
