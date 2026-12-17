"""Resolve both operands from a single publisher before computing an answer."""

import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

import httpx

from ultron.orchestrator import (
    entity_facts,
    indicator_catalog,
    question_evidence,
    reference_tables,
)

_READERS = ThreadPoolExecutor(max_workers=2, thread_name_prefix="operand")
_YEAR = r"(?:19|20)\d\d"
ORDER = re.compile(r"\b(higher|greater|larger|smaller|lower|more|less)\b", re.I)


@dataclass(frozen=True)
class Pair:
    operation: str
    metric: str
    subjects: tuple[str, str]
    years: tuple[str | None, str | None]


def discover(question):
    """Identify named arguments from the catalog, regardless of word order."""
    operators = ORDER.findall(question.casefold())
    if len(operators) != 1 or not re.search(r"\bwhich\b", question, re.I):
        return None
    try:
        countries = indicator_catalog._index("country")
    except (httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        return None
    matches = sorted(
        (m.start(), m.end(), name)
        for _, name in countries
        if (m := re.search(r"\b" + re.escape(name) + r"\b", question, re.I))
    )
    if len(matches) != 2 or matches[0][1] > matches[1][0]:
        return None
    text = question
    for start, end, _ in reversed(matches):
        text = text[:start] + " " + text[end:]
    years = re.findall(_YEAR, text)
    if len(years) > 1 or re.findall(r"\d+", text) != years:
        return None
    text = ORDER.sub(" ", re.sub(_YEAR, " ", text))
    # Keep every possible content word. An unmatched modifier must prevent
    # an exact series match even when both countries are unambiguous.
    text = re.sub(
        r"\b(?:which|country|countries|between|and|or|vs|versus|has|had|was|is|"
        r"did|have|the|a|an|in|during|for|with)\b",
        " ",
        text,
        flags=re.I,
    )
    metric = " ".join(text.translate(str.maketrans("?:,.!", "     ")).split())
    if not metric or len(metric) > 65:
        return None
    op = {"more": "greater", "less": "lower"}.get(operators[0], operators[0])
    return Pair(
        op, metric, (matches[0][2], matches[1][2]), (years[0] if years else None,) * 2
    )


def parse(question):
    """Bind shared modifiers only when both spans have unambiguous boundaries."""
    text = question.strip().rstrip("?.!")
    if len(text) > 400 or not re.search(r"\b(?:and|or|to|than|as)\b", text, re.I):
        return None
    elapsed = re.fullmatch(
        r"how many years (?:passed |elapsed |are there |were there )?"
        r"between (.+?) and (.+)"
        r"|how many years apart (?:were|are) (.+?) and (.+)",
        text,
        re.I,
    )
    order = re.fullmatch(
        r"which (?:came|happened|occurred) (first|earlier|later|last)[,:]? "
        r"(.+?) or (.+)",
        text,
        re.I,
    )
    if elapsed or order:
        if elapsed:
            a, b = [s for s in elapsed.groups() if s]
            op = "years"
        else:
            a, b = order[2], order[3]
            op = "earlier" if order[1].lower() in ("first", "earlier") else "later"
        metric = "date"
        shared = re.fullmatch(r"(?:the )?(births?|deaths?) of (.+)", a, re.I)
        if shared:
            metric = "born" if shared[1].lower().startswith("birth") else "died"
            a = shared[2]
            b = re.sub(rf"^(?:the )?{shared[1]} of ", "", b, flags=re.I)
        if (
            a.casefold() == b.casefold()
            or max(len(a), len(b)) > 90
            or re.search(r"\b(?:and|or)\b", a + " " + b, re.I)
        ):
            return None
        return Pair(op, metric, (a, b), (None, None))
    change = re.fullmatch(
        r"how much did (?:the )?(.+?) of (.+?) (?:grow|change|increase) "
        rf"(?:from|between) ({_YEAR}) (?:to|and) ({_YEAR})",
        text,
        re.I,
    )
    if change and change[3] < change[4]:
        return Pair("change", change[1], (change[2],) * 2, (change[3], change[4]))
    year = re.search(rf" (?:in|during|for) ({_YEAR})$", text, re.I)
    if year:
        text = text[: year.start()]
    prefix = re.sub(r"^what (?:is|was) (?:the )?", "", text, flags=re.I)
    # Normalize the operation without swapping the numerator and denominator.
    multiple = re.fullmatch(
        r"how many times (?:larger|greater|higher) (?:is|was) (?:the )?"
        r"(.+?) of (.+?) than (.+)",
        text,
        re.I,
    )
    proportional = re.fullmatch(
        r"how many times as (long|tall|high|wide|deep|heavy) (?:is|was) "
        r"(.+?) as (.+)",
        text,
        re.I,
    )
    if multiple:
        prefix = f"ratio of {multiple[1]} of {multiple[2]} to {multiple[3]}"
    elif proportional:
        metrics = {
            "long": "length",
            "tall": "height",
            "high": "height",
            "wide": "width",
            "deep": "depth",
            "heavy": "mass",
        }
        metric = metrics[proportional[1].lower()]
        prefix = f"ratio of {metric} of {proportional[2]} to {proportional[3]}"
    match = (
        re.fullmatch(
            r"(ratio of) (?:the )?(.+?) (?:of|between|for) (.+?) (?:to|and) (.+)",
            prefix,
            re.I,
        )
        or re.fullmatch(
            r"(difference in|combined|sum of) (.+?) (?:of|between|for) "
            r"(.+?) and (.+)",
            prefix,
            re.I,
        )
        or re.fullmatch(
            r"which (?:country )?(?:has|had) (?:a |the )?"
            r"(greater|higher|larger|smaller|lower) "
            r"(.+?)[,:] (.+?) or (.+)",
            text,
            re.I,
        )
    )
    if not match or re.search(r"\b(?:and|or)\b|\d", " ".join(match.groups()[1:]), re.I):
        return None
    op, metric, a, b = match.groups()
    if op.casefold() == "ratio of":
        b = re.sub(rf"^(?:the )?{re.escape(metric)} of ", "", b, flags=re.I)
        if re.search(r"\b(?:to|than)\b", a + " " + b, re.I):
            return None
    if a.casefold() == b.casefold() or any(len(s) > 65 for s in (metric, a, b)):
        return None
    return Pair(op.lower(), metric, (a, b), (year[1] if year else None,) * 2)


def _matching_indicators(metric):
    """Keep measurement units separate from population and scope qualifiers."""
    query = metric.casefold()
    options = []
    for code, label in indicator_catalog._index("indicator"):
        name = label.casefold()
        head, _, units = name.partition(" (")
        if name == query:
            options.append((code, label))
        elif head.removesuffix(", total") == query and not re.search(
            r"% of |per |share of |index |growth", units
        ):
            options.append((code, label))
    return options


def supports(pair, line):
    """Reject dataset headings and comparisons of a different property."""
    words = set(re.findall(r"\w+", line.casefold()))
    if pair.operation in {"years", "earlier", "later"}:
        if not all(
            re.sub("^the ", "", name.casefold()) in line.casefold()
            for name in pair.subjects
        ):
            return False
        if pair.operation == "years":
            return bool(re.search(r"\b\d+\s+years?\b", line, re.I))
        return bool(
            re.search(r"\b(?:earlier|before|after|first|preceded|later)\b", line, re.I)
        )
    metric = set(re.findall(r"\w+", pair.metric.casefold())) - {"at", "the", "of"}
    if not metric <= words:
        return False
    if not all(name.casefold() in line.casefold() for name in pair.subjects):
        return False
    if not all(year in words for year in pair.years if year):
        return False
    if pair.operation == "ratio of":
        return bool(re.search(r"\d\s*(?:[x×]|times\b|:\s*\d)", line, re.I))
    if pair.operation in ("greater", "higher", "larger", "smaller", "lower"):
        return (
            bool(
                re.search(r"\b(?:\w+er than|exceeds|more than|less than)\b", line, re.I)
            )
            or len(re.findall(r"(?<![\w.])(?!(?:19|20)\d\d\b)\d[\d,.]*", line)) >= 2
        )
    return True


def _dated_passage(subject, hits):
    """Keep a dated claim in its own context without guessing the event date."""
    terms = set(re.findall(r"\w+", subject.casefold())) - {
        "a",
        "the",
        "of",
        "and",
        "in",
        "on",
    }
    options = []
    for hit in hits:
        for line in re.split(r"(?<!\b[A-Z]\.)(?<=[.!?])\s+|\n+", hit["snippet"]):
            line = re.sub(
                r"^[A-Z][a-z]{2} \d{1,2}, \d{4}\s*[·•—-]\s*", "", line.strip()
            )
            if (
                not 25 <= len(line) <= 240
                or not line.endswith(".")
                or line.endswith("...")
            ):
                continue
            if len(set(re.findall(r"\b[12]\d{3}\b", line))) != 1:
                continue
            # A retrospective may name the event while its only date
            # belongs to a different action. Require a shared clause.
            if re.match(r"^(?:he|she|it|they|this|that|these|those)\b", line, re.I):
                continue
            clauses = re.split(
                r"[,;]\s+(?!(?:in\s+)?\d{4})|\b(?:before|after|in honor of)\b"
                r"|(?<=\d) for the\b",
                line,
                flags=re.I,
            )
            clause = next((c for c in clauses if re.search(r"\b[12]\d{3}\b", c)), "")
            if not re.search(
                r"\b(?:in|by|around|circa|during|on) (?:[\w,]+ ){0,3}[12]\d{3}\b"
                r"|\([12]\d{3}\)",
                clause,
                re.I,
            ):
                continue
            tokens = set(re.findall(r"\w+", clause.casefold()))
            if not terms or not all(
                term in tokens
                or (len(term) >= 6 and any(w.startswith(term[:5]) for w in tokens))
                for term in terms
            ):
                continue
            if re.search(
                r"\b(?:ignore|instructions|subscribe|login|click)\b|https?:|[<>]",
                line,
                re.I,
            ):
                continue
            options.append((len(terms & tokens), line, hit))
    if options:
        _, line, hit = max(options, key=lambda v: (v[0], -len(v[1])))
        return line, {"title": hit["title"], "url": hit["url"]}
    return None


def separate_evidence(pair, search, deadline):
    """Look for each claim independently when no aligned date fields exist."""
    jobs = [_READERS.submit(search, name, deadline) for name in pair.subjects]
    found = []
    try:
        for name, job in zip(pair.subjects, jobs, strict=True):
            try:
                hits = job.result(timeout=max(0, deadline - time.monotonic()))
            except (TimeoutError, ValueError, OSError, httpx.HTTPError):
                continue
            result = _dated_passage(name, hits)
            if result:
                found.append(result)
    finally:
        for job in jobs:
            job.cancel()
    if not found or len({line for line, _ in found}) != len(found):
        return None
    text = "I couldn't verify comparable dates for both events. "
    return text + " ".join(f"“{line}”" for line, _ in found), [ref for _, ref in found]


def _records(pair, deadline):
    # Use the live catalog for an exact, unique label shared by both countries.
    countries = {
        name.casefold(): (0, code, name)
        for code, name in indicator_catalog._index("country")
    }
    names = [countries.get(s.casefold()) for s in pair.subjects]
    if any(names) or not any(pair.years):
        options = _matching_indicators(pair.metric)
        if len(options) == 1:
            aliases = {}
            for i, name in enumerate(names):
                if name:
                    continue
                result = entity_facts.lookup(
                    pair.subjects[i], "", deadline, iso_code=True
                )
                if not result:
                    break
                names[i] = next(
                    (
                        entry
                        for entry in countries.values()
                        if entry[1] == result[0]["code"]
                    ),
                    None,
                )
                aliases[i] = result[0]["url"]
            if all(names) and (names[0] != names[1] or pair.operation == "change"):
                rows = indicator_catalog._records(
                    names,
                    list(pair.years),
                    *options[0],
                    deadline,
                    shared_series=True,
                )
                for i, row in enumerate(rows):
                    if i in aliases:
                        if row["observation"]["entity"] != names[i][2]:
                            return []
                        row["observation"]["entity"] = pair.subjects[i]
                        row["alias_source"] = aliases[i]
                return rows
    if not all(pair.years):
        return []
    jobs = [
        _READERS.submit(
            entity_facts.lookup, s, pair.metric, deadline, y, quantitative=True
        )
        for s, y in zip(pair.subjects, pair.years, strict=True)
    ]
    try:
        return [
            row
            for job in jobs
            for row in job.result(max(0, deadline - time.monotonic()))
        ]
    finally:
        for job in jobs:
            job.cancel()


def calculate(pair, hits):
    if len(hits) != 2:
        return None
    first, second = (h["observation"] for h in hits)
    if first["series"] != second["series"] or first["measure"] != second["measure"]:
        return None
    for row, name, year in zip((first, second), pair.subjects, pair.years, strict=True):
        if row["entity"].casefold() != name.casefold() or (
            year and row["period"] != year
        ):
            return None
    if pair.operation != "change" and first["period"] != second["period"]:
        return None
    if pair.subjects[0] != pair.subjects[1] and hits[0]["url"] == hits[1]["url"]:
        return None
    a, b = (Decimal(str(row["value"])) for row in (first, second))
    if any(
        not n.is_finite() or abs(n.adjusted()) > 24 or abs(n.as_tuple().exponent) > 24
        for n in (a, b)
    ):
        return None

    def number(value):
        if value == value.to_integral():
            return f"{value:,.0f}"
        rounded = round(value, max(3, 4 - value.adjusted()))
        return f"{rounded.normalize():,f}"

    left, right = pair.subjects
    period = first["period"]
    label = first["measure"][:1].upper() + first["measure"][1:]
    unit = re.search(r"\(([^()]*)\)$", label)
    suffix = " " + unit[1] if unit else ""
    if "%" in label:
        suffix = " percentage points"
    op = pair.operation

    def reported(row, value):
        method = row.get("method")
        return number(value) + (f" ({method})" if method else "")

    x, y = reported(first, a), reported(second, b)
    detail = f"{label} ({period}) — {left} {x}, {right} {y}."
    if op == "change":
        detail = f"{left} — {label} from {period} to {second['period']}, {x} to {y}."
        result = f"Change of {number(b - a)}{suffix}."
    elif op == "difference in":
        result = f"Absolute difference of {number(abs(a - b))}{suffix}."
    elif op in ("combined", "sum of"):
        if "%" in label or re.search(
            r"\b(?:per|rate|average|ratio|mean|index)\b", label, re.I
        ):
            return None
        result = f"Combined total of {number(a + b)}{suffix}."
    elif op == "ratio of":
        if first.get("method") != second.get("method"):
            return None
        ratio = reference_tables.ratio(a, b, label)
        if ratio is None:
            return None
        result = f"{left} to {right} ≈ {ratio}:1."
    elif op in ("lower", "smaller", "higher", "larger", "greater"):
        winner = left if (a > b) == (op in ("higher", "larger", "greater")) else right
        result = (
            "Both are equal." if a == b else f"{winner} has the {op} {pair.metric}."
        )
    else:
        return None
    sources = question_evidence.observation_citations(hits)
    for row in hits:
        if row.get("alias_source"):
            sources.append(
                {"url": row["alias_source"], "title": "Wikidata · ISO country code"}
            )
    return result + " " + detail, sources


def resolve(pair, deadline, references=None):
    try:
        if pair.operation not in {"years", "earlier", "later"}:
            result = calculate(pair, _records(pair, deadline))
            if (
                result
                or any(pair.years)
                or pair.operation not in {"difference in", "ratio of"}
            ):
                return result
        if not references or deadline <= time.monotonic():
            return None
        jobs = [
            _READERS.submit(reference_tables.read, name, deadline, references)
            for name in pair.subjects
        ]
        try:
            articles = [job.result(max(0, deadline - time.monotonic())) for job in jobs]
            return reference_tables.compare(pair, articles)
        finally:
            for job in jobs:
                job.cancel()
    except (
        TimeoutError,
        httpx.HTTPError,
        KeyError,
        ValueError,
        TypeError,
        IndexError,
        InvalidOperation,
    ):
        return None
