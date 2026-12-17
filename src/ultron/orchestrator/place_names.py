"""Optional public place-name vocabulary for search and evidence matching."""

import json
import re
import time
from collections import Counter
from threading import Lock

import httpx

_URL = "https://raw.githubusercontent.com/mledoze/countries/master/countries.json"
_LOCK = Lock()
_names = {}
_search_names = {}
_regions = {}
_retry_at = 0.0


def _index(rows):
    names = {}
    for row in rows:
        name = row["name"]["common"]
        adjective = row.get("demonyms", {}).get("eng", {}).get("m", "")
        if not all(
            re.fullmatch(r"[A-Z][A-Za-z -]{2,48}", value) for value in (name, adjective)
        ):
            continue
        names.setdefault(name.casefold(), set()).add(adjective)
    uses = Counter(word.casefold() for words in names.values() for word in words)
    return {
        name: word
        for name, words in names.items()
        for word in words
        if len(words) == 1 and uses[word.casefold()] == 1
    }


def warm(deadline, *, wait=False):
    """Load once per process, without sending any question to the catalog."""
    global _names, _search_names, _regions, _retry_at
    if _names:
        return
    timeout = max(0, min(1.5, deadline - time.monotonic())) if wait else 0
    if not _LOCK.acquire(timeout=timeout):
        return
    try:
        left = deadline - time.monotonic()
        if left < 0.4 or _names or time.monotonic() < _retry_at:
            return
        _retry_at = time.monotonic() + 300
        body = bytearray()
        with httpx.stream("GET", _URL, timeout=min(1.5, left)) as response:
            response.raise_for_status()
            for chunk in response.iter_bytes(32768):
                body.extend(chunk)
                if len(body) > 2_000_000 or time.monotonic() >= deadline:
                    return
        rows = json.loads(body)
        _regions = {
            row["name"]["common"]: (row.get("region"), row.get("cca2")) for row in rows
        }
        # Some territories share the adjective of a sovereign state. It can
        # guide retrieval but cannot by itself establish a source's scope.
        _search_names = _index(row for row in rows if row.get("independent") is True)
        _names = _index(rows)
    except (httpx.HTTPError, AttributeError, KeyError, ValueError, TypeError):
        return
    finally:
        _LOCK.release()


def adjective(name):
    return _names.get(name.casefold(), "")


def region_codes(region):
    return {
        name: code
        for name, (area, code) in _regions.items()
        if area == region and code and re.fullmatch("[A-Z]{2}", code)
    }


def search_adjective(name):
    return adjective(name) or _search_names.get(name.casefold(), "")


def alternate(question):
    """Keep all terms except the explicit place being rephrased."""
    if re.search(r"\b(?:between|versus|vs|and|or|compare)\b", question, re.I):
        return ""
    matches = list(
        re.finditer(
            r"\b(?:in|within|across) (?:the )?([A-Z][a-z]+(?: [A-Z][a-z]+)*)\b",
            question,
        )
    )
    if len(matches) != 1:
        return ""
    match = matches[0]
    word = search_adjective(match[1])
    if not word:
        return ""
    phrase = question[: match.start()] + " " + question[match.end() :]
    # Keep the adjective adjacent to its noun, without question filler.
    lead = re.match(
        r"^what (percent(?:age)?|share|fraction|proportion) of (?:the )?", phrase, re.I
    )
    if lead:
        phrase = phrase[lead.end() :].rstrip(" ?") + " " + lead[1]
        if not adjective(match[1]):
            noun = question[lead.end() : match.start()].strip()
            action = question[match.end() :].strip(" ?")
            if re.fullmatch(r"[a-z]+s", noun) and re.fullmatch(
                r"[a-z]+(?: [a-z]+){1,5}", action
            ):
                return f'"of {noun}" {match[1]} "{action}"'
            return ""
    return " ".join((word + " " + phrase).split())
