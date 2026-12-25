"""Bounded Decisions window classifier and Agent dispatcher (issue #49, §10).

Owns ONLY the streaming-transcript path: classify one authenticated
``conversation.window`` into separate conversation/agent labels, then dispatch
agent-affecting decisions to the native Agent executor. No personality, no
conversation generation, no transcript persistence here.
"""

import asyncio
import hashlib
import json
import re
import time
from typing import NamedTuple

import httpx
from pydantic import ValidationError

from core.policy import PolicyDenied
from packages.contracts.live_decisions import LiveWindowDecision, LiveWindowLabels
from packages.contracts.models import (
    AppendRequest,
    InterruptRequest,
    JournalEntry,
    SpeechWindow,
    SteerRequest,
    Task,
    TaskRequest,
    TaskState,
    WindowDecision,
    new_id,
)
from packages.contracts.models import window_agent_key as _stable_key
from packages.contracts.speech_turns import (
    AGENT_KIND,
    DIRECTIVE_KIND,
    SpeechAgentDecision,
    SpeechDirective,
)
from packages.providers.decision_capture import _capture, capture_prompt_scope, capture_sources
from packages.providers.disclosure import combine_scopes, scope_allowed, source_scope
from services.decisions.prompts import DEFAULT_PROMPT, instructions, prompt_stamp

CONVERSATION_LABELS = (
    "IGNORE",
    "WAIT_FOR_NEXT_WINDOW",
    "RESPOND_INTERRUPT_USER",
    "RESPOND_WITHOUT_INTERRUPTING_USER",
)

AGENT_LABELS = (
    "IGNORE_FOR_IMMEDIATE_ROUTING",
    "STEER_CURRENT_TASK",
    "INTERRUPT_CURRENT_TASK",
    "QUEUE_UNTIL_TASK_DONE",
)

MAX_CONTEXT_ENTRIES = 12
MAX_ENTRY_CHARS = 2000
MAX_TASKS = 8
MAX_TASK_HISTORY = 8
MAX_TASK_HISTORY_SOURCES = 32
TERMINAL_TASK_STATES = frozenset({"succeeded", "failed", "cancelled"})
READ_LIMIT = 100
MAX_QUEUED_DRAIN = 50


class UnconfirmedAgentAcknowledgement(Exception):
    """A successful transport did not confirm the requested native task."""


def dispatch_failure(exc: Exception) -> dict:
    """Normalize executor admission without interpreting an untrusted error body."""
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        if status in {403, 404, 409}:
            return {"state": "rejected", "reason": "executor_rejected", "http_status": status}
    elif isinstance(exc, (PolicyDenied, ValueError, KeyError)) and not isinstance(
        exc, (ValidationError, json.JSONDecodeError)
    ):
        return {"state": "rejected", "reason": "executor_rejected"}
    return {"state": "unknown", "reason": "executor_ack_unknown"}


def acknowledged_task(
    task,
    source: JournalEntry,
    target_task_id: str | None = None,
    *,
    submission_key: str | None = None,
) -> dict:
    """Bind positive receipts to the real executor response, never a request fallback."""
    if (
        not isinstance(task, Task)
        or re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", task.task_id) is None
        or (task.session_id, task.thread_id, task.epoch)
        != (source.session_id, source.thread_id, source.epoch)
        or (target_task_id is not None and task.task_id != target_task_id)
        or (submission_key is not None and task.idempotency_key != submission_key)
    ):
        raise UnconfirmedAgentAcknowledgement("Executor task identity is unconfirmed")
    # Revalidate model_copy/native adapters too; an arbitrary state must never
    # become an affirmative UI receipt. No objective, summary or response text is copied.
    try:
        state = TaskState(task.state).value
    except (TypeError, ValueError) as exc:
        raise UnconfirmedAgentAcknowledgement("Executor task state is unconfirmed") from exc
    return {"native_task_id": task.task_id, "native_task_state": state}


_ALLOWED_SCOPES_LOCAL = {"local_only", "public_synthetic", "private_cloud_authorized"}
OVERFLOW_TASKS = 5
# Bump when the provider-visible window request shape or instructions change so
# RAM cache entries from an older request contract can never be reused.
WINDOW_REQUEST_CONTRACT = "window-request-v4"


class WindowDisclosureRefused(ValueError):
    """The current window's disclosure scope does not permit the provider."""


def _allowed_scopes(provider_info) -> set[str]:
    if provider_info is None:
        return set(_ALLOWED_SCOPES_LOCAL)
    return {scope for scope in _ALLOWED_SCOPES_LOCAL if scope_allowed(provider_info, scope)}


def _entry_scope(entry: JournalEntry) -> str:
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    if entry.kind == "conversation.window":
        try:
            return SpeechWindow.model_validate(payload).content_scope
        except ValueError:
            return "local_only"
    scope = payload.get("content_scope", "local_only")
    return scope if isinstance(scope, str) else "local_only"


def _entry_text(entry: JournalEntry) -> str:
    payload = entry.payload if isinstance(entry.payload, dict) else {}
    text = payload.get("text", "")
    return text if isinstance(text, str) else ""


MAX_TASK_DESCRIPTION_CHARS = 240


def task_description_admissible(task, provider_info=None) -> bool:
    objective = getattr(task, "objective", None)
    if not isinstance(objective, str) or not objective.strip():
        return False
    scope = getattr(task, "content_scope", "local_only")
    if not isinstance(scope, str):
        scope = "local_only"
    if provider_info is None:
        return True
    return scope_allowed(provider_info, scope)


def is_ambiguous_multi_task_target(target, tasks: list, *, provider_info=None) -> bool:
    bounded = list(tasks)[:MAX_TASKS]
    if len(bounded) <= 1 or target is None:
        return False
    if not task_description_admissible(target, provider_info):
        return True
    target_desc = getattr(target, "objective", "").strip()[:MAX_TASK_DESCRIPTION_CHARS]
    for other in bounded:
        if other.task_id == target.task_id:
            continue
        if (
            task_description_admissible(other, provider_info)
            and getattr(other, "objective", "").strip()[:MAX_TASK_DESCRIPTION_CHARS] == target_desc
        ):
            return True
    return False


