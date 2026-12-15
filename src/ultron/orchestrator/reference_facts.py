"""Small offline reference and live primary sources for well-defined questions."""

from __future__ import annotations

import json
import re
from datetime import date
from functools import lru_cache
from html import unescape
from importlib.resources import files

import httpx

_CAPITAL = re.compile(
    r"(?:what(?: is|'s) (?:the )?capital (?:city )?of|"
    r"which city is (?:the )?capital of)\s+(.+)|what(?: is|'s) (.+?)'s capital"
)
_POPULATION = re.compile(
    r"(?:how many people (?:live|reside) in|what(?: is|'s) (?:the )?"
    r"(?:current )?population of)\s+([\w -]+)"
)
_NOVEL_RECORD = re.compile(
    r"(?:what(?: is|'s)|which is|what was|name) the longest (?:book|novel)"
    r"(?: ever(?: written| published)?| in the world| of all time)?"
)
_GUINNESS = "https://www.guinnessworldrecords.com/world-records/longest-novel"


def _normalized(text: str) -> str:
    return " ".join(text.casefold().replace("’", "'").split()).strip(" ?!.")


@lru_cache(maxsize=1)
def _countries() -> dict[str, tuple[str, str, str]]:
    path = files(__package__).joinpath("country_capitals.json")
    return {
        name.casefold(): (name, code, city)
        for name, code, city in json.loads(path.read_text(encoding="utf-8"))
    }


def capital(text: str) -> tuple[str, str, str] | None:
    match = _CAPITAL.fullmatch(_normalized(text))
    if match:
        return _countries().get((match[1] or match[2]).removeprefix("the "))
    return None


def search_terms(text: str) -> str:
    query = _normalized(text)
    subject = _POPULATION.fullmatch(query)
    if subject:
        return (
            f"{subject[1]} resident population inhabitants "
            f"{date.today().year} official statistics"
        )
    if _NOVEL_RECORD.fullmatch(query):
        return "Guinness World Records longest novel characters"
    return re.sub(
        r"^(?:please )?(?:search (?:the web )?for|look up)\s+",
        "",
        text.strip(),
        flags=re.I,
    )


def primary_fact(text: str, timeout: float) -> tuple[str, str, str] | None:
    """Return an attributed answer or let the general search engine take over."""
    query = _normalized(text)
    population = _POPULATION.fullmatch(query)
    if population:
        country = _countries().get(population[1].removeprefix("the "))
        if not country:
            return None
        name, code, _ = country
        url = f"https://api.worldbank.org/v2/country/{code}/indicator/SP.POP.TOTL"
        response = httpx.get(
            url, params={"format": "json", "mrnev": 1}, timeout=timeout
        )
        response.raise_for_status()
        payload = response.json()
        if isinstance(payload, list) and len(payload) == 2 and payload[1]:
            row = payload[1][0]
            year, value = str(row.get("date", "")), row.get("value")
            if (
                row.get("countryiso3code") == code
                and re.fullmatch(r"\d{4}", year)
                and type(value) is int
                and value > 0
            ):
                link = (
                    "https://data.worldbank.org/indicator/SP.POP.TOTL?locations="
                    + row["country"]["id"]
                )
                return (
                    f"The World Bank's latest annual estimate for {name} is "
                    f"{value:,} people ({year}).",
                    f"World Bank · {name}",
                    link,
                )
    elif _NOVEL_RECORD.fullmatch(query):
        response = httpx.get(_GUINNESS, timeout=timeout)
        response.raise_for_status()
        for para in re.findall(r"<p\b[^>]*>(.*?)</p>", response.text, re.I | re.S):
            paragraph = " ".join(unescape(re.sub(r"<[^>]+>", "", para)).split())
            match = re.match(
                r"(.{2,160}?) by (.{2,80}?) contains an estimated "
                r"([\d,]+) characters\b",
                paragraph,
            )
            if match:
                title, author, count = match.groups()
                return (
                    f"By character count, Guinness lists {title} by {author} "
                    f"as the longest novel, at about {count} characters.",
                    "Guinness World Records · Longest novel",
                    _GUINNESS,
                )
    return None
