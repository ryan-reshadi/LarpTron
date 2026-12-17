"""Resolve dated archive measurements from Open-Meteo and Formula One results."""

import math
import re
import time
from datetime import date
from decimal import Decimal
from functools import lru_cache
from threading import Lock

import httpx


def _weather(question, deadline):
    coordinates = re.findall(r"\((-?\d+(?:\.\d+)?),\s*(-?\d+(?:\.\d+)?)\)", question)
    dates = re.findall(r"\b\d{4}-\d{2}-\d{2}\b", question)
    if len(coordinates) == 1 and len(dates) == 2:
        coordinates *= 2
    elif len(dates) == 1 and len(coordinates) == 2:
        dates *= 2
    if not 1 <= len(dates) == len(coordinates) <= 2:
        return []
    hits = []
    for (lat, lon), day in zip(coordinates, dates, strict=True):
        if (
            abs(float(lat)) > 90
            or abs(float(lon)) > 180
            or date.fromisoformat(day) >= date.today()
        ):
            return []
        url = (
            f"https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}"
            f"&start_date={day}&end_date={day}&daily=temperature_2m_max"
        )
        data = fetch_observation(url, deadline)
        daily = data["daily"]
        if daily["time"] != [day] or data["daily_units"]["temperature_2m_max"] != "°C":
            return []
        value = daily["temperature_2m_max"][0]
        if type(value) not in (int, float) or not math.isfinite(value):
            return []
        unit = "°C"
        if re.search(r"fahrenheit|°f\b", question, re.I):
            value = Decimal(str(value)) * 9 / 5 + 32
            unit = "°F"
        hits.append(
            _hit(
                url,
                "Open-Meteo",
                "daily maximum temperature",
                unit,
                f"({lat}, {lon})",
                day,
                str(value),
            )
        )
    return hits


def _race_results(question, deadline):
    rounds = re.findall(r"\bround\s+(\d{1,2})\b", question, re.I)
    years = re.findall(r"\b(?:19|20)\d{2}\b", question)
    if len(years) == 1:
        years *= len(rounds)
    if not 1 <= len(rounds) == len(years) <= 2:
        return []
    hits = []
    for number, year in zip(rounds, years, strict=True):
        url = f"https://api.jolpi.ca/ergast/f1/{year}/{int(number)}/results.json"
        season_url = f"https://api.jolpi.ca/ergast/f1/{year}/results/1.json?limit=100"
        season = archive(season_url, deadline)["MRData"]["RaceTable"]["Races"]
        races = [race for race in season if race["round"] == str(int(number))]
        if (
            len(races) != 1
            or races[0]["season"] != year
            or int(races[0]["round"]) != int(number)
        ):
            return []
        winner = next((r for r in races[0]["Results"] if r["position"] == "1"), None)
        if winner is None:
            return []
        hit = _hit(
            url,
            "Jolpica F1",
            "winner's lap count",
            "laps",
            races[0]["raceName"],
            year,
            int(winner["laps"]),
        )
        hit["archive_url"] = season_url
        hits.append(hit)
    return hits


@lru_cache(maxsize=1)
def _publisher_client():
    return httpx.Client(follow_redirects=True)


def fetch_observation(url, deadline):
    """Retry a transient connection failure once inside the caller's deadline."""
    for attempt in range(2):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        try:
            response = _publisher_client().get(url, timeout=min(3.5, remaining))
        except httpx.TransportError:
            if attempt:
                raise
            continue
        if (
            not attempt
            and response.status_code in (502, 503, 504)
            and "retry-after" not in response.headers
        ):
            continue
        response.raise_for_status()
        return response.json()


_ARCHIVES = {}
_ARCHIVE_LOCK = Lock()


def archive(url, deadline, *, loader=None):
    """Reuse publisher series for up to 15 minutes across related questions."""
    with _ARCHIVE_LOCK:
        cached = _ARCHIVES.get(url)
        if cached and cached[0] > time.monotonic():
            return cached[1]
    data = (loader or fetch_observation)(url, deadline)
    with _ARCHIVE_LOCK:
        if len(_ARCHIVES) >= 128:
            _ARCHIVES.pop(next(iter(_ARCHIVES)))
        _ARCHIVES[url] = time.monotonic() + 900, data
    return data


def _hit(url, publisher, metric, unit, entity, period, value):
    measure = f"{metric} ({unit})"
    return {
        "title": f"{publisher} · {metric}",
        "url": url,
        "snippet": f"{entity}, {period}: {value} {unit} ({metric}).",
        "observation": {
            "series": measure,
            "measure": measure,
            "entity": entity,
            "period": period,
            "value": value,
        },
    }


def resolver(question):
    from ultron.orchestrator import survey_data

    if survey_data.request(question):
        return survey_data.resolve
    text = question.casefold()
    if re.search(
        r"\b(?:daily (?:maximum|max|high) temp(?:erature)?|"
        r"(?:highest|maximum) temperature)\b",
        text,
    ) and ("open-meteo" in text or re.search(r"\(-?\d+(?:\.\d+)?,\s*-?\d", text)):
        return _weather
    if (
        re.search(r"formula (?:one|1)|\bf1\b", text)
        and "winner" in text
        and "lap" in text
    ):
        return _race_results
    return None