async def resolve_scoped_tasks(journal, tasks: list, *, force=False) -> list:
    """Fold each task's native source scopes and pin resolved source entries."""
    if len(tasks) <= 1 and not force:
        return tasks
    has_resolver = (
        hasattr(journal, "entry") and hasattr(journal, "resolve") and hasattr(journal, "read")
    )
    scoped = []
    for task in tasks:
        scope = getattr(task, "content_scope", "local_only") or "local_only"
        source_ids = list(getattr(task, "source_event_ids", None) or ())
        task_sources: list[JournalEntry] = []
        if source_ids and not has_resolver:
            scope = "local_only"
        else:
            for source_id in source_ids:
                if not isinstance(source_id, str) or not source_id:
                    scope = "local_only"
                    task_sources = []
                    break
                try:
                    original = await journal.entry(source_id)
                    target_id = (
                        original.payload.get("target_event_id")
                        if original.kind == "conversation.revision"
                        else original.event_id
                    )
                    if not isinstance(target_id, str) or not target_id:
                        raise ValueError("Task source target is unavailable")
                    target_entry = (
                        await journal.entry(target_id)
                        if target_id != original.event_id
                        else original
                    )
                    resolved = await journal.resolve(target_id)
                    if (
                        (original.session_id, original.thread_id, original.epoch)
                        != (task.session_id, task.thread_id, task.epoch)
                        or (target_entry.session_id, target_entry.thread_id, target_entry.epoch)
                        != (task.session_id, task.thread_id, task.epoch)
                        or (resolved.session_id, resolved.thread_id, resolved.epoch)
                        != (task.session_id, task.thread_id, task.epoch)
                    ):
                        raise ValueError("Task source session mismatch")
                    floor = await source_scope(journal, target_id, resolved=resolved)
                    resolved_scope = (
                        SpeechWindow.model_validate(resolved.payload).content_scope
                        if resolved.kind == "conversation.window"
                        else resolved.payload.get("content_scope", "local_only")
                    )
                    scope = combine_scopes(scope, resolved_scope, floor)
                    task_sources.append(resolved)
                except Exception:
                    scope = "local_only"
                    task_sources = []
                    break
        if scope != getattr(task, "content_scope", "local_only") and hasattr(task, "model_copy"):
            task = task.model_copy(update={"content_scope": scope})
        bound_sources = tuple(
            entry.model_copy(update={"payload": {**entry.payload, "content_scope": scope}})
            for entry in task_sources
        )
        object.__setattr__(task, "_disclosure_sources", bound_sources)
        scoped.append(task)
    return scoped


def _project_tasks_with_sources(
    tasks: list, *, provider_info=None, limit: int = MAX_TASKS
) -> tuple[list[dict], list[JournalEntry]]:
    bounded = list(tasks)[:limit]
    include_descriptions = len(bounded) > 1
    projected = []
    disclosed_sources: list[JournalEntry] = []
    seen: set[tuple[str, str]] = set()
    for t in bounded:
        item = {
            "task_id": t.task_id,
            "objective_revision": t.objective_revision,
            "state": str(t.state.value if hasattr(t.state, "value") else t.state),
        }
        if include_descriptions and task_description_admissible(t, provider_info):
            item["description"] = t.objective.strip()[:MAX_TASK_DESCRIPTION_CHARS]
            for src in getattr(t, "_disclosure_sources", ()) or ():
                if isinstance(src, JournalEntry):
                    key = (src.event_id, _entry_scope(src))
                    if key not in seen:
                        seen.add(key)
                        disclosed_sources.append(src)
        projected.append(item)
    return projected, disclosed_sources


def _task_projection(tasks: list, *, provider_info=None, limit: int = MAX_TASKS) -> list[dict]:
    projected, _ = _project_tasks_with_sources(tasks, provider_info=provider_info, limit=limit)
    return projected


def _project_task_history(tasks, *, provider_info=None):
    """Bound terminal observations separately from writable target candidates."""
    rows, included, sources = [], [], []
    seen = set()
    if not isinstance(tasks, (list, tuple)):
        raise ValueError("Terminal task observations require a bounded sequence")
    for task in tasks[:MAX_TASK_HISTORY]:
        scope = getattr(task, "content_scope", "local_only")
        if type(scope) is not str or scope not in _allowed_scopes(provider_info):
            continue
        references = getattr(task, "source_event_ids", ())
        bound_sources = getattr(task, "_disclosure_sources", ()) or ()
        if len(references) > MAX_TASK_HISTORY_SOURCES:
            raise ValueError("Terminal task sources exceed their bound")
        if len(bound_sources) != len(references) or any(
            not isinstance(entry, JournalEntry)
            or entry.origin != "authenticated-user"
            or entry.kind not in {"conversation.user", "conversation.window"}
            or entry.payload.get("deleted") is True
            for entry in bound_sources
        ):
            # This new informational path cannot turn an unresolved original
            # source into local disclosure authority. Omission is not absence.
            continue
        state = str(task.state.value if hasattr(task.state, "value") else task.state)
        if (
            state not in TERMINAL_TASK_STATES
            or type(task.task_id) is not str
            or not 1 <= len(task.task_id) <= 256
            or task.task_id in seen
            or type(task.objective_revision) is not int
            or not 1 <= task.objective_revision <= 9_007_199_254_740_991
        ):
            raise ValueError("Invalid terminal task observation")
        row = {
            "task_id": task.task_id,
            "objective_revision": task.objective_revision,
            "state": state,
        }
        if task_description_admissible(task, provider_info):
            row["description"] = task.objective.strip()[:MAX_TASK_DESCRIPTION_CHARS]
        rows.append(row)
        included.append(task)
        sources.extend(bound_sources)
        seen.add(task.task_id)
    return rows, included, sources


