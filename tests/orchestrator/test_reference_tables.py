"""Exercise source binding with invented names and deliberately conflicting fields."""

import time

import pytest

from ultron.orchestrator import comparisons
from ultron.orchestrator import reference_tables as tables


def article(name, *rows):
    return tables.Article(name, tuple(rows))


def test_linked_fields_use_publisher_labels_and_exact_titles(monkeypatch):
    pages = {
        "Aster": article("Aster", ("", "Keeper", "Mica")),
        "Mica": article("Mica", ("", "Guild", "Amber")),
        "Amber": article("Amber", ("", "Emblem", "Gold leaf")),
    }
    monkeypatch.setattr(tables, "_page", lambda name, _: pages.get(name))
    query = "Which emblem belongs to the guild of the keeper of Aster?"
    title = tables.linked_subject(query, [pages["Aster"].citation()])
    paths = tables.linked_fields(query, title, time.monotonic() + 2)
    text, refs = paths[-1]
    assert "Keeper: Mica → Guild: Amber → Emblem: Gold leaf" in text
    assert refs == [page.citation() for page in pages.values()]
    pages["Mica"] = article("Other Mica", ("", "Guild", "Amber"))
    assert not tables.linked_fields(query, title, time.monotonic() + 2)
    pages["Aster"] = article("Aster", ("", "Keeper", "Mica"), ("", "Keeper", "Pine"))
    assert not tables.linked_fields(query, title, time.monotonic() + 2)


def test_prose_link_keeps_original_source_and_rejects_ambiguous_names(monkeypatch):
    query = "Where was the founder of Amaranth born?"
    hit = {
        "title": "Company history",
        "url": "https://example.org/origins",
        "snippet": "Ada Pine founded Amaranth in the early days of aviation.",
    }
    pages = {
        "Ada Pine": article("Ada Pine", ("", "Born", "Vale")),
    }
    monkeypatch.setattr(tables, "_page", lambda name, _: pages.get(name))
    deadline = time.monotonic() + 2
    paths = tables.linked_fields(query, "Amaranth", deadline, [hit])
    line, refs = paths[0]
    assert hit["snippet"] in line and "Born: Vale" in line
    assert refs[0]["url"] == hit["url"] and refs[1] == pages["Ada Pine"].citation()
    hit["snippet"] = "Ada Pine and Sue Hill founded Amaranth."
    assert not tables.linked_fields(query, "Amaranth", deadline, [hit])


def test_ratio_preserves_measurement_definition():
    pair = comparisons.parse("How many times as long is Aster as Birch?")
    left = article("Aster", ("Length", "Deck", "20 m"))
    right = article("Birch", ("Length", "Deck", "8 m"))
    line, refs = tables.compare(pair, [left, right])
    assert "Length (deck) ratio ≈ 2.5:1" in line and len(refs) == 2
    converted = article("Birch", ("Length", "Deck", "26.25 ft (8 m)"))
    assert "2.5:1" in tables.compare(pair, [left, converted])[0]
    ambiguous = article("Aster", ("Length", "Deck", "20 m"), ("Length", "Hull", "25 m"))
    choices = tables.compare(pair, [ambiguous, article("Birch", ("", "Length", "8 m"))])
    assert isinstance(choices, tables.MeasurementChoices)
    assert "Hull" in choices.text and len(choices.sources) == 2
    for key, value in [("Hull", "8 m"), ("Deck", "0 m"), ("Deck", "8 km")]:
        assert not tables.compare(
            pair, [left, article("Birch", ("Length", key, value))]
        )


def test_definition_counts_preserve_group_and_source_total():
    body = """<table class="infobox"><tr><th>Entries<br>Ranked 2nd</th>
        <td><dl><dt>New</dt><dd>5</dd><dt>Returning</dt><dd>6</dd>
        <dt>Total</dt><dd>10</dd></dl></td></tr>
        <tr><th>Guests</th><td><dl><dt>Total</dt><dd>300</dd></dl></td></tr></table>"""
    assert list(tables.grouped_counts(body, "Festival", {"entries"})) == [
        "Festival — Entries — New 5, Returning 6, Total 10."
    ]
    for invalid in ["<dt>Lost</dt>", "<dt>Total</dt><dd>3</dd>"]:
        broken = body.replace("</dl>", invalid + "</dl>")
        assert not list(tables.grouped_counts(broken, "Festival", {"entries"}))


def test_separate_sources_preserve_definitions(monkeypatch):
    pair = comparisons.parse("What is the difference in width between Delta and Echo?")
    values = {
        "Delta": [("Hull", 15), ("Deck", 8)],
        "Echo": [("Deck", 11), ("Hull", 20)],
    }

    def read(name, deadline, references):
        body = '<table class="infobox wide"><tr><th colspan="2">Width</th></tr>'
        for label, value in values[name]:
            body += (
                f"<tr><th>{label}</th><td>{value} m"
                '<sup class="reference">[3]</sup></td></tr>'
            )
        return tables.Article(name, tables.fields(body + "</table>"))

    monkeypatch.setattr(tables, "read", read)
    monkeypatch.setattr(comparisons, "_records", lambda *_: [])
    text, refs = comparisons.resolve(pair, time.monotonic() + 1, lambda *_: [])
    assert "width (hull) difference is 5 m" in text
    assert "width (deck) difference is 3 m" in text
    assert [ref["title"] for ref in refs] == ["Delta", "Echo"]


