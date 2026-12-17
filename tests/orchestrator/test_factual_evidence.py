"""Generated numerical questions. Every observation comes from the test source."""

import importlib.util
import io
import json
import random
import time
import zipfile
from pathlib import Path

import httpx
import pytest

from ultron.orchestrator import (
    entity_facts,
    indicator_catalog,
    public_observations,
    question_evidence,
    question_research,
    questions,
    statistical_tables,
)


def test_stat_lookup_waits_for_existing_place_download(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock

    names = statistical_tables.place_names
    acquired = Event()
    gate = Lock()

    class ObservedLock:
        def acquire(self, timeout):
            acquired.set()
            return gate.acquire(timeout=timeout)

        def release(self):
            gate.release()

    monkeypatch.setattr(names, "_LOCK", ObservedLock())
    monkeypatch.setattr(names, "_retry_at", time.monotonic() + 300)
    monkeypatch.setattr(names, "_names", {})
    with ThreadPoolExecutor(1) as pool:
        with gate:
            job = pool.submit(names.warm, time.monotonic() + 2, wait=True)
            assert acquired.wait(1)
            assert not job.done()
            monkeypatch.setattr(names, "_names", {"delta": "Deltan"})
        job.result(1)


def _stat_feed():
    axes = {
        "freq": ["Annual"],
        "category": ["Rural", "Total"],
        "geo": ["Delta", "Arcadia"],
        "time": ["2022"],
        "unit": ["Percentage of facilities"],
    }
    return {
        "class": "dataset",
        "source": "ESTAT",
        "label": "Facilities with open gardens",
        "id": list(axes),
        "size": [len(values) for values in axes.values()],
        "dimension": {
            name: {
                "category": {
                    "index": {str(i): i for i in reversed(range(len(values)))},
                    "label": {str(i): label for i, label in enumerate(values)},
                }
            }
            for name, values in axes.items()
        },
        "value": {"0": 12, "1": 19, "2": 62, "3": 73.5},
    }


def test_stat_catalog_dynamic_table_and_country_reuse(monkeypatch):
    stats = statistical_tables
    monkeypatch.setattr(
        stats.place_names,
        "_regions",
        {"Delta": ("Europe", "AA"), "Arcadia": ("Europe", "BB")},
    )
    monkeypatch.setattr(stats, "_cached", (0, ()))
    monkeypatch.setattr(public_observations, "_ARCHIVES", {})
    urls = []

    def read(url, *args):
        urls.append(url)
        if "catalogue" in url:
            return (
                b"title\tcode\ttype\nFacilities with open gardens\talpha_943\ttable\n"
            )
        return json.dumps(_stat_feed()).encode()

    monkeypatch.setattr(stats, "_read", read)
    q = "What percentage of facilities in Arcadia have open gardens in 2022?"
    deadline = time.monotonic() + 1
    (row,) = stats.discover(q, deadline)
    assert "73.5%" in row["snippet"] and "alpha_943?time=2022" in row["url"]
    (row,) = stats.discover(q.replace("Arcadia", "Delta"), deadline)
    assert row["observation"]["value"] == 62
    assert not stats.discover(q.replace("facilities", "urban facilities"), deadline)
    assert len(urls) == 2


@pytest.mark.parametrize(
    "fault", ["period", "unit", "missing", "ambiguous", "index", "country", "value"]
)
def test_stat_projection_rejects_incompatible_cells(fault):
    feed = _stat_feed()
    dims = feed["dimension"]
    if fault == "period":
        dims["time"]["category"]["label"]["0"] = "2021"
    elif fault == "unit":
        dims["unit"]["category"]["label"]["0"] = "Persons"
    elif fault == "missing":
        del feed["value"]["3"]
    elif fault == "ambiguous":
        dims["category"]["category"]["label"]["1"] = "Urban"
    elif fault == "index":
        dims["geo"]["category"]["index"]["1"] = 0
    elif fault == "country":
        dims["geo"]["category"]["label"]["1"] = "Other"
    else:
        feed["value"]["3"] = 101
    assert (
        statistical_tables._cell(
            feed,
            "Arcadia",
            "2022",
            feed["label"],
            {"facilities", "open", "gardens"},
            True,
        )
        is None
    )


def test_year_is_not_part_of_the_entity():
    match = entity_facts.slots("What was the output of Plant Delta during 2008?")
    assert match.groups() == ("output", "Plant Delta", "2008")
    assert not entity_facts.slots("What was the output of Plant Delta?")


@pytest.mark.parametrize(
    "line",
    [
        "The exhibition began on 17 April 2009 at 20:00. [4]",
        "Video 00:02:09 — The exhibition in 2009.",
        "The 2009 exhibition was organized by 500 volunteers.",
        "The 2009 exhibition attracted 1,927 vendors.",
    ],
)
def test_activity_count_requires_matching_quantity(line):
    q = "How many people attended the 2009 exhibition?"
    assert not question_evidence.answers_measure(q, line)
    if "began" in line or "Video" in line:
        assert not question_evidence.answers_measure(
            q, "The attendance for 2009 was reported in this article. " + line
        )
    assert question_evidence.answers_measure(q, "Total attendance was 14,700 in 2009.")


def test_article_reader_uses_bounded_publisher_text(monkeypatch):
    url = "https://en.wikipedia.org/wiki/Plant_Delta"
    text = "A long historical introduction. Its output was 759 units per hour."

    def stream(method, endpoint, **kwargs):
        assert endpoint == "https://en.wikipedia.org/w/api.php"
        assert kwargs["params"]["titles"] == "Plant Delta"
        return httpx.Response(
            200,
            request=httpx.Request(method, endpoint),
            json={"query": {"pages": [{"title": "Plant Delta", "extract": text}]}},
        )

    from contextlib import closing

    monkeypatch.setattr(httpx, "stream", lambda *a, **kw: closing(stream(*a, **kw)))
    hits = [{"url": url, "title": "Plant Delta", "snippet": "Industrial history."}]
    q = "What is the output of Plant Delta?"
    question_evidence.expand(q, hits, time.monotonic() + 2)
    assert hits[-1]["snippet"] == "Its output was 759 units per hour."
    assert hits[-1]["url"] == url
    assert (
        question_evidence._article(url + "%7COther", set(), time.monotonic() + 1)
        is None
    )


def test_historical_lookup_ignores_current_preferred_rank(monkeypatch):
    def record(year, amount, rank="normal"):
        return {
            "rank": rank,
            "mainsnak": {
                "snaktype": "value",
                "datatype": "quantity",
                "datavalue": {"value": {"unit": "1", "amount": str(amount)}},
            },
            "qualifiers": {
                "P585": [
                    {
                        "datavalue": {
                            "value": {
                                "time": f"+{year}-00-00T00:00:00Z",
                                "precision": 9,
                            }
                        }
                    }
                ]
            },
        }

    records = [record(2024, 19, "preferred"), record(2008, 57)]

    def get(request):
        params = request.url.params
        if params["action"] == "wbsearchentities":
            key = "P1" if params["type"] == "property" else "Q1"
            data = {"search": [{"id": key, "match": {"text": params["search"]}}]}
        else:
            data = {"claims": {"P1": records}}
        return httpx.Response(200, json=data)

    client = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(get), **kw)
    )

    def lookup(year):
        return entity_facts.lookup("Plant Delta", "output", time.monotonic() + 2, year)

    assert lookup("2008")[0]["snippet"] == "Plant Delta — output (2008): 57."
    assert not lookup("2010")
    records.append(record(2008, 70))
    assert not lookup("2008")
    records.pop()
    records[-1]["qualifiers"]["P518"] = [{"subgroup": True}]
    assert not lookup("2008")


