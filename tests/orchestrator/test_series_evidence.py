"""Annual figures must retain the actual date and publication scope."""

from ultron.orchestrator import series_evidence as series
from ultron.orchestrator.question_evidence import limited_period


def test_calendar_year_end_labels_require_explicit_metric_and_subject():
    title = "(OAK) Oak Lines Ridership: 2018-2024"
    q = "What was Oak Lines ridership in 2022?"
    table = """<html><table>
    <tr><th>OAK Yearly Ridership</th><th>OAK Ridership</th><th>Change</th></tr>
    <tr><td>2023-12-31</td><td>4.1M</td><td>7%</td></tr>
    <tr><td>2022-12-31</td><td>3.8M</td><td>5%</td></tr>
    </table></html>"""
    (cell,) = series.extract(table, title, q)
    assert (cell.entity, cell.period, cell.value) == ("Oak Lines", "2022", "3.8M")
    for old, new in [
        ("Yearly", "Quarterly"),
        ("2023", "2022"),
        ("12-31", "09-30"),
        ("OAK Ridership", "OAK Growth"),
    ]:
        assert not series.extract(table.replace(old, new), title, q)
    assert not series.extract(table, title, q.replace("Oak", "Ash"))
    assert not series.extract(table, title, q.replace("ridership", "weekly ridership"))


def _sample_workbook():
    import io
    import zipfile

    body = io.BytesIO()
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    package = "http://schemas.openxmlformats.org/package/2006/relationships"
    with zipfile.ZipFile(body, "w") as book:
        book.writestr(
            "[Content_Types].xml",
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
        )
        book.writestr(
            "_rels/.rels",
            f"""<Relationships xmlns="{package}">
        <Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/>
        </Relationships>""",
        )
        book.writestr(
            "xl/workbook.xml",
            f"""<workbook xmlns="{main}" xmlns:r="{rel}">
        <sheets><sheet name="Survey" sheetId="1" r:id="rId1"/></sheets></workbook>""",
        )
        book.writestr(
            "xl/_rels/workbook.xml.rels",
            f"""<Relationships xmlns="{package}">
        <Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>
        </Relationships>""",
        )
        book.writestr(
            "xl/worksheets/sheet1.xml",
            f"""<worksheet xmlns="{main}">
        <sheetData><row r="1">
        <c r="A1" t="inlineStr"><is><t>Town</t></is></c>
        <c r="B1" t="inlineStr"><is><t>Year</t></is></c>
        <c r="C1" t="inlineStr"><is><t>Output</t></is></c>
        </row><row r="2">
        <c r="A2" t="inlineStr"><is><t>Delta</t></is></c>
        <c r="B2"><v>2021</v></c><c r="C2"><v>683</v></c>
        </row></sheetData></worksheet>""",
        )
    return body.getvalue()


def test_linked_excel_document_through_isolated_reader(monkeypatch):
    import time

    import httpx

    from ultron.orchestrator import question_evidence as evidence

    body = _sample_workbook()
    question = "What was the output of Delta in 2021?"

    def get(request):
        if request.url.path == "/index":
            return httpx.Response(
                200, text='<html><a href="/output.xlsx">Excel</a></html>'
            )
        assert request.url.path == "/output.xlsx"
        return httpx.Response(200, content=body)

    client = httpx.Client
    monkeypatch.setattr(evidence, "check_ssrf", lambda *_: False)
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(get))
    )
    hits = [
        {"title": "Delta", "url": "https://example.org/index", "snippet": "Report."}
    ]
    evidence.expand(question, hits, time.monotonic() + 4)
    text, refs, partial = series.select(question, hits)
    assert "683" in text and "Survey!C2" in text and not partial
    assert refs[0]["url"] == "https://example.org/output.xlsx"
    assert not evidence._workbook_hit(
        "invalid.xls", b"not Excel", question, time.monotonic() + 2
    )
    assert not evidence._workbook_hit("late.xlsx", body, question, time.monotonic() - 1)


def test_workbook_uses_literal_year_scope_and_measure():
    q = "How many books did North Press publish in 2022?"
    rows = [
        ["", "", "2021", "FY2022", "2022"],
        ["North Press", "", "", "", ""],
        ["", "Total publishing", "210", "360", "401"],
        ["", "", "2", "3", "4"],
        ["Total", "", "", "", ""],
        ["", "Total publishing", "730", "880", "905"],
    ]
    data = {"units": ["Books"], "sheets": [["Publishing", rows]]}
    (cell,) = series.workbook(data, q)
    assert cell.value == "401" and "Publishing!E3" in cell.scope
    assert not series.workbook(data, q.replace("publish", "sell"))
    assert not series.workbook(data, q.replace("books", "maps"))
    assert not series.workbook(dict(data, units=["Books", "Maps"]), q)
    assert not series.workbook(dict(data, sheets=data["sheets"] * 2), q)
    rows[0][3] = "2022"
    assert not series.workbook(data, q)


