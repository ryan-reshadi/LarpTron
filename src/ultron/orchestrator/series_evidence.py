"""Read dated cells without losing their row, heading or reference period."""

import re
import time
from dataclasses import dataclass, replace

from lxml import html

YEAR = re.compile(r"(?:19|20)\d\d")
_NUMBER = re.compile(r"-?\d+(?:,\d{3})*(?:\.\d+)?\s*%?")
_FILLER = set(
    "how many much what was did were is are does do the of in for from during "
    "to by at on per year total a an and".split()
)


@dataclass(frozen=True)
class Cell:
    entity: str
    heading: str
    period: str
    value: str
    scope: str
    indirect: bool


def _words(text):
    return set(re.findall(r"[^\W\d_]+", text.casefold())) - _FILLER


def annual_request(question):
    """Separate a named entity, action and count from a single calendar year."""
    name = r"([A-Z][\w'-]+(?: (?:of|the|and|[A-Z][\w'-]+)){0,6})"
    match = re.fullmatch(
        rf"(?i:how many) ([a-z]+s|people) (?:([a-z]+ed) (?:the )?{name}"
        rf"|did (?:the )?{name} ([a-z]+)) (?:in|during) ((?:19|20)\d\d)\??",
        question.strip(),
    )
    if not match:
        return None
    unit, active, subject, agent, action, year = match.groups()
    return subject or agent, year, unit, active or action


def dated_property(question):
    """Identify a named subject, year and explicit metric."""
    name = r"(?P<name>[A-Z][\w'-]*(?: (?:of|the|and|[A-Z][\w'-]*)){0,6})"
    metric = r"(?P<metric>[A-Za-z]+(?: [A-Za-z]+){0,5})"
    period = r" (?i:in|for|during) ((?:19|20)\d\d)\??"
    for form in (
        rf"(?i:how much did) {name} "
        rf"(?i:earn|generate|record|report|receive|have) (?i:in) {metric}",
        rf"(?i:what was) {name}['’]s {metric}",
        rf"(?i:what was the) {metric} (?i:of) {name}",
        rf"(?i:how many) {metric} (?i:did) {name} (?i:have)",
    ):
        match = re.fullmatch(form + period, question.strip())
        if match:
            return (
                match["name"],
                match[3],
                match["metric"].casefold().removeprefix("number of "),
            )
    return None


def property_cells(body, request, section):
    """Keep a named annual column's scale attached to its exact year row."""
    name, year, metric = request
    try:
        root = html.fromstring(body, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.ParserError):
        return []
    for node in root.xpath("//sup[contains(@class,'reference')]|//style|//script"):
        node.drop_tree()
    for br in root.xpath("//br"):
        br.tail = " " + (br.tail or "")
    results = []
    for table in root.xpath("//table")[:20]:
        rows = table.xpath("./tbody/tr|./tr|./thead/tr")
        if not 3 <= len(rows) <= 1500 or table.xpath(".//table|.//*[@rowspan>1]"):
            continue
        keys, start = _columns(rows)
        if not keys or keys[0].casefold() != "year":
            continue
        caption = " ".join(table.xpath("string(./caption)").split())
        if len(caption) > 120 or re.search(
            r"\b(?:quarter\w*|fiscal|monthly|weekly|estimates?|subset|excluding|only)\b",
            section + " " + caption,
            re.I,
        ):
            continue
        if (
            _words(caption)
            - _words(name + " " + metric)
            - {"key", "annual", "statistics", "data", "business", "trends", "figures"}
        ):
            continue
        for i, key in enumerate(keys[1:], 1):
            label, _, units = key.partition("(")
            label = re.sub(r"^number of ", "", label.strip().casefold())
            if label != metric:
                continue
            currency = re.fullmatch(
                r"((?:[A-Z]{1,3})?[$£€¥]|[A-Z]{3})\s*(k|m|b|bn|mn|t|million|billion|thousand)?\)",
                units,
            )
            if (
                "(" in key
                and not currency
                and not re.fullmatch(
                    r"(?:k|m|km|kg|tonnes|million|billion|thousand|%)\)", units
                )
            ):
                continue
            for row in rows[start:]:
                cells = row.xpath("./th|./td")
                if len(cells) != len(keys) or row.xpath("./*[@colspan>1]"):
                    continue
                if cells[0].text_content().strip() != year:
                    continue
                value = cells[i].text_content().strip().replace("−", "-")
                if not re.fullmatch(r"-?\d+(?:,\d{3})*(?:\.\d+)?%?", value):
                    continue
                heading = key
                if currency:
                    if value.endswith("%"):
                        continue
                    scale = {
                        "k": "thousand",
                        "m": "million",
                        "mn": "million",
                        "b": "billion",
                        "bn": "billion",
                        "t": "trillion",
                    }
                    suffix = currency[2] or ""
                    value = f"{currency[1]} {value} {scale.get(suffix, suffix)}".strip()
                    heading = key.partition("(")[0].strip()
                results.append(Cell(name, heading, year, value, caption, False))
    return results if len(results) == 1 else []