def test_discover_data_link_requires_same_origin_and_subject():
    html = """<a href="/rainfall">Rainfall charts</a>
    <a href="/river">River tables</a>
    <a href="https://other.example/river">River data</a>
    <a href="/delete?river=1">River data</a>
    <a href="/news">River news</a>"""
    assert question_evidence._data_links(
        html, "https://example.org/dashboard", {"river"}
    ) == ["https://example.org/river"]


def test_property_request_rejects_relative_description_without_value():
    question = "What is the capacity of a blue tanker?"
    relative = {
        "title": "Green tanker",
        "snippet": ("The green tanker has a similar capacity to a blue tanker."),
    }
    direct = {"title": "Blue tanker", "snippet": "Its capacity is 700 litres."}
    assert question_evidence.passages(question, [relative, direct]) == [
        (direct["snippet"], direct)
    ]


def test_named_comparator_is_not_the_measured_subject():
    other = {
        "title": "North Pier",
        "snippet": "It has a length of 90 m, second only to South Pier.",
    }
    q = "What is the length of South Pier?"
    assert not question_evidence.passages(q, [other])
    assert not question_evidence.passages(
        q, [other | {"snippet": "North Pier is 90 m long, shorter than South Pier."}]
    )
    source = {
        "title": "Port South Pier",
        "snippet": "Port South Pier opened in spring. It measures 125 m end to end.",
    }
    assert question_evidence.passages(q, [other, source])[0][0] == source["snippet"]
    unrelated = {
        "article": True,
        "title": "Delta ferry",
        "snippet": "The ferry servicing South Pier has a length of 80 m.",
    }
    assert not question_evidence.passages(q, [unrelated])


