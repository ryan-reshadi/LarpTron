"""Project matching labeled fields from independently retrieved public articles."""

import json
import re
import time
from dataclasses import dataclass
from decimal import Decimal
from typing import NamedTuple
from urllib.parse import quote

import httpx
from lxml import html

from ultron.orchestrator import series_evidence


class MeasurementChoices(NamedTuple):
    text: str
    sources: list[dict[str, str]]


@dataclass(frozen=True)
class Article:
    title: str
    fields: tuple[tuple[str, str, str], ...]
    lead: str = ""
    alternatives: tuple[str, ...] = ()

    def citation(self):
        path = quote(self.title.replace(" ", "_"))
        return {"title": self.title, "url": "https://en.wikipedia.org/wiki/" + path}


def _parse(body):
    try:
        root = html.fromstring(body, parser=html.HTMLParser(no_network=True))
    except (ValueError, html.etree.ParserError):
        return (), "", ()
    for node in root.xpath(".//style|.//script|.//sup[contains(@class,'reference')]"):
        node.drop_tree()
    lead = " ".join(
        " ".join(
            p.text_content() for p in root.xpath("//p[not(ancestor::table)]")[:6]
        ).split()
    )[:2200]
    tables = root.xpath(
        "//table[contains(concat(' ', normalize-space(@class),' '),' infobox ')]"
    )
    if not tables:
        choices = ()
        if re.search(r"\b(?:may|can) refer to\b", lead, re.I):
            choices = tuple(
                dict.fromkeys(
                    " ".join(node.text_content().split())
                    for node in root.xpath("//li/a[@title]")[:24]
                )
            )
        return (), lead, choices
    table = tables[0]
    for node in table.xpath(
        ".//style|.//script|.//sup[contains(@class,'reference')]|.//table"
    ):
        node.drop_tree()
    for node in table.xpath(".//br|.//li"):
        node.tail = " · " + (node.tail or "")
    for node in table.xpath(".//sup"):
        node.text = "^" + (node.text or "")
    section = ""
    rows = []
    for row in table.xpath("./tr|./tbody/tr")[:200]:
        cells = row.xpath("./th|./td")
        if not cells or cells[0].tag != "th":
            continue
        label = " ".join(cells[0].text_content().split())
        if len(cells) == 1:
            section = label
        elif len(cells) == 2 and cells[1].tag == "td" and label:
            lists = cells[1].xpath(".//dl")
            if lists:
                # Never concatenate adjacent values or infer a missing total.
                for group in lists:
                    children = group.xpath("./dt|./dd")
                    pairs = list(zip(children[::2], children[1::2], strict=False))
                    if len(children) % 2 or any(
                        k.tag != "dt" or v.tag != "dd" for k, v in pairs
                    ):
                        continue
                    for k, v in pairs:
                        key = " ".join(k.text_content().split())
                        value = " ".join(v.text_content().split())
                        if key and value and len(key + value) <= 200:
                            rows.append(
                                (section, label.split(" · ")[0] + " / " + key, value)
                            )
                continue
            value = " ".join(cells[1].text_content().split()).strip(" ·")
            if value and len(value) <= 450:
                rows.append((section, label, value))
    return tuple(rows), lead, ()


def fields(body):
    return _parse(body)[0]


def grouped_counts(body, title, terms):
    groups = {}
    for section, label, value in fields(body):
        parent, sep, key = label.partition(" / ")
        if (
            sep
            and re.fullmatch(r"\d[\d,]*", value)
            and (set(re.findall(r"\w+", parent.lower())) & terms)
        ):
            groups.setdefault((section, parent), []).append((key, value))
    for (section, parent), items in groups.items():
        if len({k.casefold() for k, _ in items}) != len(items):
            continue
        counts = ", ".join(f"{key} {value}" for key, value in items)
        line = " — ".join(
            filter(None, (title, section.split(" · ")[0], parent, counts))
        )
        if len(line) <= 350:
            yield line + "."