def _columns(rows):
    """Resolve a flat header or one further level of explicit column groups."""
    top = rows[0].xpath("./th")
    if not top or rows[0].xpath("./td"):
        return [], 0

    def label(cell):
        return " ".join(cell.text_content().split())

    if not rows[0].xpath("./th[@rowspan>1 or @colspan>1]"):
        return [label(c) for c in top], 1
    lower = rows[1].xpath("./th")
    if not lower or rows[1].xpath("./td|./th[@rowspan>1 or @colspan>1]"):
        return [], 0
    keys = []
    cursor = 0
    for cell in top:
        depth, width = cell.get("rowspan", "1"), cell.get("colspan", "1")
        if depth == "2" and width == "1":
            keys.append(label(cell))
        elif depth == "1" and re.fullmatch(r"[1-9]\d?", width):
            end = cursor + int(width)
            if end > len(lower) or not label(cell):
                return [], 0
            for child in lower[cursor:end]:
                if not label(child):
                    return [], 0
                keys.append(label(cell) + " " + label(child))
            cursor = end
        else:
            return [], 0
    return (keys, 2) if cursor == len(lower) else ([], 0)


_COUNT_VERBS = {
    "used",
    "handled",
    "served",
    "received",
    "recorded",
    "receive",
    "handle",
    "serve",
    "record",
    "have",
}


def missing_action(question, text):
    request = annual_request(question)
    if not request or request[3] in _COUNT_VERBS:
        return False
    action = request[3]
    stem = action.removesuffix("ed").removesuffix("e")
    return len(stem) >= 4 and not re.search(r"\b" + re.escape(stem[:6]), text, re.I)


def entity_cells(body, request, section_title=""):
    """The article supplies the entity and the record supplies the period."""
    name, year, unit, action = request
    try:
        root = html.fromstring(body, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.ParserError):
        return []
    for node in root.xpath("//sup[contains(@class,'reference')]|//style|//script"):
        node.drop_tree()
    results = []
    for table in root.xpath("//table")[:12]:
        rows = table.xpath("./tbody/tr|./tr|./thead/tr")
        if len(rows) < 2 or len(rows) > 1500 or table.xpath(".//table"):
            continue
        keys, start = _columns(rows)
        if (
            not keys
            or len(keys) != len(set(keys))
            or not all(keys)
            or keys[0].casefold() != "year"
        ):
            continue
        caption = " ".join(table.xpath("string(./caption)").split())
        if len(caption) > 140 or re.search(
            r"\b(?:fiscal|quarter|monthly|only|excluding|subset|estimates?)\b",
            caption,
            re.I,
        ):
            continue
        if (
            _words(caption)
            - _words(name + " " + section_title)
            - {unit, "statistics", "annual", "operations", "data", "figures", "counts"}
        ):
            continue
        columns = []
        for i, heading in enumerate(keys):
            words = _words(heading)
            if unit not in words or re.search(r"[%\d/]", heading):
                continue
            remaining = words - {unit, "numbers", "number", "count", "annual"}
            if action in _COUNT_VERBS:
                if remaining - _COUNT_VERBS:
                    continue
            else:
                stem = action.removesuffix("ed").removesuffix("e")
                if (
                    len(stem) < 3
                    or not remaining
                    or remaining
                    - {stem + suffix for suffix in ("", "e", "ed", "ing", "s", "es")}
                ):
                    continue
            columns.append(i)
        if len(columns) != 1 or any(
            row.xpath("./*[@rowspan>1]") for row in rows[start:]
        ):
            continue
        column = columns[0]
        for row in rows[start:]:
            cells = row.xpath("./th|./td")
            if len(cells) != len(keys) or row.xpath("./*[@colspan>1]"):
                continue
            if cells[0].text_content().strip() != year:
                continue
            value = cells[column].text_content().strip()
            if re.fullmatch(r"\d+(?:,\d{3})*", value):
                heading = re.sub(r" (?:Numbers?|Count)$", "", keys[column], flags=re.I)
                results.append(Cell(name, heading, year, value, caption, False))
    return results if len(results) == 1 else []


