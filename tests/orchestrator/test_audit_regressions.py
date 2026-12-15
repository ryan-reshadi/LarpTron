"""Regression tests for policy, run recovery and local-only speech hardening."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.orchestrator.conftest import Harness, Project
from ultron.orchestrator.models import MissionState
from ultron.orchestrator.speech import SpeechIO, SpeechUnavailable
from ultron.orchestrator.workspace import (
    WorkspaceManager,
    default_project_path,
)
from ultron.server.mission_routes import create_mission_router


@pytest.fixture
def client(harness: Harness) -> TestClient:
    app = FastAPI()
    app.include_router(
        create_mission_router(orchestrator_factory=lambda: harness.orchestrator)
    )
    return TestClient(app)


class TestProjectPathPolicy:
    def test_runnable_work_item_without_any_resolvable_project_is_refused(
        self, client: TestClient, harness: Harness
    ) -> None:
        conversation_id = client.post("/api/conversations", json={}).json()[
            "conversation_id"
        ]
        response = client.post(
            "/api/work-items",
            json={
                "title": "Run with no project",
                "runnable": True,
                "conversation_id": conversation_id,
            },
        )
        assert response.status_code >= 400, response.text
        assert client.get("/api/work-items").json()["work_items"] == []
        assert client.get("/api/runs").json()["runs"] == []

    def test_explicit_default_project_makes_a_runnable_item_work(
        self,
        client: TestClient,
        harness: Harness,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("ULTRON_DEFAULT_PROJECT", str(harness.project.path))
        harness.set_supervisor()
        response = client.post(
            "/api/work-items",
            json={"title": "Use default project", "runnable": True},
        )
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["work_item"]["project_path"] == str(harness.project.path.resolve())
        assert body["run_id"]

    def test_a_to_do_cannot_store_a_path_outside_the_project_root(
        self, client: TestClient, harness: Harness
    ) -> None:
        outside = str(Path(harness.orchestrator.config.project_root).parent)
        response = client.post(
            "/api/work-items",
            json={
                "title": "Outside path",
                "runnable": False,
                "project_path": outside,
            },
        )
        assert response.status_code >= 400, response.text
        assert client.get("/api/work-items").json()["work_items"] == []

    def test_legacy_bad_path_is_revalidated_when_marked_runnable(
        self, client: TestClient, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        conversation = store.create_conversation("legacy")
        outside = str(Path(harness.orchestrator.config.project_root).parent)
        item = store.create_work_item(
            title="Legacy outside path",
            conversation_id=conversation.conversation_id,
            runnable=False,
            project_path=outside,
        )
        response = client.patch(
            f"/api/work-items/{item.work_item_id}",
            json={"runnable": True, "expected_version": item.version},
        )
        assert response.status_code >= 400, response.text
        assert client.get("/api/runs").json()["runs"] == []
        assert store.require_work_item(item.work_item_id).runnable is False

    def test_workspace_manager_rejects_projects_outside_allowed_root(
        self, tmp_path: Path
    ) -> None:
        root = tmp_path / "root"
        root.mkdir()
        inside = Project(root / "app")
        outside = Project(tmp_path / "outside" / "app")
        manager = WorkspaceManager(str(tmp_path / "ws"), allowed_root=str(root))
        with pytest.raises(Exception):
            manager.create("mission-outside", str(outside.path))
        info = manager.create("mission-inside", str(inside.path))
        assert manager.remove(info.path, str(inside.path), force=True) is True

    def test_default_project_is_git_root_or_env_only(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("ULTRON_DEFAULT_PROJECT", raising=False)
        root = tmp_path / "root"
        root.mkdir()
        project = Project(root / "repo")
        assert default_project_path(str(root)) == ""
        assert default_project_path(str(project.path)) == str(project.path.resolve())
        monkeypatch.setenv("ULTRON_DEFAULT_PROJECT", str(project.path))
        assert default_project_path(str(root)) == str(project.path.resolve())


class TestRunLifecycleHardening:
    def test_high_risk_awaiting_approval_locks_scope(
        self, client: TestClient, harness: Harness
    ) -> None:
        harness.set_supervisor()
        created = client.post(
            "/api/work-items",
            json={
                "title": "Risky change",
                "runnable": True,
                "risk": "high",
                "project_path": str(harness.project.path),
            },
        )
        assert created.status_code == 201, created.text
        body = created.json()
        item = body["work_item"]
        run_id = body["run_id"]
        assert harness.orchestrator.store.require_mission(run_id).state == (
            MissionState.AWAITING_USER_APPROVAL.value
        )
        changed = client.patch(
            f"/api/work-items/{item['work_item_id']}",
            json={
                "title": "Sneaky scope change",
                "expected_version": item["version"],
            },
        )
        assert changed.status_code >= 400, changed.text
        detail = client.get(f"/api/work-items/{item['work_item_id']}").json()
        assert detail["work_item"]["title"] == "Risky change"

    def test_blocked_permission_run_can_be_recovered_with_a_new_path(
        self, client: TestClient, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        conversation = store.create_conversation(
            "p", project_path=str(harness.project.path)
        )
        item = store.create_work_item(
            title="Recover path",
            conversation_id=conversation.conversation_id,
            runnable=True,
            project_path="",
        )
        blocked = store.create_mission(
            goal="Recover path",
            conversation_id=conversation.conversation_id,
            work_item_id=item.work_item_id,
            project_path="",
        )
        store.transition_mission(blocked.mission_id, MissionState.READY)
        store.transition_mission(
            blocked.mission_id,
            MissionState.BLOCKED_PERMISSION,
            reason="the mission has no project path",
        )
        patched = client.patch(
            f"/api/work-items/{item.work_item_id}",
            json={
                "project_path": str(harness.project.path),
                "expected_version": store.require_work_item(item.work_item_id).version,
            },
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["work_item"]["project_path"] == str(
            harness.project.path.resolve()
        )
        assert store.require_mission(blocked.mission_id).project_path == str(
            harness.project.path.resolve()
        )
        harness.set_supervisor()
        rerun = client.post(f"/api/work-items/{item.work_item_id}/run")
        assert rerun.status_code == 200, rerun.text
        new_run_id = rerun.json()["run_id"]
        assert new_run_id and new_run_id != blocked.mission_id
        detail = client.get(f"/api/work-items/{item.work_item_id}").json()
        assert len(detail["runs"]) == 2

    def test_cancelled_and_rejected_runs_leave_the_item_retryable(
        self, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        conversation = store.create_conversation(
            "retry", project_path=str(harness.project.path)
        )
        item = store.create_work_item(
            title="Retryable",
            conversation_id=conversation.conversation_id,
            runnable=True,
            project_path=str(harness.project.path),
        )
        first = store.create_mission(
            goal="Retryable",
            conversation_id=conversation.conversation_id,
            work_item_id=item.work_item_id,
            project_path=str(harness.project.path),
        )
        store.transition_mission(first.mission_id, MissionState.READY)
        store.transition_mission(first.mission_id, MissionState.CANCELLED)
        assert store.require_work_item(item.work_item_id).state == "open"

        second = store.create_mission(
            goal="Retryable",
            conversation_id=conversation.conversation_id,
            work_item_id=item.work_item_id,
            project_path=str(harness.project.path),
        )
        store.transition_mission(second.mission_id, MissionState.AWAITING_USER_APPROVAL)
        store.transition_mission(
            second.mission_id, MissionState.REJECTED, reason="not now"
        )
        assert store.require_work_item(item.work_item_id).state == "open"

    def test_cancelling_the_work_item_keeps_it_cancelled(
        self, harness: Harness
    ) -> None:
        store = harness.orchestrator.store
        conversation = store.create_conversation(
            "cancel", project_path=str(harness.project.path)
        )
        item = store.create_work_item(
            title="Cancel me",
            conversation_id=conversation.conversation_id,
            runnable=True,
            project_path=str(harness.project.path),
        )
        run = store.create_mission(
            goal="Cancel me",
            conversation_id=conversation.conversation_id,
            work_item_id=item.work_item_id,
            project_path=str(harness.project.path),
        )
        store.transition_mission(run.mission_id, MissionState.READY)
        store.update_work_item(item.work_item_id, {"state": "cancelled"})
        store.transition_mission(run.mission_id, MissionState.CANCELLED)
        assert store.require_work_item(item.work_item_id).state == "cancelled"


class TestLocalOnlySpeech:
    def test_cloud_stt_backend_is_refused_even_with_cloud_keys(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-local-only")
        fake_config = SimpleNamespace(
            speech=SimpleNamespace(
                backend="openai",
                model="base",
                device="auto",
                compute_type="float16",
            )
        )
        monkeypatch.setattr("ultron.core.config.load_config", lambda: fake_config)
        speech = SpeechIO()
        status = speech.status()
        assert status["stt"]["local"] is True
        assert status["stt"]["available"] is False
        assert status["stt"]["backend"] == ""
        assert "only local faster-whisper" in status["stt"]["reason"]
        with pytest.raises(SpeechUnavailable):
            speech.transcribe(b"RIFF")

    def test_cloud_tts_opt_in_never_selects_a_cloud_provider(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENAI_API_KEY", "sk-test-local-only")
        monkeypatch.setenv("ULTRON_ALLOW_CLOUD_TTS", "1")
        unavailable = {
            "default": {"provider": "piper"},
            "providers": [
                {
                    "id": "piper",
                    "available": False,
                    "reason": "piper is not installed",
                },
                {
                    "id": "kokoro",
                    "available": False,
                    "reason": "kokoro is not installed",
                },
            ],
        }
        monkeypatch.setattr("ultron.speech.local_voice.voice_info", lambda: unavailable)
        speech = SpeechIO()
        status = speech.status()
        assert status["tts"]["local"] is True
        assert status["tts"]["available"] is False
        assert status["tts"]["backend"] in {"", "piper", "kokoro"}
        with pytest.raises(SpeechUnavailable):
            speech.speak("hello")
