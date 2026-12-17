"""Discover measurements from the public NHANES examination variable catalog."""

import json
import re
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import BoundedSemaphore

import httpx
from lxml import html

from ultron.orchestrator.question_evidence import expand_units

# This release has a single examination weight and participant key. Other
# survey cycles require checking the sampling design before combining them.
_CYCLE = "2021-2023"
_BASE = "https://wwwn.cdc.gov"
_CATALOG = (
    f"{_BASE}/nchs/nhanes/search/variablelist.aspx?Component=Examination&Cycle={_CYCLE}"
)
_FILES = f"{_BASE}/Nchs/Data/Nhanes/Public/{_CYCLE[:4]}/DataFiles/"
_SLOT = BoundedSemaphore(1)
_UNITS = {
    "cm": ("cm", 1),
    "centimeters": ("cm", 1),
    "m": ("cm", 100),
    "meters": ("cm", 100),
    "inches": ("cm", 2.54),
    "in": ("cm", 2.54),
    "ft": ("cm", 30.48),
    "feet": ("cm", 30.48),
    "kg": ("kg", 1),
    "kilograms": ("kg", 1),
    "lb": ("kg", 0.45359237),
    "lbs": ("kg", 0.45359237),
    "pounds": ("kg", 0.45359237),
}
_OPS = {
    "above": ">",
    "over": ">",
    "greater than": ">",
    "more than": ">",
    "below": "<",
    "under": "<",
    "less than": "<",
    "at least": ">=",
    "at most": "<=",
}
_SCOPE = re.compile(r"\b(?:u\.?s\.?a?|united states|americans?)\b", re.I)
_FILLER = set(
    (
        "what which how the a an is are has have does do of in with for "
        "population people residents percent percentage fraction share proportion "
        "average mean"
    ).split()
)


def request(question):
    text = expand_units(question.casefold()).strip(" ?.!")
    if not _SCOPE.search(text):
        return None
    text = _SCOPE.sub("", text)
    if re.search(r"\b(?:average|mean)\b", text):
        operation, threshold, units = "mean", None, None
    elif re.search(r"\b(?:percent(?:age)?|fraction|share|proportion)\b", text):
        match = re.search(
            r"\b("
            + "|".join(_OPS)
            + r")\s+(\d+(?:\.\d+)?)\s*([a-z]+)(?:\s+(\d+)\s+inches)?$",
            text,
        )
        if not match or match[3] not in _UNITS:
            return None
        units, factor = _UNITS[match[3]]
        threshold = float(match[2]) * factor
        if match[4]:
            if match[3] not in {"ft", "feet"} or int(match[4]) >= 12:
                return None
            threshold += int(match[4]) * 2.54
        threshold = round(threshold, 8)
        operation = _OPS[match[1]]
        text = text[: match.start()]
    else:
        return None
    if re.search(r"\d", text):
        return None
    words = set(re.findall(r"[a-z]+", text)) - _FILLER
    return (words, operation, threshold, units) if words else None


def _download(url, deadline):
    left = deadline - time.monotonic()
    if left < 0.1:
        raise TimeoutError
    with httpx.stream("GET", url, timeout=min(3, left)) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_bytes(65536):
            body.extend(chunk)
            if len(body) > 4_000_000 or time.monotonic() >= deadline:
                raise ValueError("Survey download exceeded budget")
    if url.endswith(".xpt") and not body.startswith(b"HEADER RECORD"):
        raise ValueError("Unexpected survey format")
    return bytes(body)


def _catalog(url, deadline):
    doc = html.fromstring(
        _download(url, deadline), parser=html.HTMLParser(no_network=True)
    )
    variables = []
    for tr in doc.xpath("//tr[td]"):
        cells = [" ".join(td.text_content().split()) for td in tr.xpath("./td")]
        if (
            len(cells) != 8
            or cells[-1] != "None"
            or "-".join(cells[4:6]) != _CYCLE
            or cells[6] != "Examination"
        ):
            continue
        code, label, dataset = cells[:3]
        if not all(re.fullmatch("[A-Z0-9_]+", v) for v in (code, dataset)):
            continue
        match = re.fullmatch(r"([^()]+) \((cm|kg)\)", label)
        if match:
            variables.append((code, match[1], match[2], dataset))
    return variables


def resolve(question, deadline):
    from ultron.orchestrator.public_observations import archive

    parsed = request(question)
    if not parsed or not _SLOT.acquire(blocking=False):
        return []
    try:
        words, operation, threshold, units = parsed
        deadline = min(deadline, time.monotonic() + 5.5)
        options = [
            v
            for v in archive(_CATALOG, deadline, loader=_catalog)
            if (units is None or v[2] == units)
            and words <= set(v[1].lower().split())
            and v[1].lower().split()[-1] in words
        ]
        if len(options) != 1:
            return []
        code, label, unit, dataset = options[0]
        files = [_FILES + name + ".xpt" for name in ("DEMO_L", dataset)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [
                pool.submit(archive, url, deadline, loader=_download) for url in files
            ]
            demo, data = [job.result() for job in jobs]
        if deadline - time.monotonic() < 0.4:
            return []
        plan = dict(
            demo_size=len(demo),
            data_size=len(data),
            key="SEQN",
            measurement=code,
            weight="WTMEC2YR",
            age="RIDAGEYR",
            operation=operation,
            threshold=threshold,
        )
        proc = subprocess.run(
            [
                sys.executable,
                "-I",
                "-B",
                str(Path(__file__).with_name("survey_math.py")),
            ],
            input=(json.dumps(plan) + "\n").encode() + demo + data,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=max(0.1, deadline - time.monotonic()),
            check=True,
        )
        result = json.loads(proc.stdout)
        if not result:
            return []
        n = result["count"]
        k = result["matches"]
        value = result["value"]
        if k is None:
            answer = f"Mean {label.lower()} was {value:,.2f} {unit}."
        else:
            relation = {">": "above", "<": "below", ">=": "at least", "<=": "at most"}[
                operation
            ]
            original = re.search(
                r"\b\d+(?:\.\d+)?\s*[a-z]+(?: \d+ inches)?$",
                expand_units(question.casefold()).strip(" ?.!"),
            )
            cutoff = f"{threshold:g} {unit}"
            if original and original[0] != cutoff:
                cutoff = f"{original[0]} ({cutoff})"
            article = "an" if label[0].lower() in "aeiou" else "a"
            answer = (
                f"About {value:.2f}% had {article} {label.lower()} {relation} "
                f"{cutoff}. Before weighting, {k:,} of {n:,} "
                "measured participants met that condition."
            )
            if min(k, n - k) < 30:
                answer += " Few observations support this estimate, so it is imprecise."
        answer += f" This estimate uses {_CYCLE} U.S. NHANES examination weights."
        if result["min_age"] > 0:
            answer += (
                f" Measurements start at age {result['min_age']}, "
                "so the estimate excludes younger children."
            )
        return [
            dict(
                title="CDC NHANES · " + label,
                url=_FILES + dataset + ".htm",
                archive_url=_FILES + "DEMO_L.htm",
                snippet=answer,
                display=answer,
                survey=dict(period=_CYCLE, variable=code, count=n, matches=k),
            )
        ]
    except (
        OSError,
        subprocess.SubprocessError,
        httpx.HTTPError,
        ValueError,
        html.etree.ParserError,
    ):
        return []
    finally:
        _SLOT.release()