def test_vertical_properties_preserve_scope_and_skip_column_tables():
    properties = []
    question_evidence._html_rows(
        """<h2>Laboratory tests</h2><table><caption>Prototype</caption>
        <tr><th colspan="2">Under load</th></tr>
        <tr><th>Range</th><td>156 km at 15 °C</td></tr>
        <tr><th>Mass</th><td>820 kg</td></tr></table>
        <table><tr><th>Parameter</th><th>Excluded group</th></tr>
        <tr><th>Range</th><td>810 km</td></tr></table>""",
        {"range"},
        properties,
        "Vehicle A",
    )
    assert properties == [
        "Vehicle A — Laboratory tests — Prototype — Under load — "
        "Range — 156 km at 15 °C"
    ]


def test_reader_never_returns_unlabeled_cells_as_a_sentence(monkeypatch):
    html = """<html><head><link rel="manifest" href="/manifest.json"></head>
    <body><table><caption>Junior runners</caption>
    <tr><th>Speed</th><th>Percentile</th><th>Category</th></tr>
    <tr><td>14 mph</td><td>92%</td><td>Fast</td></tr></table></body></html>"""

    def get(request):
        assert request.url.path == "/survey"
        return httpx.Response(200, text=html)

    client = httpx.Client
    monkeypatch.setattr(question_evidence, "check_ssrf", lambda _: None)
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(get), **kw)
    )
    q = "What percent of runners were above 14 mph?"
    doc = question_evidence.read_public(
        "https://example.org/survey", q, time.monotonic() + 2
    )
    assert "Junior runners | Speed: 14 mph | Percentile: 92%" in doc["snippet"]
    assert not question_evidence.passages(q, [doc])
    assert "8%" in question_evidence.distribution_evidence(q, [doc])[0]


def test_discover_catalog_by_subject_unit_and_scope(monkeypatch):
    indexes = {
        "country": [("XXX", "Arcadia")],
        "indicator": [
            ("N", "Recycled material"),
            ("P", "Recycled material (% of total material)"),
        ],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)
    monkeypatch.setattr(
        indicator_catalog, "_records", lambda countries, years, code, *_: code
    )

    def find(query, reply="no"):
        return indicator_catalog.discover(
            query, time.monotonic() + 3, object(), lambda *_: reply
        )

    q = "What was the recycled material of Arcadia in 2022?"
    assert find(q) == "N"
    assert find(q.replace("the", "the percentage of")) == "P"
    assert not find(q.replace("material", "material from farms"))
    assert not find(q.replace("2022", "2020 and 2022"))
    assert not find(q.replace("Arcadia", "Atlantis"))
    indexes["indicator"].append(("OTHER", "Recycled material (kg)"))
    assert not find(q)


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


def _world_bank_csv_zip(first="25", second="91"):
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as bundle:
        bundle.writestr(
            "API_example.csv",
            "Data Source,World Development Indicators\n\n"
            "Country Name,Country Code,Indicator Name,Indicator Code,2013,2014\n"
            f"Example,ABC,Sample size,EX.SIZE,{first},{second}\n",
        )
    return content.getvalue()