def _encode_request(
    window: SpeechWindow,
    entries: list[JournalEntry],
    task_refs: list[dict],
    task_history=(),
    *,
    window_contract_version=1,
    source_sequence=None,
) -> str:
    return json.dumps(
        {
            **({"window_contract_version": 2} if window_contract_version == 2 else {}),
            "latest": {
                "text": window.text,
                "user_speaking": window.user_speaking,
                "capture_ended": window.capture_ended,
                "utterance_id": window.utterance_id,
                "window_index": window.window_index,
                "revision": window.revision,
            },
            "context": [
                {
                    # Ordered turns (#744) route after Converse has answered.
                    "kind": "conversation.converse.reply_to_latest"
                    if source_sequence is not None and entry.sequence > source_sequence
                    else entry.kind,
                    "text": _entry_text(entry)[:MAX_ENTRY_CHARS],
                }
                for entry in entries
            ],
            "tasks": task_refs,
            **({"task_history": task_history} if task_history else {}),
        }
    )


class WindowRequest(NamedTuple):
    """Exact provider-visible window request and the native inputs it includes."""

    body: str
    context: list[JournalEntry]
    tasks: list
    task_history: list | tuple = ()


def build_window_request(
    source: JournalEntry,
    context: list[JournalEntry],
    tasks: list,
    *,
    provider_info,
    window_chars: int,
    task_history=(),
    window_contract_version=1,
) -> WindowRequest:
    """Build the single authorization-first, bounded window classifier request.

    The current source is admitted before any of its text is read into the
    request; withheld context is filtered before projection. The result is
    idempotent: rebuilding from its own ``context``, ``tasks`` and
    ``task_history`` yields the identical ``body``, so the worker's reuse identity
    and provider call bind the same bytes (including the overflow fold).
    """
    if type(window_contract_version) is not int or window_contract_version not in {1, 2}:
        raise ValueError("Unsupported Decisions window contract")
    window = SpeechWindow.model_validate(source.payload)
    if provider_info is not None and not scope_allowed(provider_info, window.content_scope):
        raise WindowDisclosureRefused("Window disclosure does not permit this provider")
    allowed = _allowed_scopes(provider_info)
    entries = [e for e in context[-MAX_CONTEXT_ENTRIES:] if _entry_scope(e) in allowed]
    included_tasks = list(tasks)[:MAX_TASKS]
    history_refs, included_history, _ = _project_task_history(
        task_history, provider_info=provider_info
    )
    task_refs = _task_projection(included_tasks, provider_info=provider_info, limit=MAX_TASKS)
    body = _encode_request(
        window,
        entries,
        task_refs,
        history_refs,
        window_contract_version=window_contract_version,
        source_sequence=source.sequence,
    )
    if len(body) > window_chars:
        # Overflow drops conversational history and folds active targets;
        # terminal observations remain part of the bounded request.
        entries, included_tasks = [], included_tasks[:OVERFLOW_TASKS]
        task_refs = _task_projection(
            included_tasks, provider_info=provider_info, limit=OVERFLOW_TASKS
        )
        body = _encode_request(
            window,
            entries,
            task_refs,
            history_refs,
            window_contract_version=window_contract_version,
        )
    if len(body) > window_chars:
        raise ValueError("Current window exceeds classifier context bound")
    return WindowRequest(body, entries, included_tasks, included_history)


class WindowProjection(NamedTuple):
    source_admissible: bool
    context: list[JournalEntry]
    tasks: list
    body: str | None
    digest: str | None
    task_history: list | tuple = ()


def admissible_window_projection(
    source: JournalEntry,
    context: list[JournalEntry],
    tasks: list,
    *,
    provider_info=None,
    window_chars: int = 36000,
    agent_enabled: bool = True,
    agent_available: bool = True,
    model_stamp: str | None = None,
    instructions_stamp: str | None = None,
    task_history=(),
    window_contract_version=1,
) -> WindowProjection:
    """Project the exact classifier request and its canonical reuse digest.

    Withheld/private context entries and private task descriptions are excluded
    before projection so forbidden text never enters the request or the cache digest.
    A refused current source yields no digest and no text-bearing hash.
    Invalid or over-bound requests raise before classification or reuse;
    failed projection must never become a smaller request without its tasks.
    """
    try:
        request = build_window_request(
            source,
            context,
            tasks,
            provider_info=provider_info,
            window_chars=window_chars,
            task_history=task_history,
            window_contract_version=window_contract_version,
        )
    except WindowDisclosureRefused:
        return WindowProjection(False, [], [], None, None)
    window = SpeechWindow.model_validate(source.payload)
    _, task_sources = _project_tasks_with_sources(
        request.tasks, provider_info=provider_info, limit=len(request.tasks)
    )
    _, _, history_sources = _project_task_history(request.task_history, provider_info=provider_info)
    task_sources += history_sources
    canonical = {
        "contract": WINDOW_REQUEST_CONTRACT,
        "body": request.body,
        "content_scope": window.content_scope,
        "task_sources": [
            {
                "event_id": e.event_id,
                "kind": e.kind,
                "revision": e.payload.get("revision", 1) if isinstance(e.payload, dict) else 1,
                "content_scope": _entry_scope(e),
            }
            for e in task_sources
        ],
        "context_identity": [
            {
                "event_id": e.event_id,
                "kind": e.kind,
                "revision": e.payload.get("revision", 1) if isinstance(e.payload, dict) else 1,
                "content_scope": _entry_scope(e),
            }
            for e in request.context
        ],
        "agent_enabled": bool(agent_enabled),
        "agent_available": bool(agent_available),
        "provider": (
            {
                "provider": provider_info.provider,
                "model": provider_info.model,
                "local": bool(provider_info.local),
            }
            if provider_info is not None
            else None
        ),
        "allowed_scopes": sorted(_allowed_scopes(provider_info)),
        "model_stamp": model_stamp,
        "instructions_stamp": instructions_stamp,
        "window_chars": window_chars,
    }
    digest = hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    return WindowProjection(
        True, request.context, request.tasks, request.body, digest, request.task_history
    )


