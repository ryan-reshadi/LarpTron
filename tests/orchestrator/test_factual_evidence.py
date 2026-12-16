"""Generated numerical questions. Every observation comes from the test source."""

import io
import json
import random
import time
import zipfile

import httpx
import pytest

from ultron.orchestrator import (
    indicator_catalog,
    public_observations,
    question_evidence,
    question_research,
    questions,
)


@pytest.mark.parametrize(
    "wording",
    [
        "What was the World Bank sample size of Example in {year}?",
        "What was Example’s sample size in {year} according to the World Bank?",
    ],
)
def test_live_catalog_uses_publisher_labels_and_dates(monkeypatch, wording):
    indexes = {
        "country": [("WLD", "World"), ("ABC", "Example")],
        "indicator": [("EX.SIZE", "Sample size (items)")],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)

    def get(url, timeout):
        assert "/ABC/indicator/EX.SIZE" in url
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json=[
                {},
                [
                    {
                        "countryiso3code": "ABC",
                        "country": {"value": "Example"},
                        "indicator": {"id": "EX.SIZE", "value": "Sample size (items)"},
                        "value": 431,
                        "date": "2022",
                    }
                ],
            ],
        )

    monkeypatch.setattr(
        indicator_catalog,
        "archive",
        lambda url, deadline: get(url, deadline).json(),
    )
    for year in ("2022", "2021"):
        q = wording.format(year=year)
        rows = indicator_catalog.observations(
            q, None, time.monotonic() + 1, lambda *_: pytest.fail("exact label")
        )
        assert bool(rows) == (year == "2022")


def test_date_in_search_result_is_not_a_measurement():
    q = "What was the maximum temperature in Lisbon on 2022-05-02?"
    assert not question_evidence.answers_measure(q, "Lisbon weather data for 2022.")
    assert not question_evidence.answers_measure(q, "Lisbon weather on 2022-05-02.")
    assert question_evidence.answers_measure(q, "On 2022-05-02 it reached 18.8 °C.")


def test_world_bank_timeout_uses_publisher_csv_for_the_exact_series(monkeypatch):
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as bundle:
        bundle.writestr(
            "API_example.csv",
            "Data Source,World Development Indicators\n\n"
            "Country Name,Country Code,Indicator Name,Indicator Code,2013,2014\n"
            "Example,ABC,Sample size,EX.SIZE,25,91\n",
        )

    def get(url, **kwargs):
        return httpx.Response(
            200, content=content.getvalue(), request=httpx.Request("GET", url)
        )

    def archive(url, deadline, *, loader=None):
        if loader:
            return loader(url, deadline)
        raise httpx.ReadTimeout("publisher timed out")

    monkeypatch.setattr(indicator_catalog, "archive", archive)
    monkeypatch.setattr(indicator_catalog.httpx, "get", get)
    deadline = time.monotonic() + 2
    rows, source = indicator_catalog._observation_rows(
        "https://example.org", "ABC", "EX.SIZE", "2013", deadline
    )
    assert rows[0]["value"] == 25 and source.endswith("/EX.SIZE?downloadformat=csv")
    assert (
        indicator_catalog._observation_rows(
            "https://example.org", "ABC", "EX.OTHER", "2013", deadline
        )[0]
        == []
    )


@pytest.mark.parametrize("operands,route", [([18, 5], "research"), ([5, 18], "web")])
def test_agent_first_comparison_checks_operand_order(monkeypatch, operands, route):
    q = "What is the World Bank population difference (first minus second)?"
    rows = [
        {
            "title": city,
            "url": f"https://example.org/{city}",
            "snippet": f"{city} had {value} residents in {year}.",
            "observation": {
                "series": "population",
                "measure": "population",
                "entity": city,
                "period": year,
                "value": value,
            },
        }
        for city, year, value in [("A", "2019", 18), ("B", "2020", 5)]
    ]
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setenv("ULTRON_QUESTION_STRATEGY", "early_agent")
    monkeypatch.setattr(questions, "_CACHE", {})
    monkeypatch.setattr(questions, "_data_sources", lambda *_: rows)

    def research(*_):
        return json.dumps(
            {
                "answer": "A (2019) minus B (2020): {result} residents.",
                "calculation": {"op": "difference", "values": operands},
                "evidence": [
                    {"source": i, "quote": row["snippet"]}
                    for i, row in enumerate(rows, 1)
                ],
            }
        )

    result = questions.answer_question("research", q, None, research=research)
    assert result.route == route and "13" in result.text and "-13" not in result.text
    assert len(result.sources) == 2


def test_historical_weather_requires_matching_day_and_unit(monkeypatch):
    q = "Open-Meteo daily maximum temperature (1.25, -3.5), 2012-02-29 in Fahrenheit"
    body = {
        "daily": {"time": ["2012-02-29"], "temperature_2m_max": [-2.5]},
        "daily_units": {"temperature_2m_max": "°C"},
    }
    monkeypatch.setattr(public_observations, "fetch_observation", lambda *_: body)
    resolve = public_observations.resolver(q)
    (hit,) = resolve(q, time.monotonic() + 1)
    assert "27.5 °F" in hit["snippet"] and "latitude=1.25" in hit["url"]
    body["daily"]["time"] = ["2012-03-01"]
    assert resolve(q, time.monotonic() + 1) == []


