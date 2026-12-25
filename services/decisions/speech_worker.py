"""Ordered speech turns (#744): conversation timing first, Agent routing second.

Both steps ask the unchanged classifier. The first uses only its timing answer,
plus an explicit interruption. The second asks again with Converse's reply in
context and uses only the Agent answer. With no reply the second request is
identical, so the parent's reuse identity answers it without another call.
"""

import asyncio
import hashlib
import re
import time
from datetime import UTC, datetime

import httpx

from packages.contracts.models import AppendRequest, SpeechWindow
from packages.contracts.speech_turns import (
    AGENT_KIND,
    CONTRACT,
    DIRECTIVE_KIND,
    REFUSAL_KIND,
    RESPOND,
    WAITING,
    SpeechAgentDecision,
    SpeechDirective,
    SpeechRefusal,
)
from packages.providers.decision_capture import CaptureNativeUnavailable
from packages.providers.text import ProviderError, ProviderRefusal
from services.decisions.window_worker import (
    MAX_ATTEMPTS,
    RETRY_DELAY,
    JournalUnavailable,
    WindowDecisionsWorker,
    failure_reason,
)


def _reason(value):
    """Keep a label. Model prose is not one, and must not reach the journal."""
    if type(value) is str and re.fullmatch(r"[a-z0-9][a-z0-9_]{0,119}", value):
        return value
    return "classified"


def _failure(value):
    return re.sub(r"[^a-z0-9]+", "_", re.sub(r"(?<=[a-z])(?=[A-Z])", "_", value).lower()).strip("_")