@pytest.mark.parametrize("second", ["3 km", "3", "3–4 m", "3 m to 4 m", "unknown"])
def test_no_arithmetic_on_missing_or_incompatible_quantities(second):
    pair = comparisons.parse("What is the difference in width between Delta and Echo?")
    assert not tables.compare(
        pair,
        [
            article("Delta", ("", "Width", "6 m")),
            article("Echo", ("", "Width", second)),
        ],
    )


def test_dates_are_bound_to_the_requested_field():
    pair = comparisons.parse("How many years apart were the births of Aster and Birch?")
    a = article(
        "Aster", ("", "Died", "1989"), ("", "Born", "(1919-04-10)10 April 1919")
    )
    b = article("Birch", ("", "Born", "1915"), ("", "Died", "1997"))
    assert "4 calendar years" in tables.compare(pair, [a, b])[0]
    assert not tables.compare(pair, [a, article("Birch", ("", "Died", "1997"))])
    assert not tables.compare(pair, [a, a])


def test_repeated_dates_and_aliases():
    pair = comparisons.parse(
        "How many years passed between the first Delta launch and Echo?"
    )
    a = article(
        "Project Star",
        ("", "Launch date", "15 March 2001"),
        ("", "Launch date", "17 March 2001"),
    )
    b = article("Echo", ("", "Date", "2006 to 2009"))
    text, _ = tables.compare(pair, [a, b])
    assert "5 calendar years" in text and "Using Project Star" in text
    conflict = article(a.title, *a.fields, ("", "Launch date", "2004"))
    assert not tables.compare(pair, [conflict, b])


def test_table_values_preserve_exponents_and_distinct_fields(monkeypatch):
    body = """<table class="infobox"><tr><th>Mass (dry)</th>
    <td>2 × 10<sup>12</sup> kg<br>estimated</td></tr>
    <tr><th>Mass (wet)</th><td>4 × 10<sup>12</sup> kg</td></tr></table>"""
    a = tables.Article("Orchid", tables.fields(body))
    monkeypatch.setattr(tables, "read", lambda *_: a)
    hit = tables.property_rows("Orchid", "mass", time.monotonic() + 1)[0]
    assert "10^12 kg · estimated" in hit["snippet"]
    assert "Mass (wet)" in hit["snippet"]
    assert not tables.property_rows("Orchid II", "mass", time.monotonic() + 1)


def test_ambiguous_event_returns_all_dated_choices():
    pair = comparisons.parse(
        "How many years passed between the Pine Fire and Bay Race?"
    )
    left = tables.Article("Pine Fire", (), "The Pine Fire occurred on 8 May 1900.")
    right = tables.Article(
        "Bay Race",
        *tables._parse("""
       <p>Bay Race may refer to:</p><ul>
       <li><a title="1892 Bay Race">1892 Bay Race</a></li>
       <li><a title="Other">1909 Other Race</a></li>
       <li><a title="1918 Bay Race">1918 Bay Race</a></li></ul>"""),
    )
    text, refs = tables.compare(pair, [left, right])
    assert "1892 (8 years earlier)" in text and "1918 (18 years later)" in text
    assert "1909" not in text and len(refs) == 2


def test_qualified_metrics_require_same_definition():
    pair = comparisons.parse("What is the difference in speed between A and B?")
    first = article("A", ("", "Speed (average)", "10 m/s · 36 km/h"))
    second = article("B", ("", "Speed (maximum)", "30 m/s"))
    assert tables.compare(pair, [first, second]) is None
    assert tables.compare(
        pair, [first, article("B", ("", "Speed (average)", "19 m/s"))]
    )[0].startswith("The speed (average) difference is 9 m/s")
    assert tables._quantity("15 m · 17 m") is None


def test_intro_measurement_needs_subject_and_property():
    a = tables.Article(
        "Point C", (), "Point C has a peak elevation of 1,800 m (5,906 ft)."
    )
    assert tables._measures(a, "elevation")["elevation"] == (1800, "m")
    assert not tables._measures(a, "length")


def test_count_binds_year_and_does_not_silently_choose_a_subset(monkeypatch):
    a = article(
        "City Fair",
        ("", "Dates", "May 7–9, 1999"),
        ("", "Attendance", "200 to 300 (estimate)"),
        ("", "Exhibitors", "14"),
    )
    monkeypatch.setattr(tables, "read", lambda *_: a)

    def lookup(text):
        return tables.count_rows(text, time.monotonic() + 1)

    result = lookup("How many people attended City Fair in 1999?")
    assert "200 to 300 (estimate)" in result[0]["snippet"]
    assert not lookup("How many people attended City Fair in 1998?")
    assert not lookup("How many people attended City Fair in May 1999?")
    assert not lookup("How many people volunteered at City Fair in 1999?")
    assert "14" in lookup("How many exhibitors did City Fair have?")[0]["snippet"]