def test_race_winner_comes_from_position_and_matching_round(monkeypatch):
    q = "How many laps did the Formula One race winner complete in round 8 in 2014?"
    race = {
        "season": "2014",
        "round": "8",
        "raceName": "Example Grand Prix",
        "Results": [{"position": "3", "laps": "48"}, {"position": "1", "laps": "50"}],
    }
    monkeypatch.setattr(
        public_observations,
        "archive",
        lambda *_: {"MRData": {"RaceTable": {"Races": [race]}}},
    )
    resolve = public_observations.resolver(q)
    (hit,) = resolve(q, time.monotonic() + 1)
    assert hit["observation"]["value"] == 50
    assert "/2014/8/" in hit["url"]
    race["round"] = "9"
    assert resolve(q, time.monotonic() + 1) == []


def test_archive_retries_transient_errors_and_reuses_a_successful_response(monkeypatch):
    calls = []

    def handle(request):
        calls.append(request.url)
        return httpx.Response(503 if len(calls) == 1 else 200, json={"observed": 5})

    monkeypatch.setattr(public_observations, "_ARCHIVES", {})
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setattr(public_observations, "_publisher_client", lambda: client)
        for _ in range(2):
            assert public_observations.archive(
                "https://example.org/archive", time.monotonic() + 1
            ) == {"observed": 5}
    assert len(calls) == 2


@pytest.mark.parametrize("seed", [71023, 103, 723099])
def test_generated_thresholds(seed):
    rng = random.Random(seed)
    counts = [rng.randint(10, 9999) for _ in range(25)]
    rows = [{"size": i, "group": "A", "count": n} for i, n in enumerate(counts)]
    rows += [{"size": i, "group": "B", "count": 10} for i in range(25)]
    hit = {
        "url": "https://example.org/survey.csv",
        "title": "Survey",
        "snippet": "Counts of specimens by size.",
        "table": rows,
    }
    for threshold in rng.sample(range(1, 22), 6):
        for op, start in ((">", threshold + 1), (">=", threshold)):
            plan = {
                "column": "count",
                "source": 1,
                "op": "percent",
                "scope": [["group", "=", "A"]],
                "subset": [["size", op, threshold]],
            }
            text, sources = question_evidence.verify(
                json.dumps({"answer": "{result}% of the sample.", "table": plan}), [hit]
            )
            assert (
                abs(float(text.split("%")[0]) - 100 * sum(counts[start:]) / sum(counts))
                <= 0.005
            )
            assert sources == [{"url": hit["url"], "title": hit["title"]}]
        plan["column"] = "missing"
        assert (
            question_evidence.verify(
                json.dumps({"answer": "{result}", "table": plan}), [hit]
            )
            is None
        )


@pytest.mark.parametrize("operation", ["difference", "percent_change", "ratio", "sum"])
def test_generated_multisource_calculations(operation):
    rng = random.Random(21)
    for _ in range(10):
        a, b = rng.sample(range(12, 999), 2)
        hits = [
            {
                "title": "Observation",
                "url": f"https://example.org/{i}",
                "snippet": f"The observed value was {v} kg.",
            }
            for i, v in enumerate((a, b))
        ]
        claims = [{"source": i, "quote": h["snippet"]} for i, h in enumerate(hits, 1)]
        result = question_evidence.verify(
            json.dumps(
                {
                    "answer": "{result}",
                    "calculation": {"op": operation, "values": [a, b]},
                    "evidence": claims,
                }
            ),
            hits,
        )
        expected = {
            "difference": a - b,
            "percent_change": 100 * (b - a) / a,
            "ratio": a / b,
            "sum": a + b,
        }[operation]
        assert abs(float(result[0].replace(",", "")) - expected) <= 0.005
        assert len(result[1]) == 2


def test_exhausted_agent_falls_back_to_verified_local_evidence(monkeypatch):
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setattr(questions, "_CACHE", {})
    monkeypatch.setattr(questions, "_data_sources", lambda *_: [])
    hit = {
        "url": "https://example.org/figures",
        "title": "Figures",
        "snippet": "A was 75 and B was 25.",
    }
    monkeypatch.setattr(questions, "_search", lambda *_: [hit])
    monkeypatch.setattr(question_evidence, "expand", lambda *_: None)
    monkeypatch.setattr(
        questions,
        "_complete",
        lambda *_: json.dumps(
            {
                "answer": "The difference is {result}.",
                "calculation": {"op": "difference", "values": [75, 25]},
                "evidence": [{"source": 1, "quote": hit["snippet"]}],
            }
        ),
    )

    def unavailable(*_):
        raise question_research.ResearchUnavailable("rate_limited")

    result = questions.answer_question(
        "research", "What was the difference?", None, research=unavailable
    )
    assert result.text == "The difference is 50." and result.sources
    assert result.audit["agent_outcome"] == "rate_limited"


def test_expired_cache_does_not_supply_an_answer(monkeypatch):
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setattr(
        questions, "_CACHE", {"what was the rate?": (time.monotonic() - 1, None)}
    )
    monkeypatch.setattr(questions, "_data_sources", lambda *_: [])
    monkeypatch.setattr(questions, "_search", lambda *_: [])
    assert (
        questions.answer_question("web", "What was the rate?", None).outcome
        == "search_unavailable"
    )
