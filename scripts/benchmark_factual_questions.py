"""Cold public-fact evaluation. Run against a fresh isolated HUD API process.

Example: python scripts/benchmark_factual_questions.py --count 100 --seed 41391
The independent grader fetches observations after the answer is received. Only
the question is posted to Ultron. Results are JSON lines; exit 1 fails the gate.
"""

import argparse
import contextlib
import json
import math
import os
import random
import re
import secrets
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psutil

_ORACLE_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


def _oracle_get(client, url):
    """Fetch an oracle observation with a bounded retry for transient errors."""
    for attempt in range(4):
        try:
            response = client.get(url)
        except httpx.TransportError:
            if attempt == 3:
                raise
            time.sleep(min(0.5 * 2**attempt, 4.0))
            continue
        if response.status_code in _ORACLE_RETRY_STATUSES and attempt < 3:
            delay = min(0.5 * 2**attempt, 4.0)
            retry_after = response.headers.get("retry-after", "").strip()
            if retry_after.isdigit():
                delay = min(float(retry_after), 5.0)
            time.sleep(delay)
            continue
        response.raise_for_status()
        return response
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class Observation:
    subject: str
    period: str
    unit: str
    url: str
    domain: str

    def read(self, client):
        response = _oracle_get(client, self.url)
        data = response.json()
        if self.domain == "weather":
            return data["daily"]["temperature_2m_max"][0]
        if self.domain == "sports":
            rows = data["MRData"]["RaceTable"]["Races"][0]["Results"]
            winner = next(row for row in rows if row["position"] == "1")
            return int(winner["laps"])
        rows = data[1]
        return next(r["value"] for r in rows if r["date"] == self.period)


_COUNTRIES = {
    "SWE": "Sweden",
    "PRT": "Portugal",
    "ESP": "Spain",
    "FRA": "France",
    "AUS": "Australia",
    "NZL": "New Zealand",
    "KEN": "Kenya",
    "MEX": "Mexico",
    "CAN": "Canada",
    "BRA": "Brazil",
    "JPN": "Japan",
    "GHA": "Ghana",
}
_SERIES = {
    "demographics": ("SP.POP.TOTL", "resident population", "people"),
    "geography": ("AG.LND.TOTL.K2", "land area", "km²"),
    "economics": ("NY.GDP.MKTP.CD", "GDP at current prices", "US dollars"),
}
_CITIES = {
    "Lisbon": (38.72, -9.14),
    "Berlin": (52.52, 13.41),
    "Tokyo": (35.68, 139.69),
    "Madrid": (40.42, -3.70),
    "Paris": (48.86, 2.35),
}


def sample(rng, domain):
    year = rng.randrange(2015, 2024)
    if domain == "weather":
        city, (lat, lon) = rng.choice(list(_CITIES.items()))
        day = f"{year}-{rng.randrange(1, 13):02}-{rng.randrange(1, 29):02}"
        return Observation(
            f"Open-Meteo daily maximum temperature at {city} ({lat}, {lon})",
            day,
            "°C",
            f"https://archive-api.open-meteo.com/v1/archive?latitude={lat}&longitude={lon}&start_date={day}&end_date={day}&daily=temperature_2m_max",
            domain,
        )
    if domain == "sports":
        race = rng.randrange(1, 17)
        return Observation(
            f"lap count of the Formula One race winner in round {race}",
            str(year),
            "laps",
            f"https://api.jolpi.ca/ergast/f1/{year}/{race}/results.json",
            domain,
        )
    code, country = rng.choice(list(_COUNTRIES.items()))
    indicator, metric, unit = _SERIES[domain]
    return Observation(
        f"World Bank {metric} of {country}",
        str(year),
        unit,
        f"https://api.worldbank.org/v2/country/{code}/indicator/{indicator}?format=json&date={year}",
        domain,
    )