def _matches(name, question):
    if len(name) < 2 or len(name) > 80 or not name[0].isalpha():
        return False
    if re.search(r"\b" + re.escape(name) + r"\b", question, re.I):
        return True
    # Use only a unique multiword expansion of an explicitly capitalized
    # abbreviation. Display the full publisher label in the result.
    initials = "".join(w[0] for w in name.split() if w[0].isupper())
    return len(initials) >= 2 and initials in re.findall(r"\b[A-Z]{2,}\b", question)


def _year_end(keys, rows, title, question, year):
    """Resolve annual series whose date column repeats the metric and symbol."""
    label = re.fullmatch(r"(?:(\w+) )?(?:Yearly|Annual) (.+)", keys[0], re.I)
    if not label or len(rows) < 2 or len(keys) < 2:
        return []
    symbol, metric = label.groups()
    prefix = f"{symbol} " if symbol else ""
    if keys[1].casefold() != (prefix + metric).casefold():
        return []
    # Bind the symbol and complete entity to the same metric in the page title.
    name = re.match(
        (rf"\({re.escape(symbol)}\) " if symbol else "")
        + rf"([\w -]{{2,65}}?) {re.escape(metric)}(?:\s*[:|–-]|$)",
        title,
        re.I,
    )
    if not name or not _matches(name[1], question):
        return []
    wanted = _words(question) - {"earn", "earned", "annual", "yearly"}
    if wanted != _words(name[1] + " " + metric):
        return []
    values = {}
    for row in rows:
        if len(row) != len(keys):
            return []
        date = re.fullmatch(r"((?:19|20)\d\d)-12-31", row[0])
        if not date or date[1] in values:
            return []
        values[date[1]] = row[1]
    value = values.get(year, "")
    if not re.fullmatch(r"-?[$€£¥]?\d+(?:,\d{3})*(?:\.\d+)?[KMBT%]?", value):
        return []
    return [Cell(name[1], metric, year, value, f"year ended {year}-12-31", False)]


def extract(body, title, question):
    """Accept flat annual data in either long or wide format."""
    years = YEAR.findall(question)
    if len(years) != 1 or re.findall(r"\d+", question) != years:
        return []
    try:
        root = html.fromstring(body, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.ParserError):
        return []
    for node in root.xpath("//sup[contains(@class,'reference')]|//style|//script"):
        node.drop_tree()
    found = []
    for table in root.xpath("//table")[:20]:
        rows = table.xpath("./tbody/tr|./tr|./thead/tr")
        if (
            len(rows) < 2
            or len(rows) > 1500
            or table.xpath(".//table|.//*[@rowspan>1]")
        ):
            continue

        def cells(row):
            return [" ".join(x.text_content().split()) for x in row.xpath("./th|./td")]

        keys = cells(rows[0])
        if not rows[0].xpath("./th") or len(set(keys)) != len(keys) or not all(keys):
            continue
        caption = " ".join(table.xpath("string(./caption)").split())
        if len(caption) > 160:
            continue
        if not caption and re.search(r"\b(?:Yearly|Annual)\b", keys[0], re.I):
            found.extend(
                _year_end(
                    keys, [cells(row) for row in rows[1:]], title, question, years[0]
                )
            )
        records = (cells(row) for row in rows[1:] if not row.xpath("./*[@colspan>1]"))
        found.extend(_scan(keys, records, title, caption, question))
    return found if len({c.entity for c in found}) == 1 else []


def records(rows, question):
    """Only use complete, rectangular publisher records with explicit labels."""
    years = YEAR.findall(question)
    if (
        len(years) != 1
        or re.findall(r"\d+", question) != years
        or not isinstance(rows, list)
        or not 1 <= len(rows) <= 10000
        or not isinstance(rows[0], dict)
    ):
        return []
    keys = list(rows[0])
    if not 3 <= len(keys) <= 128 or any(not k or len(k) > 160 for k in keys):
        return []
    template = rows[0].keys()
    if any(
        not isinstance(r, dict)
        or r.keys() != template
        or any(type(v) not in (str, float, int, type(None)) for v in r.values())
        for r in rows
    ):
        return []
    headings = [" ".join(k.replace("_", " ").split()) for k in keys]
    if len(set(k.casefold() for k in headings)) != len(keys):
        return []
    values = (
        [str(r[k]).strip() if r[k] is not None else "" for k in keys] for r in rows
    )
    return _scan(headings, values, "", "", question, strict=True)