GROUPED = """<table><caption>Annual statistics at North Library</caption>
<tr><th rowspan="2">Year</th><th colspan="2">Readers</th>
<th colspan="2">Books</th></tr><tr><th>Numbers</th><th>% change</th>
<th>Numbers</th><th>% change</th></tr>
<tr><td>2022</td><td>900</td><td>0</td><td>20</td><td>0</td></tr>
<tr><td>2023<sup class="reference">[4]</sup></td>
<td>1,800</td><td>100</td><td>90</td><td>350</td></tr></table>"""


def test_grouped_columns_keep_year_quantity_and_change_separate():
    q = "How many readers used the North Library in 2023?"
    request = series.annual_request(q)
    (cell,) = series.entity_cells(GROUPED, request)
    assert (cell.entity, cell.heading, cell.period, cell.value) == (
        "North Library",
        "Readers",
        "2023",
        "1,800",
    )
    for invalid in (
        GROUPED.replace('colspan="2"', 'colspan="3"', 1),
        GROUPED.replace('rowspan="2"', 'rowspan="3"'),
        GROUPED.replace("North Library", "South Library"),
        GROUPED.replace("Annual statistics", "Fiscal statistics"),
        GROUPED.replace("Readers", "New readers"),
        GROUPED.replace("1,800", "18%"),
        GROUPED + GROUPED.replace("1,800", "1,801"),
    ):
        assert not series.entity_cells(invalid, request)


def test_entity_lookup_only_reads_one_matching_section(monkeypatch):
    from ultron.orchestrator import reference_tables

    q = "How many boxes did North Factory produce in 2023?"
    page = """<table><tr><th>Year</th><th>Boxes sold</th><th>Boxes produced</th></tr>
    <tr><td>2023</td><td>100</td><td>120</td></tr></table>"""
    calls = []

    def parse(name, deadline, prop, section=None):
        calls.append((name, prop, section))
        return {
            "title": name,
            "sections": [
                {"line": "Introduction", "index": "1"},
                {
                    "line": "Annual statistics",
                    "index": "16",
                    "anchor": "Annual_statistics",
                },
            ],
            "text": page,
        }

    monkeypatch.setattr(reference_tables, "_parse_page", parse)
    hits = reference_tables.annual_rows(q, 100)
    assert calls == [
        ("North Factory", "sections", None),
        ("North Factory", "text", "16"),
    ]
    text, refs, partial = series.select(q, hits)
    assert "120" in text and "100" not in text and not partial
    assert refs[0]["url"].endswith("#Annual_statistics")
    assert not reference_tables.annual_rows(q.replace("produce", "export"), 100)


def test_find_named_column_in_uninformative_section(monkeypatch):
    from ultron.orchestrator import reference_tables

    q = "What was the number of stations of North Rail in 2023?"
    raw = "==Organization==\n{|\n! Year !! Stations\n|-\n|2023||145\n|}"
    page = """<table><tr><th>Year</th><th>Stations</th><th>Balance<br>(US$ mn)</th></tr>
    <tr><td>2022</td><td>140</td><td>5</td></tr>
    <tr><td>2023</td><td>145</td><td>−2.5</td></tr></table>"""

    def parse(name, deadline, prop, section=None):
        return {
            "title": name,
            "sections": [{"line": "Organization", "index": "3"}],
            "wikitext": raw,
            "text": page,
        }

    monkeypatch.setattr(reference_tables, "_parse_page", parse)
    hits = reference_tables.annual_rows(q, 100)
    assert hits[0]["_cells"][0].value == "145"
    paraphrase = "How many stations did North Rail have in 2023?"
    assert reference_tables.annual_rows(paraphrase, 100) == hits
    request = series.dated_property(q)
    assert request == ("North Rail", "2023", "stations")
    assert not reference_tables._property_section(raw + "\n" + raw, request)
    for invalid in (
        page.replace("Stations", "New stations"),
        page.replace("2022", "2023"),
        page.replace("Year", "Fiscal year"),
        page.replace("Stations", "Stations (urban)"),
    ):
        assert not series.property_cells(invalid, request, "Organization")
    amount = series.dated_property("What was North Rail's balance in 2023?")
    assert (
        series.property_cells(page, amount, "Organization")[0].value
        == "US$ -2.5 million"
    )
    assert not series.property_cells(page, amount, "Quarterly statistics")


def test_reporting_period_matches_requested_resolution():
    q = "What percentage of residents cycled in 2023?"
    assert limited_period(q, "The rate was 14% between October 2022 and August 2023.")
    assert limited_period(q, "The rate was 14% in 2023/24.")
    assert not limited_period(q, "In 2023 the rate was 14%, up from 13% in 2022.")
    assert not limited_period(
        q.replace("2023", "June 2023"), "It was 14% in June 2023."
    )
    assert not limited_period("When was the venue opened in 2023?", "June 2023.")


