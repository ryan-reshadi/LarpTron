"""Conversational QA through the same ingress and queue as the HUD."""

import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tests.orchestrator.local_helpers import close_local, interp, make_local
from ultron.orchestrator import questions
from ultron.orchestrator.local_provider import LocalModelTimeout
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
    monkeypatch.setattr(questions.reference_facts, "primary_fact", lambda *_: None)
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
        return [BOOK if "book" in query else POPULATION]

    monkeypatch.setattr(questions, "_search", search)
    model.replies.extend(
        [
            '{"answer":"Spain had 49,000,000 residents on 1 July 2026.","source":1}',
            '{"answer":"By characters, the longest novel is The Example Novel.",'
            '"source":1}',
        ]
    )
    for i, (utterance, expected) in enumerate(
        [
            ("what is your name?", "Ultron"),
            ("what is 2+2", "4"),
            ("what is seven factorial", "5040"),
            ("what is the capital of Spain?", "Madrid"),
            ("How many people live in Spain?", "49,000,000"),
            ("What is the longest book ever written?", "longest novel"),
        ]
    ):
        payload = {key: utterance, "message_id": f"question-{i}"}
        submitted = client.post(base + "/" + endpoint, json=payload).json()
        assert submitted["queued"] == (i >= 4)
        assert not submitted["acknowledgement"]
        if i < 4:
            assert expected in submitted["data"]["assistant_message"]["content"]
        h.drain()
        replay = client.post(base + "/" + endpoint, json=payload).json()
        reply = replay["data"]["assistant_message"]
        assert expected in reply["content"]
        assert reply["reply_to"] == payload["message_id"]
        assert bool(reply["sources"]) == (i >= 3)
    detail = client.get(base).json()
    assert len(detail["messages"]) == 12
    assert detail["work_items"] == detail["runs"] == []
    assert len(searches) == 2
    assert all("work_item" not in prompt.lower() for prompt in model.prompts)


def test_ordering_clarification_and_concurrent_retry(app):
    h, model, client, base = app
    model.replies.append("Gravity.")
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
        "what is 2+2 and create a task?",
        "what is this file?",
        "what is the value of API_TOKEN=abc?",
    ],
)
def test_ambiguous_and_private_turns_stay_with_interpreter(text):
    assert questions.classify(text) is None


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
    assert answer.sources and "2026" in answer.text
    monkeypatch.setattr(questions, "QUESTION_SECONDS", 0.05)
    monkeypatch.setattr(questions, "_search", lambda *_: time.sleep(0.4))
    start = time.monotonic()
    assert (
        questions.answer_question("web", "anything", model).outcome
        == "search_unavailable"
    )
    assert time.monotonic() - start < 0.25


def test_authoritative_country_and_record_lookup(monkeypatch):
    import httpx

    from ultron.orchestrator import reference_facts

    assert reference_facts.capital("What's the capital of France?")[2] == "Paris"
    assert reference_facts.capital("what is Spain's capital and create a task") is None

    def get(url, **kwargs):
        req = httpx.Request("GET", url)
        if "worldbank" in url:
            assert "/ESP/" in url
            return httpx.Response(
                200,
                request=req,
                json=[
                    {},
                    [
                        {
                            "countryiso3code": "ESP",
                            "country": {"id": "ES"},
                            "date": "2025",
                            "value": 49355143,
                        }
                    ],
                ],
            )
        return httpx.Response(
            200,
            request=req,
            text="<p><em>An Example</em> by "
            "Some Author contains an estimated 1,234,567 characters.</p>",
        )

    monkeypatch.setattr(reference_facts.httpx, "get", get)
    text, _, url = reference_facts.primary_fact("how many people live in Spain?", 2)
    assert "49,355,143" in text and "2025" in text and "locations=ES" in url
    text, _, url = reference_facts.primary_fact(
        "what is the longest book ever written?", 2
    )
    assert "longest novel" in text and "1,234,567 characters" in text
    assert url.startswith("https://www.guinnessworldrecords.com/")
    assert reference_facts.primary_fact("longest novel by page count", 2) is None


def test_model_echo_uses_attributed_excerpt(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    model.replies.extend(["An equilateral triangle.", "null"])
    hit = {
        "title": "Equilateral triangle",
        "url": "https://example.org/geometry",
        "snippet": "An equilateral triangle has three sides of equal length.",
    }
    monkeypatch.setattr(questions, "_search", lambda *_: [hit])
    answer = questions.answer_question(
        "local", "What is an equilateral triangle?", model
    )
    assert "equal length" in answer.text and answer.sources[0]["url"] == hit["url"]
    assert answer.outcome == "source_excerpt"


def test_uncertainty_searches_once_and_rejects_unsupported_answer(app, monkeypatch):
    _, model, _, _ = app
    monkeypatch.setenv("ULTRON_TOOLS_ALLOWED", "web")
    model.replies.extend(["NEEDS_LOOKUP", '{"answer":"An invented fact","source":9}'])
    calls = []

    def search(q, deadline):
        calls.append(q)
        return [BOOK]

    monkeypatch.setattr(questions, "_search", search)
    answer = questions.answer_question("local", "Who composed this opera?", model)
    assert answer.outcome == "insufficient_evidence"
    assert calls == ["Who composed this opera?"]
