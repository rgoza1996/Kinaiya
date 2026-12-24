"""List the models one OpenRouter key can use, for the owner's OpenRouter preset.

The key goes only to the fixed OpenRouter origin. The reply is untrusted: it is
read within a bound and reduced to the few fields the model picker shows.
Listing never runs a model, saves anything or changes a selection.
"""

import asyncio
import json
import unicodedata
from decimal import Decimal, InvalidOperation

import httpx

BASE_URL = "https://openrouter.ai/api/v1"
MAX_BYTES = 16 * 1024 * 1024
MAX_MODELS = 1000
# The app reads at most 256 KiB; leave room for the envelope.
MAX_LIST_BYTES = 240 * 1024
TIMEOUT_S = 15
_EFFORTS = ("minimal", "low", "medium", "high", "xhigh")
_BY_STATUS = {
    401: "key_rejected",
    403: "forbidden",
    429: "rate_limited",
}


def _result(status, models=(), truncated=False):
    return {
        "schema_version": "1.0",
        "status": status,
        "base_url": BASE_URL,
        "models": list(models),
        "truncated": truncated,
    }


def _text(value, limit):
    if (
        type(value) is not str
        or value != value.strip()
        or any(unicodedata.category(char).startswith("C") for char in value)
        or not 1 <= len(value.encode("utf-8", "replace")) <= limit
    ):
        raise ValueError("Unusable model text")
    return value


def _per_million(value):
    """USD per million tokens, or None when OpenRouter states no fixed price."""
    try:
        price = Decimal(value) * 1_000_000 if type(value) is str and len(value) <= 32 else None
    except InvalidOperation:
        return None
    if price is None or not price.is_finite() or not 0 <= price <= 1_000_000:
        return None
    return format(price.quantize(Decimal("0.0001")).normalize(), "f")


def _reasoning(raw):
    """Off, unless the model says it refuses that; then its own default."""
    if type(raw) is not dict or raw.get("mandatory") is not True:
        return "none"
    default, supported = raw.get("default_effort"), raw.get("supported_efforts")
    if default in _EFFORTS:
        return default
    if type(supported) is list:
        return next((effort for effort in _EFFORTS if effort in supported), "low")
    return "low"


def _model(raw):
    """One chat model, or None for anything that is not text in and text out."""
    shape = raw["architecture"]
    if "text" not in shape["input_modalities"] or "text" not in shape["output_modalities"]:
        return None
    model_id = _text(raw["id"], 256)
    try:
        name = _text(raw["name"], 128)
    except (ValueError, KeyError):
        name = model_id if len(model_id) <= 128 else model_id[:128]
    context = raw.get("context_length")
    top = raw.get("top_provider")
    output = top.get("max_completion_tokens") if type(top) is dict else None
    parameters = raw.get("supported_parameters")
    pricing = raw.get("pricing")
    pricing = pricing if type(pricing) is dict else {}
    return {
        "id": model_id,
        "name": name,
        "context_tokens": context
        if type(context) is int and 1 <= context <= 1_000_000_000
        else None,
        "max_output_tokens": output
        if type(output) is int and 16 <= output <= 1_000_000_000
        else None,
        "tools": type(parameters) is list and "tools" in parameters,
        "reasoning": _reasoning(raw.get("reasoning")),
        "input_price": _per_million(pricing.get("prompt")),
        "output_price": _per_million(pricing.get("completion")),
    }


def _models(body):
    rows = json.loads(body)["data"]
    if type(rows) is not list:
        raise ValueError("Unusable model list")
    models = {}
    for raw in rows:
        try:
            model = _model(raw)
        except (ValueError, TypeError, KeyError, AttributeError):
            continue  # One malformed row must not hide every other model.
        if model is not None:
            models.setdefault(model["id"], model)
    if rows and not models:
        raise ValueError("Unusable model list")
    ordered = sorted(models.values(), key=lambda model: (model["name"].casefold(), model["id"]))
    kept, size = [], 0
    for model in ordered[:MAX_MODELS]:
        size += len(json.dumps(model, ensure_ascii=True)) + 2
        if size > MAX_LIST_BYTES:
            break
        kept.append(model)
    return kept, len(kept) < len(ordered)


async def list_models(key, *, transport=None):
    """Ask for the models this account may use, which also checks the key."""
    try:
        async with (
            asyncio.timeout(TIMEOUT_S),
            httpx.AsyncClient(
                follow_redirects=False,
                timeout=TIMEOUT_S,
                # Like the chat adapter: no ambient proxy or netrc gets the key.
                trust_env=False,
                transport=transport,
            ) as client,
            client.stream(
                "GET",
                f"{BASE_URL}/models/user",
                headers={"Authorization": f"Bearer {key}", "Accept": "application/json"},
            ) as response,
        ):
            if response.status_code != 200:
                return _result(_BY_STATUS.get(response.status_code, "unavailable"))
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_BYTES:
                    return _result("unavailable")
    except (TimeoutError, httpx.HTTPError):
        return _result("unreachable")
    try:
        models, truncated = await asyncio.to_thread(_models, bytes(body))
    except (ValueError, TypeError, KeyError, RecursionError):
        return _result("unavailable")
    return _result("ok", models, truncated)