def page_html(title, deadline, *, intro=True):
    return _parse_page(title, deadline, "text", 0 if intro else None)


def _parse_page(title, deadline, prop, section=None):
    remaining = deadline - time.monotonic()
    if remaining <= 0 or ":" in title or "|" in title:
        return None
    with httpx.stream(
        "GET",
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "parse",
            "page": title,
            "prop": prop,
            **({"section": section} if section is not None else {}),
            "format": "json",
            "formatversion": 2,
            "redirects": 1,
        },
        headers={
            "User-Agent": "OpenUltron QA/1.0 (https://github.com/openjarvis/openjarvis)"
        },
        timeout=min(2, remaining),
    ) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes(32768):
            body.extend(chunk)
            if len(body) > 1_048_576 or time.monotonic() >= deadline:
                return None
    page = json.loads(body).get("parse")
    if (
        not page
        or not all(page.get(k) for k in prop.split("|"))
        or ":" in page["title"]
    ):
        return None
    return page


def _property_section(source, request):
    """Use markup only to locate a unique table. Verify cells in rendered HTML."""
    _, year, metric = request
    heading = ""
    matches = []
    header = None
    for line in source.splitlines():
        if line.startswith("=="):
            heading = line.strip("= ")
        elif line.startswith("{|"):
            header = []
        elif line.startswith("|}"):
            header = None
        elif header is not None:
            if line.startswith("!") and len(header) < 64:
                header.append(line)
            if re.search(rf"(?:^|[|!])\s*{year}\s*(?:$|\|)", line):
                terms = set(re.findall(r"\w+", " ".join(header).casefold()))
                if "year" in terms and set(metric.split()) <= terms:
                    matches.append(heading)
                header = None
    return matches[0] if len(matches) == 1 else None


def annual_rows(question, deadline):
    """Fetch at most one relevant section, even on very large articles."""
    request = series_evidence.annual_request(question)
    prop = series_evidence.dated_property(question)
    if not request and not prop:
        return []
    name, _, unit = prop or request[:3]
    directory = _parse_page(name, deadline, "sections|wikitext" if prop else "sections")
    if not directory or directory["title"].casefold() != name.casefold():
        return []
    heading = _property_section(directory["wikitext"], prop) if prop else None
    choices = []
    for section in directory["sections"][:200]:
        label = section["line"]
        index = section["index"]
        if not re.fullmatch(r"\d{1,4}", index):
            continue
        if prop:
            if heading and label == heading:
                choices.append((1, index, section.get("anchor", ""), label))
            continue
        words = set(re.findall(r"[a-z]+", label.lower()))
        score = 4 * ("annual" in words) + 3 * bool(
            words & {"statistics", "data", "figures", "totals"}
        )
        if score and not words & {"monthly", "quarterly", "daily", "weekly"}:
            choices.append(
                (score + 2 * (unit in words), index, section.get("anchor", ""), label)
            )
    choices.sort(reverse=True)
    if not choices or (len(choices) > 1 and choices[0][0] == choices[1][0]):
        return []
    _, index, anchor, label = choices[0]
    section = _parse_page(name, deadline, "text", index)
    if not section or section["title"] != directory["title"]:
        return []
    cells = (
        series_evidence.property_cells(section["text"], prop, label)
        if prop
        else series_evidence.entity_cells(section["text"], request, label)
    )
    if not cells:
        return []
    ref = Article(directory["title"], ()).citation()
    if anchor:
        ref["url"] += "#" + quote(anchor)
    return [dict(ref, snippet="", _cells=cells)]


def _page(title, deadline):
    page = page_html(title, deadline)
    return Article(page["title"], *_parse(page["text"])) if page else None


