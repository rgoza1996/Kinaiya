"""OpenRouter as a Converse text model (ADR 0116), over synthetic HTTP."""

import json
from types import SimpleNamespace

import httpx
import pytest

from packages.providers.openrouter_chat import OpenRouterTextProvider, is_openrouter_origin
from packages.providers.prompt_budget import PromptCountUnavailable, endpoint_checks_context
from packages.providers.text import CompatibleTextProvider, ProviderError
from services.converse.model_settings import ConverseModelSettings
from services.launcher import provider as host_provider
from services.resources.providers import ResourceBoundProvider
from services.settings.provider_factory import inspect_recipe, open_recipe
from tests.integration.test_converse_tools import asks, says, sse
from tests.integration.test_converse_tools import chat as chat
from tests.unit.test_measured_chat_binding import binding as binding_of
from tests.unit.test_measured_chat_binding import catalog as catalog
from tests.unit.test_measured_chat_binding import change

ORIGIN = "https://openrouter.ai/api/v1"
KEY = "synthetic-openrouter-key"
NO_COMPRESSION = [{"id": "context-compression", "enabled": False}]


class OpenRouter:
    def __init__(self, *replies):
        self.replies, self.requests = list(replies), []

    def __call__(self, request):
        assert str(request.url) == ORIGIN + "/chat/completions"
        assert request.headers["authorization"] == "Bearer " + KEY
        self.requests.append(json.loads(request.content))
        reply = self.replies.pop(0)
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, text=reply)


def model(endpoint, **options):
    return OpenRouterTextProvider(
        ORIGIN,
        "synthetic/model",
        api_key=KEY,
        allow_cloud=True,
        transport=httpx.MockTransport(endpoint),
        **options,
    )


async def events(chat, text):
    s = chat.session
    from packages.contracts.models import ConverseRequest

    request = ConverseRequest(
        session_id=s.session_id,
        thread_id=s.thread_id,
        epoch=s.epoch,
        text=text,
        idempotency_key=text,
        content_scope="public_synthetic",
    )
    return [event async for event in chat.runtime.events(request)]


async def test_typed_turns_send_the_whole_history_uncompressed(chat):
    endpoint = OpenRouter(*[says(f"Reply {n}.") for n in range(30)])
    c = chat(model(endpoint), enabled=False)
    for n in range(30):
        result = await c.type(f"Message {n}", scope="public_synthetic")
        assert result["text"] == f"Reply {n}."
    said = [m["content"] for m in endpoint.requests[-1]["messages"] if m["role"] == "user"]
    assert said == [f"Message {n}" for n in range(30)]
    assert all(r["plugins"] == NO_COMPRESSION for r in endpoint.requests)
    assert all("models" not in r and "tools" not in r for r in endpoint.requests)


async def test_spoken_turns_use_the_same_connection(chat):
    endpoint = OpenRouter(says("Hello there."))
    c = chat(model(endpoint), enabled=False)
    await c.say("Hi", scope="public_synthetic")
    assert c.heard() == "Hello there."
    assert endpoint.requests[0]["plugins"] == NO_COMPRESSION


async def test_a_private_message_never_reaches_openrouter(chat):
    endpoint = OpenRouter(says("Never."))
    c = chat(model(endpoint), enabled=False)
    with pytest.raises((ValueError, RuntimeError)):
        await c.type("Private words", scope="local_only")
    assert endpoint.requests == []


async def test_earlier_private_words_are_left_out_of_a_cloud_request(chat):
    endpoint = OpenRouter(says("Public reply."))
    c = chat(model(endpoint), enabled=False)
    from packages.contracts.models import AppendRequest

    s = c.session
    c.store.append(
        AppendRequest(
            session_id=s.session_id,
            thread_id=s.thread_id,
            epoch=s.epoch,
            kind="conversation.user",
            payload={"text": "Secret locker seven", "final": True, "content_scope": "local_only"},
            idempotency_key="private",
        ),
        "converse",
    )
    await c.type("Hello", scope="public_synthetic")
    assert "locker" not in json.dumps(endpoint.requests)


