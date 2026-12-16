"""API and CLI tests for the mission control plane."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.orchestrator.conftest import (
    Harness,
    mission_reply,
    review_reply,
    task_reply,
)
from ultron.cli.mission_cmd import mission as mission_cli
from ultron.server.mission_routes import create_mission_router


@pytest.fixture
def client(harness: Harness) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_mission_router(orchestrator_factory=lambda: harness.orchestrator)
    )
    return TestClient(app)


@pytest.fixture
def cli(harness: Harness, monkeypatch: pytest.MonkeyPatch) -> CliRunner:
    monkeypatch.setattr(
        "ultron.cli.mission_cmd.get_orchestrator", lambda: harness.orchestrator
    )
    return CliRunner()


class TestMissionApi:
    def test_the_legacy_local_ui_is_gone(self, client: TestClient) -> None:
        assert client.get("/ui").status_code == 404

    def test_status_reports_the_control_plane(self, client: TestClient) -> None:
        body = client.get("/api/missions/status").json()
        assert body["runtime"] == "opencode"
        assert body["zero_spend"]["default_state"] == "ZERO_COST_ONLY"
        assert "implementation" in body["lanes"]

    def test_a_conversation_round_trip(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_supervisor(task_reply("Buy milk"))
        created = client.post("/api/conversations", json={"title": "errands"}).json()
        conversation_id = created["conversation_id"]
        posted = client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"text": "buy milk"},
        )
        assert posted.status_code == 202
        harness.drain()
        messages = client.get(f"/api/conversations/{conversation_id}/messages").json()[
            "messages"
        ]
        assert [item["role"] for item in messages] == ["user", "assistant"]
        assert messages[1]["content"].startswith("Created task-")

    def test_a_command_does_not_need_a_model(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_supervisor()
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"text": "/status"},
        )
        messages = client.get(f"/api/conversations/{conversation_id}/messages").json()[
            "messages"
        ]
        assert "OpenUltron status" in messages[1]["content"]

    def test_work_item_and_run_api_round_trip(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_implementer(
            lambda request: _write(request.workspace, "greet.txt", "hello\n")
        )
        harness.set_supervisor(
            mission_reply("Add a greeting", ["Add greet.txt"])
        )
        harness.set_reviewer(review_reply("pass"))
        created = client.post(
            "/api/work-items",
            json={
                "title": "Add a greeting",
                "runnable": True,
                "project_path": str(harness.project.path),
                "acceptance_criteria": ["greet.txt exists"],
            },
        )
        assert created.status_code == 201, created.text
        body = created.json()
        work_item_id = body["work_item"]["work_item_id"]
        run_id = body["run_id"]
        assert run_id
        queued = client.get("/api/work-queue").json()["groups"]["queued"]
        assert [row["run_id"] for row in queued["rows"]] == [run_id]
        harness.drain()
        detail = client.get(f"/api/work-items/{work_item_id}").json()
        assert detail["work_item"]["title"] == "Add a greeting"
        assert detail["work_item"]["runnable"] is True
        assert detail["runs"]
        assert detail["runs"][0]["run_id"] == run_id
        listing = client.get("/api/work-items").json()["work_items"]
        assert [item["work_item_id"] for item in listing] == [work_item_id]
        runs = client.get("/api/runs").json()["runs"]
        assert [run["run_id"] for run in runs] == [run_id]
        run_detail = client.get(f"/api/runs/{run_id}").json()
        assert run_detail["mission"]["state"] == "accepted"
        assert run_detail["tasks"]
        assert all(step["state"] == "done" for step in run_detail["tasks"])
        groups = client.get("/api/work-queue").json()["groups"]
        assert all(group["total"] == 0 for group in groups.values())
        assert run_detail["work_item"]["work_item_id"] == work_item_id
        updated = client.patch(
            f"/api/work-items/{work_item_id}",
            json={
                "priority": 90,
                "expected_version": detail["work_item"]["version"],
            },
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["work_item"]["priority"] == 90
        assert client.get("/api/notifications").json()["notifications"]
        audit = client.get(
            f"/api/audit?conversation_id={detail['work_item']['conversation_id']}"
        ).json()["events"]
        assert audit

    def test_queue_command_matches_dashboard_across_conversations(
        self, client: TestClient, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        first, second = [
            client.post("/api/conversations", json={}).json()["conversation_id"]
            for _ in range(2)
        ]
        for title, conversation in [
            ("Make list", first), ("Read draft", second),
            ("Check dates", first), ("Publish report", second),
        ]:
            store.create_work_item(title=title, conversation_id=conversation)
        dashboard = client.get("/api/work-queue?limit=3").json()
        before = store.list_queue()
        for conversation, path, payload in [
            (first, "messages", {"text": "/queue"}),
            (second, "messages", {"text": "show queue"}),
            (second, "speech", {"transcript": "Show the queue."}),
        ]:
            result = client.post(f"/api/conversations/{conversation}/{path}",
                                 json=payload).json()
            assert result["state"] == "completed" and not result["queued"]
            assert result["data"]["groups"] == dashboard["groups"]
            assert "4 open" in result["reply"]
            titles = [row["title"] for row in dashboard["groups"]["open"]["rows"]]
            positions = [result["reply"].index(title) for title in titles]
            assert positions == sorted(positions)
            assert "Publish report" not in result["reply"]
        assert store.list_queue() == before

    def test_todo_work_item_does_not_start_a_run(
        self, client: TestClient, harness: Harness
    ) -> None:
        created = client.post(
            "/api/work-items",
            json={"title": "Buy milk"},
        )
        assert created.status_code == 201, created.text
        body = created.json()
        assert body["work_item"]["runnable"] is False
        assert body["run_id"] == ""
        assert client.get("/api/runs").json()["runs"] == []
        work_item_id = body["work_item"]["work_item_id"]
        cancelled = client.post(f"/api/work-items/{work_item_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["work_item"]["state"] == "cancelled"

    def test_a_mission_is_created_and_listed(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_implementer(
            lambda request: _write(request.workspace, "greet.txt", "hello\n")
        )
        harness.set_reviewer(review_reply("pass"))
        created = client.post(
            "/api/missions",
            json={
                "goal": "Add a greeting",
                "project_path": str(harness.project.path),
                "plan": ["Add greet.txt"],
                "acceptance_criteria": ["the file exists"],
            },
        )
        assert created.status_code == 201
        mission_id = created.json()["mission_id"]
        listing = client.get("/api/missions").json()["missions"]
        assert [item["mission_id"] for item in listing] == [mission_id]
        detail = client.get(f"/api/missions/{mission_id}").json()
        assert detail["mission"]["state"] in {
            "ready",
            "scheduled",
            "running",
            "implementation_complete",
        }
        assert detail["tasks"]

    def test_pause_resume_cancel(self, client: TestClient, harness: Harness) -> None:
        created = client.post(
            "/api/missions",
            json={
                "goal": "Add a greeting",
                "project_path": str(harness.project.path),
                "plan": ["Add greet.txt"],
                "acceptance_criteria": ["the file exists"],
                "run": False,
            },
        ).json()
        mission_id = created["mission_id"]
        assert created["state"] == "paused"
        resumed = client.post(f"/api/missions/{mission_id}/resume")
        assert resumed.json()["state"] == "ready"
        cancelled = client.post(f"/api/missions/{mission_id}/cancel")
        assert cancelled.json()["state"] == "cancelled"

    def test_an_unknown_mission_is_a_404(self, client: TestClient) -> None:
        assert client.get("/api/missions/mission-nope").status_code == 404

    def test_speech_is_accepted_and_muted(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_supervisor(task_reply("from speech"))
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        first = client.post(
            f"/api/conversations/{conversation_id}/speech",
            json={"transcript": "add a task"},
        )
        assert first.status_code == 202
        harness.drain()
        harness.say(conversation_id, "/mute")
        muted = client.post(
            f"/api/conversations/{conversation_id}/speech",
            json={"transcript": "another task"},
        ).json()
        assert muted["state"] == "muted"


class TestSpeechApi:
    def test_audio_is_transcribed_then_queued(
        self, client: TestClient, harness: Harness
    ) -> None:
        from ultron.orchestrator.speech import SpeechIO

        harness.set_supervisor(task_reply("from audio"))
        harness.orchestrator.speech = SpeechIO(
            transcriber=lambda audio, fmt: {"text": "add a task"}
        )
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        posted = client.post(
            f"/api/conversations/{conversation_id}/audio",
            content=b"RIFF....WAVE",
            headers={"x-audio-format": "wav"},
        )
        assert posted.status_code == 202, posted.text
        assert posted.json()["transcript"] == "add a task"
        harness.drain()
        tasks = harness.orchestrator.store.list_tasks(conversation_id=conversation_id)
        assert [task.title for task in tasks] == ["from audio"]

    def test_an_empty_audio_body_is_refused(
        self, client: TestClient, harness: Harness
    ) -> None:
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        posted = client.post(f"/api/conversations/{conversation_id}/audio", content=b"")
        assert posted.status_code == 422

    def test_speak_returns_a_local_file(
        self, client: TestClient, harness: Harness
    ) -> None:
        from ultron.orchestrator.speech import SpeechIO

        harness.set_supervisor(task_reply("A task"))
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        client.post(
            f"/api/conversations/{conversation_id}/messages",
            json={"text": "make a task"},
        )
        harness.drain()
        harness.orchestrator.speech = SpeechIO(
            speaker=lambda text, voice: {
                "path": "/tmp/reply.mp3",
                "format": "mp3",
                "backend": "fake",
            }
        )
        spoken = client.post(f"/api/conversations/{conversation_id}/speak", json={})
        assert spoken.status_code == 200, spoken.text
        assert spoken.json()["path"] == "/tmp/reply.mp3"


def _write(workspace: str, name: str, text: str) -> str:
    (Path(workspace) / name).write_text(text, encoding="utf-8")
    return f"wrote {name}"


class TestMissionCli:
    def test_status(self, cli: CliRunner) -> None:
        result = cli.invoke(mission_cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "runtime=opencode" in result.output
        assert "Policy: zero_cost_only" in result.output
        assert "paid inference: disabled" in result.output

    def test_create_and_show(self, cli: CliRunner, harness: Harness) -> None:
        created = cli.invoke(
            mission_cli,
            [
                "create",
                "Add a file",
                "--project",
                str(harness.project.path),
                "--plan",
                "Add it",
                "--criteria",
                "the file exists",
                "--no-run",
                "--json",
            ],
        )
        assert created.exit_code == 0, created.output
        payload = json.loads(created.output)
        mission_id = payload["mission_id"]
        shown = cli.invoke(mission_cli, ["show", mission_id])
        assert shown.exit_code == 0
        assert mission_id in shown.output
        assert "paused" in shown.output

    def test_approve_and_cancel(self, cli: CliRunner, harness: Harness) -> None:
        harness.set_supervisor(
            mission_reply("Add a file", ["Add it"], ["the file exists"])
        )
        started = cli.invoke(
            mission_cli,
            [
                "create",
                "Add a file",
                "--project",
                str(harness.project.path),
                "--plan",
                "Add it",
                "--criteria",
                "the file exists",
                "--no-run",
            ],
        )
        mission_id = started.output.split()[0]
        approved = cli.invoke(mission_cli, ["approve", mission_id])
        assert approved.exit_code != 0  # it is paused, not awaiting approval
        assert "paused" in str(approved.exception).lower()

    def test_say_and_conversations(self, cli: CliRunner, harness: Harness) -> None:
        harness.set_supervisor(task_reply("A task"))
        started = cli.invoke(
            mission_cli,
            [
                "new-conversation",
                "--title",
                "cli",
                "--project",
                str(harness.project.path),
            ],
        )
        conversation_id = started.output.strip()
        sent = cli.invoke(mission_cli, ["say", conversation_id, "make a task"])
        assert sent.exit_code == 0, sent.output
        harness.drain()
        listed = cli.invoke(mission_cli, ["conversations"])
        assert conversation_id in listed.output

    def test_providers_and_audit(self, cli: CliRunner, harness: Harness) -> None:
        providers = cli.invoke(mission_cli, ["providers"])
        assert providers.exit_code == 0
        assert "opencode/free-model-1" in providers.output
        audit = cli.invoke(mission_cli, ["audit", "--limit", "5"])
        assert audit.exit_code == 0

    def test_say_without_text_is_refused(self, cli: CliRunner) -> None:
        result = cli.invoke(mission_cli, ["say", "conv-1"])
        assert result.exit_code != 0