def linked_subject(question, hits):
    """Find an unambiguous starting page actually named in the request."""
    names = {
        hit["title"]
        for hit in hits
        if hit["url"].startswith("https://en.wikipedia.org/wiki/")
        and 3 <= len(hit["title"]) <= 100
        and re.search(r"(?<!\w)" + re.escape(hit["title"]) + r"(?!\w)", question, re.I)
    }
    if not names:
        # A search may find the publisher or a biography instead of the
        # subject's own page. Only try names also present in the index.
        phrases = re.findall(
            r"\b[A-Z][\w'-]{2,}(?:\s+(?:(?:of|the|and|in)\s+)*[A-Z][\w'-]+)*",
            question.split(" ", 1)[-1],
        )
        names = {
            phrase
            for phrase in phrases
            if any(phrase in h["title"] or phrase in h["snippet"] for h in hits)
        }
        if not names:
            return None
    name = max(names, key=len)
    if all(n.casefold() in name.casefold() for n in names):
        return name
    return None


def _relationship_terms(text):
    # Use morphology to propose candidates only. The reader sees the
    # original labels and values when checking the relationship.
    return {
        re.sub(r"(?<=\w{5})(?:ed|er|or|ing)$", "", word)
        for word in re.findall(r"\w{3,}", text.casefold())
    }


def _prose_link(title, terms, hits):
    """Use a name as a lookup hint only when the source supplies the link."""
    for hit in hits:
        for line in re.split(r"(?<!\b[A-Z]\.)(?<=[.!?])\s+|\n", hit["snippet"][:900]):
            if not 20 <= len(line) <= 240 or title.casefold() not in line.casefold():
                continue
            words = _relationship_terms(line) & terms
            if not words or not terms - words:
                continue
            names = set(
                re.findall(
                    r"\b[A-Z][\w’-]+(?: (?:[A-Z]\.|[A-Z][\w’-]+))+",
                    line.replace(title, " "),
                )
            )
            if len(names) == 1:
                ref = {"url": hit["url"], "title": hit["title"]}
                return line, names.pop(), words, ref
    return None


def linked_fields(question, title, deadline, hits=()):
    """Follow source-defined relationships, preserving the full path and citations."""
    remaining = re.sub(re.escape(title), " ", question, flags=re.I)
    terms = _relationship_terms(remaining)
    terms -= set(
        "the who what when where which how was are does did for and from".split()
    )
    if len(terms) < 2:
        return []
    path, refs, choices = [], [], []
    while terms and len(refs) < 3 and time.monotonic() < deadline:
        try:
            article = _page(title, deadline)
        except (httpx.HTTPError, KeyError, ValueError, TypeError):
            article = None
        if not article or article.title.casefold() != title.casefold():
            if path:
                break
            # A named subject need not have an encyclopedia entry. An
            # indexed passage can still establish the first relationship.
            article = Article(title, ())
        citation = article.citation()
        if citation in refs:
            break
        refs.append(citation)
        matches = []
        for section, label, value in article.fields:
            words = _relationship_terms(label)
            if not words & terms or len(value) > 200:
                continue
            context = section + " / " if section and title not in section else ""
            # Some pages include a machine-readable date and its display
            # form side by side. Keep the display date in the excerpt.
            value = re.sub(r"\((\d{4})-\d\d-\d\d\)\s*(?=[^·]{0,25}\b\1\b)", "", value)
            row = f"{context}{label}: {value}"
            if path:
                line = " → ".join([*path, row])
                if len(line) <= 420:
                    choices.append((line, list(refs)))
            if terms - words and re.fullmatch(r"[^\W\d_][\w .’'()-]{2,90}", value):
                matches.append((row, value, words))
        if not matches and not path:
            link = _prose_link(title, terms, hits)
            if link:
                line, title, words, refs[0] = link
                path.append(f"“{line}” → {title}")
                terms -= words
                continue
        if len(matches) != 1:
            break
        row, value, words = matches[0]
        path.append((title + " — " if not path else "") + row)
        terms -= words
        title = value
    return choices if len(choices) <= 5 else []