def test_world_bank_timeout_uses_publisher_csv_for_the_exact_series(monkeypatch):
    content = _world_bank_csv_zip()

    def get(url, **kwargs):
        return httpx.Response(200, content=content, request=httpx.Request("GET", url))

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


@pytest.mark.parametrize(
    "status,headers",
    [
        (429, {}),
        (500, {}),
        (502, {}),
        (503, {}),
        (503, {"Retry-After": "60"}),
        (504, {}),
    ],
)
def test_world_bank_retryable_status_uses_publisher_csv(monkeypatch, status, headers):
    content = _world_bank_csv_zip()
    bulk_calls = []

    def archive(url, deadline, *, loader=None):
        if loader:
            bulk_calls.append(url)
            return loader(url, deadline)
        request = httpx.Request("GET", url)
        raise httpx.HTTPStatusError(
            "publisher error",
            request=request,
            response=httpx.Response(status, headers=headers, request=request),
        )

    monkeypatch.setattr(indicator_catalog, "archive", archive)
    monkeypatch.setattr(
        indicator_catalog.httpx,
        "get",
        lambda url, **kwargs: httpx.Response(
            200, content=content, request=httpx.Request("GET", url)
        ),
    )
    rows, source = indicator_catalog._observation_rows(
        "https://example.org", "ABC", "EX.SIZE", "2013", time.monotonic() + 2
    )
    expected = "https://api.worldbank.org/v2/en/indicator/EX.SIZE?downloadformat=csv"
    assert rows[0]["value"] == 25
    assert source == expected and bulk_calls == [expected]


@pytest.mark.parametrize("raw", ["..", "not-a-number", "nan", ""])
def test_world_bank_non_numeric_csv_cell_returns_no_row(monkeypatch, raw):
    content = _world_bank_csv_zip(raw, "91")

    def archive(url, deadline, *, loader=None):
        if loader:
            return loader(url, deadline)
        raise httpx.ReadTimeout("publisher timed out")

    monkeypatch.setattr(indicator_catalog, "archive", archive)
    monkeypatch.setattr(
        indicator_catalog.httpx,
        "get",
        lambda url, **kwargs: httpx.Response(
            200, content=content, request=httpx.Request("GET", url)
        ),
    )
    assert indicator_catalog._observation_rows(
        "https://example.org", "ABC", "EX.SIZE", "2013", time.monotonic() + 2
    ) == ([], None)


