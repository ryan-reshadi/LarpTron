"""FastAPI routes for OpenUltron missions and conversations.

The routes are a thin control plane: every decision lives in
``ultron.orchestrator``. Nothing here starts a model session on the request
thread, so a slow provider never holds an HTTP connection open.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from ultron.orchestrator import Orchestrator, get_orchestrator
from ultron.orchestrator.models import MissionState, OrchestratorError
from ultron.server.mission_ui import MISSION_UI_HTML


class MissionCreate(BaseModel):
    goal: str = Field(min_length=1, max_length=8000)
    project_path: str = ""
    conversation_id: str = ""
    plan: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    risk: str = "low"
    priority: int = 0
    run: bool = True


class ConversationCreate(BaseModel):
    title: str = ""
    project_path: str = ""


class ConversationMessage(BaseModel):
    text: str = Field(min_length=1, max_length=32000)
    message_id: str = ""


class SpeechMessage(BaseModel):
    transcript: str = Field(min_length=1, max_length=32000)
    message_id: str = ""


class SpeakRequest(BaseModel):
    text: str = ""
    voice_id: str = ""


class Decision(BaseModel):
    reason: str = ""


def _handle(action: Callable[[], Any]) -> Any:
    try:
        return action()
    except OrchestratorError as exc:
        message = str(exc)
        status = 404 if "no mission" in message.lower() else 409
        raise HTTPException(status_code=status, detail=message) from exc


def create_mission_router(
    *, orchestrator_factory: Callable[[], Orchestrator] = get_orchestrator
) -> APIRouter:
    """Build the mission router bound to one orchestrator factory."""
    router = APIRouter(tags=["missions"])

    def service() -> Orchestrator:
        return orchestrator_factory()

    @router.get("/ui", response_class=HTMLResponse, include_in_schema=False)
    async def mission_ui() -> HTMLResponse:
        """A local, dependency-free page over the documented JSON API."""
        return HTMLResponse(
            MISSION_UI_HTML,
            headers={
                "Content-Security-Policy": (
                    "default-src 'self'; script-src 'self' 'unsafe-inline'; "
                    "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
                    "object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
                ),
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
            },
        )

    @router.get("/api/missions/status")
    async def status() -> dict[str, Any]:
        return _handle(lambda: service().status())

    @router.get("/api/missions/providers")
    async def providers() -> dict[str, Any]:
        return _handle(lambda: service().providers())

    @router.get("/api/missions/audit")
    async def audit(
        mission_id: str = "", conversation_id: str = "", limit: int = 100
    ) -> dict[str, Any]:
        events = service().audit(
            mission_id=mission_id,
            conversation_id=conversation_id,
            limit=max(1, min(limit, 1000)),
        )
        return {"events": events}

    @router.get("/api/missions/lanes")
    async def lanes() -> dict[str, Any]:
        return _handle(lambda: service().status()["lanes"])

    @router.get("/api/missions/states")
    async def states() -> dict[str, Any]:
        return {"states": [state.value for state in MissionState]}

    @router.get("/api/missions")
    async def list_missions(
        state: str = "", project_path: str = "", limit: int = 50
    ) -> dict[str, Any]:
        missions = service().missions.list(
            state=state or None, limit=max(1, min(limit, 200))
        )
        if project_path:
            missions = [
                mission for mission in missions if mission.project_path == project_path
            ]
        return {"missions": [mission.to_dict() for mission in missions]}

    @router.post("/api/missions", status_code=201)
    async def create_mission(payload: MissionCreate) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            return service().create_mission(
                payload.goal,
                project_path=payload.project_path,
                conversation_id=payload.conversation_id,
                plan=payload.plan,
                acceptance_criteria=payload.acceptance_criteria,
                risk=payload.risk,
                priority=payload.priority,
                run=payload.run,
            )

        return _handle(action)

    @router.get("/api/missions/{mission_id}")
    async def mission_detail(mission_id: str) -> dict[str, Any]:
        return _handle(lambda: service().mission_detail(mission_id))

    @router.post("/api/missions/{mission_id}/approve")
    async def approve(mission_id: str) -> dict[str, Any]:
        return _handle(lambda: service().approve(mission_id))

    @router.post("/api/missions/{mission_id}/reject")
    async def reject(
        mission_id: str, payload: Optional[Decision] = None
    ) -> dict[str, Any]:
        reason = (payload.reason if payload else "") or "rejected by the user"
        return _handle(lambda: service().reject(mission_id, reason))

    @router.post("/api/missions/{mission_id}/cancel")
    async def cancel(
        mission_id: str, payload: Optional[Decision] = None
    ) -> dict[str, Any]:
        reason = (payload.reason if payload else "") or "cancelled by the user"
        return _handle(lambda: service().cancel(mission_id, reason))

    @router.post("/api/missions/{mission_id}/pause")
    async def pause(mission_id: str) -> dict[str, Any]:
        return _handle(lambda: service().pause(mission_id))

    @router.post("/api/missions/{mission_id}/resume")
    async def resume(mission_id: str) -> dict[str, Any]:
        return _handle(lambda: service().resume(mission_id))

    @router.get("/api/conversations")
    async def list_conversations(limit: int = 50) -> dict[str, Any]:
        conversations = service().store.list_conversations(
            limit=max(1, min(limit, 200))
        )
        return {"conversations": [item.to_dict() for item in conversations]}

    @router.post("/api/conversations", status_code=201)
    async def create_conversation(payload: ConversationCreate) -> dict[str, Any]:
        return _handle(
            lambda: service().start_conversation(payload.title, payload.project_path)
        )

    @router.get("/api/conversations/{conversation_id}/messages")
    async def list_messages(conversation_id: str, limit: int = 200) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            orchestrator = service()
            orchestrator.store.require_conversation(conversation_id)
            messages = orchestrator.store.list_messages(
                conversation_id, limit=max(1, min(limit, 1000))
            )
            return {"messages": [message.to_dict() for message in messages]}

        return _handle(action)

    @router.post("/api/conversations/{conversation_id}/messages", status_code=202)
    async def send_message(
        conversation_id: str, payload: ConversationMessage
    ) -> dict[str, Any]:
        return _handle(
            lambda: service().say(
                conversation_id, payload.text, message_id=payload.message_id
            )
        )

    @router.post("/api/conversations/{conversation_id}/speech", status_code=202)
    async def send_speech(
        conversation_id: str, payload: SpeechMessage
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            orchestrator = service()
            orchestrator.store.require_conversation(conversation_id)
            if orchestrator.conversations.speech_muted(conversation_id):
                return {
                    "state": "muted",
                    "reason": "speech is muted in this conversation",
                }
            return orchestrator.conversations.submit_speech(
                conversation_id,
                payload.transcript,
                message_id=payload.message_id or None,
            ).to_dict()

        return _handle(action)

    @router.post("/api/conversations/{conversation_id}/audio", status_code=202)
    async def send_audio(conversation_id: str, request: Request) -> dict[str, Any]:
        body = await request.body()
        if not body:
            raise HTTPException(status_code=422, detail="the audio body is empty")
        audio_format = request.headers.get("x-audio-format", "wav")
        return _handle(
            lambda: service().listen(conversation_id, body, format=audio_format)
        )

    @router.post("/api/conversations/{conversation_id}/speak")
    async def speak(conversation_id: str, payload: SpeakRequest) -> dict[str, Any]:
        return _handle(
            lambda: service().speak(
                conversation_id, payload.text, voice_id=payload.voice_id
            )
        )

    return router


__all__ = ["create_mission_router"]
