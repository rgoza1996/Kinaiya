"""Experimental Converse tools (ADR 0115) through both real reply paths.

Endpoints are synthetic HTTP transports, so request bodies and streamed tool
calls use the adapters' actual wire formats. Model judgement is not tested.
"""

import json
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from packages.contracts.models import (
    AppendRequest,
    ConverseRequest,
    SessionRequest,
    SpeechWindow,
    WindowDecision,
)
from packages.providers.measured_chat import MeasuredChatProvider
from packages.providers.text import (
    CompatibleTextProvider,
    MetaResponsesProvider,
    ScriptedProvider,
)
from services.common.auth import Auth
from services.converse.api import create_app
from services.converse.runtime import ConverseRuntime
from services.converse.tools import ConverseTools, current_time, match_messages
from services.converse.windows import WindowConverseController
from services.session.store import LocalJournal, Store


def sse(*events):
    return "".join(f"data: {event}\n\n" for event in [*map(json.dumps, events), "[DONE]"])


def says(text):
    return sse({"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]})


def asks(*calls, text=None, finish="tool_calls"):
    """Stream each call in fragments, as real servers do."""
    events = [{"choices": [{"delta": {"content": text}}]}] if text else []
    for index, (name, arguments) in enumerate(calls):
        head = {"index": index, "id": f"call-{index}", "type": "function"}
        middle = len(arguments) // 2
        events += [
            {"choices": [{"delta": {"tool_calls": [part]}}]}
            for part in (
                {**head, "function": {"name": name, "arguments": arguments[:middle]}},
                {"index": index, "function": {"arguments": arguments[middle:]}},
            )
        ]
    return sse(*events, {"choices": [{"delta": {}, "finish_reason": finish}]})


class Endpoint:
    def __init__(self, *replies, tokens=100):
        self.replies, self.tokens = list(replies), tokens
        self.requests, self.counted = [], []

    def __call__(self, request):
        body = json.loads(request.content)
        if request.url.path.endswith("input_tokens"):
            self.counted.append(body)
            tokens = self.tokens(body) if callable(self.tokens) else self.tokens
            return httpx.Response(
                200, json={"object": "response.input_tokens", "input_tokens": tokens}
            )
        self.requests.append(body)
        return httpx.Response(200, text=self.replies.pop(0))


def measured(endpoint):
    return MeasuredChatProvider(
        "http://127.0.0.1:9/v1",
        "synthetic",
        context_tokens=4096,
        max_tokens=256,
        transport=httpx.MockTransport(endpoint),
    )


class Chat:
    def __init__(self, path, provider, *, enabled=True, **options):
        self.store = Store(path / "journal.sqlite")
        self.session = self.store.create_session(SessionRequest(channel="converse"))
        self.runtime = ConverseRuntime(
            LocalJournal(self.store, "converse"), provider, context_budgeted=True, **options
        )
        self.runtime.tools = ConverseTools(path / "tools.json")
        self.runtime.tools.setting.set(enabled)

    async def type(self, text, scope="local_only"):
        s = self.session
        return await self.runtime.turn(
            ConverseRequest(
                session_id=s.session_id,
                thread_id=s.thread_id,
                epoch=s.epoch,
                text=text,
                idempotency_key=text,
                content_scope=scope,
            )
        )

    async def say(self, text, scope="local_only"):
        s = self.session
        controller = WindowConverseController(self.runtime)
        source = await controller.ingest(
            SpeechWindow(
                session_id=s.session_id,
                thread_id=s.thread_id,
                epoch=s.epoch,
                utterance_id="one",
                window_index=0,
                text=text,
                start_ms=0,
                end_ms=1000,
                user_speaking=False,
                content_scope=scope,
            )
        )
        decision = WindowDecision(
            source_event_id=source.event_id,
            source_sequence=source.sequence,
            source_revision=1,
            conversation="RESPOND_WITHOUT_INTERRUPTING_USER",
            agent_route="IGNORE_FOR_IMMEDIATE_ROUTING",
        )
        entry = self.store.append(
            AppendRequest(
                session_id=s.session_id,
                thread_id=s.thread_id,
                epoch=s.epoch,
                kind="routing.window_decided",
                payload=decision.model_dump(mode="json"),
                causes=[source.event_id],
                idempotency_key="decision",
            ),
            "decisions",
        )
        await controller.process(entry)
        await controller.pending[s.session_id].task
        await controller.close()

    def records(self, kind):
        return [e.payload for e in self.store.read(kinds=[kind])]

    def heard(self):
        return " ".join(p["text"] for p in self.records("conversation.converse"))


@pytest.fixture
def chat(tmp_path):
    made = []

    def make(provider, **options):
        path = tmp_path / str(len(made))
        path.mkdir()
        made.append(Chat(path, provider, **options))
        return made[-1]

    yield make
    for item in made:
        item.store.close()


@pytest.mark.parametrize("spoken", [False, True])
async def test_a_reply_can_use_a_tool_and_only_speaks_text(chat, spoken):
    endpoint = Endpoint(
        asks(("get_current_time", '{"timezone": "Asia/Tokyo"}'), text="Let me check."),
        says("It is morning in Tokyo."),
    )
    c = chat(measured(endpoint))
    await (c.say if spoken else c.type)("What time is it in Tokyo?")
    assert c.heard() == "Let me check. It is morning in Tokyo."
    first, second = endpoint.requests
    assert [t["function"]["name"] for t in first["tools"]] == [
        "get_current_time",
        "search_conversation",
    ]
    call, result = second["messages"][-2:]
    assert call["tool_calls"][0]["function"]["name"] == "get_current_time"
    assert result["tool_call_id"] == call["tool_calls"][0]["id"]
    assert json.loads(result["content"])["utc_offset"] == "+0900"
    # Every request, tool definitions and results included, was counted exactly.
    assert first in endpoint.counted and second in endpoint.counted
    assert c.records("converse.tool_call") == [
        {
            "source_event_id": c.records("converse.tool_call")[0]["source_event_id"],
            "tool": "get_current_time",
            "outcome": "completed",
        }
    ]


@pytest.mark.parametrize("spoken", [False, True])
async def test_off_sends_the_original_request_and_still_refuses_tool_output(chat, spoken):
    endpoint = Endpoint(asks(("get_current_time", "{}")))
    c = chat(measured(endpoint), enabled=False)
    await (c.say if spoken else c.type)("What time is it?")
    assert "tools" not in endpoint.requests[0] and "tool_choice" not in endpoint.requests[0]
    assert len(endpoint.requests) == 1
    assert c.heard() == "" and not c.records("converse.tool_call")


async def test_search_finds_earlier_words_and_keeps_their_scope(chat):
    endpoint = Endpoint(
        says("Noted."),
        asks(("search_conversation", '{"query": "locker combination"}')),
        says("You said seven."),
    )
    c = chat(measured(endpoint))
    await c.type("My locker number is seven.", "local_only")
    await c.type("What was my locker number?", "public_synthetic")
    found = json.loads(endpoint.requests[-1]["messages"][-1]["content"])["matches"]
    assert found == [{"speaker": "user", "text": "My locker number is seven."}]
    assert c.records("conversation.converse")[-1]["content_scope"] == "local_only"


async def test_search_never_reveals_private_words_to_a_cloud_model(chat):
    endpoint = Endpoint(
        asks(("search_conversation", '{"query": "locker"}')), says("I cannot see it.")
    )
    c = chat(
        CompatibleTextProvider(
            "https://example.invalid/v1",
            "synthetic",
            allow_cloud=True,
            transport=httpx.MockTransport(endpoint),
        )
    )
    c.runtime.context_budgeted = False
    s = c.session
    c.store.append(
        AppendRequest(
            session_id=s.session_id,
            thread_id=s.thread_id,
            epoch=s.epoch,
            kind="conversation.user",
            payload={"text": "My locker is private.", "final": True, "revision": 1},
            idempotency_key="private",
        ),
        "owner",
    )
    await c.type("What did I say about my locker?", "public_synthetic")
    assert json.loads(endpoint.requests[-1]["messages"][-1]["content"]) == {"matches": []}
    assert "private" not in json.dumps(endpoint.requests)


@pytest.mark.parametrize(
    "call",
    [
        ("shell", '{"command": "ls"}'),
        ("get_current_time", "not json"),
        ("get_current_time", "[]"),
        ("get_current_time", '{"timezone": "../../etc/passwd"}'),
        ("get_current_time", '{"timezone": 5}'),
        ("get_current_time", '{"other": 1}'),
        ("search_conversation", "{}"),
        ("search_conversation", '{"query": " "}'),
        ("search_conversation", json.dumps({"query": "a" * 201})),
    ],
)
async def test_bad_requests_are_refused_and_the_model_can_still_answer(chat, call):
    endpoint = Endpoint(asks(call), says("I cannot do that."))
    c = chat(measured(endpoint))
    await c.type("Try something.")
    assert "error" in json.loads(endpoint.requests[-1]["messages"][-1]["content"])
    [record] = c.records("converse.tool_call")
    assert record["outcome"] == "refused"
    assert record["tool"] == (call[0] if call[0] != "shell" else "unknown")
    assert c.heard() == "I cannot do that."


async def test_a_model_that_only_asks_for_tools_is_stopped(chat):
    endpoint = Endpoint(*[asks(("get_current_time", "{}"))] * 4)
    c = chat(measured(endpoint))
    result = await c.type("Loop forever.")
    assert [body["tool_choice"] for body in endpoint.requests] == ["auto", "auto", "none"]
    assert result["events"][-1] == {"type": "error", "error": "ProviderRefusal"}
    assert len(c.records("converse.tool_call")) == 2


async def test_tool_results_that_do_not_fit_are_not_sent(chat):
    endpoint = Endpoint(
        asks(("get_current_time", "{}")),
        tokens=lambda body: 4000 if body["messages"][-1]["role"] == "tool" else 100,
    )
    c = chat(measured(endpoint))
    result = await c.type("What time is it?")
    assert len(endpoint.requests) == 1
    assert result["events"][-1] == {"type": "error", "error": "ContextBudgetOverflow"}


async def test_turning_converse_off_stops_the_tool_loop(chat):
    endpoint = Endpoint(asks(("get_current_time", "{}")), says("Too late."))
    c = chat(measured(endpoint))
    original = c.runtime.journal.append

    async def append(request):
        if request.kind == "converse.tool_call":
            c.runtime.enabled = False
        return await original(request)

    c.runtime.journal.append = append
    await c.type("What time is it?")
    assert len(endpoint.requests) == 1 and c.heard() == ""


async def test_models_without_tool_support_reply_as_before(chat):
    provider = ScriptedProvider(["Plain reply."])
    c = chat(provider)
    c.runtime.context_budgeted = False
    await c.type("Hello")
    assert c.heard() == "Plain reply."


async def test_meta_uses_responses_items_for_the_same_tools(chat):
    def event(kind, **fields):
        return "data: " + json.dumps({"type": kind, **fields}) + "\n\n"

    call = {
        "type": "function_call",
        "call_id": "c1",
        "name": "get_current_time",
        "arguments": '{"timezone": "UTC"}',
    }
    endpoint = Endpoint(
        event("response.output_text.delta", delta="One moment.")
        + event("response.output_item.done", item=call)
        + event("response.completed"),
        event("response.output_text.delta", delta="It is noon.") + event("response.completed"),
    )
    c = chat(
        MetaResponsesProvider(
            api_key="synthetic",
            allow_cloud=True,
            context_tokens=8192,
            max_tokens=256,
            transport=httpx.MockTransport(endpoint),
        )
    )
    await c.type("What time is it?", "public_synthetic")
    assert c.heard() == "One moment. It is noon."
    first, second = endpoint.requests
    assert first["tools"][0]["name"] == "get_current_time"
    assert second["input"][-3:-1] == [{"role": "assistant", "content": "One moment."}, call]
    assert second["input"][-1]["type"] == "function_call_output"
    assert first in endpoint.counted and second in endpoint.counted


def test_time_and_matching_are_deterministic():
    now = datetime(2026, 7, 4, 19, 30, tzinfo=UTC)
    assert current_time({"timezone": "America/Los_Angeles"}, now=now).content == {
        "local_time": "2026-07-04 12:30",
        "weekday": "Saturday",
        "time_zone": "PDT",
        "utc_offset": "-0700",
    }
    rows = [{"role": "user", "content": f"cat {i} " + "x" * 400} for i in range(9)]
    rows += [{"role": "assistant", "content": "cat and dog"}, {"role": "system", "content": "cat"}]
    found = match_messages(rows, "Cat DOG")
    assert len(found) == 5 and found[-1] == {"speaker": "you", "text": "cat and dog"}
    assert all(len(row["text"]) <= 302 for row in found)


def test_owner_switch_is_off_by_default_durable_and_owner_only(tmp_path):
    store = Store(tmp_path / "j.sqlite")
    tokens = {role: role[0] * 32 for role in ("owner", "converse", "decisions", "agent")}
    path = tmp_path / "private" / "tools.json"

    def client(role="owner", provider=None):
        runtime = ConverseRuntime(LocalJournal(store, "converse"), provider or measured(Endpoint()))
        runtime.tools = ConverseTools(path)
        return TestClient(
            create_app(runtime, Auth(tokens)), headers={"Authorization": "Bearer " + tokens[role]}
        ), runtime

    url = "/v1/converse/options/tools"
    owner, runtime = client()
    first = owner.get(url).json()
    assert first["enabled"] is False and first["model_supported"] is True
    saved = owner.post(url, json={"enabled": True, "expected_revision": first["revision"]})
    assert saved.json()["enabled"] is True and runtime.tools.enabled()
    stale = owner.post(url, json={"enabled": False, "expected_revision": first["revision"]})
    assert stale.status_code == 409
    for bad in ({"enabled": 1, "expected_revision": 1}, {"enabled": True}, {}):
        assert owner.post(url, json=bad).status_code == 422
    assert client("agent")[0].get(url).status_code == 403
    assert client(provider=ScriptedProvider([]))[0].get(url).json()["model_supported"] is False
    assert client()[0].get(url).json()["enabled"] is True  # Survives a restart.
    path.write_text("{}")
    assert not runtime.tools.enabled()  # A damaged choice is not consent.
    assert owner.get(url).status_code == 503
    runtime.tools = None
    assert owner.get(url).status_code == 503
    store.close()
