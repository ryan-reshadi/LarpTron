"""Find observations through the World Bank's published country and indicator indexes.

Look up the requested country and period in the publisher's API. Its bulk CSV
distribution supplies the same series when the record endpoint times out or
returns a retryable publisher error.
"""

import csv
import io
import math
import re
import time
import zipfile
from collections import Counter
from functools import lru_cache

import httpx

from ultron.orchestrator.public_observations import archive, fetch_observation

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
    payload = fetch_observation(f"{_BASE}/{path}", time.monotonic() + 6)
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


def _bulk_series(url, deadline):
    """Read the publisher's WDI CSV distribution in memory."""
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    response = httpx.get(url, follow_redirects=True, timeout=min(4, remaining))
    response.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(response.content)) as bundle:
        member = next(
            (
                m
                for m in bundle.infolist()
                if m.filename.startswith("API_")
                and m.filename.endswith(".csv")
                and m.file_size <= 16_000_000
            ),
            None,
        )
        if not member:
            raise ValueError("World Bank series CSV is missing")
        with bundle.open(member) as stream:
            rows = csv.reader(io.TextIOWrapper(stream, encoding="utf-8-sig"))
            header = next(
                (
                    r
                    for r in rows
                    if r[:4]
                    == [
                        "Country Name",
                        "Country Code",
                        "Indicator Name",
                        "Indicator Code",
                    ]
                ),
                None,
            )
            if not header:
                raise ValueError("World Bank series header is missing")
            return {r[1]: dict(zip(header, r)) for r in rows if len(r) == len(header)}


def _observation_rows(url, code, indicator, year, deadline):
    try:
        payload = archive(url, min(deadline, time.monotonic() + 2.5))
        if (
            isinstance(payload, list)
            and len(payload) == 2
            and isinstance(payload[1], list)
        ):
            return payload[1], None
        return [], None
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status != 429 and status < 500:
            raise
    except (TimeoutError, httpx.TransportError):
        pass
    return _bulk_observation(code, indicator, year, deadline)


def _bulk_observation(code, indicator, year, deadline):
    bulk_url = f"{_BASE}/en/indicator/{indicator}?downloadformat=csv"
    try:
        series = archive(bulk_url, deadline, loader=_bulk_series)
    except zipfile.BadZipFile as exc:
        raise ValueError("Invalid World Bank series download") from exc
    record = series.get(code, {})
    if record.get("Indicator Code") != indicator:
        return [], None
    period = year or max(
        (k for k, v in record.items() if re.fullmatch(r"\d{4}", k) and v), default=""
    )
    raw = record.get(period)
    if not raw:
        return [], None
    try:
        text = str(raw).strip()
        if not text:
            return [], None
        value = int(text) if re.fullmatch(r"-?\d+", text) else float(text)
    except (TypeError, ValueError):
        return [], None
    if not math.isfinite(value):
        return [], None
    row = {
        "countryiso3code": code,
        "country": {"value": record["Country Name"]},
        "indicator": {"id": indicator, "value": record["Indicator Name"]},
        "value": value,
        "date": period,
    }
    return [row], bulk_url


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


def _share_candidate(question, query):
    """Find a unique close match for semantic review, never for direct use."""

    def roots(words):
        return {
            "population"
            if word in {"people", "individuals", "persons"}
            else re.sub(r"(?:ing|ed|s)$", "", word)
            if len(word) >= 5
            else word
            for word in words
            if len(word) >= 3
        }

    wanted = roots(query)
    # Keep the requested denominator separate from the action. An aggregate
    # can otherwise score well on the action while losing the population.
    scope = re.search(
        r"\b(?:percent(?:age)?|share|fraction|proportion)\s+of\s+"
        r"(?:all |the )?([a-z]{3,}s\b|[a-z]+(?: [a-z]+){0,3}?"
        r"(?= (?:in|within|across)\b))",
        question,
        re.I,
    )
    group = roots(_terms(scope[1])) if scope else set()
    ranked = []
    for code, label in _index("indicator"):
        if "%" not in label or re.search(
            r"\d|[,;]|\b(?:excluding|except|including)\b", label, re.I
        ):
            continue
        head, _, unit = label.partition(" (")
        topic = roots(_terms(head))
        denominator = roots(_terms(unit) - {"total"})
        terms = topic | denominator
        common = wanted & terms
        if (
            not group <= terms
            or not wanted & topic
            or len(common) < 2
            or len(wanted - terms) > 2
            or len(terms - wanted) > 2
        ):
            continue
        ranked.append((len(common) * 3 - len(terms - wanted), code, label))
    ranked.sort(reverse=True)
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return None
    return ranked[0][1:]


