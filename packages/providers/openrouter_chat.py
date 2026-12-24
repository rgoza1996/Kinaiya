"""OpenRouter text chat for Converse (ADR 0116).

OpenRouter cannot count a prompt before generating. This adapter therefore never
reports a count: Converse sends the whole qualified history, and every request
turns off OpenRouter's own prompt compression so an oversized conversation is
refused instead of silently losing its middle.
"""

from urllib.parse import urlsplit

from packages.providers.text import CompatibleTextProvider, ProviderError

MAX_ERROR_BYTES = 16 * 1024


class OpenRouterError(ProviderError):
    """Fixed text only. The response body is untrusted and is never repeated."""

    message = "OpenRouter refused the request"

    def __init__(self):
        super().__init__(self.message)


class OpenRouterConversationTooLong(OpenRouterError):
    message = "The conversation is too long for the selected OpenRouter model"


class OpenRouterKeyRejected(OpenRouterError):
    message = "OpenRouter rejected the API key"


class OpenRouterCreditsRequired(OpenRouterError):
    message = "The OpenRouter account or key has no credit left"


class OpenRouterModelUnavailable(OpenRouterError):
    message = "The OpenRouter model is unavailable with this account's settings"


class OpenRouterRateLimited(OpenRouterError):
    message = "OpenRouter is limiting requests to the selected model"


_BY_STATUS = {
    401: OpenRouterKeyRejected,
    402: OpenRouterCreditsRequired,
    404: OpenRouterModelUnavailable,
    413: OpenRouterConversationTooLong,
    429: OpenRouterRateLimited,
}


def is_openrouter_origin(base_url) -> bool:
    """Recognise the exact public origin; never infer it from a model name."""
    try:
        parsed = urlsplit(base_url)
        return (
            parsed.scheme == "https"
            and parsed.netloc in {"openrouter.ai", "openrouter.ai:443"}
            and parsed.path.rstrip("/") == "/api/v1"
            and not parsed.query
            and not parsed.fragment
        )
    except (ValueError, TypeError, AttributeError):
        return False


async def _refusal(response):
    known = _BY_STATUS.get(response.status_code)
    if known is not None:
        return known()
    if response.status_code == 400:
        # The status alone does not separate a long prompt from other bad
        # requests. This only picks which fixed message the owner sees.
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            raw.extend(chunk[: MAX_ERROR_BYTES - len(raw)])
            if len(raw) >= MAX_ERROR_BYTES:
                break
        text = bytes(raw).lower().replace(b"_", b" ")
        if b"context length" in text:
            return OpenRouterConversationTooLong()
    return OpenRouterError()


class OpenRouterTextProvider(CompatibleTextProvider):
    # Read by Converse's context builder: the endpoint itself admits or refuses
    # the complete prompt. It is not a claim that anything was measured.
    endpoint_checks_context = True
    trailing_usage_choice = True

    def __init__(self, base_url, model, *, api_key="", allow_cloud=False, **options):
        if not is_openrouter_origin(base_url):
            raise ProviderError("OpenRouter chat requires the exact OpenRouter HTTPS origin")
        if allow_cloud is not True:
            raise ProviderError("OpenRouter requires explicit cloud disclosure authorization")
        if not api_key:
            raise ProviderError("OpenRouter requires an API key")
        super().__init__(base_url, model, api_key=api_key, allow_cloud=True, **options)

    def _body(self, messages, stream):
        body = super()._body(messages, stream)
        # On by default for models with small contexts, so always say no.
        body["plugins"] = [{"id": "context-compression", "enabled": False}]
        return body

    async def _http_refusal(self, response):
        return await _refusal(response)