def streamed(keys, reader, question, deadline):
    """Scan larger downloads without retaining the entire table or a prefix."""
    years = YEAR.findall(question)
    if (
        len(years) != 1
        or re.findall(r"\d+", question) != years
        or not 3 <= len(keys) <= 128
        or any(not k or len(k) > 160 for k in keys)
    ):
        return []
    headings = [" ".join(k.replace("_", " ").split()) for k in keys]
    if len(set(k.casefold() for k in headings)) != len(keys):
        return []

    def checked():
        for i, row in enumerate(reader):
            if i >= 50000 or len(row) != len(keys) or time.monotonic() >= deadline:
                raise ValueError("Incomplete annual table")
            yield [v.strip() for v in row]

    try:
        return _scan(headings, checked(), "", "", question, strict=True)
    except ValueError:
        return []


def _scan(keys, rows, title, caption, question, *, strict=False):
    found = []
    wide = [i for i, k in enumerate(keys) if YEAR.fullmatch(k)]
    dates = [i for i, k in enumerate(keys) if k.lower() == "year"]
    if (wide and dates) or (not wide and len(dates) != 1):
        return []
    labels = {"metric", "indicator", "indicator name", "measure", "variable"}
    metadata = {
        "unit",
        "units",
        "notes",
        "note",
        "source",
        "code",
        "id",
        "country code",
        "indicator code",
    }
    dimensions = [
        i
        for i, k in enumerate(keys)
        if k.casefold() not in labels | metadata and i not in wide + dates
    ]
    names = {}
    target = int(YEAR.search(question)[0])
    for values in rows:
        if len(values) != len(keys):
            continue
        if dates and (
            not YEAR.fullmatch(values[dates[0]])
            or abs(int(values[dates[0]]) - target) > 3
        ):
            continue
        matches = []
        for i in dimensions:
            v = values[i]
            if not v or not v[0].isalpha():
                continue
            if v not in names:
                names[v] = _matches(v, question)
            if names[v]:
                matches.append(i)
        if len(matches) != 1:
            continue
        entity = values[matches[0]]
        terms = _words(question) - _words(entity)
        terms -= set(
            w.lower()
            for w in re.findall(r"\b[A-Z]{2,}\b", question)
            if w == "".join(x[0] for x in entity.split() if x[0].isupper())
        )
        if not terms:
            continue
        label = " ".join(
            v for k, v in zip(keys, values, strict=True) if k.casefold() in labels
        )
        if wide:
            entries = [(i, keys[i], label or caption or title) for i in wide]
        else:
            period = values[dates[0]]
            if not YEAR.fullmatch(period):
                continue
            entries = [
                (i, period, label if label and key.casefold() == "value" else key)
                for i, key in enumerate(keys)
                if i not in (matches[0], dates[0])
                and key.casefold() not in metadata | {"rank", "references", "#"}
                and _NUMBER.fullmatch(values[i])
            ]
            if len(entries) > 1:
                entries = [e for e in entries if terms.intersection(_words(e[2]))]
                if len(entries) != 1:
                    continue
        for i, year, heading in entries:
            if strict and any(
                j not in (matches[0], i) and values[j] for j in dimensions
            ):
                continue
            if strict and (
                not heading or (label and label != heading) or len(heading) > 160
            ):
                continue
            if not _NUMBER.fullmatch(values[i]):
                continue
            if not terms <= _words(title + " " + caption + " " + heading):
                continue
            notes = [
                v
                for k, v in zip(keys, values, strict=True)
                if k.lower() in {"note", "notes", "unit", "units"} and v
            ]
            scope = " · ".join(filter(None, ["" if wide else caption, *notes]))
            indirect = not terms <= _words(heading + " " + scope)
            if strict and _words(heading) - terms:
                indirect = True
            if ("%" in values[i] or "%" in heading or "%" in scope) and not re.search(
                r"\b(?:percent|percentage|share|fraction)\b|%", question, re.I
            ):
                indirect = True
            if len(scope) <= 200:
                if len(found) >= 512:
                    return []
                found.append(Cell(entity, heading, year, values[i], scope, indirect))
    return found if len({c.entity for c in found}) == 1 else []


