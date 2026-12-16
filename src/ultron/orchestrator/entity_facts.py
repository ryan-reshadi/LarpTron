"""Resolve an entity and a property by name against the live Wikidata catalog."""

import re
import time

import httpx

_PROPERTY = re.compile(
    r"what(?: is|'s) (?:the )?([\w -]{2,45}) of (?:the )?([\w -]{2,65})", re.I
)
_API = "https://www.wikidata.org/w/api.php"


def slots(question):
    return _PROPERTY.fullmatch(question.strip().rstrip("?.!"))


def lookup(subject, attribute, deadline):
    def request(**params):
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError
        response = client.get(
            _API, params={"format": "json", **params}, timeout=min(3, left)
        )
        response.raise_for_status()
        return response.json()

    def search(label, kind):
        hits = request(
            action="wbsearchentities", search=label, language="en", type=kind, limit=1
        )
        for item in hits.get("search", []):
            if item.get("match", {}).get("text", "").casefold() == label.casefold():
                return item["id"]
        return None

    with httpx.Client(
        headers={
            "User-Agent": "OpenUltron QA (https://github.com/openjarvis/openjarvis)"
        }
    ) as client:
        entity = search(subject, "item")
        prop = search(attribute, "property")
        if not entity or not prop:
            return []
        claims = (
            request(action="wbgetclaims", entity=entity, property=prop)
            .get("claims", {})
            .get(prop, [])
        )
        usable = [
            row
            for row in claims
            if row.get("rank") != "deprecated"
            and row.get("mainsnak", {}).get("snaktype") == "value"
            and "P582" not in row.get("qualifiers", {})
        ]
        preferred = [row for row in usable if row.get("rank") == "preferred"]
        rows = preferred or usable
        if len(rows) != 1:
            return []
        row = rows[0]
        snak = row["mainsnak"]
        value = snak["datavalue"]["value"]

        def label(qid):
            return request(
                action="wbgetentities", ids=qid, props="labels", languages="en"
            )["entities"][qid]["labels"]["en"]["value"]

        when = ""
        dates = row.get("qualifiers", {}).get("P585", [])
        if dates:
            when = " (" + dates[0]["datavalue"]["value"]["time"][1:5] + ")"
        if snak["datatype"] == "wikibase-item":
            display = label(value["id"])
        elif snak["datatype"] == "quantity":
            if not when:
                return []
            display = value["amount"].lstrip("+")
            if value["unit"] != "1":
                unit = value["unit"].rsplit("/", 1)[-1]
                if not re.fullmatch(r"Q\d+", unit):
                    return []
                display += " " + label(unit)
        elif snak["datatype"] == "string":
            display = value
        else:
            return []
        return [
            {
                "title": f"Wikidata · {subject}",
                "url": f"https://www.wikidata.org/wiki/{entity}#{prop}",
                "snippet": f"{subject.capitalize()} — {attribute}{when}: {display}.",
                "exact_property": True,
            }
        ]