class SpeechTurnWorker(WindowDecisionsWorker):
    def __init__(self, *args, reply_timeout=10, **kwargs):
        super().__init__(*args, **kwargs)
        if self.external_agent is not None:
            raise ValueError("Ordered speech turns do not support the external Agent")
        if type(reply_timeout) not in (int, float) or not 0.1 <= reply_timeout <= 60:
            raise ValueError("Converse reply wait must be .1..60 seconds")
        self.reply_timeout = reply_timeout
        self.routes = {}
        self.route_attempts = {}

    # First step: the parent's admission, retries and capture; its own record.

    async def _decided(self, source):
        return await self._native("speech_directed", source.event_id) is not None

    async def _pending(self):
        return await self._native("pending_windows", limit=100, ordered=True)

    async def _append(self, source, kind, record, causes, key):
        return await self._native(
            "append",
            AppendRequest(
                session_id=source.session_id,
                thread_id=source.thread_id,
                epoch=source.epoch,
                kind=kind,
                payload=record.model_dump(mode="json"),
                causes=causes,
                idempotency_key=key,
            ),
        )

    async def _publish(self, source, window, labels, reused, classifier_ms):
        conversation = labels["conversation"]
        # Stopping cannot wait for a reply. All other work waits for step two.
        interrupt = (
            labels["agent_route"] == "INTERRUPT_CURRENT_TASK" and conversation not in WAITING
        )
        directive = SpeechDirective(
            contract=CONTRACT,
            decision_id="speech-" + hashlib.sha256(source.event_id.encode()).hexdigest()[:32],
            utterance_id=window.utterance_id,
            source_event_id=source.event_id,
            source_sequence=source.sequence,
            source_revision=window.revision,
            evidence="transcript",
            transcript_event_id=source.event_id,
            conversation=conversation,
            interrupt_task_id=labels.get("target_task_id") if interrupt else None,
            interrupt_objective_revision=(
                labels.get("expected_objective_revision") if interrupt else None
            ),
            reason_code=_reason(labels.get("reason_code")),
            classifier_ms=classifier_ms,
        )
        await self._append(
            source,
            DIRECTIVE_KIND,
            directive,
            [source.event_id],
            f"speech-directive:{source.event_id}",
        )
        await self.status(source, "classified", directive.reason_code)

    async def _failed(self, source, reason):
        await super()._failed(source, reason)
        await self._refuse(source, reason)

    async def _refuse(self, source, reason, directive=None):
        record = SpeechRefusal(
            contract=CONTRACT,
            stage="agent" if directive is not None else "directive",
            utterance_id=source.payload["utterance_id"],
            source_event_id=source.event_id,
            source_sequence=source.sequence,
            source_revision=source.payload.get("revision", 1),
            directive_event_id=directive.event_id if directive is not None else None,
            reason_code=_failure(reason) or "failed",
        )
        owner = directive or source
        await self._append(
            source,
            REFUSAL_KIND,
            record,
            [source.event_id] + ([directive.event_id] if directive is not None else []),
            f"speech-refusal:{owner.event_id}",
        )

    # Second step: Agent routing once Converse is finished with the turn.

    async def tick(self):
        count = await super().tick()
        for key, task in list(self.routes.items()):
            if task.done():
                await asyncio.gather(task, return_exceptions=True)
                self.routes.pop(key)
        directives = await self._native("pending_speech_directives", limit=100)
        waiting = {directive.event_id for directive in directives}
        self.route_attempts = {k: v for k, v in self.route_attempts.items() if k in waiting}
        for directive in directives:
            if len(self.routes) >= self.parallel:
                break
            if directive.event_id in self.routes:
                continue
            state = await self._route_ready(directive)
            if state is not None:
                self.routes[directive.event_id] = asyncio.create_task(self._route(directive, state))
        return count

    async def _route_ready(self, directive):
        """Observe readiness; dispose of a turn that can no longer be routed."""
        state = await self._native("speech_route_state", directive.event_id)
        window = state["window"]
        if window is None:
            return None
        age = (datetime.now(UTC) - directive.created_at).total_seconds()
        reason = (
            "superseded_by_newer_speech"
            if state["superseded"]
            else "words_already_routed"
            if state["duplicate"]
            else "routing_age_limit"
            if age > self.max_age
            else "no_transcript_text"
            if not window.payload["text"].strip()
            else None
        )
        if reason is not None:
            await self._refuse(window, reason, directive)
            return None
        if directive.payload["conversation"] in RESPOND:
            waiting = state["result"] is None and age < self.reply_timeout
        else:
            # Rolling speech can be ignored while the user is still speaking.
            waiting = window.payload["user_speaking"]
        return None if waiting else state

    async def _route(self, directive, state):
        attempts = self.route_attempts.get(directive.event_id, 0)
        try:
            source = state["window"]
            source, window = await self._scoped_source(
                source, SpeechWindow.model_validate(source.payload)
            )
            started = time.monotonic()
            if self.agent_enabled:
                labels, _, started = await self._evaluate(
                    source,
                    window,
                    attempt=min(attempts + 1, MAX_ATTEMPTS),
                    replies=state["replies"],
                )
            else:
                labels = {
                    "agent_route": "IGNORE_FOR_IMMEDIATE_ROUTING",
                    "reason_code": "agent_disabled",
                }
            latest = await self._native("speech_route_state", directive.event_id)
            if latest != state:
                return  # Converse or the user moved on; observe again next tick.
            await self._publish_route(directive, state, labels, (time.monotonic() - started) * 1000)
        except (JournalUnavailable, CaptureNativeUnavailable):
            # An unconfirmed append is reconciled by its exact idempotency key.
            self.last_error = "journal_unavailable"
            await asyncio.sleep(RETRY_DELAY)
        except Exception as exc:
            self.last_error = reason = failure_reason(exc)
            self.route_attempts[directive.event_id] = attempts + 1
            transient = isinstance(
                exc, (TimeoutError, httpx.TransportError, ProviderError)
            ) and not (
                isinstance(exc, ProviderRefusal)
                or reason in {"provider_budget_refused", "provider_output_limit"}
            )
            if transient and attempts + 1 < MAX_ATTEMPTS:
                await asyncio.sleep(RETRY_DELAY)
                return
            try:
                await self._refuse(state["window"], reason, directive)
            except JournalUnavailable:
                self.last_error = "journal_unavailable"

    async def _publish_route(self, directive, state, labels, classifier_ms):
        source, result = state["window"], state["result"]
        route, reason = labels["agent_route"], _reason(labels.get("reason_code"))
        target = labels.get("target_task_id")
        if route == "INTERRUPT_CURRENT_TASK" and target == directive.payload["interrupt_task_id"]:
            route, reason, target = "IGNORE_FOR_IMMEDIATE_ROUTING", "already_interrupted", None
        decision = SpeechAgentDecision(
            contract=CONTRACT,
            decision_id="speech-agent-"
            + hashlib.sha256(directive.event_id.encode()).hexdigest()[:32],
            utterance_id=source.payload["utterance_id"],
            source_event_id=source.event_id,
            source_sequence=source.sequence,
            source_revision=source.payload.get("revision", 1),
            directive_event_id=directive.event_id,
            converse=(
                "not_requested"
                if directive.payload["conversation"] not in RESPOND
                else "not_observed"
                if result is None
                else result.payload["outcome"]
            ),
            converse_result_event_id=result.event_id if result is not None else None,
            agent_route=route,
            target_task_id=target,
            expected_objective_revision=(
                labels.get("expected_objective_revision") if target is not None else None
            ),
            clarifies_event_id=None,
            content_scope=source.payload.get("content_scope", "local_only"),
            reason_code=reason,
            classifier_ms=classifier_ms,
        )
        causes = [source.event_id, directive.event_id]
        if result is not None:
            causes.append(result.event_id)
        await self._append(
            source, AGENT_KIND, decision, causes, f"speech-route:{directive.event_id}"
        )

    async def close(self):
        tasks = list(self.routes.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.routes.clear()
        await super().close()