def cases(seed, count):
    rng = random.Random(seed)
    domains = [*_SERIES, "weather", "sports"]
    seen = set()
    for index in range(count):
        for complex_case in (False, True):
            domain = domains[index % len(domains)]
            while True:
                a = sample(rng, domain)
                b = sample(rng, domain) if complex_case else None
                label = f"{a.subject} in {a.period}"
                q = f"What was the {label}, in {a.unit}?"
                operation = "value"
                if b:
                    if a == b:
                        continue
                    pair = f"the {label} and the {b.subject} in {b.period}"
                    operation = ("difference", "sum", "percent")[
                        (index // len(domains)) % 3
                    ]
                    if operation == "difference":
                        q = (
                            f"What was the difference in {a.unit} between {pair} "
                            "(first minus second)?"
                        )
                    elif operation == "sum":
                        q = f"What is the combined total of {pair}, in {a.unit}?"
                    else:
                        q = (
                            f"What percent was the {label} of "
                            f"the {b.subject} in {b.period}?"
                        )
                elif index % 3 == 1:
                    q = f"How large was the {label}, measured in {a.unit}?"
                if (
                    not b
                    and domain == "weather"
                    and index >= len(domains)
                    and index % 2
                ):
                    q = f"What was the {label} in degrees Fahrenheit?"
                    operation = "fahrenheit"
                if q not in seen:
                    break
            seen.add(q)
            yield q, a, b, operation


def submit(client, base, q, speech):
    cid = (
        client.post(
            base + "/api/conversations", json={"title": "Factual QA evaluation"}
        )
        .raise_for_status()
        .json()["conversation_id"]
    )
    path = f"{base}/api/conversations/{cid}"
    start = time.monotonic()
    response = (
        client.post(
            path + ("/speech" if speech else "/messages"),
            json={("transcript" if speech else "text"): q},
        )
        .raise_for_status()
        .json()
    )
    reply = (response.get("data") or {}).get("assistant_message")
    mid = response["message"]["message_id"]
    while not reply and time.monotonic() - start < 27:
        time.sleep(0.08)
        rows = client.get(path + "/messages").raise_for_status().json()["messages"]
        reply = next((row for row in rows if row.get("reply_to") == mid), None)
    elapsed = time.monotonic() - start
    events = (
        client.get(base + "/api/audit", params={"conversation_id": cid, "limit": 15})
        .raise_for_status()
        .json()["events"]
    )
    audit = next(
        (
            e.get("data")
            for e in events
            if e.get("subject_id") == mid
            and e.get("kind", e.get("event_type")) == "question_answer"
        ),
        {},
    )
    return reply or {}, elapsed, audit


def grade(client, reply, a, b, operation):
    records = [a, b] if b else [a]
    values = [Decimal(str(r.read(client))) for r in records]
    if operation == "percent":
        expected = 100 * values[0] / values[1]
    elif operation == "sum":
        expected = sum(values)
    elif operation == "difference":
        expected = values[0] - values[1]
    elif operation == "fahrenheit":
        expected = values[0] * 9 / 5 + 32
    else:
        expected = values[0]
    answer = reply.get("content", "")
    numbers = [
        Decimal(n.replace(",", ""))
        for n in re.findall(
            r"(?<!\w)-?\d+(?:,\d{3})*(?:\.\d+)?",
            re.sub(r"\b(?:19|20)\d\d(?:-\d\d-\d\d)?\b", "", answer),
        )
    ]
    # Year alone must never earn credit for the measured quantity.
    numeric = any(abs(n - expected) <= Decimal("0.005") for n in numbers)
    aliases = {
        "km²": ("km²", "km2", "sq. km", "square kilom"),
        "US dollars": ("dollar", "usd", "us$", "$"),
        "people": ("people", "residents", "population"),
        "°C": ("°c", "celsius"),
        "laps": ("lap",),
    }
    unit = any(
        word in answer.casefold() for word in (w.casefold() for w in aliases[a.unit])
    )
    if operation == "percent":
        unit = "%" in answer or "percent" in answer.lower()
    elif operation == "fahrenheit":
        unit = "°f" in answer.casefold() or "fahrenheit" in answer.casefold()
    periods = all(r.period in answer for r in records)
    # Alternate publisher pages need evidence as well; inspect the linked
    # document independently. A citation to a publisher homepage earns no credit.
    sources = [s["url"] for s in reply.get("sources", [])]

    def supports(record, value):
        for url in sources:
            if url == record.url:
                return True
            if urlsplit(url).hostname not in {
                "data.worldbank.org",
                "api.worldbank.org",
                "databank.worldbank.org",
                "archive-api.open-meteo.com",
                "api.jolpi.ca",
                "www.formula1.com",
            }:
                continue
            page = client.get(url).raise_for_status().text.replace(",", "")
            if (
                record.period in page
                and str(value) in page
                and all(
                    word.casefold() in page.casefold()
                    for word in record.subject.split()[-1:]
                    if word.isalpha()
                )
            ):
                return True
        return False

    cited = all(supports(r, v) for r, v in zip(records, values, strict=True))
    return numeric and unit and periods and cited, str(expected)


@contextlib.contextmanager
def isolated_api():
    from ultron import launcher

    launcher.load_env_file(launcher.HOME_DIR / "orchestrator.env")
    with tempfile.TemporaryDirectory(prefix="ultron-eval-") as root:
        models = launcher.HOME_DIR / "orchestrator-models.json"
        if models.is_file():
            shutil.copyfile(models, Path(root) / models.name)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        base = f"http://127.0.0.1:{port}"
        env = {
            **os.environ,
            "ULTRON_HOME": root,
            "ULTRON_PROJECT_ROOT": root,
            "ULTRON_ORCHESTRATOR_RUNTIME": "opencode",
        }
        with open(Path(root) / "api.log", "wb") as log:
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "ultron.server.orchestrator_app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                ],
                env=env,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                start = time.monotonic()
                while time.monotonic() - start < 25 and proc.poll() is None:
                    try:
                        if httpx.get(base + "/health", timeout=1).is_success:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.2)
                else:
                    raise RuntimeError("isolated API did not start")
                yield base
            finally:
                if proc.poll() is None:
                    children = psutil.Process(proc.pid).children(recursive=True)
                    for child in reversed(children):
                        try:
                            child.terminate()
                        except psutil.NoSuchProcess:
                            pass
                    proc.terminate()
                    proc.wait(10)
                    psutil.wait_procs(children, timeout=5)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        help="explicit existing test API; default launches a cold isolated API",
    )
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--count", type=int, default=100, help="questions per tier")
    parser.add_argument(
        "--release",
        action="store_true",
        help="require two independent full cold runs and a real agent answer",
    )
    parser.add_argument(
        "--strategy",
        choices=["parallel", "model_first", "early_agent"],
        default="parallel",
    )
    args = parser.parse_args()
    if args.release:
        if args.count != 100 or args.base or args.seed is not None:
            parser.error("--release requires fresh seeds and isolated 100-case tiers")
        for _ in range(2):
            env = {**os.environ, "ULTRON_EVAL_RELEASE": "1"}
            run = subprocess.run(
                [
                    sys.executable,
                    __file__,
                    "--seed",
                    str(secrets.randbits(63)),
                    "--strategy",
                    args.strategy,
                ],
                env=env,
                check=False,
            )
            if run.returncode:
                return 1
        return 0
    if not 1 <= args.count <= 100:
        parser.error("--count must be between 1 and 100")
    seed = args.seed if args.seed is not None else secrets.randbits(63)
    os.environ["ULTRON_QUESTION_STRATEGY"] = args.strategy
    print(
        json.dumps(
            {
                "seed": seed,
                "count_per_tier": args.count,
                "base": args.base,
                "strategy": args.strategy,
            }
        ),
        flush=True,
    )
    results = {False: [], True: []}
    external_pass = False
    smoke_ok = True
    api = contextlib.nullcontext(args.base) if args.base else isolated_api()
    with (
        api as base,
        httpx.Client(timeout=30) as hud,
        httpx.Client(timeout=12, follow_redirects=True) as oracle,
    ):
        if os.environ.get("ULTRON_EVAL_RELEASE") == "1":
            for q, expected in (
                ("What is your name?", "I'm Ultron."),
                ("What is 2+2?", "4"),
                ("What is 7 factorial?", "5040"),
            ):
                reply, elapsed, audit = submit(hud, base, q, False)
                smoke_ok &= reply.get("content") == expected and elapsed <= 0.25
            for q in (
                "What percent of people were affected?",
                "What was the observed global population on July 1, 2850?",
            ):
                reply, _, audit = submit(hud, base, q, True)
                smoke_ok &= audit.get("outcome") in {
                    "clarification",
                    "insufficient_evidence",
                }
        for i, (q, a, b, operation) in enumerate(cases(seed, args.count)):
            elapsed = None
            row = {
                "question": q,
                "domain": a.domain,
                "complex": bool(b),
                "oracle": [r.url for r in (a, b) if r],
            }
            try:
                reply, elapsed, audit = submit(hud, base, q, bool((i // 2 + i) % 2))
                row.update(
                    answer=reply.get("content"),
                    sources=reply.get("sources"),
                    seconds=elapsed,
                    audit=audit,
                )
                correct, row["expected"] = grade(oracle, reply, a, b, operation)
                row["pass"] = correct and elapsed <= (25 if b else 8)
                external_pass |= bool(
                    b and row["pass"] and audit.get("route") == "research"
                )
            except (
                httpx.HTTPError,
                KeyError,
                ValueError,
                IndexError,
                TypeError,
                StopIteration,
                ArithmeticError,
            ) as exc:
                row.update(error=type(exc).__name__, **{"pass": False})
            results[bool(b)].append((row["pass"], elapsed))
            print(json.dumps(row, ensure_ascii=True), flush=True)
    ok = smoke_ok and (external_pass or os.environ.get("ULTRON_EVAL_RELEASE") != "1")
    for tier, rows in results.items():
        passed = sum(p for p, _ in rows)
        times = sorted(t for _, t in rows if t is not None)
        print(
            json.dumps(
                {
                    "complex": tier,
                    "passed": passed,
                    "total": len(rows),
                    "p50": statistics.median(times) if times else None,
                    "p95": times[math.ceil(0.95 * len(times)) - 1] if times else None,
                }
            )
        )
        ok &= passed >= math.ceil(0.95 * len(rows))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
