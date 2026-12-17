"""Discover annual Eurostat tables and project a single labelled JSON-stat cell."""

import csv
import io
import json
import math
import re
import time
from threading import Lock

import httpx

from ultron.orchestrator import place_names, public_observations

_BASE = "https://ec.europa.eu/eurostat/api/dissemination/"
_IGNORE = set(
    "the a an what which did does in for to of and is was were are do have has "
    "having at with percentage percent level share latest current eurostat".split()
)
_lock = Lock()
_cached = (0, ())


def _words(text):
    words = re.findall(r"\w+", text.casefold())
    return frozenset("rate" if word == "rates" else word for word in words) - _IGNORE


def _read(url, deadline, limit):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    data = bytearray()
    with httpx.stream("GET", url, timeout=min(3, remaining)) as response:
        response.raise_for_status()
        for chunk in response.iter_bytes(32768):
            data.extend(chunk)
            if len(data) > limit or time.monotonic() >= deadline:
                raise TimeoutError
    return data


def _catalog(deadline):
    global _cached
    if time.monotonic() < _cached[0]:
        return _cached[1]
    if not _lock.acquire(blocking=False):
        return ()
    try:
        raw = _read(_BASE + "catalogue/toc/txt?lang=en", deadline, 4_000_000)
        tables = {}
        for row in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")), delimiter="\t"):
            if row["type"] != "table" or not re.fullmatch(r"\w+", row["code"]):
                continue
            title = row["title"].strip()
            tables[row["code"]] = (title, _words(title))
        entries = tuple(tables.items())
        _cached = time.monotonic() + 86400, entries
        return entries
    finally:
        _lock.release()


def _cell(data, country, year, title, terms, share):
    axes = data["id"]
    if (
        data["source"] != "ESTAT"
        or data["class"] != "dataset"
        or data["label"].casefold() != title.casefold()
        or len(axes) != len(set(axes))
        or not {"geo", "time", "freq", "unit"} <= set(axes)
    ):
        return None
    offset = 0
    context = []
    for axis, size in zip(axes, data["size"], strict=True):
        cat = data["dimension"][axis]["category"]
        labels = cat["label"]
        index = cat["index"]
        if (
            not 0 < size <= 5000
            or len(labels) != size
            or set(labels) != set(index)
            or sorted(index.values()) != list(range(size))
        ):
            return None
        if axis == "geo":
            label = country
        elif axis in ("time", "freq"):
            if size != 1:
                return None
            label = next(iter(labels.values()))
            if axis == "freq" and label != "Annual":
                return None
            if axis == "time":
                if not re.fullmatch(r"\d{4}", label) or (year and year != label):
                    return None
                period = label
        elif axis == "unit":
            units = [
                k for k, v in labels.items() if not share or v.startswith("Percentage")
            ]
            if len(units) != 1:
                return None
            label = labels[units[0]]
            unit = label
        else:
            selected = [
                v
                for v in labels.values()
                if v == "Total" or (_words(v) and _words(v) <= terms)
            ]
            if size == 1:
                label = next(iter(labels.values()))
            elif len(selected) == 1:
                label = selected[0]
            else:
                return None
            if label != "Total":
                context.append(label)
        keys = [k for k, v in labels.items() if v == label]
        if len(keys) != 1:
            return None
        offset = offset * size + index[keys[0]]
    value = data["value"].get(str(offset))
    if type(value) not in (int, float) or not math.isfinite(value):
        return None
    if share and not 0 <= value <= 100:
        return None
    return period, value, unit, context


def discover(question, deadline):
    years = re.findall(r"\b(?:19|20)\d\d\b", question)
    if len(years) > 1 or re.findall(r"\d+", question) != years:
        return []
    if not years and re.search(
        r"\b(?:was|were|did|had|previous|last)\b", question, re.I
    ):
        return []
    if not place_names.region_codes("Europe") and re.search(
        r"\b(?:in|across|within) (?:the )?[A-Z][a-z]+", question
    ):
        place_names.warm(deadline, wait=True)
    places = [
        (name, code)
        for name, code in place_names.region_codes("Europe").items()
        if re.search(rf"\b{re.escape(name)}\b", question, re.I)
    ]
    if len(places) != 1:
        return []
    country, geo = places[0]
    year = years[0] if years else ""
    topic = re.sub(rf"\b{re.escape(country)}\b(?:['’]s)?", "", question, flags=re.I)
    terms = _words(topic) - set(years)
    if len(terms) < 2:
        return []
    matches = [
        (code, title) for code, (title, words) in _catalog(deadline) if words == terms
    ]
    if len(matches) != 1:
        return []
    code, title = matches[0]
    period_filter = f"time={year}" if year else "lastTimePeriod=1"
    url = f"{_BASE}statistics/1.0/data/{code}?{period_filter}"

    def download(endpoint, end):
        return bytes(_read(endpoint, end, 512_000))

    try:
        body = public_observations.archive(url, deadline, loader=download)
    except httpx.HTTPStatusError as exc:
        if (
            exc.response.status_code not in (500, 502, 503, 504)
            or "retry-after" in exc.response.headers
        ):
            raise
        url = f"{_BASE}statistics/1.0/data/{code}?geo={geo}&{period_filter}"
        body = download(url, deadline)
    data = json.loads(body)
    share = bool(re.search(r"\b(?:percent(?:age)?|share)\b|%", question, re.I))
    result = _cell(data, country, year, title, terms, share)
    if not result:
        return []
    period, value, unit, context = result
    if unit.startswith("Percentage") and not share and "rate" not in terms:
        return []
    detail = ", ".join([unit, *context])
    suffix = "%" if unit.startswith("Percentage") else ""
    text = f"{country} — {title} ({period}): {value:,}{suffix} ({detail})."
    return [
        {
            "title": "Eurostat · " + title,
            "url": url,
            "snippet": text,
            "observation": {
                "series": code,
                "period": period,
                "entity": country,
                "value": value,
                "measure": detail,
            },
        }
    ]
