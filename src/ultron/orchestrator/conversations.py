"""Conversation Manager.

Owns conversations, message ordering and the message lifecycle. It is not
owned by the supervisor: a provider outage or a supervisor restart leaves the
conversation intact. Interpretation runs as a queued job, so one slow message
never blocks another conversation.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from functools import partial
from typing import Any

from ultron.orchestrator import question_research, questions, task_reads
from ultron.orchestrator.context import (
    build_context,
    last_assistant_message,
    summarise,
)
from ultron.orchestrator.local_context import load_state
from ultron.orchestrator.models import (
    Conversation,
    Message,
    MessageState,
    Modality,
    OrchestratorError,
    PolicyViolation,
    QueueItem,
    StaleVersion,
    new_id,
)
from ultron.orchestrator.notifications import (
    resolve_background_followup,
    resolve_completion_followup,
)
from ultron.orchestrator.providers import ProviderUnavailable
from ultron.orchestrator.router import Command, parse_command

logger = logging.getLogger(__name__)

MAX_MESSAGE_CHARS = 20000
PROVIDER_BACKOFF_SECONDS = 60.0
IMMEDIATE_ACKNOWLEDGEMENT = "Working on it, I'll get back to you in a second."


@dataclass
class SubmissionResult:
    message: Message
    state: str
    reply: str = ""
    request_id: str = ""
    queued: bool = False
    task_id: str = ""
    mission_id: str = ""
    acknowledgement: str = ""
    data: dict[str, Any] | None = None

    @property
    def work_item_id(self) -> str:
        return self.task_id

    @property
    def run_id(self) -> str:
        return self.mission_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "message": self.message.to_dict(),
            "state": self.state,
            "reply": self.reply,
            "acknowledgement": self.acknowledgement,
            "request_id": self.request_id,
            "queued": self.queued,
            "work_item_id": self.task_id,
            "run_id": self.mission_id,
            "task_id": self.task_id,
            "mission_id": self.mission_id,
            "data": dict(self.data or {}),
        }


class ConversationManager:
    """Message ingress, routing, context assembly and stale protection."""

    def __init__(
        self,
        store: Any,
        config: Any,
        *,
        supervisor: Any = None,
        applier: Any = None,
        commands: Any = None,
        local_interpreter: Any = None,
    ) -> None:
        self.store = store
        self.config = config
        self.supervisor = supervisor
        self.applier = applier
        self.commands = commands
        self.local_interpreter = local_interpreter

    # -- conversations --------------------------------------------------
    def start(
        self, title: str = "", project_path: str = "", profile: str = "local"
    ) -> Conversation:
        conversation = self.store.create_conversation(
            title=title, project_path=project_path, profile=profile
        )
        self.store.append_audit(
            "conversation_created",
            actor="user",
            subject_type="conversation",
            subject_id=conversation.conversation_id,
            conversation_id=conversation.conversation_id,
            message=title[:200],
        )
        return conversation

    def get(self, conversation_id: str) -> Conversation:
        return self.store.require_conversation(conversation_id)

    def list(self, *, limit: int = 50) -> list[Conversation]:
        return self.store.list_conversations(limit=limit)

    def history(self, conversation_id: str, limit: int = 50) -> list[Message]:
        self.store.require_conversation(conversation_id)
        return self.store.list_messages(conversation_id, limit=limit)

    def context(self, conversation_id: str) -> Any:
        return build_context(
            self.store,
            conversation_id,
            recent=getattr(self.config, "recent_messages", 8),
        )

    # -- ingress --------------------------------------------------------
    def submit(
        self,
        conversation_id: str,
        text: str,
        *,
        modality: str = Modality.TYPED.value,
        message_id: str | None = None,
        reply_to: str = "",
        source: str = "",
    ) -> SubmissionResult:
        """Accept one typed or spoken message. Never blocks on a model."""
        with self.store.transaction():
            return self._submit(
                conversation_id, text, modality, message_id, reply_to, source
            )

    def _submit(self, conversation_id, text, modality, message_id, reply_to, source):
        conversation = self.store.require_conversation(conversation_id)
        message_id = message_id or new_id("msg")
        existing = self.store.get_message(message_id)
        if existing is not None:
            if existing.conversation_id != conversation_id or existing.role != "user":
                raise OrchestratorError("Message id is already in use")
            assistant = self.store.reply_for(existing)
            is_pending = existing.state == MessageState.INTERPRETATION_PENDING.value
            quiet = is_pending and bool(
                task_reads.parse_read(existing.content)
                or self._classify_question(existing)
            )
            details = {"assistant_message": assistant.to_dict()} if assistant else {}
            if quiet:
                details["question_pending"] = True
            return SubmissionResult(
                message=existing,
                state=existing.state,
                reply=assistant.content if assistant else "",
                data=details,
                request_id=existing.request_id,
                queued=is_pending,
                task_id=existing.task_ids[0] if existing.task_ids else "",
                mission_id=existing.mission_ids[0] if existing.mission_ids else "",
                acknowledgement=IMMEDIATE_ACKNOWLEDGEMENT
                if is_pending and not quiet
                else "",
            )
        raw = str(text or "")
        source_name = str(source or "").strip().lower()
        effective_modality = modality
        if source_name in {
            "external_transcription",
            "transcription",
            "transcribed_speech",
            "speech",
        }:
            effective_modality = Modality.SPEECH.value
        elif source_name in {"text", "typed"}:
            effective_modality = Modality.TYPED.value
        if effective_modality not in {m.value for m in Modality}:
            effective_modality = Modality.TYPED.value
        message = self.store.add_message(
            conversation_id,
            role="user",
            content=raw,
            modality=effective_modality,
            message_id=message_id,
            reply_to=reply_to,
        )
        if not raw.strip():
            failed = self.store.set_message_state(
                message.message_id, MessageState.FAILED, error="the message is empty"
            )
            reply = "The message was empty."
            self._reply(conversation_id, reply, reply_to=message.message_id)
            return SubmissionResult(message=failed, state=failed.state, reply=reply)
        if len(raw) > MAX_MESSAGE_CHARS:
            failed = self.store.set_message_state(
                message.message_id,
                MessageState.FAILED,
                error=(f"the message is longer than {MAX_MESSAGE_CHARS} characters"),
            )
            reply = f"The message is longer than {MAX_MESSAGE_CHARS} characters."
            self._reply(conversation_id, reply, reply_to=message.message_id)
            return SubmissionResult(
                message=failed,
                state=failed.state,
                reply=reply,
            )
        self.store.set_message_state(message.message_id, MessageState.NORMALIZED)

        command = parse_command(raw.strip())
        if command is not None and self.commands is not None:
            return self._run_command(command, conversation, message)

        zone = task_reads.request_zone()
        waiting = self.store.has_pending_turn_before(message)
        read = task_reads.parse_read(raw)
        if not waiting:
            result = self._finish_task_read(message, zone, immediate=True)
            if result:
                return result
        if not (waiting and read):
            result = self._run_job_followup(conversation, message, immediate=True)
            if result:
                return result

        question = self._classify_question(message)
        if isinstance(question, questions.Answer) and not waiting:
            self.store.set_message_state(
                message.message_id, MessageState.ROUTED_DETERMINISTIC
            )
            return self._finish_question(message, question)

        request_id = new_id("interp")
        revision = conversation.revision
        pending = self.store.set_message_state(
            message.message_id, MessageState.ROUTED_REMOTE
        )
        pending = self.store.set_message_state(
            pending.message_id, MessageState.INTERPRETATION_PENDING
        )
        self.store.update_message_request(pending.message_id, request_id)
        local_enabled = self.local_interpreter is not None and getattr(
            self.local_interpreter, "enabled", False
        )
        self.store.append_audit(
            "message_routed",
            actor="openultron",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=conversation_id,
            message=(
                "needs local interpretation"
                if local_enabled
                else "needs remote interpretation"
            ),
            data={
                "modality": pending.modality,
                "revision": revision,
                "source": source_name or pending.modality,
            },
        )
        self.store.enqueue(
            lane="interactive",
            kind="interpret_message",
            priority=80,
            payload={
                "conversation_id": conversation_id,
                "message_id": pending.message_id,
                "request_id": request_id,
                "revision": revision,
                "task_read_timezone": zone,
            },
            dedupe_key=f"interpret:{pending.message_id}",
        )
        return SubmissionResult(
            message=pending,
            state="interpretation_pending",
            request_id=request_id,
            queued=True,
            acknowledgement="" if question or read else IMMEDIATE_ACKNOWLEDGEMENT,
            data={"question_pending": True} if question or read else {},
        )

    def _classify_question(self, message: Message):
        if not self.local_interpreter or not self.local_interpreter.enabled:
            return None
        question = questions.classify(message.content)
        if (
            question
            and not load_state(
                self.store, message.conversation_id
            ).pending_clarification
        ):
            return question
        return None

    def _finish_task_read(self, message: Message, zone: str, *, immediate: bool):
        with self.store.transaction():
            reply = task_reads.answer_task_read(self.store, message, zone)
            if reply is None:
                return None
            if immediate:
                self.store.set_message_state(
                    message.message_id, MessageState.ROUTED_DETERMINISTIC
                )
            return self._finish_question(message, questions.Answer(reply, "task_read"))

    def _finish_question(
        self, message: Message, answer: questions.Answer
    ) -> SubmissionResult:
        with self.store.transaction():
            existing = self.store.reply_for(message)
            if existing:
                assistant = existing
            else:
                assistant = self.store.add_message(
                    message.conversation_id,
                    role="assistant",
                    content=answer.text,
                    state=MessageState.COMPLETED.value,
                    reply_to=message.message_id,
                    sources=answer.sources,
                )
                self._update_summary(message.conversation_id, assistant.content)
                self.store.append_audit(
                    "question_answer",
                    actor="openultron",
                    subject_type="message",
                    subject_id=message.message_id,
                    conversation_id=message.conversation_id,
                    message=answer.outcome,
                    data={
                        "route": answer.route,
                        **answer.audit,
                        "outcome": answer.outcome,
                        "elapsed": time.time() - message.created_at,
                    },
                )
            completed = self.store.set_message_state(
                message.message_id, MessageState.COMPLETED
            )
        return SubmissionResult(
            message=completed,
            state=completed.state,
            reply=assistant.content,
            data={"assistant_message": assistant.to_dict()},
        )

    def submit_speech(
        self, conversation_id: str, transcript: str, *, message_id: str | None = None
    ) -> SubmissionResult:
        """Transcribed speech enters the same pipeline as typed text."""
        return self.submit(
            conversation_id,
            transcript,
            modality=Modality.SPEECH.value,
            message_id=message_id,
            source="external_transcription",
        )

    # -- deterministic completion follow-ups ----------------------------
    def _run_job_followup(
        self,
        conversation: Conversation,
        message: Message,
        *,
        immediate: bool,
    ) -> SubmissionResult | None:
        args = self.store, conversation.conversation_id, message.content
        followup = resolve_background_followup(*args) or resolve_completion_followup(
            *args
        )
        if not followup:
            return None
        if immediate:
            self.store.set_message_state(
                message.message_id, MessageState.ROUTED_DETERMINISTIC
            )
        mission_id = str(followup.get("mission_id") or "")
        reply = str(followup.get("reply") or "")
        assistant = self._reply(
            conversation.conversation_id,
            reply,
            mission_ids=[mission_id] if mission_id else [],
            reply_to=message.message_id,
        )
        self.store.set_message_state(
            message.message_id,
            MessageState.COMPLETED,
            mission_ids=[mission_id] if mission_id else None,
        )
        kind = str(followup.get("kind") or "completion")
        data = {
            "notification_id": str(followup.get("notification_id") or ""),
            "job_id": mission_id,
            "topic": str(followup.get("topic") or ""),
            "kind": kind,
            "answered": bool(followup.get("answered")),
            "clarification": bool(followup.get("clarification")),
        }
        self.store.append_audit(
            "background_followup_answered"
            if kind == "active"
            else "completion_followup_answered",
            actor="openultron",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=conversation.conversation_id,
            mission_id=mission_id,
            message=data["topic"] or "follow-up",
            data={**data, "reply_message": assistant.message_id},
        )
        self._update_summary(conversation.conversation_id, reply)
        return SubmissionResult(
            message=message,
            state="completed",
            reply=reply,
            mission_id=mission_id,
            data=data,
        )

    # -- deterministic commands -----------------------------------------
    def _run_command(
        self, command: Command, conversation: Conversation, message: Message
    ) -> SubmissionResult:
        self.store.set_message_state(
            message.message_id, MessageState.ROUTED_DETERMINISTIC
        )
        try:
            outcome = self.commands.handle(command, conversation.conversation_id)
        except OrchestratorError as exc:
            reply = f"I could not run that command: {exc}"
            self.store.set_message_state(
                message.message_id, MessageState.FAILED, error=str(exc)[:2000]
            )
            assistant = self._reply(
                conversation.conversation_id, reply, reply_to=message.message_id
            )
            return SubmissionResult(
                message=message, state="failed", reply=assistant.content
            )
        assistant = self._reply(
            conversation.conversation_id,
            outcome.text,
            reply_to=message.message_id,
            task_ids=[outcome.task_id] if outcome.task_id else [],
            mission_ids=[outcome.mission_id] if outcome.mission_id else [],
        )
        self.store.set_message_state(
            message.message_id,
            MessageState.COMPLETED,
            task_ids=[outcome.task_id] if outcome.task_id else None,
            mission_ids=[outcome.mission_id] if outcome.mission_id else None,
        )
        self.store.append_audit(
            "command_handled",
            actor="openultron",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=conversation.conversation_id,
            mission_id=outcome.mission_id,
            task_id=outcome.task_id,
            message=f"command {command.kind}",
            data={"command": command.kind, "state": outcome.state},
        )
        return SubmissionResult(
            message=message,
            state=outcome.state,
            reply=assistant.content,
            task_id=outcome.task_id,
            mission_id=outcome.mission_id,
            data=outcome.data,
        )

    def _reply(
        self,
        conversation_id: str,
        text: str,
        *,
        task_ids: list[str] | None = None,
        mission_ids: list[str] | None = None,
        reply_to: str = "",
    ) -> Message:
        return self.store.add_message(
            conversation_id,
            role="assistant",
            content=text,
            reply_to=reply_to,
            modality="typed",
            state=MessageState.COMPLETED.value,
            task_ids=task_ids or [],
            mission_ids=mission_ids or [],
        )

    # -- interpretation (runs on the interactive lane) -------------------
    def process_job(self, item: QueueItem) -> dict[str, Any]:
        if item.kind != "interpret_message":
            return {"handled": False}
        payload = dict(item.payload)
        try:
            return self._interpret(
                conversation_id=str(payload.get("conversation_id") or ""),
                message_id=str(payload.get("message_id") or ""),
                request_id=str(payload.get("request_id") or ""),
                revision=int(payload.get("revision") or 0),
                attempt=int(payload.get("attempt") or 0),
                task_read_timezone=str(payload.get("task_read_timezone") or ""),
            )
        except Exception as exc:  # noqa: BLE001 - a job never kills the lane
            logger.exception("interpretation job failed")
            return {"handled": True, "status": "error", "error": str(exc)[:2000]}

    def _stale_reason(
        self,
        message: Message,
        conversation: Conversation,
        revision: int,
        *,
        local: bool = False,
    ) -> str:
        if MessageState(message.state) is not MessageState.INTERPRETATION_PENDING:
            return f"the message is already {message.state}"
        if local:
            return ""
        if conversation.revision != revision:
            return "the conversation changed while the reply was pending"
        newer = [
            item
            for item in self.store.list_messages(conversation.conversation_id, limit=50)
            if item.seq > message.seq and item.role == "user"
        ]
        if newer:
            return "a newer message in this conversation superseded it"
        return ""

    def _interpret(
        self,
        *,
        conversation_id: str,
        message_id: str,
        request_id: str,
        revision: int,
        attempt: int,
        task_read_timezone: str = "",
    ) -> dict[str, Any]:
        if not conversation_id or not message_id:
            return {"handled": True, "status": "error", "error": "bad payload"}
        conversation = self.store.require_conversation(conversation_id)
        message = self.store.get_message(message_id)
        if message is None:
            return {"handled": True, "status": "skipped", "reason": "no message"}
        local_enabled = self.local_interpreter is not None and getattr(
            self.local_interpreter, "enabled", False
        )
        if message.state == MessageState.INTERPRETATION_PENDING.value:
            result = self._finish_task_read(
                message, task_read_timezone, immediate=False
            )
            if not result and task_reads.parse_read(message.content):
                result = self._run_job_followup(conversation, message, immediate=False)
            if result:
                return {
                    "handled": True,
                    "status": "answered",
                    "outcome": "answered",
                    "reply": result.reply,
                    "reply_message": self.store.reply_for(message).message_id,
                }
        stale = self._stale_reason(message, conversation, revision, local=local_enabled)
        if stale:
            self._discard(message, stale)
            return {"handled": True, "status": "stale", "reason": stale}
        if local_enabled:
            return self._interpret_local(conversation_id, message_id, request_id)
        if self.supervisor is None or self.applier is None:
            return self._blocked(
                message,
                attempt,
                "no supervisor is configured; set ULTRON_ORCHESTRATOR_RUNTIME",
            )
        context = build_context(
            self.store,
            conversation_id,
            recent=getattr(self.config, "recent_messages", 8),
        )
        try:
            result = self.supervisor.interpret(context, message.content)
        except ProviderUnavailable as exc:
            return self._blocked(message, attempt, str(exc))
        except OrchestratorError as exc:
            return self._fail(message, f"the supervisor could not answer: {exc}")
        # Stale check again: the model call may have taken a while.
        conversation = self.store.require_conversation(conversation_id)
        current = self.store.get_message(message_id)
        if current is None:
            return {"handled": True, "status": "skipped"}
        stale = self._stale_reason(current, conversation, revision)
        if stale:
            self._discard(current, stale)
            return {"handled": True, "status": "stale", "reason": stale}
        self.store.set_message_state(message_id, MessageState.INTERPRETED)
        self.store.append_audit(
            "message_interpreted",
            actor=f"model:{result.model}",
            subject_type="message",
            subject_id=message_id,
            conversation_id=conversation_id,
            message=result.proposal.operation.value,
            data={"model": result.model, "elapsed": result.elapsed},
        )
        try:
            applied = self.applier.apply(
                result.proposal,
                conversation_id=conversation_id,
                message_id=message_id,
            )
        except (StaleVersion, PolicyViolation, OrchestratorError) as exc:
            return self._fail(
                message,
                f"I could not apply that safely: {exc}",
                state=MessageState.INTERPRETED,
            )
        self.store.set_message_state(
            message_id,
            MessageState.VALIDATED,
            task_ids=[applied.task_id] if applied.task_id else None,
            mission_ids=[applied.mission_id] if applied.mission_id else None,
        )
        assistant = self._reply(
            conversation_id,
            applied.reply,
            reply_to=message_id,
            task_ids=[applied.task_id] if applied.task_id else [],
            mission_ids=[applied.mission_id] if applied.mission_id else [],
        )
        # The message lifecycle ends at COMPLETED even when the reply asks a
        # question; the assistant message carries the question.
        self.store.set_message_state(
            message_id,
            MessageState.APPLIED,
            task_ids=[applied.task_id] if applied.task_id else None,
            mission_ids=[applied.mission_id] if applied.mission_id else None,
        )
        self.store.set_message_state(message_id, MessageState.COMPLETED)
        self._update_summary(conversation_id, assistant.content)
        return {
            "handled": True,
            "status": "applied",
            "operation": result.proposal.operation.value,
            "task_id": applied.task_id,
            "mission_id": applied.mission_id,
            "reply_message": assistant.message_id,
            "needs_clarification": applied.message_state == "needs_clarification",
        }

    def _interpret_local(
        self, conversation_id: str, message_id: str, request_id: str
    ) -> dict[str, Any]:
        message = self.store.require_message(message_id)
        try:
            question = self._classify_question(message)
            if question is not None:
                answer = (
                    question
                    if isinstance(question, questions.Answer)
                    else questions.answer_question(
                        question,
                        message.content,
                        self.local_interpreter.provider,
                        research=(
                            partial(
                                question_research.research,
                                self.supervisor,
                                self.config.opencode_command,
                            )
                            if self.config.runtime == "opencode"
                            else None
                        ),
                    )
                )
                result = self._finish_question(message, answer)
                return {
                    "handled": True,
                    "status": answer.outcome,
                    "outcome": answer.outcome,
                    "reply": result.reply,
                    "reply_message": result.data["assistant_message"]["message_id"],
                }
            outcome = self.local_interpreter.interpret(
                conversation_id,
                message_id,
                message.content,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - a job never kills the lane
            logger.exception("local interpretation failed")
            return self._fail(message, f"Local interpretation failed: {exc}")
        if outcome.outcome == "clarification_required":
            self.store.set_message_state(message_id, MessageState.NEEDS_CLARIFICATION)
            assistant = self._reply(conversation_id, outcome.reply, reply_to=message_id)
            self.store.set_message_state(message_id, MessageState.COMPLETED)
            self.store.append_audit(
                "message_interpreted",
                actor=f"model:{outcome.model or outcome.provider}",
                subject_type="message",
                subject_id=message_id,
                conversation_id=conversation_id,
                message="clarification_required",
                data={
                    "outcome": outcome.outcome,
                    "provider": outcome.provider,
                    "model": outcome.model,
                    "elapsed": outcome.elapsed,
                },
            )
            return {
                "handled": True,
                "status": "clarification_required",
                "outcome": outcome.outcome,
                "needs_clarification": True,
                "reply_message": assistant.message_id,
                "reply": outcome.reply,
                "provider": outcome.provider,
                "model": outcome.model,
            }
        if outcome.is_failure:
            error_text = outcome.error or outcome.reply
            self.store.set_message_state(
                message_id,
                MessageState.FAILED,
                error=f"{outcome.outcome}: {error_text}"[:2000],
            )
            assistant = self._reply(conversation_id, outcome.reply, reply_to=message_id)
            self.store.append_audit(
                "interpretation_failed",
                actor="openultron",
                subject_type="message",
                subject_id=message_id,
                conversation_id=conversation_id,
                message=outcome.reply[:2000],
                data={
                    "outcome": outcome.outcome,
                    "provider": outcome.provider,
                    "model": outcome.model,
                    "error": outcome.error[:2000],
                },
            )
            return {
                "handled": True,
                "status": "failed",
                "outcome": outcome.outcome,
                "reason": outcome.reply,
                "reply_message": assistant.message_id,
            }
        task_ids = list(outcome.task_ids)
        mission_ids = list(outcome.mission_ids)
        self.store.set_message_state(message_id, MessageState.INTERPRETED)
        self.store.set_message_state(
            message_id,
            MessageState.VALIDATED,
            task_ids=task_ids or None,
            mission_ids=mission_ids or None,
        )
        assistant = self._reply(
            conversation_id,
            outcome.reply,
            reply_to=message_id,
            task_ids=task_ids,
            mission_ids=mission_ids,
        )
        self.store.set_message_state(
            message_id,
            MessageState.APPLIED,
            task_ids=task_ids or None,
            mission_ids=mission_ids or None,
        )
        self.store.set_message_state(
            message_id,
            MessageState.COMPLETED,
            task_ids=task_ids or None,
            mission_ids=mission_ids or None,
        )
        self._update_summary(conversation_id, assistant.content)
        self.store.append_audit(
            "message_interpreted",
            actor=f"model:{outcome.model or outcome.provider}",
            subject_type="message",
            subject_id=message_id,
            conversation_id=conversation_id,
            message=outcome.intent or outcome.outcome,
            data={
                "outcome": outcome.outcome,
                "provider": outcome.provider,
                "model": outcome.model,
                "elapsed": outcome.elapsed,
                "operations": list(outcome.operations),
            },
        )
        return {
            "handled": True,
            "status": outcome.outcome,
            "outcome": outcome.outcome,
            "operation": outcome.intent,
            "operations": list(outcome.operations),
            "work_item_id": task_ids[0] if task_ids else "",
            "run_id": mission_ids[0] if mission_ids else "",
            "task_id": task_ids[0] if task_ids else "",
            "mission_id": mission_ids[0] if mission_ids else "",
            "work_item_ids": task_ids,
            "run_ids": mission_ids,
            "task_ids": task_ids,
            "mission_ids": mission_ids,
            "reply_message": assistant.message_id,
            "provider": outcome.provider,
            "model": outcome.model,
            "elapsed": outcome.elapsed,
            "time_to_first_token": outcome.time_to_first_token,
        }

    def _update_summary(self, conversation_id: str, reply: str) -> None:
        conversation = self.store.require_conversation(conversation_id)
        summary = summarise(conversation.summary, [], limit=4000)
        combined = (summary + "\n" + reply)[-4000:] if summary else reply[-4000:]
        self.store.update_conversation(
            conversation_id, summary=combined, bump_revision=False
        )

    def _discard(self, message: Message, reason: str) -> None:
        try:
            self.store.set_message_state(
                message.message_id, MessageState.FAILED, error=f"discarded: {reason}"
            )
        except OrchestratorError:
            return
        self.store.append_audit(
            "stale_interpretation_discarded",
            actor="openultron",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=message.conversation_id,
            message=reason,
        )

    def _blocked(self, message: Message, attempt: int, reason: str) -> dict[str, Any]:
        delay = min(PROVIDER_BACKOFF_SECONDS * (attempt + 1), 900.0)
        self.store.append_audit(
            "interpretation_blocked",
            actor="policy",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=message.conversation_id,
            message=reason,
            data={"attempt": attempt, "retry_in": delay},
        )
        return {
            "handled": True,
            "status": "blocked_provider_unavailable",
            "reason": reason,
            "requeue_in": delay,
        }

    def _fail(
        self,
        message: Message,
        reason: str,
        *,
        state: MessageState | None = None,
    ) -> dict[str, Any]:
        try:
            self.store.set_message_state(
                message.message_id, MessageState.FAILED, error=reason
            )
        except OrchestratorError:
            pass
        self._reply(message.conversation_id, reason, reply_to=message.message_id)
        self.store.append_audit(
            "interpretation_failed",
            actor="openultron",
            subject_type="message",
            subject_id=message.message_id,
            conversation_id=message.conversation_id,
            message=reason[:2000],
        )
        return {"handled": True, "status": "failed", "reason": reason}

    # -- status ---------------------------------------------------------
    def last_reply(self, conversation_id: str) -> str:
        return (
            last_assistant_message(self.store.list_messages(conversation_id, limit=20))
            or Message(message_id="", conversation_id=conversation_id)
        ).content

    def speech_muted(self, conversation_id: str) -> bool:
        return bool(self.store.get_preference(conversation_id, "speech_muted", False))

    def status(self, conversation_id: str) -> dict[str, Any]:
        conversation = self.store.require_conversation(conversation_id)
        messages = self.store.list_messages(conversation_id, limit=1000)
        pending = [
            item
            for item in messages
            if item.state == MessageState.INTERPRETATION_PENDING.value
        ]
        return {
            "conversation": conversation.to_dict(),
            "messages": len(messages),
            "pending_interpretations": len(pending),
            "work_items": len(
                self.store.list_work_items(conversation_id=conversation_id, limit=200)
            ),
            "runs": len(
                self.store.list_runs(conversation_id=conversation_id, limit=200)
            ),
            "tasks": len(
                self.store.list_tasks(conversation_id=conversation_id, limit=200)
            ),
            "missions": len(
                self.store.list_missions(conversation_id=conversation_id, limit=200)
            ),
            "speech_muted": self.speech_muted(conversation_id),
            "revision": conversation.revision,
            "updated_at": conversation.updated_at or time.time(),
        }


__all__ = ["ConversationManager", "SubmissionResult", "MAX_MESSAGE_CHARS"]