class WindowClassifier:
    """Classify one streaming window with the configured provider.

    Model output is ONLY the five routing labels; every binding
    (source identity, sequence, revision) comes from the native source
    entry, never from the model. Missing/invalid output raises, it is
    never silently replaced with a fabricated classification.
    """

    def __init__(
        self, provider, window_chars: int = 36000, *, prompt=None, window_contract_version=1
    ):
        if type(window_contract_version) is not int or window_contract_version not in {1, 2}:
            raise ValueError("Unsupported Decisions window contract")
        self.window_contract_version = window_contract_version
        self.provider = provider
        self.window_chars = window_chars
        self.prompt = DEFAULT_PROMPT if prompt is None else prompt

    def _build(
        self, source: JournalEntry, context: list[JournalEntry], tasks: list, task_history=()
    ):
        return build_window_request(
            source,
            context,
            tasks,
            provider_info=self.provider.info,
            window_chars=self.window_chars,
            task_history=task_history,
            window_contract_version=self.window_contract_version,
        )

    def _request_body(
        self, source: JournalEntry, context: list[JournalEntry], tasks: list, *, task_history=()
    ) -> str:
        return self._build(source, context, tasks, task_history).body

    async def classify(
        self,
        source: JournalEntry,
        context: list[JournalEntry],
        tasks: list,
        *,
        task_history=(),
    ) -> dict:
        prompt = self.prompt
        prompt_stamp(
            prompt,
            "window",
            self.provider.info,
            window_contract_version=self.window_contract_version,
        )
        capture_prompt_scope(prompt.content_scope)
        if source.kind != "conversation.window":
            raise ValueError(f"WindowClassifier needs a conversation.window, got {source.kind!r}")
        window = SpeechWindow.model_validate(source.payload)
        if self.window_contract_version == 2 and (
            source.origin != "authenticated-user"
            or (source.session_id, source.thread_id, source.epoch)
            != (window.session_id, window.thread_id, window.epoch)
        ):
            raise ValueError("Contract2.0 needs its authenticated native window scope")
        capture = _capture.get()
        if capture is not None and any(
            getattr(t, "source_event_ids", None) and getattr(t, "_disclosure_sources", None) is None
            for t in tasks
        ):
            tasks = await resolve_scoped_tasks(capture.journal, tasks)
        if capture is not None and any(
            getattr(t, "source_event_ids", None) and getattr(t, "_disclosure_sources", None) is None
            for t in task_history
        ):
            task_history = await resolve_scoped_tasks(capture.journal, task_history, force=True)
        system_instructions = instructions(
            prompt, "window", window_contract_version=self.window_contract_version
        )
        started = time.monotonic()
        request = self._build(source, context, tasks, task_history)
        body = request.body
        context_used = json.loads(body)["context"]
        _, task_sources = _project_tasks_with_sources(
            request.tasks, provider_info=self.provider.info, limit=len(request.tasks)
        )
        _, _, history_sources = _project_task_history(
            request.task_history, provider_info=self.provider.info
        )
        task_sources += history_sources
        capture_sources(source, [*request.context, *task_sources])
        raw = await self.provider.complete(
            [
                {"role": "system", "content": system_instructions},
                {"role": "user", "content": body},
            ]
        )
        classifier_ms = (time.monotonic() - started) * 1000.0
        text = raw.strip() if isinstance(raw, str) else ""
        if text.startswith("```"):
            text = text.split("\n", 1)[1].rsplit("```", 1)[0]
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError("Classifier returned non-JSON output") from exc
        if not isinstance(data, dict):
            raise ValueError("Classifier output must be a JSON object")
        if self.window_contract_version == 2:
            labels = LiveWindowLabels.model_validate(data)
            if labels.target_task_id is not None and not any(
                (task["task_id"], task["objective_revision"])
                == (labels.target_task_id, labels.expected_objective_revision)
                for task in json.loads(body)["tasks"]
            ):
                raise ValueError("Live Agent target does not match its submitted native revision")
            return LiveWindowDecision(
                **labels.model_dump(),
                decision_id=new_id(),
                session_id=source.session_id,
                thread_id=source.thread_id,
                epoch=source.epoch,
                utterance_id=window.utterance_id,
                window_index=window.window_index,
                source_event_id=source.event_id,
                source_sequence=source.sequence,
                source_revision=window.revision,
                prompt_chars=len(system_instructions) + len(body),
                history_chars=sum(len(e["text"]) for e in context_used),
                context_entries=len(context_used),
                classifier_ms=classifier_ms,
            ).model_dump(mode="json")
        if set(data) - {
            "conversation",
            "agent_route",
            "target_task_id",
            "expected_objective_revision",
            "reason_code",
        }:
            raise ValueError("Classifier returned unsupported fields")
        for key in ("conversation", "agent_route", "reason_code"):
            if key not in data:
                raise ValueError(f"Classifier output is missing {key!r}")
        if data["conversation"] not in CONVERSATION_LABELS:
            raise ValueError(f"Unknown conversation label {data['conversation']!r}")
        if data["agent_route"] not in AGENT_LABELS:
            raise ValueError(f"Unknown agent route {data['agent_route']!r}")
        reason = data["reason_code"]
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 120:
            raise ValueError("Classifier reason_code must be a short non-empty label")
        target = data.get("target_task_id")
        revision = data.get("expected_objective_revision")
        if target is not None and not isinstance(target, str):
            raise ValueError("target_task_id must be a string or null")
        # Bindings come from the native source, never from the model.
        decision = WindowDecision(
            decision_id=new_id(),
            source_event_id=source.event_id,
            source_sequence=source.sequence,
            source_revision=window.revision,
            conversation=data["conversation"],
            agent_route=data["agent_route"],
            target_task_id=target,
            expected_objective_revision=revision,
            reason_code=reason.strip(),
            classifier_ms=classifier_ms,
        )
        return {
            "prompt_chars": len(system_instructions) + len(body),
            "history_chars": sum(len(e["text"]) for e in context_used),
            "context_entries": len(context_used),
            "conversation": decision.conversation,
            "agent_route": decision.agent_route,
            "target_task_id": decision.target_task_id,
            "expected_objective_revision": decision.expected_objective_revision,
            "reason_code": decision.reason_code,
        }


