"""Composition tests use fictional measures and independently varied operands."""

import time
from dataclasses import replace

import pytest

from ultron.orchestrator import comparisons, entity_facts


def record(name, value, period="2018", series="metric:units"):
    return {
        "url": "https://data.example/" + name,
        "title": name,
        "observation": {
            "entity": name,
            "value": value,
            "period": period,
            "measure": "Output (units)",
            "series": series,
        },
    }


@pytest.mark.parametrize(
    "question,expected",
    [
        ("What was the combined output of Aster and Birch in 2018?", "19.75"),
        ("What was the difference in output between Aster and Birch in 2018?", "4.25"),
        ("Which had a smaller output, Aster or Birch in 2018?", "Aster"),
        ("Which had a larger output, Aster or Birch in 2018?", "Birch"),
        ("What is the ratio of the output of Aster to Birch in 2018?", "0.64583:1"),
        (
            "How many times larger was the output of Aster than Birch in 2018?",
            "0.64583:1",
        ),
    ],
)
def test_pair_uses_both_sources(question, expected):
    pair = comparisons.parse(question)
    a, b = record("Aster", "7.75"), record("Birch", 12)
    answer, sources = comparisons.calculate(pair, [a, b])
    assert expected in answer.split(". ")[0]
    assert {s["url"] for s in sources} == {a["url"], b["url"]}
    assert comparisons.calculate(pair, [a]) is None
    assert comparisons.calculate(pair, [b, a]) is None
    for invalid in (
        record("Birch", 12, series="metric:other units"),
        record("Birch", 12, period="2019"),
        record("Birch", "NaN"),
        record("Birch", "1e99999"),
        record("Birch", 12) | {"url": a["url"]},
    ):
        assert comparisons.calculate(pair, [a, invalid]) is None


def test_change_preserves_direction_and_deduplicates_citations():
    pair = comparisons.parse(
        "How much did the output of Aster change from 2018 to 2020?"
    )
    rows = [record("Aster", 13), record("Aster", 4, period="2020")]
    answer, refs = comparisons.calculate(pair, rows)
    assert "-9" in answer and len(refs) == 1
    assert not comparisons.calculate(replace(pair, years=("2020", "2018")), rows)


def test_ambiguous_or_incomplete_scope():
    assert not comparisons.parse("What is the combined output of A and B and C?")
    assert not comparisons.parse(
        "What is the difference in size between A in 2015 and B in 2016?"
    )
    assert not comparisons.parse("How much did the size of A change from 2020 to 2019?")
    pair = comparisons.parse("Which has a higher output, A or B?")
    assert (
        comparisons.calculate(pair, [record("A", 10), record("B", 11, "2021")]) is None
    )


def test_qualifier_metadata_not_subsets():
    row = {
        "qualifiers": {
            "P585": [
                {"datavalue": {"value": {"time": "+2018-01-01", "precision": 11}}}
            ],
            "P805": [{}],
        }
    }
    assert entity_facts._dated_record(row, "2018")
    row["qualifiers"]["P518"] = [{}]
    assert not entity_facts._dated_record(row, "2018")


def test_comparison_preserves_source_context_when_milestones_differ():
    pair = comparisons.parse("Which came first, the Red Fair or the Blue Festival?")
    assert comparisons.supports(pair, "The Red Fair happened before the Blue Festival.")
    assert not comparisons.supports(pair, "Dates for the Red Fair and Blue Festival.")

    def search(subject, deadline):
        if "Red" in subject:
            return [
                {
                    "title": "Red",
                    "url": "https://example.org/r",
                    "snippet": "May 2, 2021 · The Red Fair was proposed in 1942.",
                }
            ]
        return [
            {
                "title": "Blue",
                "url": "https://example.org/b",
                "snippet": "Tickets for the Blue Festival went on sale in 1946.",
            }
        ]

    text, refs = comparisons.separate_evidence(pair, search, time.monotonic() + 2)
    assert len(refs) == 2 and "1942" in text and "1946" in text and "2021" not in text
    assert (
        "proposed" in text and "tickets" in text.lower() and "couldn't verify" in text
    )
    assert not comparisons.separate_evidence(pair, lambda *_: [], time.monotonic() + 2)
    assert not comparisons._dated_passage(
        "Red Fair",
        [
            {
                "snippet": "The committee received an award in 1988 for the Red Fair.",
                "title": "Awards",
                "url": "https://example.org/award",
            }
        ],
    )


def test_catalog_keeps_aggregate_and_rejects_relative_units(monkeypatch):
    labels = [
        ("A", "Output, total (pieces)"),
        ("B", "Output, junior (pieces)"),
        ("C", "Output (% of all sales)"),
    ]
    monkeypatch.setattr(comparisons.indicator_catalog, "_index", lambda _: labels)
    assert comparisons._matching_indicators("output") == [labels[0]]
    assert comparisons._matching_indicators("output, junior") == [labels[1]]


def test_catalog_discovers_operands_independent_of_order(monkeypatch):
    countries = [("AB", "Aster"), ("BC", "Birch"), ("CD", "Cedar")]
    monkeypatch.setattr(comparisons.indicator_catalog, "_index", lambda _: countries)
    pair = comparisons.discover(
        "In 2019, between Aster and Birch, which had more output?"
    )
    assert pair == comparisons.Pair(
        "greater", "output", ("Aster", "Birch"), ("2019", "2019")
    )
    assert (
        comparisons.discover("Aster vs Birch, which had more junior output?").metric
        == "junior output"
    )
    assert not comparisons.discover("Aster, Birch or Cedar, which had more output?")


def test_fallback_requires_named_subjects_and_actual_comparison():
    pair = comparisons.parse("Which has a higher annual output, Aster or Birch?")
    assert not comparisons.supports(pair, "Annual output for Aster and Birch.")
    assert not comparisons.supports(
        pair, "Monthly output of Aster is higher than Birch."
    )
    assert comparisons.supports(pair, "Annual output of Aster is higher than Birch.")
    assert comparisons.supports(pair, "Annual output was 59 in Aster and 50 in Birch.")


def test_two_endpoints_fail_closed(monkeypatch):
    monkeypatch.setattr(comparisons.indicator_catalog, "_index", lambda _: [])

    def lookup(name, *args, **kwargs):
        assert kwargs["quantitative"]
        return [record(name, 3)] if name == "A" else []

    monkeypatch.setattr(entity_facts, "lookup", lookup)
    pair = comparisons.parse("What was the combined output of A and B in 2018?")
    assert comparisons.resolve(pair, time.monotonic() + 2) is None


def test_join_by_iso_code_retains_requested_entity_and_citation(monkeypatch):
    indices = {
        "country": [("AAA", "Aster"), ("BBB", "Birchland")],
        "indicator": [("X", "Output (units)")],
    }
    monkeypatch.setattr(comparisons.indicator_catalog, "_index", indices.__getitem__)

    def by_code(name, *args, **kw):
        assert kw["iso_code"] and name == "Birch"
        return [{"code": "BBB", "url": "https://example.org/alias"}]

    def records(countries, *args, **kw):
        assert [r[1] for r in countries] == ["AAA", "BBB"]
        return [record("Aster", 2), record("Birchland", 5)]

    monkeypatch.setattr(entity_facts, "lookup", by_code)
    monkeypatch.setattr(comparisons.indicator_catalog, "_records", records)
    pair = comparisons.parse("Which country has a higher output, Aster or Birch?")
    result, refs = comparisons.resolve(pair, time.monotonic() + 1)
    assert result.startswith("Birch has")
    assert refs[-1]["url"] == "https://example.org/alias"
