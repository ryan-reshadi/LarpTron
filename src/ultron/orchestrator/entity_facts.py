"""Resolve an entity and a property by name against the live Wikidata catalog."""

import re
import time

import httpx

_PROPERTY = re.compile(
    r"what(?: is|'s| was) (?:the )?([\w -]{2,45}) of (?:the )?([\w -]{2,65}?)"
    r"(?: (?:in|for|during) ((?:19|20)\d{2}))?",
    re.I,
)
_API = "https://www.wikidata.org/w/api.php"


def slots(question):
    match = _PROPERTY.fullmatch(question.strip().rstrip("?.!"))
    if match and re.match("what was ", match[0], re.I) and not match[3]:
        return None
    return match


def _dated_record(row, year):
    qualifiers = row.get("qualifiers", {})
    dates = qualifiers.get("P585", [])
    # P459 records the determination method. Never relax qualifiers
    # restricting the population, geography or other scope of the value.
    # P805 links a description of this statement, not a scope restriction.
    if set(qualifiers) - {"P585", "P459", "P805"} or len(dates) != 1:
        return False
    point = dates[0].get("datavalue", {}).get("value", {})
    return (
        point.get("precision", 0) >= 9
        and point.get("time", "").startswith(f"+{year}-")
        and not point.get("before")
        and not point.get("after")
    )


def lookup(
    subject, attribute, deadline, year=None, *, quantitative=False, iso_code=False
):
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
        # Use the publisher's stable ISO alpha-3 property for joining catalogs.
        prop = "P298" if iso_code else search(attribute, "property")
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
        if year:
            rows = [row for row in usable if _dated_record(row, year)]
        else:
            preferred = [row for row in usable if row.get("rank") == "preferred"]
            rows = preferred or usable
        if len(rows) != 1:
            return []
        row = rows[0]
        snak = row["mainsnak"]
        value = snak["datavalue"]["value"]
        if iso_code:
            if (
                row.get("qualifiers")
                or not isinstance(value, str)
                or not re.fullmatch(r"[A-Z]{3}", value)
            ):
                return []
            return [
                {"code": value, "url": f"https://www.wikidata.org/wiki/{entity}#P298"}
            ]

        def label(qid):
            return request(
                action="wbgetentities", ids=qid, props="labels", languages="en"
            )["entities"][qid]["labels"]["en"]["value"]

        when = ""
        dates = row.get("qualifiers", {}).get("P585", [])
        if dates:
            when = " (" + dates[0]["datavalue"]["value"]["time"][1:5] + ")"
        method = ""
        if year:
            methods = row.get("qualifiers", {}).get("P459", [])
            if methods:
                if len(methods) != 1:
                    return []
                method = label(methods[0]["datavalue"]["value"]["id"])
                when += f" ({method})"
        observation = {}
        if quantitative and (
            snak["datatype"] != "quantity" or not year or not row.get("references")
        ):
            return []
        if snak["datatype"] == "wikibase-item":
            display = label(value["id"])
        elif snak["datatype"] == "quantity":
            if not when:
                return []
            display = value["amount"].lstrip("+")
            unit_name = ""
            if value["unit"] != "1":
                unit = value["unit"].rsplit("/", 1)[-1]
                if not re.fullmatch(r"Q\d+", unit):
                    return []
                unit_name = label(unit)
                display += " " + unit_name
            if quantitative:
                observation["observation"] = {
                    "series": f"{prop}:{value['unit']}",
                    "entity": subject,
                    "period": year,
                    "value": value["amount"],
                    "measure": attribute + (f" ({unit_name})" if unit_name else ""),
                    "method": method,
                }
        elif snak["datatype"] == "string":
            display = value
        else:
            return []
        return [
            {
                "title": f"Wikidata · {subject}",
                "url": f"https://www.wikidata.org/wiki/{entity}#{prop}",
                "snippet": f"{subject[:1].upper() + subject[1:]} — "
                f"{attribute}{when}: {display}.",
                "exact_property": True,
                **observation,
            }
        ]
