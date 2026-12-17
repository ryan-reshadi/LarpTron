"""Conversational QA through the same ingress and queue as the HUD."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tests.orchestrator.local_helpers import close_local, interp, make_local
from tests.orchestrator.stub_opencode import StubOpenCode
from ultron.orchestrator import questions
from ultron.orchestrator.local_provider import LocalModelTimeout
from ultron.orchestrator.runtime import OpenCodeServer
from ultron.server.orchestrator_app import create_orchestrator_app

POPULATION = {
    "title": "National statistics office",
    "url": "https://example.org/census",
    "snippet": "The population of Spain stood at 49,000,000 on 1 July 2026.",
}
BOOK = {
    "title": "Longest novel",
    "url": "https://example.org/records",
    "snippet": "The Example Novel holds the record with 9,000,000 characters.",
}


@pytest.fixture
def app(tmp_path, project, monkeypatch):
    monkeypatch.setattr(questions, "_CACHE", {})
    monkeypatch.setattr(questions, "_data_sources", lambda *_: [])
    monkeypatch.setattr(questions.question_evidence, "expand", lambda *_: None)
    h, model = make_local(tmp_path, project)
    client = TestClient(
        create_orchestrator_app(orchestrator_factory=lambda: h.orchestrator)
    )
    cid = client.post("/api/conversations", json={}).json()["conversation_id"]
    yield h, model, client, "/api/conversations/" + cid
    client.close()
    close_local(h)


@pytest.mark.parametrize(
    "endpoint,key", [("messages", "text"), ("speech", "transcript")]
)
def test_typed_and_spoken_questions(app, endpoint, key, monkeypatch):
    h, model, client, base = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    searches = []

    def search(query, deadline):
        searches.append(query)
        if "book" in query:
            return [BOOK]
        if "capital" in query:
            return [POPULATION | {"snippet": "Madrid is the capital of Spain."}]
        if "percent" in query:
            return [
                POPULATION
                | {"snippet": "In 2025, 300 of the 400 residents were age 21 or older."}
            ]
        return [POPULATION]

    monkeypatch.setattr(questions, "_search", search)
    model.replies.extend(
        [
            "1",
            json.dumps(
                {
                    "answer": "{result}% of residents were age 21 or older in 2025.",
                    "calculation": {"op": "percent", "values": [300, 400]},
                    "evidence": [
                        {
                            "source": 1,
                            "quote": (
                                "In 2025, 300 of the 400 residents "
                                "were age 21 or older."
                            ),
                        }
                    ],
                }
            ),
            "1",
            "1",
        ]
    )
    for i, (utterance, expected) in enumerate(
        [
            ("what is your name?", "Ultron"),
            ("what is 2+2", "4"),
            ("what is seven factorial", "5040"),
            ("what is the capital of Spain?", "Madrid"),
            (
                "what percent of people are over the age of 20 in the united states?",
                "75% of residents were age 21 or older",
            ),
            ("How many people live in Spain?", "49,000,000"),
            ("What is the longest book ever written?", "9,000,000 characters"),
        ]
    ):
        payload = {key: utterance, "message_id": f"question-{i}"}
        submitted = client.post(base + "/" + endpoint, json=payload).json()
        assert submitted["queued"] == (i >= 3)
        assert not submitted["acknowledgement"]
        if i < 3:
            assert expected in submitted["data"]["assistant_message"]["content"]
        h.drain()
        replay = client.post(base + "/" + endpoint, json=payload).json()
        reply = replay["data"]["assistant_message"]
        assert expected in reply["content"]
        assert reply["reply_to"] == payload["message_id"]
        assert bool(reply["sources"]) == (i >= 3)
    detail = client.get(base).json()
    assert len(detail["messages"]) == 14
    assert detail["work_items"] == detail["runs"] == []
    assert len(searches) == 4
    assert all("work_item" not in prompt.lower() for prompt in model.prompts)


def test_ordering_clarification_and_concurrent_retry(app):
    h, model, client, base = app
    model.replies.append('{"local":"Gravity."}')
    queued = client.post(base + "/messages", json={"text": "what is gravity?"}).json()
    payload = {"text": "what is two plus two", "message_id": "same"}
    with ThreadPoolExecutor(2) as ex:
        retries = list(
            ex.map(
                lambda _: client.post(base + "/messages", json=payload).json(), range(2)
            )
        )
    assert all(r["queued"] for r in retries)
    h.drain()
    replies = [
        row for row in client.get(base).json()["messages"] if row["role"] == "assistant"
    ]
    assert [row["reply_to"] for row in replies] == [
        queued["message"]["message_id"],
        "same",
    ]
    cid = queued["message"]["conversation_id"]
    h.orchestrator.store.set_preference(
        cid,
        "local_interpretation_state",
        {
            "pending_clarification": {
                "question": "Which item?",
                "candidate_entities": [],
            }
        },
    )
    model.replies.append(interp("answer", answer="Clarification handled."))
    assert client.post(
        base + "/messages", json=payload | {"message_id": "next"}
    ).json()["queued"]
    h.drain()
    assert "USER_UTTERANCE" in model.prompts[-1]


@pytest.mark.parametrize(
    "text",
    [
        "remind me to look up Spain's population",
        "what is the status of my project?",
        "When did my first passenger train run in Japan?",
        "When did the latest backup job run in London?",
        "When did the first test script run in Paris?",
        "When did the last run finish?",
        "what is 2+2 and create a task?",
        "what is this file?",
        "Which is the document that contains my secrets?",
        "What was that about?",
        "what is the value of API_TOKEN=abc?",
        "In my files, which year had the most invoices?",
        "How many private schools are in my files?",
        "What percentage of private accounts are inactive?",
        "How many private schools have private messages?",
        "How many private companies have internal records?",
        "In 2020, what was the population and create a task?",
    ],
)
def test_ambiguous_and_private_turns_stay_with_interpreter(text):
    assert questions.classify(text) is None


@pytest.mark.parametrize(
    "question",
    [
        "what percent of the US population has a height above 6'5",
        "What fraction of rentals cost above $500?",
        "What percentage of students in Australia attend private schools?",
        "How many private hospitals operate in Denmark?",
        "Which peaks rise above 2000 metres?",
        "Which object is near the moon that has a blue surface?",
        "Could you look up the distance between Earth and Venus?",
        "In 2018, between Brazil and Peru, which had more forest area?",
        "Among the member states, which has the highest population?",
        "During 1995 how many people visited Sweden?",
        "When did the first passenger train run in Japan?",
        "When did the first tram service run through Madrid?",
    ],
)
def test_public_measurements_reach_search(question):
    assert questions.classify(question) == "web"


def test_context_reference_is_not_a_threshold():
    assert questions.classify("What is the answer to the above question?") is None
    assert questions.classify("What is my balance above $100?") is None


def test_index_suggestions_are_constrained_to_spelling():
    text = "What is the popualtion of West City in 2020?"
    fixed = text.replace("popualtion", "population")
    assert questions._spelling(text, "population west city in 2022") == fixed
    assert not questions._spelling(text, "population west city in 2020 extra")
    assert not questions._spelling(text, "https://evil.example west city in 2020")
    assert not questions._spelling(text, "average west city in 2020")


def test_corrected_title_cannot_select_a_different_work(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    text = "Who wrote Silver Mornign?"
    original = questions._SearchHits()
    original.suggestion = "Who wrote Silver Morning?"

    def item(name, author):
        return {
            "url": "https://en.wikipedia.org/wiki/" + name.replace(" ", "_"),
            "title": name,
            "snippet": f"{name} is a novel by {author}.",
        }

    options = [
        item("Silver Morning Returns", "Miller"),
        item("Silver Morning", "Green"),
    ]
    monkeypatch.setattr(
        questions, "_search", lambda q, d: original if q == text else options
    )
    model.replies.append("1")
    answer = questions.answer_question("web", text, model)
    assert "Green" in answer.text
    assert "Miller" not in model.messages[-1][-1]["content"]


def test_corrected_search_keeps_constraints_on_fallback(monkeypatch):
    import time

    q = "What percentage of Arland households used electricity in 2019?"
    hit = dict(BOOK, snippet="In 2019, 83% of Arland households used electricity.")
    monkeypatch.setattr(questions, "_search", lambda *_: [])

    def lookup(query, deadline):
        assert query == "What percent of Arland households used electricity in 2019"
        return [hit]

    monkeypatch.setattr(questions, "_web_results", lookup)
    assert questions._corrected_search(q, time.monotonic() + 2) == [hit]


def test_matching_denominator_cannot_replace_requested_condition():
    q = "What percent of the Arland population has indoor plumbing?"
    wrong = dict(
        BOOK, title="Arland", snippet="In Arland, 54% of the population has a car."
    )
    right = dict(
        BOOK,
        title="Arland",
        snippet="In Arland, 72% of residents have indoor plumbing.",
    )
    assert questions.question_evidence.passages(q, [wrong, right]) == [
        (right["snippet"], right)
    ]


def test_unrelated_percentage_does_not_end_correction(monkeypatch):
    query = "What percentage of residents use bicycles?"
    other = dict(BOOK, snippet="In the survey 72% of residents use trains.")
    wanted = dict(BOOK, snippet="In the survey 32% of residents use bicycles.")
    assert questions.question_evidence.passages(query, [other])
    monkeypatch.setattr(questions, "_search", lambda *_: [other])
    monkeypatch.setattr(questions, "_web_results", lambda *_: [wanted])
    hits = questions._corrected_search(
        query, time.monotonic() + 2, query.replace("bicycles", "bicycels")
    )
    assert wanted in hits


def test_empty_search_preserves_index_feedback(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    text = "Who desigend the Zephyr?"
    hits = questions._SearchHits()
    hits.suggestion = "Who designed the Zephyr?"
    monkeypatch.setattr(questions, "_references", lambda *_: hits)
    calls = []

    def web(query, deadline):
        calls.append(query)
        if query == text:
            return []
        return [BOOK | {"snippet": "The Zephyr was designed by Morgan."}]

    monkeypatch.setattr(questions, "_web_results", web)
    model.replies.append("1")
    result = questions.answer_question("web", text, model)
    assert calls == [text, hits.suggestion]
    assert "Morgan" in result.text and result.audit["index_correction"]
    assert "rewrite" not in result.audit["stages_ms"]


def test_nonnumeric_lookup_recovers_after_empty_search(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Who designed the Zephyr?"
    calls = []

    def search(query, deadline):
        calls.append(query)
        return (
            []
            if query == question
            else [BOOK | {"snippet": "The Zephyr was designed by Morgan."}]
        )

    model.replies.extend(["Zephyr designer", "1"])
    monkeypatch.setattr(questions, "_search", search)
    result = questions.answer_question("web", question, model)
    assert calls == [question, "Zephyr designer"]
    assert result.sources and "Morgan" in result.text


def test_scoped_table_rows_do_not_become_a_population_total():
    evidence = questions.question_evidence
    question = "What share of runners finish with a time above 40 minutes?"
    doc = """<table><caption>Junior runners</caption>
        <tr><th>Time</th><th>Percentile</th></tr>
        <tr><td>40 minutes</td><td>84%</td></tr>
        <tr><td>55 minutes</td><td>90%</td></tr></table>"""
    rows = evidence._html_rows(doc, {"40 minutes"})
    assert rows == [
        {
            "scope": "Junior runners",
            "fields": {"Time": "40 minutes", "Percentile": "84%"},
        }
    ]
    hit = BOOK | {"snippet": "Junior runners | Time: 40 minutes | Percentile: 84%"}
    result, refs = evidence.distribution_evidence(question, [hit])
    assert (
        "Junior runners" in result and "16%" in result and "couldn't verify" in result
    )
    assert refs[0]["url"] == hit["url"]
    assert evidence.distribution_evidence(question.replace("40", "50"), [hit]) is None


def test_two_sources_must_support_the_value_and_scope():
    verify = questions.question_evidence.corroborated
    q = "What is the optical diameter of Arcadia?"
    line = "The optical diameter of Arcadia is 300 km."
    assert verify(q, [(line, BOOK), (line, POPULATION)]) is None
    other = POPULATION | {"url": "https://survey.example.net/obs"}
    assert verify(q, [(line, BOOK), (line.replace("300", "200"), other)]) is None
    assert verify(q, [(line, BOOK), (line.replace("Arcadia", "Luna"), other)]) is None
    assert verify(q, [(line, BOOK), (line, other)])[0] == line


def test_sparse_search_reads_source_before_retry(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    old = BOOK | {"snippet": "The Zephyr inspired many later designs."}
    new = old | {"snippet": "The Zephyr was designed by Morgan."}
    monkeypatch.setattr(questions, "_search", lambda *_: [old])
    monkeypatch.setattr(
        questions.question_evidence, "expand", lambda q, hits, end: hits.append(new)
    )
    model.replies.extend(["0", "1"])
    result = questions.answer_question("web", "Who designed the Zephyr?", model)
    assert result.text == new["snippet"]
    assert result.audit["expanded_sources"] == 1
    assert "retry_search" not in result.audit["stages_ms"]


def test_short_reference_gets_full_passage_before_selection(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    old = {
        "title": "North Pier",
        "url": "https://en.wikipedia.org/wiki/North_Pier",
        "snippet": "North Pier was originally planned to have a length of 55 m.",
    }
    text = "The pier is 210 metres long, including the entrance."
    new = old | {"snippet": text, "article": True, "lead": [text]}
    monkeypatch.setattr(questions, "_search", lambda *_: [old])
    monkeypatch.setattr(questions, "_data_sources", lambda *_: [])
    monkeypatch.setattr(
        questions.question_evidence, "expand", lambda q, hits, end: hits.append(new)
    )
    model.replies.append("1")
    result = questions.answer_question(
        "web", "What is the length of North Pier?", model
    )
    assert text in result.text
    assert result.audit["expanded_sources"] == 1
    assert "retry_select" not in result.audit["stages_ms"]


def test_rejected_passages_are_replaced_on_retry(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Who designed the Zephyr?"
    old = BOOK | {"snippet": "The Zephyr inspired many later designs."}
    new = POPULATION | {"snippet": "The Zephyr was designed by Morgan."}
    monkeypatch.setattr(
        questions, "_search", lambda q, _: [old if q == question else new]
    )
    model.replies.extend(["0", "1"])
    result = questions.answer_question("web", question, model)
    assert result.text == new["snippet"]
    assert "retry_select" in result.audit["stages_ms"]
    assert old["snippet"] not in model.messages[-1][-1]["content"]


def test_prevalence_does_not_accept_change_or_comparator():
    q = "What percent of the population subscribed to the service?"
    level = "In 2024, 20% of the population subscribed to the service."
    delta = "Subscriptions showed a 4% increase in the population in 2024."
    comparator = "It was higher in the U.K. than in the population, which was 8%."
    subgroup = "They represent 12% of the population."
    source = BOOK | {"snippet": " ".join([delta, comparator, subgroup, level])}
    assert questions.question_evidence.passages(q, [source]) == [(level, source)]
    assert questions.question_evidence.answers_measure(
        "What was the percent increase?", delta
    )


def test_matching_population_and_year_are_insufficient_without_subject():
    evidence = questions.question_evidence
    question = (
        "What percentage of the population of Arcadia bought electric vehicles in 2023?"
    )
    irrelevant = "In 2023, 60% of the population of Arcadia owned a home."
    relevant = "In 2023, 25% of the population of Arcadia bought electric vehicles."
    doc = BOOK | {
        "title": "Vehicles in Arcadia",
        "snippet": irrelevant + " " + relevant,
    }
    assert evidence.passages(question, [doc]) == [(relevant, doc)]
    assert not evidence.passages(
        "What share of runners ran above 12 mph?",
        [BOOK | {"snippet": "| Speed: 12 mph | Percentile: 85%"}],
    )
    assert not evidence.answers_measure(
        "How wide is the river?", "It is the widest river."
    )
    assert not evidence.answers_measure(
        "Which festival has the shortest queue?",
        "This festival has the shortest shows.",
    )


def test_interval_is_not_the_requested_share():
    evidence = questions.question_evidence
    q = "What percent of subscribers renewed?"
    interval = (
        "Of the 8 million subscribers, 2 million subscribers "
        "renewed (95% CI, 1.9 to 2.1)."
    )
    source = BOOK | {"snippet": interval}
    assert evidence.passages(q, [source])[0][0].startswith("25.00%")
    for invalid in (
        "Renewals affected subscribers (95% CI, 1.9 to 2.1).",
        interval.replace("2 million", "2 billion"),
        interval.replace("2 million subscribers", "2 million dollars"),
    ):
        assert not evidence.passages(q, [BOOK | {"snippet": invalid}])


def test_empty_index_uses_public_reference(monkeypatch):
    monkeypatch.setattr(questions, "_web_results", lambda *_: [])
    monkeypatch.setattr(questions, "_references", lambda *_: [BOOK])
    assert questions._search("What novel holds the record?", time.monotonic() + 1) == [
        BOOK
    ]


def test_ranking_checks_the_requested_relationship_and_entity():
    q = "Which country manufactures the most instruments?"
    related = "Arcadia exports the most instruments."
    answer = "The largest manufacturer of instruments was Borland."
    candidates = questions.question_evidence.passages(
        q, [BOOK | {"snippet": related + " " + answer}]
    )
    assert [line for line, _ in candidates] == [answer]
    q = "When was Silver Peak discovered?"
    candidates = questions.question_evidence.passages(
        q,
        [
            BOOK
            | {
                "title": "Silver Peak (software)",
                "snippet": "Silver Peak launched in 1992.",
            },
            BOOK | {"title": "Silver Peak", "snippet": "It was found in 1870."},
        ],
    )
    assert candidates[0][0] == "It was found in 1870."


def test_slow_index_does_not_lose_fallback(monkeypatch):
    monkeypatch.setattr(questions, "_web_results", lambda *_: time.sleep(0.4))
    monkeypatch.setattr(questions, "_references", lambda *_: [BOOK])
    started = time.monotonic()
    assert questions._search("What novel holds the record?", started + 0.1) == [BOOK]
    assert time.monotonic() - started < 0.25


def test_offline_disabled_empty_and_shared_timeout(app, monkeypatch):
    _, model, _, _ = app
    model.fail = LocalModelTimeout("offline")
    assert questions.classify("What's your name?").text == "I'm Ultron."
    assert questions.classify("2 ^ (9 ^ 99)").outcome == "invalid_expression"
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setenv("ULTRON_TOOLS_DENIED", "web")
    monkeypatch.setattr(questions, "_search", lambda *_: pytest.fail("denied web call"))
    assert (
        questions.answer_question("web", "population of Spain", model).outcome
        == "search_disabled"
    )
    monkeypatch.delenv("ULTRON_TOOLS_DENIED")
    monkeypatch.setattr(questions, "_search", lambda *_: [])
    assert (
        questions.answer_question("web", "anything", model).outcome
        == "search_unavailable"
    )
    monkeypatch.setattr(questions, "_search", lambda *_: [POPULATION])
    answer = questions.answer_question("web", "how many people live in Spain?", model)
    assert not answer.sources and answer.outcome == "insufficient_evidence"
    monkeypatch.setattr(questions, "QUESTION_SECONDS", 0.05)
    monkeypatch.setattr(questions, "_search", lambda *_: time.sleep(0.4))
    start = time.monotonic()
    assert (
        questions.answer_question("web", "anything", model).outcome
        == "search_unavailable"
    )
    assert time.monotonic() - start < 0.25


def test_router_and_verified_cache(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    searches = []

    def search(q, deadline):
        searches.append(q)
        return [POPULATION]

    monkeypatch.setattr(questions, "_search", search)
    model.replies.extend(['{"search":"official Spain estimates"}', "1"])
    first = questions.answer_question("local", "What is the estimate for Spain?", model)
    second = questions.answer_question(
        "local", "What is the estimate for Spain?", model
    )
    assert first.sources and second.audit["cache_hit"]
    assert searches == ["official Spain estimates"]
    monkeypatch.setenv("ULTRON_TOOLS_DENIED", "web")
    assert (
        questions.answer_question(
            "web", "What is the estimate for Spain?", model
        ).outcome
        == "search_disabled"
    )


def test_research_conversation_followup_reads_fresh_evidence(app, monkeypatch):
    h, _, client, base = app
    monkeypatch.setenv("ULTRON_QUESTION_STRATEGY", "early_agent")
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setattr(h.orchestrator.config, "runtime", "opencode")
    question = "What was the difference between the two recorded heights?"
    hit = {
        "title": "Measurements",
        "url": "https://example.org/heights",
        "snippet": "The heights were 75 m and 25 m.",
    }
    workspaces = []
    queries = []

    def search(query, deadline):
        queries.append(query)
        return [hit]

    def respond(call):
        workspace = Path(call.location["directory"])
        workspaces.append(workspace)
        assert "evidence.txt" in call.prompt and question not in call.prompt
        payload = json.loads((workspace / "evidence.txt").read_text(encoding="utf-8"))
        assert payload["question"] == question
        if len(workspaces) == 1:
            assert payload["sources"] == []
            return '{"search":"published heights"}'
        assert payload["sources"] == [hit]
        return json.dumps(
            {
                "answer": "The difference is {result} m.",
                "calculation": {"op": "difference", "values": [75, 25]},
                "evidence": [{"source": 1, "quote": hit["snippet"]}],
            }
        )

    stub = StubOpenCode()

    def start(server):
        assert server.evidence_only
        server.base_url = stub.url
        server.password = ""
        return stub.url

    monkeypatch.setattr(questions, "_search", search)
    monkeypatch.setattr(OpenCodeServer, "start", start)
    try:
        stub.on("supervisor", respond).on("supervisor", respond)
        client.post(base + "/messages", json={"text": question}).raise_for_status()
        h.drain()
        detail = client.get(base).json()
        reply = detail["messages"][-1]
        assert reply["content"] == "The difference is 50 m."
        assert [s["url"] for s in reply["sources"]] == [hit["url"]]
        assert queries == ["published heights"]
        assert detail["runs"] == []
        assert len(set(workspaces)) == 2
        assert all(not path.exists() for path in workspaces)
    finally:
        stub.stop()


def test_missing_percentage_retries_and_checks_original_scope(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "What percent of the U.S. population uses bicicles?"
    alternate = "U.S. population bicycle use percentage"
    model.replies.extend([alternate, "1"])
    queries = []
    passage = "In 2023, 23% of the U.S. population used bicycles."

    def search(query, deadline):
        queries.append(query)
        if query == question:
            return [BOOK]
        return [
            {"title": "Survey", "url": "https://example.org/data", "snippet": passage}
        ]

    monkeypatch.setattr(questions, "_search", search)
    answer = questions.answer_question("web", question, model)
    assert queries == [question, alternate]
    assert answer.text == passage
    assert answer.sources[0]["url"] == "https://example.org/data"
    assert "retry_search" in answer.audit["stages_ms"]
    assert question in model.messages[-1][-1]["content"]
    followup = "What percentage of the US population uses bicycles?"
    assert not questions._related_passages(followup.replace("US", "UK"))
    assert not questions._related_passages(followup + " in 2022")
    model.replies.extend(["1", "1"])
    monkeypatch.setattr(questions, "_search", lambda *_: [])
    reused = questions.answer_question("web", followup, model)
    assert reused.audit["related_passages"] == 1
    assert reused.text == passage and "select" in reused.audit["stages_ms"]


def test_failed_retrieval_escalates_without_inventing_sources(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    model.replies.extend(["bicycle use share", "null"])
    monkeypatch.setattr(questions, "_search", lambda *_: [])
    calls = []

    def research(system, payload, deadline):
        calls.append(json.loads(payload))
        return '{"answer":"85%","evidence":[{"source":1,"quote":"made up"}]}'

    q = "What percent of people use bicycles?"
    answer = questions.answer_question("web", q, model, research=research)
    assert calls == [{"question": q, "sources": []}]
    assert answer.outcome == "insufficient_evidence" and not answer.sources


def test_short_web_fallback_stays_local(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setattr(questions, "_search", lambda *_: [BOOK])
    monkeypatch.setattr(questions.question_evidence, "passages", lambda *_: [])
    model.replies.append(
        json.dumps(
            {
                "answer": BOOK["snippet"],
                "evidence": [{"source": 1, "quote": BOOK["snippet"]}],
            }
        )
    )
    result = questions.answer_question(
        "web",
        "Which novel holds the record?",
        model,
        research=lambda *_: pytest.fail("short fallback launched remote research"),
    )
    assert result.route == "web" and result.sources


@pytest.mark.parametrize("remote", [False, True])
def test_follow_discovered_terms_across_sources(app, monkeypatch, remote):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Which emblem represents the organization behind the festival?"
    texts = ["Festival organizer: Lark", "Lark belongs to Jade", "Jade emblem: pine"]
    rows = [
        dict(title="Source", url=f"https://example.org/{n}", snippet=text)
        for n, text in enumerate(texts)
    ]
    calls = []

    def search(query, deadline):
        calls.append(query)
        return [rows[len(calls) - 1]]

    monkeypatch.setattr(questions, "_search", search)
    replies = [
        '{"search":"Lark organization"}',
        '{"search":"Jade emblem"}',
        json.dumps(
            {
                "answer": "Jade uses a pine emblem.",
                "evidence": [{"source": n, "quote": t} for n, t in enumerate(texts, 1)],
            }
        ),
    ]

    def research(system, payload, deadline):
        assert json.loads(payload)["sources"] == rows[: len(calls)]
        return replies.pop(0)

    if not remote:
        model.replies.extend(replies)
    result = questions.answer_question(
        "research", question, model, research=research if remote else None
    )
    assert calls == [question, "Lark organization", "Jade emblem"]
    assert [s["url"] for s in result.sources] == [r["url"] for r in rows]


@pytest.mark.parametrize(
    "term", ["private passwords", "https://example.org", "Lark 2035"]
)
def test_invalid_followups_never_reach_search(app, monkeypatch, term):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    calls = []
    monkeypatch.setattr(
        questions, "_search", lambda query, _: calls.append(query) or [BOOK]
    )
    model.replies.append("null")
    result = questions.answer_question(
        "research",
        "Who published the record?",
        model,
        research=lambda *_: json.dumps({"search": term}),
    )
    assert calls == ["Who published the record?"]
    assert not result.sources


def test_explanation_keeps_reason_and_omits_question_echo(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Why does the surface darken?"
    reason = "The grains scatter less light. Hence the surface darkens."
    hit = dict(BOOK, title="Optics", snippet=question + " " + reason)
    monkeypatch.setattr(questions, "_search", lambda *_: [hit])
    model.replies.extend(["1", "YES"])
    answer = questions.answer_question("web", question, model)
    assert answer.text == reason
    assert "select_scope" in answer.audit["stages_ms"]


def test_linked_evidence_is_selected_in_context(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    query = "In which city was the keeper of Aster born?"
    assert questions.classify(query) == "web"
    assert questions.classify("In which folder are my files?") is None
    tables = questions.reference_tables
    pages = {
        "Aster": tables.Article("Aster", (("", "Keeper", "River"),)),
        "River": tables.Article("River", (("", "Born", "Amber City"),)),
    }
    monkeypatch.setattr(tables, "_page", lambda title, _: pages.get(title))
    hit = dict(pages["Aster"].citation(), snippet="Aster is a monument.")
    monkeypatch.setattr(questions, "_search", lambda *_: [hit])
    model.replies.append("1")
    answer = questions.answer_question("web", query, model)
    assert answer.text == "Aster — Keeper: River → Born: Amber City"
    assert answer.sources == [p.citation() for p in pages.values()]


def test_external_handoff_requires_evidence(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    monkeypatch.setattr(questions, "_search", lambda *_: [POPULATION])

    def research(system, payload, deadline):
        assert json.loads(payload)["sources"] == [POPULATION]
        return json.dumps(
            {
                "answer": "49,000,000 people in 2026.",
                "evidence": [{"source": 1, "quote": POPULATION["snippet"]}],
            }
        )

    result = questions.answer_question(
        "research", "What was the population?", model, research=research
    )
    assert (
        result.route == "research"
        and result.sources
        and result.audit["delegation_reason"] == "multi_step"
    )


@pytest.mark.parametrize(
    "change",
    [
        {"evidence": [{"source": 2, "quote": POPULATION["snippet"]}]},
        {"answer": "Spain had 490 residents."},
        {"answer": "{result}", "calculation": {"op": "sum", "values": [17, 22]}},
        {"evidence": [{"source": 1, "quote": "invented passage"}]},
    ],
)
def test_evidence_requires_exact_passage_and_operands(change):
    data = {
        "answer": "49,000,000",
        "evidence": [{"source": 1, "quote": POPULATION["snippet"]}],
    } | change
    assert questions.question_evidence.verify(json.dumps(data), [POPULATION]) is None


def test_exact_publisher_record_precedes_unrelated_prose(app, monkeypatch):
    h, model, client, base = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "What was the ridership of Metroville in 2022?"
    cells = questions.series_evidence.records(
        [{"City": "Metroville", "Year": 2022, "Ridership": 384, "Unit": "trips"}], q
    )
    doc = dict(POPULATION, _cells=cells)
    monkeypatch.setattr(questions, "_search", lambda *_: [doc])
    payload = {"text": q, "message_id": "record"}
    client.post(base + "/messages", json=payload)
    h.drain()
    reply = client.post(base + "/messages", json=payload).json()["data"][
        "assistant_message"
    ]
    assert "384 (trips)" in reply["content"]
    assert reply["sources"][0]["url"] == doc["url"]


def test_many_links_with_one_distinct_passage_still_prefetch(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "Who designed the Zephyr?"
    old = BOOK | {"snippet": "The Zephyr inspired other designs."}
    hits = [old | {"url": f"https://example.org/article/{i}"} for i in range(8)]
    new = old | {"snippet": "The Zephyr was designed by Morgan."}
    monkeypatch.setattr(questions, "_search", lambda *_: hits.copy())
    monkeypatch.setattr(
        questions.question_evidence, "expand", lambda q, pages, end: pages.append(new)
    )
    model.replies.extend(["0", "1"])
    result = questions.answer_question("web", q, model)
    assert result.text == new["snippet"]
    assert "retry_search" not in result.audit["stages_ms"]
    assert result.audit["expanded_sources"] == 1


def test_second_query_can_find_new_passage_at_same_url(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "Who designed the Zephyr?"
    old = BOOK | {"snippet": "The Zephyr inspired other designs."}
    new = BOOK | {"snippet": "The Zephyr was designed by Morgan."}
    monkeypatch.setattr(
        questions, "_search", lambda query, _: [old if query == q else new]
    )
    model.replies.extend(["0", "1"])
    result = questions.answer_question("web", q, model)
    assert result.text == new["snippet"]
    assert questions._merge_hits([old], [old, new]) == [old, new]


def test_ambiguous_adjective_requires_named_place_and_complete_breakdown(monkeypatch):
    names = questions.place_names
    monkeypatch.setattr(names, "_names", {})
    monkeypatch.setattr(names, "_search_names", {"arcadia": "Island"})
    q = "What percentage of schools in Arcadia use a projector?"
    assert (
        questions._keywords(names.alternate(q))
        == '"of schools" Arcadia "use a projector"'
    )
    evidence = questions.question_evidence.complementary_share
    text = (
        "Apr 12, 2024 · 15 percent of Island schools do not use a projector. "
        "55% of schools use one projector and 30% of schools use two projectors."
    )
    hit = dict(BOOK, title="Schools in Arcadia", snippet=text)
    result, refs = evidence(q, [hit])
    assert "85%" in result and "published in 2024" in result
    assert refs[0]["url"] == hit["url"]
    assert not evidence(q, [dict(hit, title="School report")])
    assert not evidence(
        q, [hit, dict(hit, snippet=text.replace("15", "25").replace("55", "45"))]
    )
    for invalid in [
        text.replace("30%", "29%"),
        text.replace("30% of schools", "30% of teachers"),
        text.replace("use two projectors", "did not answer"),
        text.replace("do not use", "do not purchase"),
        text.split(". ")[0] + ".",
    ]:
        assert not evidence(q, [dict(hit, snippet=invalid)])


def test_misspelling_and_number_inflection_need_independent_evidence():
    q = "What percentage of residents experience comuting delays?"
    line = "An annual poll found 23% reported a commuting delay."
    source = dict(BOOK, snippet=line)
    unrelated = dict(BOOK, snippet=line.replace("commuting", "shipping"))
    assert questions.question_evidence.passages(q, [source, unrelated]) == [
        (line, source)
    ]
    assert not questions.question_evidence._near_subject(
        {"gardens", "garden"}, ["garden"]
    )


def test_percentage_for_opposite_action_is_not_a_direct_answer():
    q = "What percentage of residents voted?"
    check = questions.question_evidence.answers_measure
    line = "Over 40% of residents did not vote."
    assert not check(q, line)
    assert check("What percentage of residents did not vote?", line)
    assert check(q, "About 50% of residents voted and 40% did not.")


@pytest.mark.parametrize(
    "qualifier,noun",
    [("eligible", "voters"), ("full-time", "employees"), ("rural", "households")],
)
def test_unconfirmed_denominator_is_partial(app, monkeypatch, qualifier, noun):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = f"What percentage of {qualifier} {noun} responded to the regional survey?"
    line = f"About 35% of {noun} responded to the regional survey."
    exact = f"About 31% of {qualifier} {noun} responded to the regional survey."
    doc = BOOK | {"snippet": line}
    monkeypatch.setattr(questions, "_search", lambda *_: [doc])
    model.replies.append("1")
    result = questions.answer_question("web", q, model)
    assert result.outcome == "partial_evidence"
    assert line in result.text
    assert not questions.question_evidence.missing_qualifier(q, exact)
    assert not questions.question_evidence.missing_qualifier(q, exact.replace("-", " "))


def test_named_group_is_distinct_from_general_population():
    missing = questions.question_evidence.missing_qualifier
    for group in ("adults", "students", "pensioners"):
        q = f"What percentage of {group} in Arcadia own bicycles?"
        assert missing(q, "Around 35% of residents in Arcadia own bicycles.")
        assert not missing(q, f"Around 35% of {group} in Arcadia own bicycles.")


def test_new_observation_outranks_older_and_other_locations():
    evidence = questions.question_evidence
    q = "What percentage of households in Arcadia own bicycles?"
    year = time.localtime().tm_year - 1
    exact = f"In {year}, 31% of households in Arcadia own bicycles."
    old = exact.replace(str(year), "2005")
    other = exact.replace("Arcadia", "Borland")
    prediction = (
        f"In {year}, 91% of households in Arcadia are projected to own bicycles."
    )
    doc = BOOK | {"snippet": " ".join([old, other, prediction, exact])}
    lines = [s for s, h in evidence.passages(q, [doc])]
    assert lines[0] == exact and prediction not in lines
    assert evidence.needs_refresh(q, [(old, doc)])
    assert not evidence.needs_refresh(q, [(old, doc), (exact, doc)])
    assert not evidence.needs_refresh(q + " in 2005", [(old, doc)])
    assert not evidence.observation_year("Sales rose by 2020 units.")
    assert not evidence.observation_year("In 2001 and in 2002, sales rose.")


def test_old_result_retries_before_answering(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "What percentage of households in Arcadia own bicycles?"
    old = "In 2001, 25% of households in Arcadia own bicycles."
    latest = (
        f"In {time.localtime().tm_year - 1}, 34% of households in Arcadia own bicycles."
    )
    calls = []

    def search(query, deadline):
        calls.append(query)
        return [BOOK | {"snippet": old if query == q else latest}]

    monkeypatch.setattr(questions, "_search", search)
    model.replies.append("1")
    answer = questions.answer_question("web", q, model)
    assert len(calls) == 2 and "latest" in calls[1]
    assert answer.text == latest and answer.outcome == "answered"


def test_historical_only_evidence_is_labeled(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    old = "In 2001, 25% of households in Arcadia owned bicycles."
    monkeypatch.setattr(questions, "_search", lambda *_: [BOOK | {"snippet": old}])
    model.replies.append("1")
    answer = questions.answer_question(
        "web", "What percentage of households in Arcadia own bicycles?", model
    )
    assert answer.outcome == "partial_evidence" and old in answer.text


@pytest.mark.parametrize("selected", [True, False])
def test_partial_scope_is_only_offered_after_exact_scope_is_rejected(
    app, monkeypatch, selected
):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "What percent of rural residents completed the survey in 2024?"
    exact = "In 2024, 18% of rural residents completed the survey."
    partial = "In 2024, 45% of residents completed the survey."
    hits = [BOOK | {"snippet": partial}, POPULATION | {"snippet": exact}]
    monkeypatch.setattr(questions, "_search", lambda *_: hits.copy())
    model.replies.extend(["1"] if selected else ["0", "1"])
    answer = questions.answer_question("web", question, model)
    first = model.messages[0][-1]["content"]
    assert exact in first and partial not in first
    if selected:
        assert answer.text == exact
    else:
        assert answer.outcome == "partial_evidence" and partial in answer.text


def test_local_synthesis_checks_citations_against_reordered_excerpts(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Which observatory discovered Zephyr in 2017?"
    line = "Summit Observatory discovered Zephyr in 2017."
    results = [
        dict(BOOK, url=f"https://example.org/{i}", snippet=f"Archive entry {i}.")
        for i in range(5)
    ]
    source = dict(
        results[3],
        title="Observatory records",
        snippet="Navigation. " * 60 + "\n" + line,
    )
    results.append(source)
    monkeypatch.setattr(questions, "_search", lambda *_: results.copy())
    monkeypatch.setattr(questions.question_evidence, "passages", lambda *_: [])
    model.replies.append(
        json.dumps({"answer": line, "evidence": [{"source": 1, "quote": line}]})
    )
    answer = questions.answer_question("web", question, model)
    assert answer.text == line
    assert answer.sources[0]["url"] == source["url"]
    payload = json.loads(model.messages[-1][-1]["content"])
    sources = payload["sources"]
    assert sources[0]["snippet"] == line
    assert len(sources) == 3 and all(len(h["snippet"]) <= 480 for h in sources)
    assert len({h["url"] for h in sources}) == 3


def test_synthesis_keeps_original_passage_and_rejects_unseen_quotes():
    evidence = questions.question_evidence
    q = "What percentage of rural residents in Arcadia own bicycles in 2025?"
    exact = "In 2025, 51% of rural residents in Arcadia own bicycles."
    unrelated = "In 2011, 81% of residents in Arcadia owned bicycles."
    text = unrelated + "\n" + ("Events. " * 119) + exact
    source = BOOK | {"snippet": text}
    selected = evidence.synthesis_sources(q, [source])
    assert exact in selected[0]["snippet"]
    assert selected[0]["snippet"] in text
    assert source["snippet"] == text
    raw = json.dumps(
        {"answer": unrelated, "evidence": [{"source": 1, "quote": unrelated}]}
    )
    assert evidence.verify(raw, selected) is None


def test_wrong_geography_excluded_from_selection_and_synthesis():
    evidence = questions.question_evidence
    q = "What percentage of households in Arcadia own bicycles?"
    wrong = BOOK | {"snippet": "In Borland, 97% of households own bicycles."}
    right = POPULATION | {
        "title": "Arcadian transport census",
        "snippet": "Around 40% of households own bicycles.",
    }
    assert evidence.synthesis_sources(q, [wrong, right]) == [right]
    assert evidence.passages(q, [wrong, right]) == [(right["snippet"], right)]
    assert not evidence.synthesis_sources(q, [wrong])
    assert not evidence._place_constraint("How many flights landed in February?")
    assert not evidence._place_constraint(
        "How many flights landed in Arcadia and Borland?"
    )
    assert evidence._place_constraint(q.replace("Arcadia", "United States")).search(
        "U.S. households"
    )
    assert evidence._place_constraint(q.replace("Arcadia", "Canada")).search(
        "Canadian households"
    )


def test_group_and_place_are_not_enough_without_the_requested_condition():
    evidence = questions.question_evidence
    question = "What percentage of households in Arcadia own a van?"
    unrelated = BOOK | {
        "title": "Housing in Arcadia",
        "snippet": "65% of households in Arcadia own houses.",
    }
    prefix = BOOK | {
        "title": "Transport in Arcadia",
        "snippet": "72% of households own vanity plates.",
    }
    relevant = BOOK | {
        "title": "Census in Arcadia",
        "snippet": "15% of households own vans.",
    }
    assert evidence.synthesis_sources(question, [unrelated, prefix, relevant]) == [
        relevant
    ]
    assert evidence.passages(question, [unrelated, prefix, relevant]) == [
        (relevant["snippet"], relevant)
    ]


def test_selector_timeout_can_quote_two_matching_reports(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "What percentage of households in Arcadia own a bicycle?"
    one = BOOK | {"snippet": "In Arcadia, 34% of households own a bicycle."}
    two = POPULATION | {
        "url": "https://census.example.net/data",
        "snippet": "Of all Arcadia households, 34 percent own bicycles.",
    }
    model.fail = LocalModelTimeout("deadline")
    monkeypatch.setattr(questions, "_search", lambda *_: [one, two])
    answer = questions.answer_question("web", q, model)
    assert answer.outcome == "partial_evidence"
    assert len(answer.sources) == 2
    quotes = {h["url"]: h["snippet"] for h in (one, two)}
    assert {ref["url"] for ref in answer.sources} == set(quotes)
    assert quotes[answer.sources[0]["url"]] in answer.text
    evidence = questions.question_evidence
    for bad in (
        two | {"url": one["url"]},
        two | {"snippet": two["snippet"].replace("34", "30")},
        two | {"snippet": one["snippet"]},
    ):
        assert evidence.supporting_excerpt(q, evidence.passages(q, [one, bad])) is None


def test_share_must_be_bound_to_the_requested_category():
    q = "What percentage of schools in Arcadia own a printer?"
    check = questions.question_evidence.answers_measure
    assert not check(q, "60% of schools own a device, including printers and tablets.")
    assert not check(q, "60% of schools own a printer or tablet.")
    assert check(q, "60% of schools own a tablet and 32% own a printer.")
    assert check(q, "About 35% of schools own at least one printer.")


def test_annual_retrieval_does_not_substitute_subsets():
    q = "How many readers used the North Library in 2024?"
    evidence = questions.question_evidence
    assert evidence.annual_query(q) == "North Library 2024 total readers used"
    assert not evidence.annual_query(q.replace("in 2024", "in April 2024"))
    assert evidence.limited_period(
        q, "April 12, 2024 was the busiest day with 30 readers."
    )
    assert not evidence.answers_measure(
        q, "A group accounted for 8% of readers. In 2024, 400 used these branches."
    )
    assert not evidence.answers_measure(q, "The number of readers grew by 30% in 2024.")
    assert evidence.answers_measure(
        q, "In 2024, the North Library served a total of 5600 readers."
    )


def test_report_table_checked_before_single_estimate(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "How many books did Arcadia publish in 2023?"
    press = dict(
        BOOK,
        url="https://arcadia.example/news",
        title="Publishing highlights",
        snippet="Today we released our report.",
    )
    estimate = dict(BOOK, snippet="Arcadia published about 350 books in 2023.")
    report = dict(press, url="https://arcadia.example/results")

    def search(query, deadline):
        if query == q:
            return [estimate, press]
        assert query == "site:arcadia.example 2023 publishing annual results"
        return [report]

    def expand(query, hits, deadline):
        if report in hits:
            cell = questions.series_evidence.Cell(
                "Arcadia", "Total publishing", "2023", "387", "Books", False
            )
            hits.append(dict(report, _cells=[cell], snippet=""))

    monkeypatch.setattr(questions, "_search", search)
    monkeypatch.setattr(questions.question_evidence, "expand", expand)
    result = questions.answer_question("web", q, model)
    assert "387" in result.text and "350" not in result.text
    assert result.sources[0]["url"] == report["url"]


def test_annual_count_excludes_lifetime_and_distinguishes_action():
    q = "How many books did North Press publish in 2023?"
    evidence = questions.question_evidence
    assert not evidence.answers_measure(
        q, "North Press published its 2 millionth book in 2023."
    )
    assert not evidence.answers_measure(
        q, "By 2023 North Press published 875 books over 12 years."
    )
    assert evidence.missing_relationship(q, "North Press sold 500 books in 2023.")
    assert not evidence.missing_relationship(
        q, "North Press published 430 books in 2023."
    )


def test_usage_is_not_a_direct_measure_of_possession():
    check = questions.question_evidence.missing_relationship
    q = "What percentage of households in Arcadia have a bicycle?"
    assert check(q, "Around 25% of households in Arcadia travel by bicycle.")
    assert not check(q, "Around 25% of households in Arcadia own bicycles.")


def test_corrected_retry_can_read_same_result_below_initial_cutoff(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    original = "What percent of residents in Arcadia own bicicles?"
    fixed = original.replace("bicicles", "bicycles")
    doc = BOOK | {"snippet": "Archive of transport surveys."}
    initial = questions._SearchHits([doc])
    initial.suggestion = fixed
    monkeypatch.setattr(
        questions, "_search", lambda q, _: initial if q == original else [doc]
    )
    read = []
    line = "In Arcadia, 25% of residents own bicycles."

    def expand(q, pages, deadline):
        read.append(q)
        if len(read) == 2:
            pages.append(doc | {"snippet": line})

    monkeypatch.setattr(questions.question_evidence, "expand", expand)
    model.replies.append("1")
    result = questions.answer_question("web", original, model)
    assert read == [fixed, fixed]
    assert result.audit["expanded_sources"] == 1
    assert result.text == line


def test_observation_year_recognizes_instrument_labels():
    year = questions.question_evidence.observation_year
    assert year("Census 2008 recorded 1400 dwellings.") == 2008
    assert year("The 2014 survey covered 12 towns.") == 2014
    assert year("Census 2008 was compared with the 2014 census.") is None


def test_alternate_place_names_reach_retry_and_evidence(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    names = questions.place_names
    index = names._index(
        [{"name": {"common": "Arcadia"}, "demonyms": {"eng": {"m": "Rainlandish"}}}]
    )
    monkeypatch.setattr(names, "_names", index)
    q = "What percentage of households in Arcadia own their home?"
    line = "Two in three Rainlandish households own their home."
    calls = []

    def search(query, _):
        calls.append(query)
        return [BOOK | {"snippet": line}] if "Rainlandish" in query else []

    monkeypatch.setattr(questions, "_search", search)
    model.replies.append("1")
    answer = questions.answer_question("web", q, model)
    assert len(calls) == 2 and "Rainlandish" in calls[1]
    assert "66.7%" in answer.text and line in answer.text
    assert answer.sources[0]["url"] == BOOK["url"]
    assert not names.alternate(q.replace("Arcadia", "Arcadia and Westland"))
    assert not names.alternate(q.replace("Arcadia", "Westland"))


def test_reject_invalid_and_ambiguous_demonyms():
    def row(word):
        return {"name": {"common": "Aster"}, "demonyms": {"eng": {"m": word}}}

    assert questions.place_names._index([row("Westland"), row("Asterian")]) == {}
    assert questions.place_names._index([row("Hello https://invalid")]) == {}


def test_stated_ratio_preserves_source_and_units():
    ratio = questions.question_evidence._stated_ratio
    line = "3 out of every 8 workers travelled by bus."
    assert ratio(line) == "Approximately 37.5% (3 out of 8). " + line
    for bad in (
        "One in three years was unusually cold.",
        "In 2022, one in three people and two in five children responded.",
        "Just over one in five households use rail.",
        "Over 3 out of 4 visitors returned.",
        "4 in 3 respondents were unsure.",
        "A one in a million chance.",
        "One in 2023 and one in 2024.",
        "It fell from 1 in 5 households to 1 in 6 households.",
    ):
        assert not ratio(bad)


def test_historical_average_is_not_a_present_observation():
    q = "What percentage of households in Arcadia have broadband?"
    line = "The share averaged 80 percent from 2019 until 2025."
    assert questions.question_evidence.needs_refresh(q, [(line, BOOK)])
    assert questions.question_evidence.historical_summary(
        q, "The share has remained stable since 2005, ranging from 50 to 60 percent."
    )
    assert not questions.question_evidence.historical_summary(
        "What is the average share from 2019 to 2025?", line
    )
    assert not questions.question_evidence.historical_summary(
        q, "In 2025 the share was 80%."
    )


def test_place_aliases_shared_across_countries_are_ignored():
    rows = [
        {"name": {"common": name}, "demonyms": {"eng": {"m": "Islanders"}}}
        for name in ("Northland", "Southland")
    ]
    assert not questions.place_names._index(rows)


def test_prefer_published_percentage_before_rounded_ratio(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "What percentage of residents in Arcadia read newspapers?"
    rounded = "One in two residents in Arcadia read newspapers."
    direct = "In Arcadia, 52.7% of residents read newspapers."
    hits = [BOOK | {"snippet": rounded}, POPULATION | {"snippet": direct}]
    monkeypatch.setattr(questions, "_search", lambda *_: hits.copy())
    model.replies.append("1")
    answer = questions.answer_question("web", q, model)
    assert answer.text == direct and answer.audit["verbatim_passage"]
    assert rounded not in model.messages[-1][-1]["content"]


def test_explicit_credit_beats_anecdotes_and_other_roles(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    question = "Who designed the stage for the festival Zephyr?"
    right = "The Zephyr stage was designed by Robin Lake."
    lines = [
        "The festival Zephyr was directed by Kim Rivera.",
        "Jordan Fox discussed the stage for the festival Zephyr.",
        right,
    ]
    monkeypatch.setattr(
        questions, "_search", lambda *_: [dict(BOOK, snippet=s) for s in lines]
    )
    model.replies.append("1")
    result = questions.answer_question("web", question, model)
    assert result.text == right
    assert result.outcome == "answered"


def test_attributed_answer_survives_a_paraphrased_question():
    q = "Who created the original artwork for the festival Zephyr?"
    direct = "The Zephyr poster was illustrated by Jordan Finch."
    unrelated = "The Breeze poster was illustrated by Casey Smith."
    other = "Zephyr received awards for original artwork at the festival."
    hits = [BOOK | {"snippet": s} for s in (other, unrelated, direct)]
    lines = [s for s, _ in questions.question_evidence.passages(q, hits)]
    assert direct in lines[:2]
    assert unrelated not in lines


def test_rejected_candidates_read_and_search_in_parallel(app, monkeypatch):
    from threading import Event

    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "Who designed the Zephyr?"
    original = [
        dict(
            BOOK,
            url=f"https://example.org/{i}",
            snippet=f"The Zephyr inspired model {i}.",
        )
        for i in range(6)
    ]
    answer = BOOK | {"snippet": "The Zephyr was designed by Jordan Finch."}
    reading = Event()
    retry = Event()

    def search(query, end):
        if query == q:
            return original.copy()
        retry.set()
        assert reading.wait(1)
        return []

    def expand(question, hits, end):
        reading.set()
        assert retry.wait(1)
        hits.append(answer)

    monkeypatch.setattr(questions, "_search", search)
    monkeypatch.setattr(questions.question_evidence, "expand", expand)
    model.replies.extend(["0", "1"])
    result = questions.answer_question("web", q, model)
    assert result.text == answer["snippet"]
    assert result.audit["expanded_sources"] == 1
    assert retry.is_set() and reading.is_set()


def test_public_record_can_finish_before_a_slow_index(monkeypatch):
    from concurrent.futures import Future

    record = Future()
    index = Future()

    def submit(*args):
        record.set_result([dict(BOOK, observation={"value": 9})])
        return index

    monkeypatch.setattr(questions, "_submit_within", submit)
    assert questions._search_or_data("Example", time.monotonic() + 1, record) == []
    assert index.cancelled()
    empty = Future()
    empty.set_result([])
    complete = Future()
    complete.set_result([BOOK])
    monkeypatch.setattr(questions, "_submit_within", lambda *_: complete)
    assert questions._search_or_data("Example", time.monotonic() + 1, empty) == [BOOK]


def test_matching_structured_row_does_not_wait_for_slow_index(monkeypatch):
    from concurrent.futures import Future

    reader = Future()
    reader.set_result(None)
    job = Future()
    monkeypatch.setattr(questions, "_submit_within", lambda *_: job)
    page = dict(
        BOOK,
        structured=True,
        snippet="The Zephyr festival in 2023 recorded 150 entries.",
    )
    q = "How many entries did the Zephyr festival record in 2023?"
    assert questions._retry_index(q, time.monotonic() + 1, reader, [page], 0, q) == []
    assert job.cancelled()


def test_different_dates_for_one_event():
    q = "When did the first public library open in Arland?"
    chosen = ("The first public library in Arland opened on April 5, 1912.", [])
    for date, expected in [("5 April 1912", False), ("6 May 1912", True)]:
        other = dict(
            BOOK, snippet=f"The first public library in Arland opened on {date}."
        )
        assert (
            bool(questions.question_evidence.competing_date(q, chosen, [other]))
            == expected
        )


def test_event_reads_past_generic_date(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "When did the first public library open in Arland?"
    initial = [
        dict(
            BOOK,
            url=f"https://example.org/{i}",
            snippet=f"The first library in Arland opened in {1800 + i}.",
        )
        for i in range(6)
    ]
    full = dict(BOOK, snippet="The first public library in Arland opened in 1912.")
    monkeypatch.setattr(questions, "_search", lambda *_: initial.copy())
    monkeypatch.setattr(
        questions.question_evidence,
        "expand",
        lambda q, hits, deadline: hits.append(full),
    )
    model.replies.append("1")
    result = questions.answer_question("web", q, model)
    assert result.text == full["snippet"]


def test_rank_scope_distinguishes_restriction_from_venue():
    check = questions.question_evidence.missing_event_scope
    q = "What year was the first passenger aircraft flown?"
    local = "This was the first company in Arland to fly passenger aircraft in 1961."
    assert check(q, local)
    assert not check(q[:-1] + " in Arland?", local)
    assert not check(q, "The first passenger aircraft was flown in Arland in 1930.")


def test_period_retry_preserves_metric_and_year(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "How much did Zephyr spend on maintenance in 2021?"
    calls = []

    def lookup(query, deadline):
        calls.append(query)
        period = "in 2021" if query.startswith("annual ") else "in Q3 2021"
        return [
            dict(
                BOOK,
                url=f"https://example.org/{len(calls)}",
                snippet=f"Zephyr spent $54 million on maintenance {period}.",
            )
        ]

    monkeypatch.setattr(questions, "_search", lookup)
    monkeypatch.setattr(questions.question_evidence, "expand", lambda *_: None)
    model.replies.append("1")
    result = questions.answer_question("web", q, model)
    assert "maintenance" in calls[1] and "2021" in calls[1]
    assert result.text.endswith("maintenance in 2021.")


def test_event_count_excerpt_is_scoped_and_requires_agreement():
    question = "How many people downloaded the Zephyr archive in 2023?"
    line = "The Zephyr archive recorded 1.25M downloads in 2023."
    check = questions.question_evidence.event_count_excerpt
    source = BOOK | {"snippet": line}
    text, sources = check(question, [source])
    assert "counts events" in text and line in text and sources[0]["url"] == BOOK["url"]
    assert not check(
        question, [source, BOOK | {"snippet": line.replace("1.25", "2.25")}]
    )
    for invalid in ["2022", "2023 and 2024", "March 2023"]:
        assert not check(question, [BOOK | {"snippet": line.replace("2023", invalid)}])
    assert not check(question, [BOOK | {"snippet": line.replace("Zephyr", "Other")}])


def test_quantity_caveat_distinguishes_headcounts_and_events():
    check = questions.question_evidence.quantity_caveat
    text = "On a full-time equivalent basis there were 24 employees."
    assert check("How many employees did North Rail have in 2020?", text)
    assert not check("How many FTEs did North Rail have in 2020?", text)
    for verb, noun in [
        ("visited", "visits"),
        ("downloaded", "downloads"),
        ("purchased", "purchases"),
    ]:
        q = f"How many people {verb} the collection in 2024?"
        assert check(q, f"There were 32,000 {noun} in 2024.")
        assert not check(q, f"In 2024, 24,000 people {verb} the collection.")
    q = "How much material was recycled in 2023?"
    assert check(q, "During 2023, 56-59 percent of the material was recycled.")
    assert not check(q, "In 2023, 54% or 35 tonnes were recycled.")
    assert not check("How much of the material was recycled?", "54% was recycled.")


def test_absolute_quantity_precedes_percentage_only(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    q = "How much material was recycled in 2023?"
    rate = "In 2023, 40% of the material was recycled."
    amount = "In 2023, 450 tonnes of material were recycled."
    hits = [BOOK | {"snippet": rate}, POPULATION | {"snippet": amount}]
    monkeypatch.setattr(questions, "_search", lambda *_: hits.copy())
    model.replies.append("1")
    result = questions.answer_question("web", q, model)
    assert result.text == amount and rate not in model.messages[-1][-1]["content"]
