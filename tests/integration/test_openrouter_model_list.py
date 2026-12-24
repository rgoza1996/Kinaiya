"""The OpenRouter preset's model list: key custody, bounds and untrusted replies."""

import json
import sqlite3

import httpx
import pytest
from fastapi import FastAPI

from services.common.auth import Auth
from services.settings import openrouter_models
from services.settings.provider_api import router
from services.settings.provider_catalog import ProviderCatalog, ProviderChange

KEY = "synthetic-openrouter-key"
AUTH = Auth({role: role * 32 for role in ("owner", "agent", "converse", "decisions", "resources")})
PATH = "/v1/providers/openrouter/models"


def row(model="maker/chat", **changes):
    value = {
        "id": model,
        "name": "Maker: Chat",
        "description": "ignored",
        "context_length": 128000,
        "architecture": {"input_modalities": ["text", "image"], "output_modalities": ["text"]},
        "pricing": {"prompt": "0.00000015", "completion": "0.0000006"},
        "top_provider": {"max_completion_tokens": 16384, "is_moderated": False},
        "supported_parameters": ["max_tokens", "tools"],
    }
    value.update(changes)
    return value


async def listed(*rows, status=200, body=None):
    content = json.dumps({"data": list(rows)}).encode() if body is None else body
    return await openrouter_models.list_models(
        KEY, transport=httpx.MockTransport(lambda _: httpx.Response(status, content=content))
    )


@pytest.fixture
def host(tmp_path, monkeypatch):
    catalog = ProviderCatalog(tmp_path / "private" / "providers.sqlite", tmp_path / "work")
    sent = []

    def answer(request):
        sent.append(request)
        return httpx.Response(200, json={"data": [row()]})

    real = openrouter_models.list_models
    monkeypatch.setattr(
        openrouter_models,
        "list_models",
        lambda key: real(key, transport=httpx.MockTransport(answer)),
    )
    app = FastAPI()
    app.include_router(router(catalog, AUTH))
    yield catalog, sent, httpx.ASGITransport(app=app)
    catalog.close()


def save_key(catalog, key=KEY):
    receipt = catalog.change(
        ProviderChange.model_validate(
            {
                "schema_version": "1.0",
                "expected_revision": catalog.snapshot()["revision"],
                "idempotency_key": f"key-{catalog.snapshot()['revision']}",
                "operation": "credential_import",
                "credential_id": "openrouter-chat",
                "key": key,
            }
        )
    )
    return {name: receipt["result"][name] for name in ("id", "generation")}


async def post(transport, body, role="owner"):
    async with httpx.AsyncClient(transport=transport, base_url="http://host.local") as client:
        return await client.post(
            PATH, json=body, headers={"Authorization": f"Bearer {AUTH.tokens[role]}"}
        )


async def test_a_saved_key_lists_the_accounts_models_and_changes_nothing(host):
    catalog, sent, transport = host
    binding = save_key(catalog)
    before = catalog.snapshot()
    reply = await post(transport, {"credential": binding})
    assert reply.status_code == 200 and reply.headers["cache-control"] == "no-store"
    assert reply.json() == {
        "schema_version": "1.0",
        "status": "ok",
        "base_url": "https://openrouter.ai/api/v1",
        "truncated": False,
        "models": [
            {
                "id": "maker/chat",
                "name": "Maker: Chat",
                "context_tokens": 128000,
                "max_output_tokens": 16384,
                "tools": True,
                "reasoning": "none",
                "input_price": "0.15",
                "output_price": "0.6",
            }
        ],
    }
    assert [str(request.url) for request in sent] == ["https://openrouter.ai/api/v1/models/user"]
    assert sent[0].headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in reply.text and catalog.snapshot() == before


@pytest.mark.parametrize("role", ["agent", "converse", "decisions", "resources"])
async def test_only_the_owner_can_use_a_saved_key(host, role):
    catalog, sent, transport = host
    assert (await post(transport, {"credential": save_key(catalog)}, role)).status_code == 403
    assert sent == []


async def test_a_replaced_or_unknown_key_is_never_sent(host):
    catalog, sent, transport = host
    old = save_key(catalog)
    save_key(catalog, "synthetic-second-key")
    for binding in (old, {"id": "missing", "generation": "0" * 32}):
        reply = await post(transport, {"credential": binding})
        assert reply.status_code == 409 and KEY not in reply.text
    assert sent == []


