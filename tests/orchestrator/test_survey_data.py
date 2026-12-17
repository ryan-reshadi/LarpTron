import time

import pytest

from ultron.orchestrator import public_observations, survey_data, survey_math


@pytest.mark.parametrize(
    "op, expected", [(">", 50), (">=", 75), ("<", 25), ("<=", 50), ("mean", 2.25)]
)
def test_weighted_estimate(op, expected):
    rows = [(1, 1, 5), (2, 1, 6), (3, 2, 7)] * 20 + [(99, 0, 0), (float("nan"), 100, 0)]
    result = survey_math.estimate(rows, op, 2)
    assert result["value"] == expected
    assert result["min_age"] == 5 and result["count"] == 60


def test_unobserved_tail_is_not_zero_prevalence():
    assert survey_math.estimate([(1, 1, 3)] * 50, ">", 2) is None
    assert survey_math.estimate([(1, 1, 3)] * 5, "mean", None) is None


@pytest.mark.parametrize(
    "quantity, expected",
    [("6'5", 195.58), ("6 ft 5 in", 195.58), ("1.7 m", 170), ("58 inches", 147.32)],
)
def test_threshold_conversion(quantity, expected):
    q = f"What share of Americans have a measurement over {quantity}?"
    assert survey_data.request(q) == ({"measurement"}, ">", expected, "cm")


def test_catalog_match_never_drops_a_subgroup_or_unit(monkeypatch):
    def catalog(url, deadline, **kwargs):
        assert url == survey_data._CATALOG
        return [
            ("ABC", "Test measurement", "cm", "TEST"),
            ("DEF", "Other measurement", "cm", "TEST"),
        ]

    monkeypatch.setattr(public_observations, "archive", catalog)
    for target in (
        "measurement",
        "test measurement among adults",
        "test measurement in 2014",
    ):
        q = f"What percent of Americans have a {target} below 80 cm?"
        assert survey_data.resolve(q, time.monotonic() + 3) == []
    for q in (
        "What share of Canadians have a test measurement above 50 cm?",
        "What share of Americans have a test measurement above 50 kg?",
    ):
        assert survey_data.resolve(q, time.monotonic() + 3) == []


def test_catalog_accepts_only_public_records_from_matching_release(monkeypatch):
    def row(code, access, year):
        fields = [
            code,
            "Novel measurement (cm)",
            "DATA_A",
            "Tests",
            year,
            "2023",
            "Examination",
            access,
        ]
        return "<tr>" + "".join(f"<td>{f}</td>" for f in fields) + "</tr>"

    rows = (
        row("NEW", "None", "2021")
        + row("OLD", "None", "2015")
        + row("X", "Restricted", "2021")
    )
    monkeypatch.setattr(
        survey_data, "_download", lambda *_: f"<table>{rows}</table>".encode()
    )
    assert survey_data._catalog("example", 0) == [
        ("NEW", "Novel measurement", "cm", "DATA_A")
    ]