async def test_tools_work_and_every_round_stays_uncompressed(chat):
    endpoint = OpenRouter(asks(("get_current_time", '{"timezone":"Asia/Tokyo"}')), says("Morning."))
    c = chat(model(endpoint))
    assert (await c.type("Time in Tokyo?", scope="public_synthetic"))["text"] == "Morning."
    assert len(endpoint.requests) == 2
    assert all(r["tools"] and r["plugins"] == NO_COMPRESSION for r in endpoint.requests)


@pytest.mark.parametrize(
    ("status", "body", "name"),
    [
        (
            400,
            {"error": {"message": "This endpoint's maximum context length is 8192 tokens. SECRET"}},
            "OpenRouterConversationTooLong",
        ),
        (400, {"error": {"code": "context_length_exceeded"}}, "OpenRouterConversationTooLong"),
        (400, {"error": {"message": "Reasoning is mandatory. SECRET"}}, "OpenRouterError"),
        (401, {}, "OpenRouterKeyRejected"),
        (402, {}, "OpenRouterCreditsRequired"),
        (404, {}, "OpenRouterModelUnavailable"),
        (413, {}, "OpenRouterConversationTooLong"),
        (429, {}, "OpenRouterRateLimited"),
        (503, {}, "OpenRouterError"),
    ],
)
async def test_refusals_are_named_without_repeating_the_response(chat, status, body, name):
    endpoint = OpenRouter(httpx.Response(status, json=body))
    c = chat(model(endpoint), enabled=False)
    seen = await events(c, "Hello")
    assert seen[-1] == {"type": "error", "error": name}
    assert "SECRET" not in json.dumps(seen) and len(endpoint.requests) == 1


async def test_an_oversized_error_body_is_read_only_to_its_bound():
    read = []

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self):
            for _ in range(1000):
                read.append(1)
                yield b"x" * 4096

    adapter = model(OpenRouter(httpx.Response(400, stream=Body())))
    with pytest.raises(ProviderError, match="refused the request"):
        [part async for part in adapter.stream([{"role": "user", "content": "Hi"}])]
    assert len(read) <= 5
    await adapter.close()


USAGE = {"prompt_tokens": 9, "completion_tokens": 2, "total_tokens": 11}


@pytest.mark.parametrize(
    "last",
    [
        {"choices": [], "usage": USAGE},
        {
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}],
            "usage": USAGE,
        },
    ],
)
async def test_final_usage_report_is_accepted(last):
    body = ": OPENROUTER PROCESSING\n\n" + sse(
        {"choices": [{"delta": {"content": "Hi."}, "finish_reason": "stop"}]}, last
    )
    adapter = model(OpenRouter(body))
    assert [p async for p in adapter.stream([{"role": "user", "content": "Hi"}])] == ["Hi."]
    await adapter.close()


@pytest.mark.parametrize(
    "last",
    [
        {"choices": [{"index": 0, "delta": {"content": "more"}}], "usage": USAGE},
        {"choices": [{"index": 0, "delta": {"content": ""}}]},
        {"choices": [], "error": {"code": 502, "message": "SECRET"}},
    ],
)
async def test_anything_else_after_the_end_is_refused(last):
    body = sse({"choices": [{"delta": {"content": "Hi."}, "finish_reason": "stop"}]}, last)
    adapter = model(OpenRouter(body))
    with pytest.raises(ProviderError) as caught:
        [p async for p in adapter.stream([{"role": "user", "content": "Hi"}])]
    assert "SECRET" not in str(caught.value)
    await adapter.close()


@pytest.mark.parametrize(
    "url",
    [
        "http://openrouter.ai/api/v1",
        "https://openrouter.ai.example.com/api/v1",
        "https://user@openrouter.ai/api/v1",
        "https://openrouter.ai:8443/api/v1",
        "https://openrouter.ai/api/v2",
        "https://openrouter.ai/api/v1?x=1",
        "https://api.together.xyz/v1",
        None,
    ],
)
def test_only_the_exact_origin_counts(url):
    assert is_openrouter_origin(url) is False
    with pytest.raises(ProviderError):
        OpenRouterTextProvider(url, "m", api_key=KEY, allow_cloud=True)


