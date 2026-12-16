"""Find observations through the World Bank's published country and indicator indexes.

Only identifiers and measure labels are cached. Observations are fetched for
the requested period. The catalog carries no preselected countries or series.
"""

import math
import re
import time
from collections import Counter
from functools import lru_cache

import httpx

from ultron.orchestrator.public_observations import archive

_BASE = "https://api.worldbank.org/v2"
_STOP = set(
    (
        "a an at in of for on and to by with the was is what how many much "
        "from between as world bank"
    ).split()
)


@lru_cache(maxsize=2)
def _index(resource):
    path = {
        "country": "country?format=json&per_page=400",
        "indicator": "source/2/indicator?format=json&per_page=20000",
    }[resource]
    result = httpx.get(f"{_BASE}/{path}", timeout=2.5)
    result.raise_for_status()
    payload = result.json()
    if (
        not isinstance(payload, list)
        or len(payload) != 2
        or not isinstance(payload[1], list)
    ):
        raise ValueError("invalid index")
    return tuple(
        (r["id"], r["name"]) for r in payload[1] if r.get("id") and r.get("name")
    )


def _terms(text):
    return set(re.findall(r"[a-z]+", text.lower())) - _STOP


def candidates(question):
    """Retrieve candidate series by inverse document frequency; the model chooses."""
    entries = _index("indicator")
    query = _terms(question)
    labels = [(code, label, _terms(label)) for code, label in entries]
    freq = Counter(term for _, _, terms in labels for term in terms)

    def score(row):
        terms = row[2]
        return sum(
            math.log(1 + len(entries) / freq[t]) for t in terms & query
        ) / math.sqrt(max(1, len(terms)))

    def named(row):
        # "Land area (sq. km)" has a different subject from "Surface area".
        phrase = row[1].split(" (", 1)[0].casefold()
        return (
            len(phrase)
            if re.search(r"\b" + re.escape(phrase) + r"\b", question, re.I)
            else 0
        )

    ranked = sorted(labels, key=lambda row: (named(row), score(row)), reverse=True)
    # Include concise series labels as well as term-rich technical labels.
    # An exact measure name can be shorter than every candidate selected by IDF.
    short = sorted(
        (row for row in labels if row[2] & query),
        key=lambda row: (len(row[2] - query), -len(row[2] & query), len(row[1])),
    )
    return list(
        dict.fromkeys(
            (code, label)
            for code, label, _ in [*ranked[:8], *short[:8]]
            if _terms(label) & query
        )
    )


def observations(question, provider, deadline, complete):
    # The index includes an aggregate named "World". Exclude the publisher's
    # name while preserving character offsets for country/period resolution.
    location_text = re.sub(r"\bworld bank\b", "          ", question, flags=re.I)
    countries = sorted(
        (m.start(), code, name)
        for code, name in _index("country")
        if (m := re.search(r"\b" + re.escape(name) + r"\b", location_text, re.I))
    )
    if not 1 <= len(countries) <= 2:
        return []
    # Common measure names differ from the publisher's display labels. Resolve
    # whole measure phrases, so e.g. rural population never selects the total.
    aliases = {
        "resident population": "Population, total",
        "total population": "Population, total",
        "population": "Population, total",
        "gdp at current prices": "GDP (current US$)",
        "nominal gdp": "GDP (current US$)",
    }
    subjects = re.findall(
        r"\bworld bank(?:'s)?\s+([\w ,().$²-]+?)\s+(?:of|in|for)\s+",
        question,
        re.I,
    )
    if len({s.casefold() for s in subjects}) > 1:
        return []
    phrase = subjects[0].strip().casefold() if subjects else ""
    canonical = aliases.get(phrase, phrase).casefold()
    exact = [
        (code, label)
        for code, label in _index("indicator")
        if canonical
        and canonical in {label.casefold(), label.split(" (")[0].casefold()}
    ]
    options = exact if len(exact) == 1 else candidates(question)
    if not options:
        return []
    # An explicitly named series can be resolved against the live catalog
    # without spending a model turn on an identifier the publisher supplied.
    if len(exact) == 1:
        indicator, label = exact[0]
    else:
        menu = "\n".join(f"{i}. {label}" for i, (_, label) in enumerate(options, 1))
        raw = complete(
            provider,
            "Which listed series answers the question? Choose the overall total "
            "unless a subgroup is specified. Return its integer ID or 0 if absent.",
            question + "\n" + menu,
            min(deadline, time.monotonic() + 4),
            6,
        )
        selected = re.fullmatch(r"\s*(\d{1,2})[.)]?\s*", raw)
        if not selected or not 1 <= int(selected[1]) <= len(options):
            return []
        indicator, label = options[int(selected[1]) - 1]
    best_name = options[0][1].split(" (", 1)[0]
    if (
        re.search(r"\b" + re.escape(best_name) + r"\b", question, re.I)
        and best_name.casefold() not in label.casefold()
    ):
        return []
    hits = []
    years = re.findall(r"\b(?:19|20)\d\d\b", question)
    if len(countries) == 1 and len(years) == 2:
        countries = countries * 2
    if len(years) > 1 and len(years) != len(countries):
        return []
    for i, (_, code, _) in enumerate(countries):
        year = years[i] if len(years) > 1 else next(iter(years), None)
        url = f"{_BASE}/country/{code}/indicator/{indicator}?format=json&" + (
            f"date={year}" if year else "mrnev=1"
        )
        if deadline <= time.monotonic():
            break
        series_url = (
            f"{_BASE}/country/{code}/indicator/{indicator}?format=json&per_page=100"
        )
        payload = archive(series_url, deadline)
        if not isinstance(payload, list) or len(payload) != 2 or not payload[1]:
            continue
        row = next(
            (
                item
                for item in payload[1]
                if (not year or item["date"] == year) and item.get("value") is not None
            ),
            None,
        )
        if (
            not row
            or row.get("countryiso3code") != code
            or row["indicator"]["id"] != indicator
            or (year and row["date"] != year)
            or type(row.get("value")) not in (float, int)
        ):
            continue
        display = (
            f"{row['value']:,.2f}" if "current US$" in label else f"{row['value']:,}"
        )
        heading = (
            f"{row['country']['value']} — {row['indicator']['value']} ({row['date']})"
        )
        hits.append(
            {
                "title": "World Bank · " + row["indicator"]["value"],
                "url": url,
                "archive_url": series_url,
                "snippet": f"{heading}: {row['value']:,}.",
                "display": f"{heading}: {display}.",
                "observation": {
                    "series": indicator,
                    "period": row["date"],
                    "entity": row["country"]["value"],
                    "value": row["value"],
                    "measure": row["indicator"]["value"],
                },
            }
        )
    return hits if len(hits) == len(countries) else []
