"""Speech, permission tiers and checkpoints."""

from __future__ import annotations

import pytest

from tests.orchestrator.conftest import Harness, mission_reply, review_reply, task_reply
from ultron.orchestrator.permissions import (
    Permission,
    PermissionDenied,
    PermissionPolicy,
)
from ultron.orchestrator.speech import SpeechIO, SpeechUnavailable


class TestSpeechPipeline:
    def test_audio_becomes_text_and_a_task(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("Buy milk"))
        fetched = {"audio": b""}

        def transcriber(audio: bytes, audio_format: str) -> dict:
            fetched["audio"] = audio
            assert audio_format == "wav"
            return {"text": "buy milk", "language": "en", "duration_seconds": 1.5}

        harness.orchestrator.speech = SpeechIO(transcriber=transcriber)
        result = harness.orchestrator.listen(
            conversation, b"RIFF....WAVE", format="wav"
        )
        harness.drain()
        assert fetched["audio"] == b"RIFF....WAVE"
        assert result["transcript"] == "buy milk"
        tasks = harness.orchestrator.store.list_tasks(conversation_id=conversation)
        assert [task.title for task in tasks] == ["Buy milk"]
        events = [item["event_type"] for item in harness.orchestrator.audit(limit=50)]
        assert "speech_transcribed" in events
        # Only the transcript can reach a model; the audio bytes stay local.
        prompts = [
            request.prompt for request in harness.runtimes["supervisor"].requests
        ]
        assert all("RIFF" not in prompt for prompt in prompts)

    def test_empty_or_unrecognised_audio_is_refused(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.orchestrator.speech = SpeechIO(
            transcriber=lambda audio, fmt: {"text": "   "}
        )
        with pytest.raises(SpeechUnavailable):
            harness.orchestrator.listen(conversation, b"RIFF")
        with pytest.raises(SpeechUnavailable):
            harness.orchestrator.listen(conversation, b"")

    def test_missing_backend_reports_instead_of_pretending(self) -> None:
        speech = SpeechIO()
        status = speech.status()
        assert status["stt"]["local"] is True
        if not status["stt"]["available"]:
            with pytest.raises(SpeechUnavailable):
                speech.transcribe(b"RIFF")

    def test_speaking_a_reply_writes_a_local_file(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("A task"))
        harness.say(conversation, "make a task")
        spoken: dict[str, str] = {}

        def speaker(text: str, voice_id: str) -> dict:
            spoken["text"] = text
            return {"path": "/tmp/reply.mp3", "format": "mp3", "backend": "fake"}

        harness.orchestrator.speech = SpeechIO(speaker=speaker)
        result = harness.orchestrator.speak(conversation)
        assert result["path"] == "/tmp/reply.mp3"
        assert spoken["text"].startswith("Created task-")

    def test_muted_conversations_do_not_speak(
        self, harness: Harness, conversation: str
    ) -> None:
        harness.set_supervisor(task_reply("A task"))
        harness.say(conversation, "make a task")
        harness.say(conversation, "/mute")
        result = harness.orchestrator.speak(conversation)
        assert result["state"] == "muted"


class TestPermissions:
    def test_role_tiers_are_default_deny(self) -> None:
        policy = PermissionPolicy()
        assert policy.allows("supervisor", Permission.READ_PROJECT)
        assert not policy.allows("supervisor", Permission.WRITE_WORKSPACE)
        assert policy.allows("implementer", Permission.WRITE_WORKSPACE)
        assert not policy.allows("implementer", Permission.MODIFY_SHARED_STATE)
        assert policy.allows("integration", Permission.MODIFY_SHARED_STATE)
        assert not policy.allows("reviewer", Permission.WRITE_WORKSPACE)

    def test_a_denied_permission_raises(self) -> None:
        with pytest.raises(PermissionDenied):
            PermissionPolicy().require("reviewer", Permission.MODIFY_SHARED_STATE)

    def test_an_unknown_role_gets_nothing(self) -> None:
        policy = PermissionPolicy()
        assert policy.grants("intruder") == frozenset()
        with pytest.raises(PermissionDenied):
            policy.require("intruder", Permission.READ_PROJECT)

    def test_permission_decisions_are_recorded_on_a_mission(
        self, harness: Harness, conversation: str
    ) -> None:
        def implementer(request):
            from pathlib import Path

            (Path(request.workspace) / "p.txt").write_text("p\n", encoding="utf-8")
            return "done"

        harness.set_implementer(implementer)
        harness.set_supervisor(mission_reply("Add p", ["Add p.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "add p")
        events = [
            item["event_type"]
            for item in harness.orchestrator.audit(
                mission_id=result["mission_id"], limit=100
            )
        ]
        assert "permission_checked" in events


class TestCheckpoints:
    def test_a_finished_mission_carries_its_checkpoints(
        self, harness: Harness, conversation: str
    ) -> None:
        def implementer(request):
            from pathlib import Path

            (Path(request.workspace) / "c.txt").write_text("c\n", encoding="utf-8")
            return "done"

        harness.set_implementer(implementer)
        harness.set_supervisor(mission_reply("Add c", ["Add c.txt"]))
        harness.set_reviewer(review_reply("pass"))
        result = harness.say(conversation, "add c")
        mission = harness.orchestrator.store.require_mission(result["mission_id"])
        stages = [item["stage"] for item in mission.metadata["checkpoints"]]
        assert stages == [
            "workspace_ready",
            "change_submitted",
            "integrated",
            "accepted",
        ]
        events = [
            item["event_type"]
            for item in harness.orchestrator.audit(
                mission_id=result["mission_id"], limit=100
            )
        ]
        assert events.count("checkpoint") == 4

    def test_status_reports_speech_and_permissions(self, harness: Harness) -> None:
        status = harness.orchestrator.status()
        assert "stt" in status["speech"] and "tts" in status["speech"]
        assert "implementer" in status["permissions"]