def read(subject, deadline, references):
    title = re.sub(r"^the ", "", subject, flags=re.I)
    if title.islower() and " " in title:
        title = title.title()
    article = _page(title, deadline)
    if article and (article.fields or article.lead):
        return article
    if not references or deadline - time.monotonic() < 0.5:
        return None
    # Match every content word in the introduction before following an alias.
    words = set(re.findall(r"\w+", title.casefold())) - {
        "a",
        "an",
        "of",
        "the",
        "in",
        "on",
    }
    for hit in references(title, deadline):
        if hit["title"] == title:
            continue
        lead = hit["snippet"].split(". ", 1)[0].casefold()
        tokens = re.findall(r"\w+", lead)
        if len(words) >= 2 and all(
            any(t == w or (len(w) > 4 and t.startswith(w[:4])) for t in tokens)
            for w in words
        ):
            return _page(hit["title"], deadline)
    return None


def count_rows(question, deadline):
    """Match a requested count to one actual field in a subject's table."""
    text = question.strip().rstrip("?.!")
    verb = re.fullmatch(
        r"how many (?:people|persons|individuals) ([a-z]{4,})ed (?:the )?(.{2,75})",
        text,
        re.I,
    )
    noun = re.fullmatch(
        r"how many ([\w -]{2,35}) (?:does|did) (?:the )?(.{2,75}) have",
        text,
        re.I,
    )
    match = verb or noun
    if not match:
        return []
    term, subject = match.groups()
    term = term.casefold()
    if verb:
        labels = {
            term + suffix for suffix in ("ance", "ence", "ers", "ors", "ants", "ees")
        }
        labels.add(term.removesuffix("at") + "ation")
    else:
        labels = {term, "number of " + term, term.removesuffix("s") + " count"}
    # Keep a trailing date separate so a current value cannot stand in for it.
    date = re.search(r" (?:in|during|for) ((?:19|20)\d\d)$", subject, re.I)
    if date:
        subject = subject[: date.start()]
    article = read(subject, deadline, None)
    if not article:
        return []
    years = set(re.findall(r"\b(?:19|20)\d\d\b", text))
    if years:
        dates = {
            year
            for _, key, value in article.fields
            if key.casefold() in {"date", "dates", "local date"}
            for year in re.findall(r"\b[12]\d{3}\b", value)
        }
        if dates != years or len(dates) != 1:
            return []
    if article.title.casefold() != subject.casefold():
        words = set(re.findall(r"[a-z]+", subject.casefold()))
        if not years or not words <= set(
            re.findall(r"[a-z]+", article.title.casefold())
        ):
            return []
    matches = [key for _, key, _ in article.fields if key.casefold() in labels]
    if len(matches) != 1:
        return []
    rows = _project(article, matches[0])
    for row in rows:
        row["table_count"] = True
        if years:
            row["snippet"] = row["snippet"].replace(
                " — ", f" ({next(iter(years))}) — ", 1
            )
    return rows


def property_rows(subject, metric, deadline):
    """Preserve all matching labels, units and qualifications in a compact reply."""
    article = read(subject, deadline, None)
    if not article or article.title.casefold() != subject.casefold():
        return []
    return _project(article, metric)


def _project(article, metric):
    query = metric.casefold()
    rows = []
    for section, key, value in article.fields:
        head = key.casefold()
        if head in (query, "total " + query) or head.startswith(query + " ("):
            label = key
        elif section.casefold() == query:
            label = f"{section} ({key})"
        else:
            continue
        if not re.search(r"\d", value) or re.search(
            r"\b(?:citation needed|disputed|unverified|clarification needed)\b",
            value,
            re.I,
        ):
            return []
        rows.append((label, value))
    if not rows or len(rows) > 4 or len({k for k, _ in rows}) != len(rows):
        return []
    text = article.title + " — " + ". ".join(f"{k}: {v}" for k, v in rows) + "."
    if len(text) > 420:
        return []
    return [{**article.citation(), "snippet": text, "exact_property": True}]