def test_world_bank_observations_fall_back_to_cached_csv(monkeypatch):
    indexes = {
        "country": [("WLD", "World"), ("ABC", "Example")],
        "indicator": [("EX.SIZE", "Sample size (items)")],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)
    monkeypatch.setattr(public_observations, "_ARCHIVES", {})

    def fail_fetch(url, deadline):
        raise httpx.ReadTimeout("publisher timed out")

    monkeypatch.setattr(public_observations, "fetch_observation", fail_fetch)
    zip_calls = []

    def get(url, **kwargs):
        zip_calls.append(url)
        return httpx.Response(
            200,
            content=_world_bank_csv_zip(),
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(indicator_catalog.httpx, "get", get)
    for year, value in (("2013", 25), ("2014", 91)):
        rows = indicator_catalog.observations(
            f"What was the World Bank sample size of Example in {year}?",
            None,
            time.monotonic() + 5,
            lambda *_: pytest.fail("exact label"),
        )
        assert len(rows) == 1
        hit = rows[0]
        assert hit["observation"]["value"] == value
        assert hit["observation"]["period"] == year
        assert hit["url"].endswith(f"indicator/EX.SIZE?format=json&date={year}")
        assert hit["archive_url"] == (
            "https://api.worldbank.org/v2/en/indicator/EX.SIZE?downloadformat=csv"
        )
        assert str(value) in hit["snippet"]
    assert zip_calls == [
        "https://api.worldbank.org/v2/en/indicator/EX.SIZE?downloadformat=csv"
    ]


def test_observation_citations_keep_records_before_unique_archives():
    hits = [
        {
            "url": "https://example.org/a",
            "title": "Record A",
            "archive_url": "https://example.org/series.csv",
        },
        {
            "url": "https://example.org/b",
            "title": "Record B",
            "archive_url": "https://example.org/series.csv",
        },
        {
            "url": "https://example.org/a",
            "title": "Record A",
            "archive_url": "https://example.org/series.csv",
        },
        {"url": "https://example.org/c", "title": "Record C"},
    ]
    assert question_evidence.observation_citations(hits) == [
        {"title": "Record A", "url": "https://example.org/a"},
        {"title": "Record B", "url": "https://example.org/b"},
        {"title": "Record C", "url": "https://example.org/c"},
        {
            "title": "Record A (source archive)",
            "url": "https://example.org/series.csv",
        },
    ]


def _benchmark_module():
    path = (
        Path(__file__).resolve().parents[2]
        / "scripts"
        / "benchmark_factual_questions.py"
    )
    spec = importlib.util.spec_from_file_location("benchmark_factual_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_oracle_fetch_retries_transient_statuses(monkeypatch):
    module = _benchmark_module()
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    replies = [
        httpx.Response(429, headers={"Retry-After": "0"}),
        httpx.Response(503),
        httpx.Response(200, json={"value": 7}),
    ]

    def handler(request):
        return replies.pop(0)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = module._oracle_get(client, "https://example.org/observation")
    assert response.json() == {"value": 7}
    assert sleeps == [0.0, 1.0]


def test_oracle_fetch_stops_after_bounded_retries(monkeypatch):
    module = _benchmark_module()
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    calls = []

    def handler(request):
        calls.append(request.url)
        return httpx.Response(500)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            module._oracle_get(client, "https://example.org/observation")
    assert len(calls) == 4
    assert sleeps == [0.5, 1.0, 2.0]


def test_oracle_fetch_caps_retry_after(monkeypatch):
    module = _benchmark_module()
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    replies = [
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(200, json={"value": 7}),
    ]

    def handler(request):
        return replies.pop(0)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = module._oracle_get(client, "https://example.org/observation")
    assert response.json() == {"value": 7}
    assert sleeps == [5.0]


def test_oracle_fetch_retries_transport_error_once(monkeypatch):
    module = _benchmark_module()
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    calls = []

    def handler(request):
        calls.append(request.url)
        if len(calls) == 1:
            raise httpx.ReadTimeout("oracle timed out", request=request)
        return httpx.Response(200, json={"value": 9})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        response = module._oracle_get(client, "https://example.org/observation")
    assert response.json() == {"value": 9}
    assert len(calls) == 2 and sleeps == [0.5]


def test_oracle_fetch_stops_after_transport_retry(monkeypatch):
    module = _benchmark_module()
    sleeps = []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)
    calls = []

    def handler(request):
        calls.append(request.url)
        raise httpx.ReadTimeout("oracle timed out", request=request)

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.ReadTimeout):
            module._oracle_get(client, "https://example.org/observation")
    assert len(calls) == 2 and sleeps == [0.5]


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


def test_undated_catalog_matches_only_unambiguous_current_measures(monkeypatch):
    indexes = {
        "country": [("AAA", "Arcadia")],
        "indicator": [("X", "Electric vehicles (% of total vehicles)")],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)
    monkeypatch.setattr(
        indicator_catalog, "_records", lambda countries, years, code, *_: (years, code)
    )

    def find(q):
        return indicator_catalog.discover(q, time.monotonic() + 2)

    q = "What share of vehicles in Arcadia are electric?"
    assert find(q) == ([], "X")
    assert not find(q.replace("are", "were"))
    assert not find(q.replace("vehicles", "vehicles over 10 years old"))
    assert not find(q.replace("vehicles", "commercial vehicles"))
    assert not find(q.replace("Arcadia", "Borland"))
    assert not find(q.replace("share", "number"))
    indexes["indicator"].append(("Y", "Electric vehicles (% of vehicles)"))
    assert not find(q)


def test_report_links_require_relevance_and_same_origin():
    doc = """<a href="/output-2020.pdf">Download PDF</a>
    <a href="/policy.pdf">Policy report</a>
    <a href="https://other.example/output.pdf">Output</a>
    <a href="/output.pdf?x=1">Output</a>"""
    assert question_evidence._data_links(
        doc, "https://example.org/about", {"output", "2020"}
    ) == ["https://example.org/output-2020.pdf"]