def select(question, html, title="Bicycles manufactured by country"):
    return series.select(
        question,
        [
            {
                "title": title,
                "url": "https://example.org/facts",
                "_cells": series.extract(html, title, question),
            }
        ],
    )


WIDE = """<table>
<caption>Bicycles manufactured</caption>
<tr><th>Country</th><th>2021</th><th>2020</th></tr>
<tr><td>South Island</td><td>10,000</td><td>40</td></tr>
<tr><td>North Island</td><td>2,376</td><td>38</td></tr>
</table>"""


def test_lookup_matches_entity_and_header_year():
    q = "How many bicycles were manufactured in North Island in 2021?"
    text, refs, partial = select(q, WIDE)
    assert "2,376" in text and "10,000" not in text
    assert not partial and refs[0]["url"] == "https://example.org/facts"
    assert not select(q.replace("bicycles", "electric bicycles"), WIDE)
    assert not select(q.replace("North", "West"), WIDE)
    assert not select(q.replace("2021", "2020 and 2021"), WIDE)


def test_nearby_figures_are_not_reported_as_requested_measure():
    q = "How many bicycles were manufactured in NI in 2022?"
    text, _, partial = select(q, WIDE)
    assert partial and "North Island" in text and "2021" in text
    revised = WIDE.replace("Bicycles manufactured", "Registrations")
    text, _, partial = select(q.replace("2022", "2021"), revised)
    assert partial and "Registrations" in text
    assert not select(q, WIDE.replace("South Island", "New Island"))


def test_long_form_notes_survive_and_conflicting_rows_are_rejected():
    html = """<table><tr><th>Country</th><th>Year</th><th>Output</th><th>Notes</th></tr>
    <tr><td>Albion</td><td>2023</td><td>500</td><td>Includes imports</td></tr>
    </table>"""
    question = "What was the output of Albion in 2023?"
    result = select(question, html, "Annual output")
    assert "Includes imports" in result[0]
    assert not select(question, html + html.replace("500", "234"), "Annual output")
    assert not select(
        question, html.replace("500", "estimate missing"), "Annual output"
    )


def test_records_reject_unrequested_subgroups_and_conflicts():
    question = "What was the ridership of Metroville in 2022?"
    row = {"City": "Metroville", "Year": 2022, "Ridership": 384, "Unit": "trips"}
    assert not series.records([dict(row, Age=18)], question)
    assert not series.records([dict(row, Group="Adults")], question)
    assert not series.records([row, {"City": "Elsewhere"}], question)
    cells = series.records([row, dict(row, Ridership=589)], question)
    assert len(cells) == 2
    assert not series.select(question, [{"_cells": cells}])
    subset = series.records(
        [{"City": "Metroville", "Year": 2022, "Adult ridership": 384}], question
    )
    assert subset[0].indirect


def test_downloaded_series_keep_question_and_source(monkeypatch):
    import time

    import httpx

    from ultron.orchestrator import question_evidence as evidence

    def get(request):
        if request.url.path == "/index":
            return httpx.Response(
                200, text='<html><a href="/annual.csv">data</a></html>'
            )
        if request.url.path == "/annual.csv":
            return httpx.Response(
                200, text="\ufeffTown,Measure,Unit,2022,2023\nDelta,Output,kg,30,50"
            )
        return httpx.Response(
            200,
            json=[
                {
                    "Town": "Delta",
                    "Year": year,
                    "Metric": "Output",
                    "Unit": "kg",
                    "Value": year - 1992,
                }
                for year in range(1992, 2024)
            ],
        )

    client = httpx.Client
    monkeypatch.setattr(evidence, "check_ssrf", lambda *_: False)
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(get), **kw)
    )
    question = "What was the output of Delta in 2022?"
    for path, expected in [("index", "annual.csv"), ("query", "query")]:
        doc = evidence.read_public(
            "https://example.org/" + path, question, time.monotonic() + 2
        )
        text, refs, partial = series.select(question, [doc])
        assert not partial and "30 (kg)" in text
        assert refs[0]["url"] == "https://example.org/" + expected


def test_stream_requires_complete_scan_and_preserves_late_conflicts():
    import time

    question = "What was the output of Delta in 2022?"
    keys = ["Town", "Year", "Output"]
    row = ["Delta", "2022", "600"]
    rows = [row] + [["Elsewhere", "2010", "30"]] * 20000
    end = time.monotonic() + 4
    assert series.streamed(keys, rows, question, end)[0].value == "600"
    assert not series.streamed(keys, rows + [["Delta", "2022"]], question, end)
    assert not series.streamed(keys, rows, question, 0)
    cells = series.streamed(keys, rows + [["Delta", "2022", "620"]], question, end)
    assert not series.select(question, [{"_cells": cells}])