def discover(question, deadline, provider=None, complete=None):
    """Resolve unbranded queries only when the live catalog has a unique match."""
    years = re.findall(r"\b(?:19|20)\d\d\b", question)
    if len(years) > 1 or re.findall(r"\d+", question) != years:
        return []
    if not years and (
        not re.search(
            r"\b(?:percent(?:age)?|proportion|share|fraction|latest|current)\b",
            question,
            re.I,
        )
        or re.search(
            r"\b(?:was|were|had|did|ever|previous|last|since|before|after|will|projected|forecast|historical)\b",
            question,
            re.I,
        )
    ):
        return []
    locations = [
        (code, name)
        for code, name in _index("country")
        if re.search(r"\b" + re.escape(name) + r"\b", question, re.I)
    ]
    if len(locations) != 1 or time.monotonic() >= deadline:
        return []
    country, name = locations[0]
    query = _terms(re.sub(re.escape(name) + r"(?:['’]s)?", "", question, flags=re.I))
    wants_share = bool(
        query & {"percent", "percentage", "share", "proportion", "fraction"}
        or "%" in question
    )
    query -= set(
        "percent percentage share proportion fraction latest did does do had has have "
        "were are which what during year".split()
    )
    matches = []
    for indicator, label in _index("indicator"):
        if ("%" in label) != wants_share:
            continue
        head, _, unit = label.partition(" (")
        topics = _terms(head)
        if len(topics) < 2 or not topics <= query:
            continue
        if len(query - topics) > 2:
            continue
        if wants_share and _terms(unit) - topics - {"total"}:
            continue
        matches.append((indicator, label))
    approximate = False
    if not matches and wants_share and provider and complete:
        candidate = _share_candidate(question, query)
        if candidate:
            matches.append(candidate)
            approximate = True
    if len(matches) != 1:
        return []
    indicator, label = matches[0]
    if approximate or query - _terms(label.partition(" (")[0]):
        if not complete or not provider:
            return []
        # Do not infer the meaning of unmatched qualifiers from word overlap.
        period = years[0] if years else "latest available"
        decision = complete(
            provider,
            "Does the indicator exactly match the question including units and scope? "
            "Reject any missing subgroup or condition. Return only yes or no.",
            question + f"\nIndicator: {name}, {period}, {label}",
            min(deadline, time.monotonic() + 4),
            4,
        )
        if decision.strip().casefold().rstrip(".") != "yes":
            return []
    return _records([(0, country, name)], years, indicator, label, deadline)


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
    if not subjects:
        for _, _, country in countries:
            possessive = re.search(
                rf"\b{re.escape(country)}['’]s\s+(.+?)"
                r"(?=\s+(?:in|for|during|according to|as of)\b|[?;]|$)",
                question,
                re.I,
            )
            if possessive:
                subjects.append(possessive[1])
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
    years = re.findall(r"\b(?:19|20)\d\d\b", question)
    return _records(countries, years, indicator, label, deadline)


def _records(countries, years, indicator, label, deadline, *, shared_series=False):
    hits = []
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
        if shared_series:
            rows, bulk_url = _bulk_observation(code, indicator, year, deadline)
        else:
            rows, bulk_url = _observation_rows(url, code, indicator, year, deadline)
        row = next(
            (
                item
                for item in rows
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
        if "%" in label:
            display = f"{row['value']:,.2f}%"
        heading = (
            f"{row['country']['value']} — {row['indicator']['value']} ({row['date']})"
        )
        hits.append(
            {
                "title": "World Bank · " + row["indicator"]["value"],
                "url": url,
                **({"archive_url": bulk_url} if bulk_url else {}),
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