class WindowAgentDispatcher:
    """Dispatch native ``routing.window_decided`` events to the Agent executor.

    Conversation timing labels are preserved untouched; only the independent
    ``agent_route`` drives executor calls. Queued work persists as
    ``routing.window_dispatch`` receipts so a reopened dispatcher resumes in
    order. No model calls happen here.
    """

    def __init__(self, journal, agent, *, enabled: bool = True, external_agent=None):
        if enabled and external_agent is not None:
            raise ValueError("Decisions requires one work executor")
        self.journal = journal
        self.agent = agent
        self.enabled = enabled
        self.external_agent = external_agent
        self.consumer = "window-dispatch-v1"
        self.last_error: str | None = None
        self.running = False
        self.queue_after = 0

    async def _receipts(self, session_id: str, decision_id: str) -> list[JournalEntry]:
        return await self.journal.window_dispatches(session_id=session_id, decision_id=decision_id)

    @staticmethod
    def _semantic_key(source, entry):
        # One action for unchanged speech, even if task state changes the model's label.
        # "Stop that and do this" has two: an urgent stop, then its later routing.
        return hashlib.sha256(
            json.dumps(
                [
                    source.epoch,
                    source.payload.get("utterance_id"),
                    source.payload.get("text"),
                    *(["interrupt"] if entry.kind == DIRECTIVE_KIND else []),
                ],
                ensure_ascii=False,
            ).encode()
        ).hexdigest()

    @staticmethod
    def _decision(entry: JournalEntry) -> WindowDecision | None:
        """Read the Agent action of a combined or an ordered (#744) decision."""
        if entry.kind == "routing.window_decided":
            return WindowDecision.model_validate(entry.payload)
        if entry.kind == AGENT_KIND:
            record = SpeechAgentDecision.model_validate(entry.payload)
            route = record.agent_route
            target, revision = record.target_task_id, record.expected_objective_revision
            if route == "CLARIFY_FIRST":
                return None
        elif entry.kind == DIRECTIVE_KIND:
            record = SpeechDirective.model_validate(entry.payload)
            route = "INTERRUPT_CURRENT_TASK"
            target, revision = record.interrupt_task_id, record.interrupt_objective_revision
            if target is None:
                return None
        else:
            return None
        return WindowDecision(
            decision_id=record.decision_id,
            source_event_id=record.source_event_id,
            source_sequence=record.source_sequence,
            source_revision=record.source_revision,
            conversation="IGNORE",  # Converse reads its own directive.
            agent_route=route,
            target_task_id=target,
            expected_objective_revision=revision,
            reason_code=record.reason_code,
        )

    async def _record(
        self,
        decision: WindowDecision,
        decision_seq: JournalEntry,
        *,
        state: str,
        reason: str,
        native_task_id: str | None = None,
        native_task_state: str | None = None,
        executor: str | None = None,
        external_task_id: str | None = None,
        external_task_state: str | None = None,
        http_status: int | None = None,
        suffix: str = "",
    ) -> None:
        payload: dict = {
            "decision_id": decision.decision_id,
            "source_event_id": decision.source_event_id,
            "target_task_id": decision.target_task_id,
            "agent_route": decision.agent_route,
            "state": state,
            "reason": reason,
            "source_sequence": decision.source_sequence,
            "source_revision": decision.source_revision,
        }
        source = await self.journal.entry(decision.source_event_id)
        payload["semantic_key"] = self._semantic_key(source, decision_seq)
        if native_task_id is not None:
            payload["native_task_id"] = native_task_id
        if native_task_state is not None:
            payload["native_task_state"] = native_task_state
        if executor is not None:
            payload["executor"] = executor
        if external_task_id is not None:
            payload["external_task_id"] = external_task_id
        if external_task_state is not None:
            payload["external_task_state"] = external_task_state
        if http_status is not None:
            payload["http_status"] = http_status
        key = f"window-dispatch:{decision.decision_id}:{state}{suffix}"
        try:
            await self.journal.append(
                AppendRequest(
                    session_id=decision_seq.session_id,
                    thread_id=decision_seq.thread_id,
                    epoch=decision_seq.epoch,
                    kind="routing.window_dispatch",
                    payload=payload,
                    causes=[decision_seq.event_id],
                    task_refs=[decision.target_task_id] if decision.target_task_id else [],
                    idempotency_key=key,
                )
            )
        except ValueError:
            # An identical receipt already exists; replays stay idempotent.
            pass

    def _receipt_for(self, receipts: list[JournalEntry], decision_id: str, state: str):
        for entry in receipts:
            payload = entry.payload if isinstance(entry.payload, dict) else {}
            if payload.get("decision_id") == decision_id and payload.get("state") == state:
                return entry
        return None

    def _terminal_for(self, receipts: list[JournalEntry], decision_id: str):
        for entry in receipts:
            payload = entry.payload if isinstance(entry.payload, dict) else {}
            if payload.get("decision_id") != decision_id:
                continue
            if payload.get("state") in {"applied", "rejected", "unknown", "not_applied"}:
                return entry
            if payload.get("state") == "queued" and payload.get("executor") == "pi":
                return entry
        return None

    async def _active_tasks(self, session_id: str, epoch: int) -> list:
        try:
            tasks = await asyncio.wait_for(self.agent.status(), 0.3)
            if not isinstance(tasks, list):
                raise ValueError("Agent status is unavailable")
        except Exception as exc:
            self.last_error = type(exc).__name__
            raise
        self.last_error = None
        return [
            t
            for t in tasks
            if getattr(t, "session_id", None) == session_id
            and getattr(t, "epoch", None) == epoch
            and str(getattr(t, "state", ""))
            not in {"TaskState.SUCCEEDED", "succeeded", "failed", "cancelled"}
            and getattr(getattr(t, "state", ""), "value", getattr(t, "state", ""))
            not in {"succeeded", "failed", "cancelled"}
        ]

    async def _task_by_id(self, task_id: str):
        try:
            tasks = await asyncio.wait_for(self.agent.status(), 0.3)
        except Exception as exc:
            self.last_error = type(exc).__name__
            raise
        if isinstance(tasks, list):
            self.last_error = None
            return next((t for t in tasks if getattr(t, "task_id", None) == task_id), None)
        self.last_error = "invalid_agent_status"
        raise ValueError("Agent status is unavailable")

    @staticmethod
    def _task_state_value(task) -> str:
        state = getattr(task, "state", "")
        return getattr(state, "value", state)

    async def _resolve_source(self, decision: WindowDecision):
        try:
            return await self.journal.resolve(decision.source_event_id)
        except Exception:
            return None

    def _source_matches(
        self, decision: WindowDecision, source: JournalEntry, entry: JournalEntry
    ) -> bool:
        if source.kind != "conversation.window":
            return False
        if source.origin != "authenticated-user":
            return False
        if (source.session_id, source.thread_id, source.epoch) != (
            entry.session_id,
            entry.thread_id,
            entry.epoch,
        ):
            return False
        if source.sequence != decision.source_sequence:
            return False
        payload = source.payload if isinstance(source.payload, dict) else {}
        return payload.get("revision", 1) == decision.source_revision

    async def _superseded_by_newer_text(self, source: JournalEntry) -> bool:
        payload = source.payload if isinstance(source.payload, dict) else {}
        utterance = payload.get("utterance_id")
        if not isinstance(utterance, str):
            return False
        try:
            latest = await self.journal.latest_window(source.session_id, source.epoch, utterance)
        except Exception:
            return False
        if latest is None or latest.event_id == source.event_id:
            newest = latest
        else:
            newest = latest
        if newest is None:
            return False
        newest_payload = newest.payload if isinstance(newest.payload, dict) else {}
        current_text = payload.get("text", "")
        # Compare against the newest snapshot text; flags alone may change.
        return newest_payload.get("text", "") != current_text and (
            newest.event_id != source.event_id
            or newest_payload.get("revision", 1) != payload.get("revision", 1)
        )

    async def _duplicate_applied(
        self, decision: WindowDecision, source: JournalEntry, entry: JournalEntry
    ) -> bool:
        matching = await self.journal.window_dispatches(
            session_id=source.session_id, semantic_key=self._semantic_key(source, entry)
        )
        for entry in matching:
            prior = entry.payload if isinstance(entry.payload, dict) else {}
            if prior.get("state") not in {"applied", "queued", "unknown"}:
                continue
            if prior.get("state") == "queued" and prior.get("executor") == "pi":
                # Session deduplicates these at the Pi send. An earlier
                # waiting window can still become stale before that check.
                continue
            if prior.get("decision_id") == decision.decision_id:
                continue
            return True
        return False

    async def _interrupt_fenced(self, source):
        control = await self.journal.window_control(
            source.session_id, source.epoch, agent_interrupt=True
        )
        return control is not None and control.payload["source_sequence"] > source.sequence

    async def _target_ready(self, decision: WindowDecision):
        """Return (task, error_reason). None task with None reason means still waiting."""
        if decision.target_task_id is None:
            return None, "untargeted"
        try:
            task = await self._task_by_id(decision.target_task_id)
        except Exception:
            # No mutation was attempted. An unavailable status cannot establish
            # that the target vanished or permit a control with a guessed binding.
            return None, "agent_status_unavailable"
        if task is None:
            return None, "unknown_target"
        if self._task_state_value(task) in {"succeeded", "failed", "cancelled"}:
            return None, "target_terminal"
        if decision.expected_objective_revision is None:
            return None, "missing_revision"
        if getattr(task, "objective_revision", None) != decision.expected_objective_revision:
            return None, "stale_revision"
        return task, None

    async def _dispatch_steer(self, decision, source, entry) -> None:
        task, error = await self._target_ready(decision)
        if error is not None or task is None:
            await self._record(
                decision,
                entry,
                state="not_applied" if error == "agent_status_unavailable" else "rejected",
                reason=error or "unknown_target",
            )
            return
        if (
            getattr(task, "session_id", None) != entry.session_id
            or getattr(task, "epoch", None) != entry.epoch
        ):
            await self._record(decision, entry, state="rejected", reason="target_session_changed")
            return
        payload = source.payload if isinstance(source.payload, dict) else {}
        text = payload.get("text", "")
        request = SteerRequest(
            instruction=text,
            content_scope=combine_scopes(payload.get("content_scope", "local_only")),
            expected_objective_revision=decision.expected_objective_revision,
            idempotency_key=_stable_key(decision.decision_id, decision.agent_route),
            source_event_ids=[source.event_id],
        )
        try:
            updated = await asyncio.wait_for(
                self.agent.steer(decision.target_task_id, request, actor="decisions"), 1
            )
            acknowledgement = acknowledged_task(updated, source, decision.target_task_id)
        except Exception as exc:
            failure = dispatch_failure(exc)
            if failure["state"] == "unknown":
                self.last_error = type(exc).__name__
            await self._record(decision, entry, **failure)
            return
        await self._record(
            decision,
            entry,
            state="applied",
            reason="steered",
            **acknowledgement,
        )

    async def _dispatch_interrupt(self, decision, source, entry) -> None:
        task, error = await self._target_ready(decision)
        if error is not None or task is None:
            await self._record(
                decision,
                entry,
                state="not_applied" if error == "agent_status_unavailable" else "rejected",
                reason=error or "unknown_target",
            )
            return
        if (
            getattr(task, "session_id", None) != entry.session_id
            or getattr(task, "epoch", None) != entry.epoch
        ):
            await self._record(decision, entry, state="rejected", reason="target_session_changed")
            return
        payload = source.payload if isinstance(source.payload, dict) else {}
        request = InterruptRequest(
            expected_objective_revision=decision.expected_objective_revision,
            idempotency_key=_stable_key(decision.decision_id, decision.agent_route),
            reason=payload.get("text", "")[:2000] or "User requested cancellation",
            source_event_ids=[source.event_id],
            source_revision=payload.get("revision", 1),
        )
        try:
            updated = await asyncio.wait_for(
                self.agent.interrupt(decision.target_task_id, request, actor="decisions"), 1
            )
            acknowledgement = acknowledged_task(updated, source, decision.target_task_id)
        except Exception as exc:
            failure = dispatch_failure(exc)
            if failure["state"] == "unknown":
                self.last_error = type(exc).__name__
            await self._record(decision, entry, **failure)
            return
        # An acknowledgment is never proof the work stopped; record only the
        # executor-reported state.
        await self._record(
            decision,
            entry,
            state="applied",
            reason="interrupt_requested",
            **acknowledgement,
        )

    async def _submit_for_queue(self, decision, source, entry) -> None:
        payload = source.payload if isinstance(source.payload, dict) else {}
        request = TaskRequest(
            session_id=entry.session_id,
            thread_id=entry.thread_id,
            epoch=entry.epoch,
            objective=payload.get("text", ""),
            content_scope=combine_scopes(payload.get("content_scope", "local_only")),
            idempotency_key=_stable_key(decision.decision_id, decision.agent_route),
            source_event_ids=[source.event_id],
            source_revision=payload.get("revision", 1),
        )
        try:
            created = await asyncio.wait_for(self.agent.submit(request, actor="decisions"), 1)
            acknowledgement = acknowledged_task(
                created, source, submission_key=request.idempotency_key
            )
        except Exception as exc:
            failure = dispatch_failure(exc)
            if failure["state"] == "unknown":
                self.last_error = type(exc).__name__
            await self._record(decision, entry, **failure)
            return
        await self._record(
            decision,
            entry,
            state="applied",
            reason="queued_submitted",
            **acknowledgement,
            suffix=":submit",
        )

    async def _maybe_drain_queue(self, decision, source, entry, receipts) -> None:
        session = await self.journal.session(entry.session_id)
        if (
            session.epoch != entry.epoch
            or await self._superseded_by_newer_text(source)
            or await self._interrupt_fenced(source)
        ):
            await self._record(decision, entry, state="rejected", reason="queue_source_obsolete")
            return
        if self._receipt_for(receipts, decision.decision_id, "queued") is None:
            await self._record(decision, entry, state="queued", reason="waiting_for_boundary")
        # Status transport failure leaves the durable queue waiting; it never means idle.
        active = await self._active_tasks(entry.session_id, entry.epoch)
        if decision.target_task_id is not None:
            task = await self._task_by_id(decision.target_task_id)
            if task is None:
                await self._record(decision, entry, state="rejected", reason="unknown_target")
                return
            if (getattr(task, "session_id", None), getattr(task, "epoch", None)) != (
                entry.session_id,
                entry.epoch,
            ):
                await self._record(
                    decision, entry, state="rejected", reason="target_session_changed"
                )
                return
            if self._task_state_value(task) == "cancelled":
                await self._record(decision, entry, state="rejected", reason="target_cancelled")
                return
            if self._task_state_value(task) not in {"succeeded", "failed", "cancelled"}:
                if (
                    decision.expected_objective_revision is not None
                    and getattr(task, "objective_revision", None)
                    != decision.expected_objective_revision
                ):
                    await self._record(decision, entry, state="rejected", reason="stale_revision")
                    return
                if self._receipt_for(receipts, decision.decision_id, "queued") is None:
                    await self._record(decision, entry, state="queued", reason="waiting_for_target")
                return
            # Target is terminal: revalidate the revision binding before submitting.
            if (
                decision.expected_objective_revision is not None
                and getattr(task, "objective_revision", None)
                != decision.expected_objective_revision
            ):
                await self._record(decision, entry, state="rejected", reason="stale_revision")
                return
            if active:
                return
            fresh = await self._resolve_source(decision)
            if fresh is None or not self._source_matches(decision, fresh, entry):
                await self._record(
                    decision, entry, state="rejected", reason="source_changed_while_queued"
                )
                return
            if self._receipt_for(receipts, decision.decision_id, "queued") is None:
                await self._record(decision, entry, state="queued", reason="target_done_submit")
            await self._submit_for_queue(decision, fresh, entry)
            return
        if active:
            if self._receipt_for(receipts, decision.decision_id, "queued") is None:
                await self._record(decision, entry, state="queued", reason="waiting_for_idle")
            return
        fresh = await self._resolve_source(decision)
        if fresh is None or not self._source_matches(decision, fresh, entry):
            await self._record(
                decision, entry, state="rejected", reason="source_changed_while_queued"
            )
            return
        if self._receipt_for(receipts, decision.decision_id, "queued") is None:
            await self._record(decision, entry, state="queued", reason="idle_submit")
        await self._submit_for_queue(decision, fresh, entry)

    async def _drain_queues(self, session_id: str, queued=None) -> None:
        if queued is None:
            queued = await self.journal.window_dispatches(
                session_id=session_id, pending_only=True, limit=MAX_QUEUED_DRAIN
            )
        for receipt in queued:
            try:
                decided = await self.journal.entry(receipt.causes[0] if receipt.causes else "")
            except Exception:
                continue
            try:
                decision = self._decision(decided)
            except ValueError:
                continue
            if decision is None:
                continue
            if not self.enabled:
                await self._record(decision, decided, state="not_applied", reason="agent_disabled")
                continue
            source = await self._resolve_source(decision)
            if source is None or not self._source_matches(decision, source, decided):
                await self._record(
                    decision, decided, state="rejected", reason="source_changed_while_queued"
                )
                continue
            fresh_receipts = await self._receipts(session_id, decision.decision_id)
            if self._terminal_for(fresh_receipts, decision.decision_id) is not None:
                continue
            await self._maybe_drain_queue(decision, source, decided, fresh_receipts)

    async def _drain_all(self) -> None:
        try:
            receipts = await self.journal.window_dispatches(
                after=self.queue_after, limit=MAX_QUEUED_DRAIN, pending_only=True
            )
            if not receipts and self.queue_after:
                receipts = await self.journal.window_dispatches(
                    after=0, limit=MAX_QUEUED_DRAIN, pending_only=True
                )
        except Exception:
            return
        sessions: list[str] = []
        for entry in receipts:
            payload = entry.payload if isinstance(entry.payload, dict) else {}
            if payload.get("state") != "queued":
                continue
            if entry.session_id not in sessions:
                sessions.append(entry.session_id)
        selected = sessions[:8]
        # Advance only through the processed prefix. A ninth waiting session
        # must not be skipped forever behind eight busy sessions.
        prefix = []
        for receipt in receipts:
            if receipt.session_id not in selected:
                break
            prefix.append(receipt)
        self.queue_after = prefix[-1].sequence if prefix else 0
        for session_id in selected:
            try:
                await self._drain_queues(
                    session_id, [e for e in prefix if e.session_id == session_id]
                )
            except Exception as exc:
                self.last_error = type(exc).__name__

    async def process(self, entry: JournalEntry):
        if entry.origin != "decisions":
            return None
        try:
            decision = self._decision(entry)
        except ValueError as exc:
            self.last_error = type(exc).__name__
            return None
        if decision is None:
            return None
        if not self.enabled and self.external_agent is None:
            await self._record(decision, entry, state="not_applied", reason="agent_disabled")
            return None
        try:
            session = await self.journal.session(entry.session_id)
        except Exception as exc:
            self.last_error = type(exc).__name__
            return None
        if session.epoch != entry.epoch:
            await self._record(decision, entry, state="rejected", reason="stale_epoch")
            return None
        source = await self._resolve_source(decision)
        if source is None or not self._source_matches(decision, source, entry):
            await self._record(decision, entry, state="rejected", reason="stale_or_unknown_source")
            return None
        if await self._superseded_by_newer_text(source):
            await self._record(
                decision, entry, state="rejected", reason="superseded_by_newer_window"
            )
            return None
        receipts = await self._receipts(entry.session_id, decision.decision_id)
        if self._terminal_for(receipts, decision.decision_id) is not None:
            return None
        if decision.agent_route == "IGNORE_FOR_IMMEDIATE_ROUTING":
            return None
        if await self._interrupt_fenced(source):
            await self._record(decision, entry, state="rejected", reason="later_interrupt")
            return None
        if await self._duplicate_applied(decision, source, entry):
            await self._record(decision, entry, state="rejected", reason="duplicate_suppressed")
            return None
        if self.external_agent is not None:
            target = self.external_agent.routing_target(source)
            key = _stable_key(decision.decision_id, decision.agent_route)
            if decision.agent_route == "QUEUE_UNTIL_TASK_DONE" and not decision.target_task_id:
                receipt = await self.external_agent.dispatch(
                    target,
                    source,
                    entry,
                    key=key,
                    event_ids=[source.event_id],
                    instruction=source.payload.get("text", ""),
                    accepted_state="applied",
                )
            elif decision.agent_route == "INTERRUPT_CURRENT_TASK":
                receipt = await self.external_agent.dispatch_interrupt(
                    target,
                    source,
                    entry,
                    key=key,
                    event_ids=[source.event_id],
                    task_id=decision.target_task_id,
                    revision=decision.expected_objective_revision,
                    accepted_state="applied",
                )
            else:
                receipt = {
                    "state": "not_applied",
                    "reason": "external_agent_unsupported",
                    "executor": "pi",
                }
            await self._record(decision, entry, **receipt)
            return decision
        try:
            if decision.agent_route == "STEER_CURRENT_TASK":
                await self._dispatch_steer(decision, source, entry)
            elif decision.agent_route == "INTERRUPT_CURRENT_TASK":
                await self._dispatch_interrupt(decision, source, entry)
            else:
                await self._maybe_drain_queue(decision, source, entry, receipts)
        except Exception as exc:
            self.last_error = type(exc).__name__
        try:
            await self._drain_queues(entry.session_id)
        except Exception as exc:
            self.last_error = type(exc).__name__
        return decision

    async def tick(self) -> int:
        cursor = await self.journal.cursor(self.consumer)
        entries = await self.journal.read(after=cursor, limit=READ_LIMIT)
        for entry in entries:
            try:
                await self.process(entry)
            except Exception as exc:
                self.last_error = type(exc).__name__
            try:
                await self.journal.acknowledge(self.consumer, entry.sequence)
            except ValueError as exc:
                self.last_error = type(exc).__name__
                break
        else:
            if entries:
                pass
        # Drain persisted queues even when no new decisions arrived, so a
        # reopened dispatcher resumes waiting work in order.
        try:
            await self._drain_all()
        except Exception as exc:
            self.last_error = type(exc).__name__
        return len(entries)

    async def run(self) -> None:
        self.running = True
        try:
            while self.running:
                try:
                    count = await self.tick()
                    if not self.enabled:
                        self.last_error = None
                    if not count:
                        await asyncio.sleep(0.05)
                except (asyncio.CancelledError, KeyboardInterrupt):
                    raise
                except Exception as exc:
                    self.last_error = type(exc).__name__
                    await asyncio.sleep(1)
        finally:
            self.running = False
