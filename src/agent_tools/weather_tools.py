"""No-key weather lookup backed by Open-Meteo."""

import asyncio
import json
import re
import urllib.parse
import urllib.request
from datetime import date


def _get_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": "Odysseus/1.0"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.load(response)


def weather_location_from_query(query: str) -> str | None:
    """Extract a place only from straightforward weather lookup phrasing."""
    text = re.sub(r"\s+", " ", query).strip(" ?.! ")
    patterns = (
        r"^(?:what(?:'s| is) the )?(?:current |today(?:'s)? |tomorrow(?:'s)? )?"
        r"(?:weather|forecast)(?: like)? (?:in|for|at) (?P<place>.+)$",
        r"^(?:weather|forecast) (?P<place>.+)$",
        r"^(?P<place>.+?) (?:weather|forecast)\b.*$",
    )
    for pattern in patterns:
        match = re.match(pattern, text, re.IGNORECASE)
        if match:
            place = re.sub(r"\b(?:today|tomorrow|now|current)\b.*$", "", match.group("place"), flags=re.IGNORECASE).strip(" ,")
            if 1 <= len(place) <= 100:
                return place
    return None


# WMO weather codes, as Open-Meteo reports them.
_WEATHER_WORDS = {
    0: "clear", 1: "mostly clear", 2: "partly cloudy", 3: "cloudy", 45: "fog", 48: "freezing fog",
    51: "light drizzle", 53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle",
    61: "light rain", 63: "rain", 65: "heavy rain", 66: "freezing rain", 67: "freezing rain",
    71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "light showers", 81: "showers",
    82: "heavy showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm",
    96: "thunderstorm with hail", 99: "thunderstorm with hail",
}


def _weather_word(code):
    return _WEATHER_WORDS.get(code, "unknown")


def _forecast_days(daily):
    """One row per day with its weekday: small models misread parallel lists."""
    rows = []
    for index, day in enumerate(daily["time"]):
        row = {"day": f"{date.fromisoformat(day):%A} {day}"}
        for key, values in daily.items():
            if key != "time" and isinstance(values, list) and index < len(values):
                row[key] = _weather_word(values[index]) if key == "weather_code" else values[index]
        if "weather_code" in row:
            row["weather"] = row.pop("weather_code")
        rows.append(row)
    return rows


# What a model writes when the user named no place; geocoding would turn "home" into a town.
_NO_PLACE = re.compile(
    r"(?:(?:my|your|the|user'?s?|users|current|local|home|default|here|near|nearby|me|auto|unknown|none|null|n/?a|"
    r"location|area|city|town|place|position)[\s_\-.]*)+", re.I)


def _time_zone_city() -> str:
    """The city that names the user's time zone, such as Tokyo for Asia/Tokyo."""
    from src.user_time import get_user_tz_name
    region, _, city = str(get_user_tz_name() or "").rpartition("/")
    return "" if not region or region.startswith("Etc") else city.replace("_", " ")


class WeatherTool:
    async def execute(self, content: str, ctx: dict) -> dict:
        try:
            args = json.loads(content) if content.strip().startswith("{") else {"location": content}
            if not isinstance(args, dict):
                return {"error": "get_weather expects a location string or JSON object", "exit_code": 1}
            location = str(args.get("location") or "").strip()
            assumed = not location or bool(_NO_PLACE.fullmatch(location))
            if assumed:
                location = _time_zone_city()
            if not location:
                return {"error": "The user named no place and their area is unknown. Ask which city they mean.", "exit_code": 1}
            if len(location) > 160:
                return {"error": "get_weather requires a location (up to 160 characters)", "exit_code": 1}

            geo_url = "https://geocoding-api.open-meteo.com/v1/search?" + urllib.parse.urlencode({
                "name": location, "count": 1, "language": "en", "format": "json",
            })
            geo = await asyncio.to_thread(_get_json, geo_url)
            places = geo.get("results") or []
            if not places:
                return {"error": f"No location found for {location!r}", "exit_code": 1}
            place = places[0]
            forecast_url = "https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode({
                "latitude": place["latitude"],
                "longitude": place["longitude"],
                "current": "temperature_2m,relative_humidity_2m,precipitation,weather_code,wind_speed_10m",
                "daily": "temperature_2m_max,temperature_2m_min,precipitation_probability_max,weather_code",
                "forecast_days": 3,
                "timezone": place.get("timezone") or "auto",
            })
            forecast = await asyncio.to_thread(_get_json, forecast_url)
            current = forecast.get("current") or {}
            daily = forecast.get("daily") or {}
            if not current.get("time") or not daily.get("time"):
                return {"error": "Weather provider returned incomplete forecast data", "exit_code": 1}
            place_parts = list(dict.fromkeys(filter(None, [place.get("name"), place.get("admin1"), place.get("country")])))
            data = {
                "location": ", ".join(place_parts),
                "timezone": forecast.get("timezone"),
                "current": current,
                "current_units": forecast.get("current_units") or {},
                "daily": daily,
                "daily_units": forecast.get("daily_units") or {},
                "source": forecast_url,
                "provider": "Open-Meteo",
            }
            data["daily"] = _forecast_days(daily)
            if current.get("weather_code") is not None:
                data["current"] = {**current, "weather": _weather_word(current["weather_code"])}
            if assumed:
                data["note"] = (f"The user named no place. {place.get('name')} is a guess from their time zone: "
                                "say so in the answer, and that they can name another city.")
            return {"output": json.dumps(data, ensure_ascii=False), "exit_code": 0, "evidence_status": "available"}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            return {"error": f"Weather lookup failed: {exc}", "exit_code": 1}