def _year(article, metric, subject):
    values = [v for _, k, v in article.fields if k.casefold() == metric]
    if not values and metric == "date":
        values = [v for _, k, v in article.fields if k.casefold() == "local date"]
    if not values and metric == "date":
        # A more specific date field must be named in the request. Distinct
        # dates in the same year are equivalent only at year precision.
        words = set(subject.casefold().split())
        values = [
            v
            for _, k, v in article.fields
            if k.lower().endswith(" date") and set(k.lower().split()[:-1]) <= words
        ]
    if not values and metric == "date":
        # A date in an unrelated historical aside does not date the subject.
        intro = article.lead.split(". ", 1)[0]
        if (
            article.title.casefold() in intro.casefold()
            and re.search(
                r"\b(?:occurred|began|started|took place|happened|was held)\b",
                intro,
                re.I,
            )
            and len(set(re.findall(r"\b[12]\d{3}\b", intro))) == 1
        ):
            values = [intro]
    years = set()
    for value in values:
        if re.search(r"\b(?:BC|BCE|circa|approx)|\bc\.", value, re.I):
            return None
        match = re.search(r"(?<!\d)([12]\d{3})(?!\d)", value)
        if not match:
            return None
        years.add(int(match[1]))
    return years.pop() if len(years) == 1 else None


def _quantity(value):
    # Accept one explicit quantity, optionally followed by a parenthesized
    # equivalent. Never infer units from the other article.
    match = re.match(
        r"^(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s*"
        r"([a-zA-Z°µ²³/%]+(?:\^[23])?)(?=\s*(?:\(|\[|·|$))",
        value,
    )
    if not match:
        return None
    amount = Decimal(match[1].replace(",", "") + (match[2] or ""))
    unit = match[3]
    if re.search(r"·\s*\d[\d,.]*\s*" + re.escape(unit) + r"(?=\s|$)", value):
        return None
    if len(match[1]) > 18 or len(unit) > 10 or unit in {"to", "or", "and", "through"}:
        return None
    return amount, unit


def _measures(article, metric, *, equivalents=False):
    rows = {}
    for section, key, value in article.fields:
        if key.casefold() in {metric, "total " + metric}:
            name = metric
        elif key.casefold().startswith(metric + " (") and key.endswith(")"):
            name = key.casefold()[len(metric) + 2 : -1]
        elif section.casefold() == metric:
            name = key.casefold()
        else:
            continue
        quantity = _quantity(value)
        if equivalents:
            # Only a bare, parenthesized second quantity on the same row.
            match = re.fullmatch(r"[^()·]+\(([^()·]+)\)", value)
            other = _quantity(match[1]) if match and quantity else None
            quantity = other if other and other[1] != quantity[1] else None
        rows[name] = None if name in rows else quantity
    if equivalents:
        return {k: v for k, v in rows.items() if v}
    if not rows and article.title.casefold() in article.lead.casefold():
        intro = article.lead.split(". ", 1)[0]
        values = re.findall(
            r"\b"
            + re.escape(metric)
            + r"\s+(?:of|is|was)\s+(\d[\d,.]*\s+[a-zA-Z°µ²³/%]+)"
            r"(?=\s*\(|[.,]?$)",
            intro,
            re.I,
        )
        if len(values) == 1:
            rows[metric] = _quantity(values[0])
    return {k: v for k, v in rows.items() if v}


def _alternatives(ambiguous, other, year):
    if not ambiguous.alternatives or not year:
        return None
    values = []
    for name in ambiguous.alternatives:
        match = re.fullmatch(r"([12]\d{3}) " + re.escape(ambiguous.title), name, re.I)
        if match:
            delta = int(match[1]) - year
            relation = (
                f"{abs(delta)} years {'later' if delta > 0 else 'earlier'}"
                if delta
                else "same year"
            )
            values.append(f"{match[1]} ({relation})")
    if 1 < len(values) <= 6:
        return (
            f"Several events match “{ambiguous.title}”. Relative to "
            f"{other.title} ({year}), the listed dates include "
            + ", ".join(values)
            + "."
        )
    return None


