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