def _address(sheet, row, col):
    letters = ""
    while col:
        col, offset = divmod(col - 1, 26)
        letters = chr(65 + offset) + letters
    return f"{sheet}!{letters}{row}"


def _grouped_sheet(sheet, rows, header, request, units):
    """A labelled section above a metric row may supply its entity."""
    name, year, unit, action = request
    if len(units) != 1 or units[0].casefold() != unit or rows[header].count(year) != 1:
        return []
    stem = action.removesuffix("ed").removesuffix("e")
    if len(stem) < 4 or not re.fullmatch(
        re.escape(stem) + r"(?:e|ed|ing|tion|ion|s)?", sheet, re.I
    ):
        return []
    col = rows[header].index(year)
    if sum(bool(YEAR.fullmatch(v)) for v in rows[header]) < 2:
        return []
    result = []
    for i in range(header + 2, len(rows)):
        row = rows[i]
        if col >= len(row) or not re.fullmatch(r"\d+(?:,\d{3})*", row[col]):
            continue
        labels = [v for v in rows[i - 1] if v]
        if len(labels) != 1 or not re.fullmatch(
            re.escape(name) + r"(?:\s+\(incl\.? [^()]{1,60}\))?", labels[0], re.I
        ):
            continue
        descriptors = [v for v in row[:col] if v and v[0].isalpha()]
        if len(descriptors) != 1:
            continue
        heading = descriptors[0].splitlines()[0].strip()
        if not re.fullmatch(
            r"(?:(?:worldwide|global|total) )?" + re.escape(sheet), heading, re.I
        ):
            continue
        value = f"{int(row[col].replace(',', '')):,}"
        result.append(
            Cell(
                labels[0],
                heading,
                year,
                value,
                units[0] + " · " + _address(sheet, i + 1, col + 1),
                False,
            )
        )
    return result


def workbook(data, question):
    """Project one explicit period, keeping sheet boundaries and coordinates."""
    years = YEAR.findall(question)
    if len(years) != 1 or re.findall(r"\d+", question) != years:
        return []
    year = years[0]
    request = annual_request(question)
    found = []
    for sheet, rows in data["sheets"]:
        for n, header in enumerate(rows[:30]):
            if year not in header and not any(v.casefold() == "year" for v in header):
                continue
            if request and year in header:
                found.extend(_grouped_sheet(sheet, rows, n, request, data["units"]))
            occupied = [j for j, v in enumerate(header) if v]
            if len(occupied) < 2 or occupied[-1] - occupied[0] + 1 != len(occupied):
                continue
            left, right = occupied[0], occupied[-1] + 1
            keys = header[left:right]
            if len(set(k.casefold() for k in keys)) != len(keys):
                continue
            for i, row in enumerate(rows[n + 1 :], n + 2):
                if not any(row) or any(row[:left]) or any(row[right:]):
                    break
                values = row[left:right]
                if values == keys:
                    break
                for c in _scan(keys, [values], sheet, "", question, strict=True):
                    if c.period != year:
                        continue
                    if year in keys:
                        col = keys.index(year)
                    elif values.count(c.value) == 1:
                        col = values.index(c.value)
                    else:
                        continue
                    scope = " · ".join(
                        filter(None, [c.scope, _address(sheet, i, left + col + 1)])
                    )
                    found.append(replace(c, scope=scope))
            break
    return found if len(found) == 1 else []


def select(question, hits):
    years = YEAR.findall(question)
    if len(years) != 1:
        return None
    target = years[0]
    candidates = [(c, h) for h in hits for c in h.get("_cells", ())]
    if not candidates:
        return None
    if len({c.entity for c, _ in candidates}) != 1:
        return None
    distance = min(abs(int(c.period) - int(target)) for c, _ in candidates)
    closest = [
        (c, h) for c, h in candidates if abs(int(c.period) - int(target)) == distance
    ]
    if len({c for c, _ in closest}) != 1 or distance > 3:
        return None
    c, h = closest[0]
    scope = f" ({c.scope})" if c.scope else ""
    result = f"{c.entity} — {c.heading} in {c.period}: {c.value}{scope}."
    if c.indirect:
        result = (
            f"I couldn't verify that measure for {target}. "
            "The table reports a related figure. " + result
        )
    elif distance:
        result = (
            f"I couldn't verify {target}. The nearest year was {c.period}. " + result
        )
    return (
        result,
        [{"title": h["title"], "url": h["url"]}],
        bool(distance or c.indirect),
    )