def test_report_preserves_page_and_denominator():
    q = "What percentage of factories in Arcadia use robots in 2023?"
    wrong = "In 2023, factories in Arcadia use 39% of all robots."
    right = "In 2023, 62% of factories in Arcadia use robots."
    assert not question_evidence.answers_measure(q, wrong)
    assert question_evidence.answers_measure(q, right)
    pages = [
        wrong,
        "",
        "52%\nof factories in Arcadia use robots.",
        right.replace("of factories", "of\r\nfactories"),
    ]
    doc = question_evidence._report_hit(
        "https://example.org/production.pdf", pages, question_evidence._terms(q), q
    )
    assert doc["url"].endswith("#page=4")
    assert doc["snippet"] == right
    assert (
        question_evidence._report_hit(
            "https://example.org/x.pdf", pages[:3], {"factories"}, q
        )
        is None
    )


def test_report_reader_bounded_child_and_late_page():
    pytest.importorskip("pypdfium2")
    # Minimal text document with four pages. The observation is on page four.
    objects = [
        "<< /Type /Catalog /Pages 2 0 R >>",
        "<< /Type /Pages /Count 4 /Kids [4 0 R 5 0 R 6 0 R 7 0 R] >>",
        "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for i in range(4):
        objects.append(
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            "/Resources << /Font << /F1 3 0 R >> >> /Contents " + str(8 + i) + " 0 R >>"
        )
    for i in range(4):
        line = "In 2022, Arcadia had 215 factories." if i == 3 else "Introduction"
        stream = f"BT /F1 12 Tf 50 600 Td ({line}) Tj ET"
        objects.append(f"<< /Length {len(stream)} >>\nstream\n{stream}\nendstream")
    body = "%PDF-1.4\n"
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(body))
        body += f"{i} 0 obj\n{obj}\nendobj\n"
    pos = len(body)
    body += "xref\n0 12\n0000000000 65535 f \n"
    body += "".join(f"{offset:010} 00000 n \n" for offset in offsets)
    body += f"trailer\n<< /Root 1 0 R /Size 12 >>\nstartxref\n{pos}\n%%EOF"
    pages = question_evidence._pdf_text(body.encode(), time.monotonic() + 3)
    assert len(pages) == 4 and "215 factories" in pages[3]
    assert not question_evidence._pdf_text(body.encode(), time.monotonic() - 1)
    assert not question_evidence._pdf_text(b"%PDF-invalid", time.monotonic() + 3)


def test_catalog_paraphrase_needs_a_unique_label_and_semantic_confirmation(monkeypatch):
    indexes = {
        "country": [("AAA", "Arcadia")],
        "indicator": [
            ("REC", "Material production from recycled sources (% of total)")
        ],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)
    fetched = []

    def records(countries, years, code, label, deadline):
        fetched.append((countries, years, code))
        return ["record"]

    monkeypatch.setattr(indicator_catalog, "_records", records)
    q = "What percentage of Arcadia's material came from recycled products in 2022?"

    def ask(question, decision):
        return indicator_catalog.discover(
            question, time.monotonic() + 3, object(), decision
        )

    def confirm(provider, prompt, payload, deadline, tokens):
        assert "Arcadia, 2022, Material production" in payload
        return "yes"

    assert not ask(q, lambda *_: "no")
    assert not ask(q, lambda *_: "maybe")
    assert not fetched
    assert ask(q, confirm) == ["record"]
    assert fetched == [([(0, "AAA", "Arcadia")], ["2022"], "REC")]
    indexes["indicator"].append(
        ("ALT", "Material output from recycled sources (% of total)")
    )
    assert not ask(q, lambda *_: pytest.fail("ambiguous label"))
    assert len(fetched) == 1


@pytest.mark.parametrize(
    "group", ["children", "young adults", "rural households", "students"]
)
def test_catalog_rejects_population_substitution_before_selection(monkeypatch, group):
    indexes = {
        "country": [("AAA", "Arcadia")],
        "indicator": [("A", "Access to education (% of population)")],
    }
    monkeypatch.setattr(indicator_catalog, "_index", indexes.__getitem__)
    q = f"What percentage of {group} in Arcadia have access to education?"
    assert not indicator_catalog.discover(
        q, time.monotonic() + 1, object(), lambda *_: pytest.fail("subgroup missing")
    )
