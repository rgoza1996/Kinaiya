"""Ordered speech turns (#744) through the real journal, Converse and Decisions.

Models and the Agent executor are synthetic. These checks prove order, single
handoff and failure behaviour, not how well a model judges.
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from packages.contracts.client import JournalClient
from packages.contracts.models import SessionRequest, SpeechWindow, Task
from packages.providers.text import ProviderError, ProviderRefusal, ScriptedProvider
from services.common.auth import Auth
from services.converse.runtime import ConverseRuntime
from services.converse.windows import WindowConverseController
from services.decisions.speech_worker import SpeechTurnWorker
from services.decisions.window_routing import WindowAgentDispatcher, WindowClassifier
from services.session.api import create_app
from services.session.store import LocalJournal, Store

RESPOND = "RESPOND_WITHOUT_INTERRUPTING_USER"
NONE = "IGNORE_FOR_IMMEDIATE_ROUTING"
QUEUE = "QUEUE_UNTIL_TASK_DONE"
TEXT = "Please research public weather data."


class Agent:
    def __init__(self):
        self.tasks, self.calls = [], []

    async def status(self):
        return list(self.tasks)

    def running(self, session, text="Public task"):
        task = Task(
            session_id=session.session_id,
            thread_id=session.thread_id,
            epoch=session.epoch,
            objective=text,
            idempotency_key="public-task",
            source_event_ids=[],
        )
        task.state = "running"
        self.tasks.append(task)
        return task

    async def submit(self, request, *, actor):
        self.calls.append(("submit", request.objective))
        task = Task(
            session_id=request.session_id,
            thread_id=request.thread_id,
            epoch=request.epoch,
            objective=request.objective,
            idempotency_key=request.idempotency_key,
            source_event_ids=request.source_event_ids,
        )
        self.tasks.append(task)
        return task

    async def interrupt(self, task_id, request, *, actor):
        self.calls.append(("interrupt", task_id))
        task = next(t for t in self.tasks if t.task_id == task_id)
        task.state = "cancelled"
        return task


class Model(ScriptedProvider):
    """A Decisions model answering from a script; keeps each request it saw."""

    def __init__(self, *answers):
        super().__init__([])
        self.answers, self.requests = list(answers), []

    async def complete(self, messages):
        self.requests.append(json.loads(messages[1]["content"]))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        conversation, route, *target = answer
        return json.dumps(
            {"conversation": conversation, "agent_route": route, "reason_code": "scripted"}
            | (
                {
                    "target_task_id": target[0].task_id,
                    "expected_objective_revision": target[0].objective_revision,
                }
                if target
                else {}
            )
        )


class Speaker(ScriptedProvider):
    def __init__(self, reply="A public reply.", *, gate=None, error=None):
        super().__init__([reply])
        self.reply, self.gate, self.error, self.calls = reply, gate, error, 0

    async def stream(self, messages):
        self.calls += 1
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        yield self.reply


class Flow:
    def __init__(self, path, model, speaker, *, http=False, **options):
        self.store = Store(path)
        self.session = self.store.create_session(SessionRequest(channel="converse"))
        self.model, self.speaker, self.agent = model, speaker, Agent()
        self.clients = []
        self.converse = WindowConverseController(
            ConverseRuntime(LocalJournal(self.store, "converse"), speaker)
        )
        decisions = self.decisions_journal(http)
        self.worker = SpeechTurnWorker(
            decisions, self.agent, WindowClassifier(model), reply_timeout=0.3, **options
        )
        self.dispatcher = WindowAgentDispatcher(
            decisions, self.agent, enabled=options.get("agent_enabled", True)
        )

    def decisions_journal(self, http):
        if not http:
            return LocalJournal(self.store, "decisions")
        tokens = {role: role[0] * 32 for role in ("owner", "converse", "decisions", "agent")}
        client = JournalClient("http://testserver", tokens["decisions"])
        client.http = httpx.AsyncClient(
            transport=httpx.ASGITransport(create_app(self.store, Auth(tokens))),
            base_url="http://testserver",
            headers={"Authorization": "Bearer " + tokens["decisions"]},
        )
        self.clients.append(client)
        return client

    async def say(self, text=TEXT, utterance="one", index=0, speaking=False):
        s = self.session
        return await self.converse.ingest(
            SpeechWindow(
                session_id=s.session_id,
                thread_id=s.thread_id,
                epoch=s.epoch,
                utterance_id=utterance,
                window_index=index,
                text=text,
                start_ms=0,
                end_ms=1000,
                user_speaking=speaking,
                content_scope="public_synthetic",
            )
        )

    async def step(self, count=1):
        for _ in range(count):
            await self.worker.tick()
            await self.converse.tick()
            await self.dispatcher.tick()
            await asyncio.sleep(0.01)

    async def until(self, kind, count=1):
        for _ in range(200):
            await self.step()
            if len(self.records(kind)) >= count:
                await self.step(3)
                return self.records(kind)
        seen = [(e.kind, e.payload.get("reason_code")) for e in self.all()]
        pytest.fail(f"No {kind}: {self.converse.last_error} {self.worker.last_error} {seen}")

    def all(self):
        return self.store.read(session_id=self.session.session_id, limit=200)

    def records(self, kind):
        return [e for e in self.all() if e.kind == kind]

    async def close(self):
        await self.worker.close()
        await self.converse.close()
        for client in self.clients:
            await client.http.aclose()
        self.store.close()


@pytest.fixture
async def flows(tmp_path):
    made = []

    def make(*answers, speaker=None, **options):
        made.append(
            Flow(tmp_path / f"{len(made)}.sqlite", Model(*answers), speaker or Speaker(), **options)
        )
        return made[-1]

    yield make
    for flow in made:
        await flow.close()


@pytest.mark.parametrize("http", [False, True])
async def test_reply_is_generated_before_agent_work_is_decided(flows, http):
    # Step one also says "queue"; only the answer given after the reply counts.
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE), http=http)
    await flow.say()
    [routed] = await flow.until("routing.speech_routed")
    order = [
        "conversation.window",
        "routing.speech_directed",
        "conversation.converse",
        "converse.speech_result",
        "routing.speech_routed",
        "routing.window_dispatch",
    ]
    kinds = [e.kind for e in flow.all() if e.kind in order]
    assert list(dict.fromkeys(kinds)) == order
    assert routed.payload["converse"] == "generated"
    assert flow.agent.calls == [("submit", TEXT)]  # The user's words, never the reply.
    first, second = flow.model.requests
    assert first["context"] == []
    assert second["context"] == [
        {"kind": "conversation.converse.reply_to_latest", "text": "A public reply."}
    ]
    assert not flow.records("routing.window_decided")


async def test_agent_work_waits_for_generation_not_playback(flows):
    gate = asyncio.Event()
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE), speaker=Speaker(gate=gate))
    flow.worker.reply_timeout = 30
    await flow.say()
    await flow.until("routing.speech_directed")
    await flow.step(20)
    assert flow.speaker.calls == 1 and not flow.agent.calls
    gate.set()
    await flow.until("routing.speech_routed")
    assert flow.agent.calls == [("submit", TEXT)]
    assert not flow.records("delivery.updated")  # Nothing was ever played.
    await flow.step(20)
    assert len(flow.agent.calls) == 1


async def test_ignored_speech_skips_converse_and_needs_one_model_call(flows):
    flow = flows(("IGNORE", QUEUE))
    await flow.say()
    [routed] = await flow.until("routing.speech_routed")
    assert routed.payload["converse"] == "not_requested"
    assert flow.speaker.calls == 0 and flow.agent.calls == [("submit", TEXT)]
    assert len(flow.model.requests) == 1


async def test_waiting_keeps_converse_and_agent_idle_until_the_turn_finishes(flows):
    flow = flows(("WAIT_FOR_NEXT_WINDOW", QUEUE), (RESPOND, NONE), (RESPOND, QUEUE))
    await flow.say("Please research")
    await flow.until("routing.speech_directed")
    await flow.step(20)
    assert flow.speaker.calls == 0 and not flow.agent.calls
    await flow.say(TEXT, index=1)
    await flow.until("routing.speech_routed")
    assert flow.speaker.calls == 1 and flow.agent.calls == [("submit", TEXT)]


async def test_a_clear_stop_does_not_wait_for_the_reply(flows):
    gate = asyncio.Event()
    flow = flows(speaker=Speaker(gate=gate))
    flow.worker.reply_timeout = 30
    task = flow.agent.running(flow.session)
    flow.model.answers = [
        (RESPOND, "INTERRUPT_CURRENT_TASK", task),
        (RESPOND, QUEUE),
    ]
    await flow.say("Stop that and check rainfall instead.")
    await flow.until("routing.window_dispatch")
    assert flow.agent.calls == [("interrupt", task.task_id)]
    gate.set()
    await flow.until("routing.speech_routed")
    await flow.step(5)
    assert flow.agent.calls[1:] == [("submit", "Stop that and check rainfall instead.")]


async def test_the_second_step_does_not_repeat_an_urgent_stop(flows):
    flow = flows()
    task = flow.agent.running(flow.session)
    stop = ("IGNORE", "INTERRUPT_CURRENT_TASK", task)
    flow.model.answers = [stop, stop]
    await flow.say("Stop that.")
    [routed] = await flow.until("routing.speech_routed")
    assert routed.payload["agent_route"] == NONE
    assert flow.agent.calls == [("interrupt", task.task_id)]


async def test_failed_reply_still_routes_and_says_so(flows):
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE), speaker=Speaker(error=ProviderError("public")))
    await flow.say()
    [routed] = await flow.until("routing.speech_routed")
    assert routed.payload["converse"] == "failed"
    assert flow.agent.calls == [("submit", TEXT)]


async def test_converse_off_skips_and_a_silent_converse_times_out(flows):
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE))
    flow.converse.runtime.enabled = False
    await flow.say()
    [routed] = await flow.until("routing.speech_routed")
    assert routed.payload["converse"] == "skipped"
    stuck = flows((RESPOND, QUEUE), (RESPOND, QUEUE), speaker=Speaker(gate=asyncio.Event()))
    await stuck.say()
    [routed] = await stuck.until("routing.speech_routed")
    assert routed.payload["converse"] == "not_observed"
    assert stuck.agent.calls == [("submit", TEXT)]


async def test_unavailable_decisions_is_visible_and_nothing_bypasses_it(flows):
    flow = flows(ProviderRefusal("public refusal"))
    await flow.say()
    [refusal] = await flow.until("routing.speech_refused")
    assert refusal.payload["stage"] == "directive"
    await flow.step(10)
    assert flow.speaker.calls == 0 and not flow.agent.calls
    assert len(flow.model.requests) == 1
    assert flow.records("routing.window_status")[-1].payload["phase"] == "error"


async def test_failed_second_step_keeps_the_reply_and_retries_once(flows):
    flow = flows((RESPOND, QUEUE), ProviderError("public"), ProviderError("public"))
    await flow.say()
    [refusal] = await flow.until("routing.speech_refused")
    assert refusal.payload["stage"] == "agent"
    assert refusal.payload["reason_code"] == "provider_unavailable"
    assert flow.speaker.calls == 1 and not flow.agent.calls
    assert len(flow.model.requests) == 3


async def test_new_words_replace_an_unrouted_turn(flows):
    gate = asyncio.Event()
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE), (RESPOND, QUEUE), speaker=Speaker(gate=gate))
    flow.worker.reply_timeout = 30
    await flow.say("Research weather.")
    await flow.until("routing.speech_directed")
    await flow.say("Research weather in Nevada.", index=1)
    gate.set()
    await flow.until("routing.speech_routed")
    assert flow.agent.calls == [("submit", "Research weather in Nevada.")]
    assert [e.payload["reason_code"] for e in flow.records("routing.speech_refused")] == [
        "superseded_by_newer_speech"
    ]


async def test_repeated_windows_of_the_same_words_hand_off_once(flows):
    flow = flows(*[(RESPOND, QUEUE)] * 6)
    await flow.say()
    await flow.until("routing.speech_routed")
    await flow.say(index=1)
    await flow.until("routing.speech_refused")
    assert flow.speaker.calls == 1 and flow.agent.calls == [("submit", TEXT)]


async def test_restart_between_the_steps_continues_without_replaying(flows):
    flow = flows((RESPOND, QUEUE), (RESPOND, QUEUE))
    await flow.say()
    for _ in range(200):
        await flow.worker.tick()
        if flow.records("routing.speech_directed"):
            break
        await asyncio.sleep(0.01)
    await flow.worker.close()
    flow.worker = SpeechTurnWorker(
        flow.worker.journal, flow.agent, WindowClassifier(flow.model), reply_timeout=0.3
    )
    await flow.until("routing.speech_routed")
    assert len(flow.records("routing.speech_directed")) == 1
    assert flow.speaker.calls == 1 and flow.agent.calls == [("submit", TEXT)]


async def test_agent_disabled_needs_no_second_model_call(flows):
    flow = flows((RESPOND, QUEUE), agent_enabled=False)
    await flow.say()
    [routed] = await flow.until("routing.speech_routed")
    assert routed.payload["reason_code"] == "agent_disabled"
    assert len(flow.model.requests) == 1 and not flow.agent.calls


async def test_model_prose_never_becomes_a_reason(flows):
    flow = flows((RESPOND, NONE), (RESPOND, NONE))
    original = flow.model.complete

    async def prose(messages):
        return json.dumps(
            json.loads(await original(messages)) | {"reason_code": "The user said a private thing"}
        )

    flow.model.complete = prose
    await flow.say()
    await flow.until("routing.speech_routed")
    assert {
        e.payload["reason_code"] for e in flow.all() if e.kind.startswith("routing.speech")
    } == {"classified"}


def test_external_agent_and_invalid_waits_are_refused():
    classifier = SimpleNamespace(window_contract_version=1)
    with pytest.raises(ValueError, match="external Agent"):
        SpeechTurnWorker(None, None, classifier, agent_enabled=False, external_agent=object())
    for wait in (0, 61, True, "10"):
        with pytest.raises(ValueError, match="reply wait"):
            SpeechTurnWorker(None, None, classifier, reply_timeout=wait)