@pytest.mark.parametrize(
    "extra", [{}, {"credential": KEY}, {"key": KEY}, {"base_url": "https://elsewhere.example"}]
)
async def test_the_request_cannot_carry_a_key_or_choose_the_address(host, extra):
    catalog, sent, transport = host
    body = {"credential": save_key(catalog), **extra} if extra else {}
    reply = await post(transport, body)
    assert reply.status_code == 422 and KEY not in reply.text and sent == []


async def test_a_storage_failure_is_not_described(host, monkeypatch):
    catalog, sent, transport = host
    binding = save_key(catalog)

    def fail(*_args, **_options):
        raise sqlite3.OperationalError(KEY)

    monkeypatch.setattr(catalog, "credential", fail)
    reply = await post(transport, {"credential": binding})
    assert reply.status_code == 409 and KEY not in reply.text and sent == []


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "key_rejected"),
        (403, "forbidden"),
        (429, "rate_limited"),
        (302, "unavailable"),
        (500, "unavailable"),
    ],
)
async def test_refusals_are_named_without_repeating_the_reply(status, expected):
    result = await listed(status=status, body=b'{"error":"private detail"}')
    assert result["status"] == expected and result["models"] == []
    assert "private detail" not in json.dumps(result)


async def test_an_unreachable_service_is_reported():
    def fail(request):
        raise httpx.ConnectError("private detail", request=request)

    result = await openrouter_models.list_models(KEY, transport=httpx.MockTransport(fail))
    assert result["status"] == "unreachable" and "private detail" not in json.dumps(result)


async def test_no_ambient_proxy_can_receive_the_key(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    real, routes = httpx.AsyncClient._transport_for_url, []

    async def answer(_transport, _request):
        return httpx.Response(200, json={"data": [row()]})

    def observed(client, url):
        routes.append(real(client, url) is client._transport)
        return real(client, url)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", answer)
    monkeypatch.setattr(httpx.AsyncClient, "_transport_for_url", observed)
    # A mock transport would bypass proxy selection, so use the real client.
    assert (await openrouter_models.list_models(KEY))["status"] == "ok"
    assert routes == [True]


@pytest.mark.parametrize("body", [b"", b"[]", b'{"data":{}}', b'{"data":[1]}', b"\xff"])
async def test_an_unusable_reply_is_not_an_empty_account(body):
    assert (await listed(body=body))["status"] == "unavailable"


async def test_an_oversized_reply_is_refused(monkeypatch):
    monkeypatch.setattr(openrouter_models, "MAX_BYTES", 10)
    assert (await listed(row()))["status"] == "unavailable"


async def test_only_text_chat_models_are_listed_and_one_bad_row_is_skipped():
    speech = {"input_modalities": ["text"], "output_modalities": ["audio"]}
    result = await listed(
        row("b/two", name="B"),
        row("a/speech", architecture=speech),
        row("a/bad\nid"),
        {"id": "a/partial"},
        row("a/one", name="a"),
        row("a/one", name="duplicate"),
        row("c/unnamed", name=None),
    )
    assert [(model["id"], model["name"]) for model in result["models"]] == [
        ("a/one", "a"),
        ("b/two", "B"),
        ("c/unnamed", "c/unnamed"),
    ]


@pytest.mark.parametrize(
    ("reasoning", "expected"),
    [
        (None, "none"),
        ({"mandatory": False, "default_effort": "high"}, "none"),
        ({"mandatory": True, "default_effort": "medium"}, "medium"),
        ({"mandatory": True, "default_effort": "max", "supported_efforts": ["high"]}, "high"),
        ({"mandatory": True}, "low"),
    ],
)
async def test_reasoning_is_off_unless_the_model_requires_it(reasoning, expected):
    assert (await listed(row(reasoning=reasoning)))["models"][0]["reasoning"] == expected


@pytest.mark.parametrize("price", ["-1", "NaN", "Infinity", "free", None, 1, "9" * 40])
async def test_an_unstated_price_is_not_shown_as_a_number(price):
    model = (await listed(row(pricing={"prompt": price, "completion": "0"})))["models"][0]
    assert model["input_price"] is None and model["output_price"] == "0"


async def test_a_long_list_is_cut_to_what_the_app_can_read():
    rows = [row(f"maker/{number:04}", name="é" * 60) for number in range(1200)]
    result = await listed(*rows)
    assert result["truncated"] is True and 100 < len(result["models"]) <= 1000
    assert len(json.dumps(result)) < 256 * 1024