def ratio(a, b, unit):
    """Format the quotient to five significant digits on ratio scales."""
    if (
        b <= 0
        or a < 0
        or re.search(r"°|(?:celsius|fahrenheit|decibels?)\b|\b(?:pH|dB)\b", unit, re.I)
    ):
        return None
    quotient = a / b
    return f"{round(quotient, 4 - quotient.adjusted()).normalize():,f}"


def compare(pair, articles):
    left, right = articles
    if not left or not right or left.title.casefold() == right.title.casefold():
        return None
    refs = [a.citation() for a in articles]
    metric = pair.metric.casefold()
    if pair.operation in {"years", "earlier", "later"}:
        a, b = (
            _year(article, metric, s)
            for article, s in zip(articles, pair.subjects, strict=True)
        )
        if a is None or b is None:
            if pair.operation == "years" and metric == "date":
                choices = _alternatives(left, right, b) or _alternatives(right, left, a)
                if choices:
                    return choices, refs
            return None
        if pair.operation == "years":
            result = f"{abs(a - b)} calendar years apart."
        elif a == b:
            return None
        else:
            winner = left if (a < b) == (pair.operation == "earlier") else right
            result = f"{winner.title} was {pair.operation}."
        label = {"born": "Birth years", "died": "Death years"}.get(
            metric, "Event start years"
        )
        assumptions = [
            f"Using {article.title} for “{subject}”."
            for article, subject in zip(articles, pair.subjects, strict=True)
            if article.title.casefold() != re.sub("^the ", "", subject.casefold())
        ]
        return " ".join(
            [
                f"{result} {label} — {left.title} ({a}) and {right.title} ({b}).",
                *assumptions,
            ]
        ), refs
    if pair.operation not in {"difference in", "ratio of"}:
        return None
    first, second = (_measures(article, metric) for article in articles)
    lines = []
    for key in first:
        if key not in second:
            continue
        a, unit = first[key]
        b, other_unit = second[key]
        if unit != other_unit:
            equivalent = _measures(right, metric, equivalents=True).get(key)
            if equivalent and equivalent[1] == unit:
                b = equivalent[0]
            else:
                equivalent = _measures(left, metric, equivalents=True).get(key)
                if not equivalent or equivalent[1] != other_unit:
                    continue
                a, unit = equivalent
        key = key.lstrip("• ")
        label = metric if key == metric else f"{metric} ({key})"
        if pair.operation == "ratio of":
            result = ratio(a, b, unit)
            if result is not None:
                lines.append(
                    f"{label.capitalize()} ratio ≈ {result}:1 "
                    f"({left.title} {a:,f} {unit}, {right.title} {b:,f} {unit})."
                )
            continue
        lines.append(
            f"The {label} difference is {abs(a - b):,f} {unit} "
            f"({left.title} {a:,f} {unit}, {right.title} {b:,f} {unit})."
        )
    if not lines and pair.operation == "ratio of":
        choices = []
        for article in articles:
            values = [
                f"{key}: {value}"
                for section, key, value in article.fields
                if (section.casefold() == metric or key.casefold() == metric)
                and re.search(r"\d", value)
            ]
            if not values or len(values) > 4:
                return None
            choices.append(f"{article.title} — " + " · ".join(values))
        if sum(map(len, choices)) < 580 and any(
            len(rows) > 1 for rows in (first, second)
        ):
            return MeasurementChoices(
                f"Which {metric} measurements should I compare? " + " | ".join(choices),
                refs,
            )
    if not 1 <= len(lines) <= 3:
        return None
    if any(
        re.search(r"\b(?:disputed|estimates vary|measurement varies)\b", a.lead, re.I)
        for a in articles
    ):
        lines.append("The sources note a dispute. I used their tabulated figures.")
    return " ".join(lines), refs
