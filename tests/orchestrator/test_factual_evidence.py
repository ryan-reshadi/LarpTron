"""Generated numerical questions. Every observation comes from the test source."""

import json
import random
import time

import httpx
import pytest

from ultron.orchestrator import (
    indicator_catalog,
    question_evidence,
    question_research,
    questions,
)


def test_live_catalog_uses_publisher_labels_and_dates(monkeypatch):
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

    monkeypatch.setattr(indicator_catalog.httpx, "get", get)
    for year in ("2022", "2021"):
        q = f"What was the World Bank sample size of Example in {year}?"
        rows = indicator_catalog.observations(
            q, None, time.monotonic() + 1, lambda *_: pytest.fail("exact label")
        )
        assert bool(rows) == (year == "2022")


def test_date_in_search_result_is_not_a_measurement():
    q = "What was the maximum temperature in Lisbon on 2022-05-02?"
    assert not question_evidence.answers_measure(q, "Lisbon weather data for 2022.")
    assert not question_evidence.answers_measure(q, "Lisbon weather on 2022-05-02.")
    assert question_evidence.answers_measure(q, "On 2022-05-02 it reached 18.8 °C.")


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