@pytest.mark.parametrize("options", [{"allow_cloud": False}, {"api_key": ""}])
def test_cloud_access_and_a_key_are_required(options):
    with pytest.raises(ProviderError):
        OpenRouterTextProvider(ORIGIN, "m", **{"api_key": KEY, "allow_cloud": True, **options})


def save(catalog, url=ORIGIN, *, key=True):
    credential = None
    if key:
        saved = change(catalog, "credential_import", "key", credential_id="router-key", key=KEY)
        credential = {"id": "router-key", "generation": saved["generation"]}
    saved = change(
        catalog,
        "profile_upsert",
        "profile",
        profile_id="router",
        label="OpenRouter",
        config={
            "kind": "compatible",
            "base_url": url,
            "model": "synthetic/model",
            "allow_cloud": True,
            "credential": credential,
        },
    )
    return binding_of(saved)


async def test_a_saved_openrouter_endpoint_can_be_chosen_for_converse_only(catalog):
    binding = save(catalog)
    adapter, recipe = open_recipe(catalog, binding, role="converse")
    assert type(adapter) is OpenRouterTextProvider
    assert adapter.http.headers["authorization"] == "Bearer " + KEY
    assert recipe.reasoning == adapter.reasoning_effort == "none"
    assert adapter.info.model_dump() == recipe.info.model_dump() and not adapter.info.local
    await adapter.close()
    with pytest.raises(ValueError, match="cannot measure Agent"):
        inspect_recipe(catalog, binding, role="agent")


def test_other_compatible_endpoints_stay_unavailable(catalog):
    with pytest.raises(ValueError, match="cannot measure Converse"):
        inspect_recipe(catalog, save(catalog, "https://api.example.com/v1"), role="converse")


def test_a_saved_endpoint_needs_a_key(catalog):
    with pytest.raises(ValueError, match="API key"):
        inspect_recipe(catalog, save(catalog, key=False), role="converse")


async def test_model_options_offer_it_and_say_who_checks_the_length(catalog):
    save(catalog)
    host = CompatibleTextProvider("http://127.0.0.1:9/v1", "host")
    settings = ConverseModelSettings(SimpleNamespace(provider=host), catalog)
    (row,) = settings._catalog_profiles()
    assert row["selectable"] is True and "OpenRouter checks" in row["reason"]
    assert "none" in row["reasoning_options"] and "high" in row["reasoning_options"]
    settings.closed = True
    settings._finish_close()
    await host.close()


async def test_host_configuration_uses_it_only_for_converse(monkeypatch):
    monkeypatch.setenv("SYNTHETIC_ROUTER_KEY", KEY)
    profile = {
        "kind": "compatible",
        "base_url": ORIGIN,
        "model": "synthetic/model",
        "allow_cloud": True,
        "api_key_env": "SYNTHETIC_ROUTER_KEY",
    }
    config = {"providers": {"converse": profile, "decisions": profile}}
    converse, decisions = (host_provider(config, role) for role in ("converse", "decisions"))
    assert type(converse) is OpenRouterTextProvider
    assert type(decisions) is CompatibleTextProvider
    await converse.close()
    await decisions.close()


async def test_resource_policy_wrapper_keeps_the_rule_for_converse_only(tmp_path):
    adapter = model(OpenRouter())
    wrapped = ResourceBoundProvider(adapter, tmp_path / "state", "converse")
    assert endpoint_checks_context(wrapped)
    assert not endpoint_checks_context(ResourceBoundProvider(adapter, tmp_path / "s", "agent"))
    plain = CompatibleTextProvider("http://127.0.0.1:9/v1", "plain")
    assert not endpoint_checks_context(ResourceBoundProvider(plain, tmp_path / "s", "converse"))
    with pytest.raises(PromptCountUnavailable):
        await wrapped.measure_prompt([])
    await adapter.close()
    await plain.close()
