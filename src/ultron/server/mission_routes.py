"""FastAPI routes for OpenUltron Work Items, Agent Runs and conversations.

The routes are a thin control plane: every decision lives in
``ultron.orchestrator``. Nothing here starts a model session on the request
thread, so a slow provider never holds an HTTP connection open.

``/api/work-items`` and ``/api/runs`` are canonical. The older ``/api/missions``
and ``/api/missions/...`` routes remain as aliases over the same Agent Run
records for clients that have not migrated yet.
"""

from __future__ import annotations

from typing import Any, Callable, Optional

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ultron.orchestrator import Orchestrator, get_orchestrator
from ultron.orchestrator.models import MissionState, OrchestratorError


class MissionCreate(BaseModel):
    goal: str = Field(min_length=1, max_length=8000)
    project_path: str = ""
    conversation_id: str = ""
    plan: list[str] = Field(default_factory=list)
    acceptance_criteria: list[str] = Field(default_factory=list)
    risk: str = "low"
    priority: int = 0
    run: bool = True


class WorkItemCreate(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    description: str = Field(default="", max_length=20000)
    conversation_id: str = ""
    runnable: bool = False
    due_at: str = ""
    timezone: str = ""
    priority: int = 0
    acceptance_criteria: list[str] = Field(default_factory=list)
    dependencies: list[str] = Field(default_factory=list)
    risk: str = "low"
    permissions: list[str] = Field(default_factory=list)
    project_path: str = ""


class WorkItemUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    description: Optional[str] = Field(default=None, max_length=20000)
    runnable: Optional[bool] = None
    due_at: Optional[str] = None
    timezone: Optional[str] = None
    priority: Optional[int] = None
    acceptance_criteria: Optional[list[str]] = None
    dependencies: Optional[list[str]] = None
    project_path: Optional[str] = None
    expected_version: Optional[int] = None


class ConversationCreate(BaseModel):
    title: str = ""
    project_path: str = ""


class ConversationMessage(BaseModel):
    text: str = Field(min_length=1, max_length=32000)
    message_id: str = ""
    source: str = ""


class SpeechMessage(BaseModel):
    transcript: str = Field(min_length=1, max_length=32000)
    message_id: str = ""
    source: str = "external_transcription"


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
        lowered = message.lower()
        status = (
            404
            if any(
                prefix in lowered
                for prefix in (
                    "no mission",
                    "no run",
                    "no agent run",
                    "no work item",
                    "no notification",
                    "no conversation",
                    "no message",
                )
            )
            else 409
        )
        raise HTTPException(status_code=status, detail=message) from exc


def create_orchestrator_router(
    *, orchestrator_factory: Callable[[], Orchestrator] = get_orchestrator
) -> APIRouter:
    """Build the canonical API router bound to one orchestrator factory."""
    router = APIRouter(tags=["openultron"])

    def service() -> Orchestrator:
        return orchestrator_factory()

    # -- diagnostics ----------------------------------------------------
    @router.get("/api/status")
    @router.get("/api/missions/status")
    def status() -> dict[str, Any]:
        return _handle(lambda: service().status())

    @router.get("/api/providers")
    @router.get("/api/missions/providers")
    async def providers() -> dict[str, Any]:
        return _handle(lambda: service().providers())

    @router.get("/api/local-model")
    @router.get("/api/missions/local-model")
    def local_model(probe: bool = False) -> dict[str, Any]:
        return _handle(
            lambda: service().local_interpretation_status(probe=probe)
        )

    @router.get("/api/audit")
    @router.get("/api/missions/audit")
    async def audit(
        mission_id: str = "",
        run_id: str = "",
        conversation_id: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        service_instance = service()
        events = service_instance.audit(
            mission_id=run_id or mission_id,
            conversation_id=conversation_id,
            limit=max(1, min(limit, 1000)),
        )
        return {"events": events}

    @router.get("/api/lanes")
    @router.get("/api/missions/lanes")
    async def lanes() -> dict[str, Any]:
        return _handle(lambda: service().status()["lanes"])

    @router.get("/api/states")
    @router.get("/api/missions/states")
    async def states() -> dict[str, Any]:
        return {"states": [state.value for state in MissionState]}

    # -- work items -----------------------------------------------------
    @router.get("/api/work-queue")
    def work_queue(
        limit: int = Query(20, ge=1, le=500),
        in_progress: int = Query(0, ge=0, le=2**31 - 1),
        queued: int = Query(0, ge=0, le=2**31 - 1),
        waiting: int = Query(0, ge=0, le=2**31 - 1),
        open_page: int = Query(0, alias="open", ge=0, le=2**31 - 1),
    ) -> dict[str, Any]:
        """Current user work across conversations, with zero-based pages per group."""
        return service().store.work_queue(
            limit,
            {"in_progress": in_progress, "queued": queued,
             "waiting": waiting, "open": open_page},
        )

    @router.get("/api/work-items")
    async def list_work_items(
        conversation_id: str = "",
        state: str = "",
        runnable: Optional[bool] = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            store = service().store
            if conversation_id:
                store.require_conversation(conversation_id)
            items = store.list_work_items(
                conversation_id=conversation_id or None,
                state=state or None,
                runnable=runnable,
                limit=max(1, min(limit, 500)),
            )
            return {"work_items": [item.to_dict() for item in items]}

        return _handle(action)

    @router.post("/api/work-items", status_code=201)
    async def create_work_item(payload: WorkItemCreate) -> dict[str, Any]:
        return _handle(
            lambda: service().create_work_item(
                payload.title,
                description=payload.description,
                conversation_id=payload.conversation_id,
                runnable=payload.runnable,
                due_at=payload.due_at,
                timezone=payload.timezone,
                priority=payload.priority,
                acceptance_criteria=payload.acceptance_criteria,
                dependencies=payload.dependencies,
                risk=payload.risk,
                permissions=payload.permissions,
                project_path=payload.project_path,
            )
        )

    @router.get("/api/work-items/{work_item_id}")
    async def work_item_detail(work_item_id: str) -> dict[str, Any]:
        return _handle(lambda: service().work_item_detail(work_item_id))

    @router.patch("/api/work-items/{work_item_id}")
    async def update_work_item(
        work_item_id: str, payload: WorkItemUpdate
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            changes = payload.model_dump(exclude_unset=True)
            expected = changes.pop("expected_version", None)
            for name in ("timezone", "project_path", "description", "due_at"):
                if name in changes and changes[name] is None:
                    changes[name] = ""
            if "due_at" in changes and changes["due_at"] is None:
                changes["due_at"] = ""
            if not changes:
                raise OrchestratorError("no work item fields were supplied")
            return service().update_work_item(
                work_item_id, changes, expected_version=expected
            )

        return _handle(action)

    @router.post("/api/work-items/{work_item_id}/run")
    async def run_work_item(work_item_id: str) -> dict[str, Any]:
        return _handle(lambda: service().start_work_item_run(work_item_id))

    @router.post("/api/work-items/{work_item_id}/cancel")
    async def cancel_work_item(
        work_item_id: str, payload: Optional[Decision] = None
    ) -> dict[str, Any]:
        reason = (payload.reason if payload else "") or "cancelled by the user"
        return _handle(lambda: service().cancel_work_item(work_item_id, reason))

    # -- agent runs -----------------------------------------------------
    @router.get("/api/runs")
    async def list_runs(
        work_item_id: str = "",
        conversation_id: str = "",
        state: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            runs = service().store.list_missions(
                work_item_id=work_item_id or None,
                conversation_id=conversation_id or None,
                state=state or None,
                limit=max(1, min(limit, 500)),
            )
            return {"runs": [run.to_dict() for run in runs]}

        return _handle(action)

    @router.get("/api/runs/{run_id}")
    async def run_detail(run_id: str) -> dict[str, Any]:
        return _handle(lambda: service().run_detail(run_id))

    @router.post("/api/runs/{run_id}/approve")
    async def approve_run(run_id: str) -> dict[str, Any]:
        return _handle(lambda: service().approve(run_id))

    @router.post("/api/runs/{run_id}/reject")
    async def reject_run(
        run_id: str, payload: Optional[Decision] = None
    ) -> dict[str, Any]:
        reason = (payload.reason if payload else "") or "rejected by the user"
        return _handle(lambda: service().reject(run_id, reason))

    @router.post("/api/runs/{run_id}/cancel")
    async def cancel_run(
        run_id: str, payload: Optional[Decision] = None
    ) -> dict[str, Any]:
        reason = (payload.reason if payload else "") or "cancelled by the user"
        return _handle(lambda: service().cancel(run_id, reason))

    @router.post("/api/runs/{run_id}/pause")
    async def pause_run(run_id: str) -> dict[str, Any]:
        return _handle(lambda: service().pause(run_id))

    @router.post("/api/runs/{run_id}/resume")
    async def resume_run(run_id: str) -> dict[str, Any]:
        return _handle(lambda: service().resume(run_id))

    # -- legacy mission aliases ----------------------------------------
    @router.get("/api/missions")
    async def list_missions(
        state: str = "", project_path: str = "", limit: int = 50
    ) -> dict[str, Any]:
        missions = service().missions.list(
            state=state or None, limit=max(1, min(limit, 200))
        )
        if project_path:
            missions = [
                mission
                for mission in missions
                if mission.project_path == project_path
            ]
        return {"missions": [mission.to_dict() for mission in missions]}

    @router.post("/api/missions", status_code=201)
    async def create_mission(payload: MissionCreate) -> dict[str, Any]:
        return _handle(
            lambda: service().create_mission(
                payload.goal,
                project_path=payload.project_path,
                conversation_id=payload.conversation_id,
                plan=payload.plan,
                acceptance_criteria=payload.acceptance_criteria,
                risk=payload.risk,
                priority=payload.priority,
                run=payload.run,
            )
        )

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

    # -- conversations --------------------------------------------------
    @router.get("/api/conversations")
    async def list_conversations(limit: int = 50) -> dict[str, Any]:
        conversations = service().store.list_conversations(
            limit=max(1, min(limit, 200))
        )
        return {"conversations": [item.to_dict() for item in conversations]}

    @router.post("/api/conversations", status_code=201)
    async def create_conversation(payload: ConversationCreate) -> dict[str, Any]:
        return _handle(
            lambda: service().start_conversation(
                payload.title, payload.project_path
            )
        )

    @router.get("/api/conversations/{conversation_id}")
    async def conversation_detail(conversation_id: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            orchestrator = service()
            conversation = orchestrator.store.require_conversation(
                conversation_id
            )
            items = orchestrator.store.list_work_items(
                conversation_id=conversation_id, limit=200
            )
            runs = orchestrator.store.list_missions(
                conversation_id=conversation_id, limit=200
            )
            messages = orchestrator.store.list_messages(
                conversation_id, limit=500
            )
            return {
                "conversation": {
                    **conversation.to_dict(),
                    "speech_muted": orchestrator.conversations.speech_muted(
                        conversation_id
                    ),
                },
                "messages": [message.to_dict() for message in messages],
                "work_items": [item.to_dict() for item in items],
                "runs": [run.to_dict() for run in runs],
            }

        return _handle(action)

    @router.get("/api/conversations/{conversation_id}/messages")
    async def list_messages(
        conversation_id: str, limit: int = 200
    ) -> dict[str, Any]:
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
                conversation_id,
                payload.text,
                message_id=payload.message_id,
                source=payload.source,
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
            submitted = orchestrator.conversations.submit_speech(
                conversation_id,
                payload.transcript,
                message_id=payload.message_id or None,
            )
            return submitted.to_dict()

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

    # -- notifications --------------------------------------------------
    @router.get("/api/notifications")
    async def list_notifications(
        conversation_id: str = "",
        mission_id: str = "",
        unread_only: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            store = service().store
            if conversation_id:
                store.require_conversation(conversation_id)
            items = store.list_notifications(
                conversation_id=conversation_id or None,
                mission_id=mission_id or None,
                unread_only=unread_only,
                limit=max(1, min(limit, 200)),
            )
            return {
                "notifications": items,
                "unread": store.unread_notification_count(
                    conversation_id or None
                ),
            }

        return _handle(action)

    @router.get("/api/conversations/{conversation_id}/notifications")
    async def list_conversation_notifications(
        conversation_id: str,
        unread_only: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            store = service().store
            store.require_conversation(conversation_id)
            items = store.list_notifications(
                conversation_id=conversation_id,
                unread_only=unread_only,
                limit=max(1, min(limit, 200)),
            )
            return {
                "notifications": items,
                "unread": store.unread_notification_count(conversation_id),
            }

        return _handle(action)

    @router.post("/api/notifications/{notification_id}/read")
    async def mark_notification_read(notification_id: str) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            store = service().store
            item = store.get_notification(notification_id)
            if item is None:
                raise OrchestratorError(f"no notification {notification_id}")
            return store.mark_notification_read(notification_id)

        return _handle(action)

    @router.post(
        "/api/conversations/{conversation_id}/notifications/{notification_id}/read"
    )
    async def mark_conversation_notification_read(
        conversation_id: str, notification_id: str
    ) -> dict[str, Any]:
        def action() -> dict[str, Any]:
            store = service().store
            store.require_conversation(conversation_id)
            item = store.get_notification(notification_id)
            if item is None or item.get("conversation_id") != conversation_id:
                raise OrchestratorError(
                    f"no notification {notification_id} in conversation "
                    f"{conversation_id}"
                )
            return store.mark_notification_read(notification_id)

        return _handle(action)

    return router


def create_mission_router(
    *, orchestrator_factory: Callable[[], Orchestrator] = get_orchestrator
) -> APIRouter:
    """Backward-compatible name for the orchestrator API router."""
    return create_orchestrator_router(
        orchestrator_factory=orchestrator_factory
    )


__all__ = [
    "create_mission_router",
    "create_orchestrator_router",
]
