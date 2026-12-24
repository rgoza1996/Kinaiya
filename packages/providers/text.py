"""Replaceable text providers. Fixture behavior is explicit and never a live fallback."""

import asyncio
import copy
import json
import math
import os
import stat
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import httpx

from packages.contracts.agent_tools import (
    LEGACY_NATIVE_TOOL_ORDER,
    agent_export_permitted,
    capture_agent_export_admission,
    capture_agent_export_check,
    current_agent_tools,
)
from packages.contracts.agent_tools import (
    SUPPORTED_NATIVE_TOOL_ORDER as NATIVE_TOOL_ORDER,
)
from packages.contracts.models import ProviderInfo
from packages.providers.chat_tools import ToolCallAssembler, ToolCallError, offered_tools


class ProviderError(RuntimeError):
    pass


class MetaTransportError(ProviderError):
    """Closed transport labels; never echo an exception, URL or credential."""

    _LABELS = {
        "connect_timeout": "connect timeout",
        "read_timeout": "read timeout",
        "write_timeout": "write timeout",
        "pool_timeout": "connection pool timeout",
        "total_timeout": "total request timeout",
        "transport_timeout": "transport timeout",
        "transport_error": "transport error",
    }

    def __init__(self, reason):
        if type(reason) is not str or reason not in self._LABELS:
            raise ValueError("Unknown Meta transport diagnostic")
        self._reason = reason
        super().__init__(
            f"Meta generation {self._LABELS[reason]}; provider completion is unknown; "
            "no automatic retry"
        )

    @property
    def reason(self):
        return self._reason

    @property
    def diagnostic(self):
        return {"stage": "generation_transport", "reason": self.reason, "completion": "unknown"}


_ACTION_JSON_REASONS = (
    "text_type",
    "size_limit",
    "json_syntax",
    "duplicate_key",
    "non_finite",
    "invalid_unicode",
    "nesting_limit",
    "not_object",
    "decode_limit",
)
_ACTION_DECODE_MESSAGES = {
    (stage, reason): f"{label} require a bounded UTF-8 JSON object"
    for stage, label in (
        ("ui_arguments", "UI publication arguments"),
        ("ui_wire", "UI publication wire fields"),
        ("unavailable_action", "Unavailable native tool response"),
        ("typed_wire", "Typed action wire fields"),
        ("catalog_wire", "Tool catalog wire fields"),
    )
    for reason in _ACTION_JSON_REASONS
}
_ACTION_DECODE_MESSAGES.update(
    {
        ("ui_arguments", "field_shape"): (
            "UI publication arguments require exactly the create or update fields"
        ),
        ("ui_wire", "field_shape"): "UI publication requires only tool and arguments wire fields",
        ("ui_wire", "unknown_fields"): "UI publication forbids undeclared wire fields",
        ("ui_wire", "argument_fields"): "UI publication requires only the ui_spec_json argument",
        ("ui_wire", "unexpected_ui_field"): "ui_spec_json is only valid for publish_ui",
        ("unavailable_action", "field_shape"): "Unavailable tool response has undeclared fields",
        ("typed_wire", "schema"): "Typed action wire fields violate the declared action schema",
        ("catalog_wire", "schema"): "Tool catalog wire fields violate the declared action schema",
    }
)


class ActionDecodeError(ProviderError):
    """A constant diagnostic, never a copy of untrusted model/parser content."""

    def __init__(self, stage: str, reason: str):
        if (
            type(stage) is not str
            or type(reason) is not str
            or (stage, reason) not in _ACTION_DECODE_MESSAGES
        ):
            raise ValueError("Unknown structured action diagnostic")
        self._stage, self._reason = stage, reason
        super().__init__(_ACTION_DECODE_MESSAGES[stage, reason])

    @property
    def stage(self) -> str:
        return self._stage

    @property
    def reason(self) -> str:
        return self._reason

    @property
    def diagnostic(self) -> dict[str, str]:
        return {"stage": self.stage, "reason": self.reason}


class SettledPublicationRejection(ActionDecodeError):
    """One rejected proposal from a consumed, closed, measured Meta request.

    The parser still rejects the original object. This constant projection
    carries no model text and cannot authorize publication or completion.
    Unmeasured calls and all other decoding failures retain their old error.
    """

    def __init__(self, request_sha256: str):
        if (
            type(request_sha256) is not str
            or len(request_sha256) != 64
            or any(char not in "0123456789abcdef" for char in request_sha256)
        ):
            raise ValueError("Invalid settled publication request")
        super().__init__("ui_arguments", "json_syntax")
        self._request_sha256 = request_sha256

    def validate_request(self, request_sha256: str) -> None:
        if (
            type(self) is not SettledPublicationRejection
            or self.stage != "ui_arguments"
            or self.reason != "json_syntax"
            or type(request_sha256) is not str
            or len(request_sha256) != 64
            or any(char not in "0123456789abcdef" for char in request_sha256)
            or self._request_sha256 != request_sha256
        ):
            raise ValueError("Invalid settled publication request")


class ProviderRefusal(ProviderError):
    """A rejected input/result must be surfaced rather than retried as a decision."""


class ProviderCleanupError(ProviderError):
    """The provider's HTTP response did not confirm resource cleanup."""


class MetaResponseError(ProviderError):
    """A terminal native status with closed, redacted request-bound metadata."""

    def __init__(self, diagnostic):
        from packages.providers.response_diagnostics import (
            meta_failure_message,
            validate_meta_diagnostic,
        )

        self._diagnostic = validate_meta_diagnostic(diagnostic)
        super().__init__(meta_failure_message(self._diagnostic))

    @property
    def diagnostic(self):
        from packages.providers.response_diagnostics import validate_meta_diagnostic

        return validate_meta_diagnostic(self._diagnostic)


@dataclass(eq=False, slots=True)
class _OutputBudgetAttempt:
    provider: object
    request_sha256: str
    owner: object
    consumed: bool = False


_output_budget_attempt = ContextVar("native_meta_output_budget_attempt", default=None)
_SETTLED_OUTPUT_BUDGET = object()


@contextmanager
def meta_output_budget_attempt(provider, request_sha256):
    """Bind one measured buffered call; this never permits an export or retry."""
    attempt = None
    if (
        type(provider) is MetaResponsesProvider
        and type(request_sha256) is str
        and len(request_sha256) == 64
        and all(char in "0123456789abcdef" for char in request_sha256)
    ):
        attempt = _OutputBudgetAttempt(provider, request_sha256, asyncio.current_task())
    token = _output_budget_attempt.set(attempt)
    try:
        yield attempt
    finally:
        # This scope contains no generator yield to the caller: runtime enters
        # and leaves it in the same Task around exactly prepared.complete().
        _output_budget_attempt.reset(token)


class SettledOutputBudgetExhaustion(MetaResponseError):
    """A one-use native notice; no incomplete model output or action survives."""

    def __init__(self, diagnostic, attempt, export_check, *, _proof=None):
        if _proof is not _SETTLED_OUTPUT_BUDGET or type(attempt) is not _OutputBudgetAttempt:
            raise ValueError("Unproven Meta output-budget settlement")
        super().__init__(diagnostic)
        self._attempt, self._export_check, self._proof = attempt, export_check, _proof
        self._provider = attempt.provider
        from packages.providers.prompt_budget import request_digest

        self._diagnostic_sha256 = request_digest(self.diagnostic)

    def validate_attempt(self, attempt):
        from packages.providers.prompt_budget import request_digest

        if (
            type(self) is not SettledOutputBudgetExhaustion
            or self._proof is not _SETTLED_OUTPUT_BUDGET
            or type(attempt) is not _OutputBudgetAttempt
            or self._attempt is not attempt
            or attempt.consumed
            or attempt.owner is not asyncio.current_task()
            or type(attempt.provider) is not MetaResponsesProvider
            or attempt.provider is not self._provider
            or request_digest(self.diagnostic) != self._diagnostic_sha256
            or self.diagnostic["request_sha256"] != attempt.request_sha256
            or self.diagnostic["status"] != "incomplete"
            or self.diagnostic["reason"] != "max_output_tokens"
            or self.diagnostic["error_code"] != "missing"
            or not callable(self._export_check)
            or self._export_check() is not True
        ):
            raise ValueError("Obsolete Meta output-budget settlement")

    def consume(self, attempt):
        self.validate_attempt(attempt)
        attempt.consumed = True


_UI_SPEC_MAX_BYTES = 48 * 1024
# JSON string escaping can expand one UTF-8 byte to six wire bytes. This
# envelope bound includes that expansion plus the other nullable wire fields.
_UI_WIRE_MAX_BYTES = 6 * _UI_SPEC_MAX_BYTES + 8192
# The largest ordinary native argument is a 256 KiB file write. Escaping may
# expand its wire representation sixfold; this bound does not grant a write.
_TYPED_WIRE_MAX_BYTES = 6 * 256 * 1024 + 8192
# Prepared complete requests bound raw, identity-encoded response bytes to
# 8 MiB. This is a native transport/memory limit, not a model context capacity.
_COMPLETE_MAX_RAW_BYTES = 8 * 1024 * 1024


def _closed_json_object(encoded, limit, stage):
    """Decode one bounded UTF-8 object, rejecting duplicates and non-finite data."""
    from packages.providers.whistle_ipc import JsonProtocolError, decode_json

    if type(encoded) is not str:
        raise ActionDecodeError(stage, "text_type")
    if not 1 <= len(encoded) <= limit:
        raise ActionDecodeError(stage, "size_limit")
    try:
        decoded = decode_json(encoded.encode("utf-8"), limit)
    except JsonProtocolError as exc:
        raise ActionDecodeError(stage, exc.reason) from exc
    except json.JSONDecodeError as exc:
        raise ActionDecodeError(stage, "json_syntax") from exc
    except UnicodeError as exc:
        raise ActionDecodeError(stage, "invalid_unicode") from exc
    except RecursionError as exc:
        raise ActionDecodeError(stage, "nesting_limit") from exc
    except (TypeError, ValueError) as exc:
        raise ActionDecodeError(stage, "decode_limit") from exc
    try:
        # parse_constant rejects NaN/Infinity; serialization also catches
        # exponent overflow (1e999) and escaped unpaired Unicode surrogates.
        json.dumps(decoded, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except UnicodeError as exc:
        raise ActionDecodeError(stage, "invalid_unicode") from exc
    except RecursionError as exc:
        raise ActionDecodeError(stage, "nesting_limit") from exc
    except ValueError as exc:
        # Parsed JSON has no arbitrary Python objects or cycles. With this
        # encoder configuration only non-finite numbers fail this check.
        raise ActionDecodeError(stage, "non_finite") from exc
    except TypeError as exc:
        raise ActionDecodeError(stage, "decode_limit") from exc
    return decoded


def _ui_spec_object(encoded):
    spec = _closed_json_object(encoded, _UI_SPEC_MAX_BYTES, "ui_arguments")
    keys = set(spec)
    if not (
        {"title", "summary", "components"} <= keys <= {"title", "summary", "components", "layout"}
        or keys == {"artifact_id", "expected_revision", "updates"}
    ):
        raise ActionDecodeError("ui_arguments", "field_shape")
    return spec


def _gateway_action_object(action):
    """Retain the existing foreign-gateway mapping for both Meta formats."""
    args = action["arguments"]
    if action.get("tool") == "run_task_harness":
        encoded = args.get("harness_input_json")
        if type(encoded) is not str or len(encoded.encode("utf-8")) > 65_536:
            raise ProviderError("Harness input requires bounded JSON object text")
        try:
            decoded = json.loads(encoded)
        except (ValueError, RecursionError) as exc:
            raise ProviderError("Harness input is invalid JSON") from exc
        if type(decoded) is not dict:
            raise ProviderError("Harness input must decode to an object")
        action["arguments"] = {
            "source_path": args.get("source_path"),
            "source_sha256": args.get("source_sha256"),
            "input": decoded,
        }
    elif action.get("tool") == "mcp_call":
        encoded = args.get("mcp_arguments_json")
        if not isinstance(encoded, str) or len(encoded) > 65536:
            raise ProviderError("MCP arguments require bounded JSON object text")
        try:
            decoded = json.loads(encoded)
        except (ValueError, RecursionError) as exc:
            raise ProviderError("MCP arguments are invalid JSON") from exc
        if not isinstance(decoded, dict):
            raise ProviderError("MCP arguments must decode to an object")
        action["arguments"] = {
            "server_id": args.get("server_id"),
            "tool": args.get("mcp_tool"),
            "arguments": decoded,
        }
    elif action.get("tool") == "plugin_call":
        encoded = args.get("plugin_arguments_json")
        if not isinstance(encoded, str) or len(encoded) > 65536:
            raise ProviderError("Plugin arguments require bounded JSON object text")
        try:
            decoded = json.loads(encoded)
        except (ValueError, RecursionError) as exc:
            raise ProviderError("Plugin arguments are invalid JSON") from exc
        if not isinstance(decoded, dict):
            raise ProviderError("Plugin arguments must decode to an object")
        action["arguments"] = {"plugin_id": args.get("plugin_id"), "arguments": decoded}
    elif action.get("tool") == "mcp_list":
        action["arguments"] = {
            key: value for key, value in args.items() if key in {"server_id", "after"}
        }
        if "mcp_tool" in args:
            action["arguments"]["tool"] = args["mcp_tool"]
    return action


def _meta_credential():
    """One bounded protected credential reference, never other user state."""
    from packages.providers.whistle_ipc import decode_json

    path = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "muse/auth.json"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        try:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or info.st_size > 65536
            ):
                raise ValueError("Unsafe credential reference")
            profile = decode_json(os.read(fd, 65537), 65536)["providers"]["meta"]
            key = profile.get("api_key") or profile.get("access_token")
            if (
                not isinstance(key, str)
                or not key
                or len(key) > 16384
                or any(c in key for c in "\0\r\n")
            ):
                raise ValueError("Invalid credential")
            return key
        finally:
            os.close(fd)
    except Exception as exc:
        raise ProviderError("Meta credential is unavailable") from exc


_http_cleanup_owned = ContextVar("http_cleanup_owned", default=False)


@contextmanager
def owned_http_stream_cleanup():
    """Opt in only while a caller retains bounded, unconfirmed stream ownership."""
    token = _http_cleanup_owned.set(True)
    try:
        yield
    finally:
        _http_cleanup_owned.reset(token)


class _OwnedHTTPStream(httpx.AsyncByteStream):
    """Keep HTTP response cleanup owned through cancellation at EOF or error."""

    def __init__(self, stream):
        self.stream = stream
        self.cleanup = None

    async def __aiter__(self):
        async for chunk in self.stream:
            yield chunk

    async def aclose(self):
        if self.cleanup is None:
            self.cleanup = asyncio.create_task(self.stream.aclose())
        interrupted = False
        while not self.cleanup.done():
            try:
                await asyncio.shield(self.cleanup)
            except asyncio.CancelledError:
                interrupted = True
            except Exception:
                break
        # This owner remains pending until real close succeeds or fails. The
        # caller's bounded cancellation policy must retain that ownership.
        try:
            self.cleanup.result()
        except (Exception, asyncio.CancelledError) as exc:
            raise ProviderCleanupError("HTTP response cleanup is unconfirmed") from exc
        if interrupted:
            raise asyncio.CancelledError


class ScriptedProvider:
    info = ProviderInfo(provider="deterministic-fixture", model="scripted", local=True)

    def __init__(self, responses, delay=0):
        self.responses = deque(responses)
        self.delay = delay
        self.calls = []

    async def complete(self, messages):
        self.calls.append(messages)
        await asyncio.sleep(self.delay)
        if not self.responses:
            raise ProviderError("Synthetic fixture exhausted")
        value = self.responses.popleft()
        if isinstance(value, Exception):
            raise value
        return value

    async def prepare_complete(self, messages):
        """An explicit non-inference fixture; never guess a tokenizer count."""
        from packages.providers.completion_budget import PreparedComplete
        from packages.providers.prompt_budget import PromptCountUnavailable, request_digest

        owner, snapshot = asyncio.current_task(), current_agent_tools()
        captured = capture_agent_export_check()
        try:
            detached = copy.deepcopy(messages)
            stamp = request_digest(detached)
        except Exception as exc:
            raise PromptCountUnavailable("Fixture complete admission is invalid") from exc

        async def generate():
            try:
                if (
                    asyncio.current_task() is not owner
                    or current_agent_tools() is not snapshot
                    or request_digest(messages) != stamp
                ):
                    raise PromptCountUnavailable("Fixture complete admission changed")
            except PromptCountUnavailable:
                raise
            except Exception as exc:
                raise PromptCountUnavailable("Fixture complete admission changed") from exc
            if not captured() or not agent_export_permitted():
                raise ProviderRefusal("Agent tool metadata disclosure changed")
            return await self.complete(detached)

        return PreparedComplete(None, generate, fixture=True)

    async def stream(self, messages):
        yield await self.complete(messages)


def _authorize_endpoint(base_url: str, allow_cloud: bool) -> bool:
    parsed = urlparse(base_url)
    local = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        raise ProviderError("Use an HTTP(S) endpoint without embedded credentials")
    if not local and not allow_cloud:
        raise ProviderError("Cloud disclosure is disabled for this provider profile")
    if not local and parsed.scheme != "https":
        raise ProviderError("Remote inference requires HTTPS")
    return local


# Inclusive entity-body, SSE framing and UTF-8 text limits. Comments and metadata
# consume the wire/line bounds; every data event, including DONE, consumes a slot.
_COMPAT_MAX_RAW_BYTES = 1024 * 1024
_COMPAT_MAX_LINE_BYTES = 64 * 1024
_COMPAT_MAX_EVENT_BYTES = 64 * 1024
_COMPAT_MAX_TEXT_BYTES = 256 * 1024
_COMPAT_MAX_DATA_EVENTS = 8192


def _refusal(reason):
    return ProviderRefusal("Compatible provider response refused: " + reason)


def _reject_compressed_response(response):
    if response.headers.get("content-encoding", "identity").strip().lower() not in {"", "identity"}:
        raise _refusal("unsupported encoding")


def _compatible_json(raw):
    def invalid_constant(value):
        raise ValueError("Non-finite JSON number")

    def unique_object(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON field")
            result[key] = value
        return result

    try:
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        value = json.loads(raw, parse_constant=invalid_constant, object_pairs_hook=unique_object)
    except (ValueError, RecursionError) as exc:
        raise _refusal("malformed UTF-8 JSON") from exc
    if not isinstance(value, dict):
        raise _refusal("malformed payload")
    if value.get("error") is not None:
        raise _refusal("provider error payload")
    return value


def _text_size(text):
    try:
        return len(text.encode("utf-8"))
    except UnicodeError as exc:
        raise _refusal("invalid UTF-8 text") from exc


def _compatible_choice(payload):
    choices = payload.get("choices")
    if not isinstance(choices, list) or len(choices) != 1:
        raise _refusal("unsupported choices")
    choice = choices[0]
    if not isinstance(choice, dict):
        raise _refusal("malformed choice")
    if "index" in choice and (type(choice["index"]) is not int or choice["index"] != 0):
        raise _refusal("unsupported choice index")
    return choice


def _compatible_tool_calls(value, assembler):
    """Join one delta's call fragments; the reply that offered no tools has no assembler."""
    calls = value.get("tool_calls") if isinstance(value, dict) else None
    if assembler is None or calls is None:
        return
    if not isinstance(calls, list):
        raise _refusal("malformed tool call")
    for call in calls:
        function = call.get("function") if isinstance(call, dict) else None
        if not isinstance(function, dict) or call.get("type") not in {None, "function"}:
            raise _refusal("malformed tool call")
        try:
            assembler.add(
                call.get("index"),
                call_id=call.get("id"),
                name=function.get("name"),
                arguments=function.get("arguments"),
            )
        except ToolCallError as exc:
            raise _refusal(str(exc)) from exc


def _compatible_content(value, *, tools=False):
    if not isinstance(value, dict):
        raise _refusal("malformed text message")
    role = value.get("role")
    if role is not None and role != "assistant":
        raise _refusal("malformed text message")
    refused = ("function_call", "refusal") if tools else ("tool_calls", "function_call", "refusal")
    if any(value.get(key) is not None for key in refused):
        raise _refusal("unsupported tool output or refusal")
    content = value.get("content")
    if content is not None and not isinstance(content, str):
        raise _refusal("non-string content")
    return content


def _validate_complete_payload(raw):
    payload = _compatible_json(raw)
    choice = _compatible_choice(payload)
    if any(choice.get(key) is not None for key in ("tool_calls", "function_call", "refusal")):
        raise _refusal("unsupported tool output or refusal")
    if choice.get("finish_reason") != "stop":
        raise _refusal("incomplete or unsupported finish")
    content = _compatible_content(choice.get("message"))
    if content is None:
        raise _refusal("non-string content")
    if _text_size(content) > _COMPAT_MAX_TEXT_BYTES:
        raise _refusal("text bound")
    return content


@dataclass(frozen=True)
class _CompatibleStreamEvent:
    """Validated SSE data; DONE alone does not confirm EOF or HTTP cleanup."""

    data: str
    text: str | None
    done: bool


async def _iter_compatible_events(
    response, assembler=None, *, trailing_usage_choice=False
) -> AsyncIterator[_CompatibleStreamEvent]:
    total = events = out_bytes = data_bytes = 0
    line_buf, data_lines = bytearray(), []
    seen_stop = seen_done = False

    def dispatch():
        nonlocal events, out_bytes, seen_stop, seen_done
        events += 1
        if events > _COMPAT_MAX_DATA_EVENTS:
            raise _refusal("event count bound")
        assembled = "\n".join(data_lines)
        if assembled == "[DONE]":
            if seen_done or not seen_stop:
                raise _refusal("out-of-order terminal")
            seen_done = True
            return _CompatibleStreamEvent(assembled, None, True)
        if seen_done:
            raise _refusal("data after DONE")
        payload = _compatible_json(assembled)
        if payload.get("choices") == [] and isinstance(payload.get("usage"), dict):
            return _CompatibleStreamEvent(assembled, None, False)
        choice = _compatible_choice(payload)
        if seen_stop:
            # OpenRouter may put its final usage report on an empty choice.
            if (
                trailing_usage_choice
                and isinstance(payload.get("usage"), dict)
                and choice.get("finish_reason") in {None, "stop", "tool_calls"}
                and not _compatible_content(choice.get("delta"))
            ):
                return _CompatibleStreamEvent(assembled, None, False)
            raise _refusal("choice after stop")
        if any(choice.get(key) is not None for key in ("tool_calls", "function_call", "refusal")):
            raise _refusal("unsupported tool output or refusal")
        content = _compatible_content(choice.get("delta"), tools=assembler is not None)
        _compatible_tool_calls(choice.get("delta"), assembler)
        finish = choice.get("finish_reason")
        # Validate the entire event before yielding, including a final delta
        # carrying both text and a finish reason.
        if finish is not None:
            # Some compatible servers end a tool request with an ordinary stop.
            if finish != "stop" and not (
                finish == "tool_calls" and assembler is not None and assembler.parts
            ):
                raise _refusal("incomplete or unsupported finish")
            seen_stop = True
        if content:
            size = _text_size(content)
            if out_bytes + size > _COMPAT_MAX_TEXT_BYTES:
                raise _refusal("text bound")
            out_bytes += size
        return _CompatibleStreamEvent(assembled, content, False)

    def feed_line(raw_line):
        nonlocal data_bytes
        try:
            line = raw_line.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise _refusal("invalid UTF-8") from exc
        if not line:
            event = dispatch() if data_lines else None
            data_lines.clear()
            data_bytes = 0
            return event
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "data":
            size = _text_size(value) + int(bool(data_lines))
            if data_bytes + size > _COMPAT_MAX_EVENT_BYTES:
                raise _refusal("event bound")
            data_bytes += size
            data_lines.append(value)
        return None

    # Encoding is checked before this iterator. With identity encoding these
    # are entity-body bytes; aiter_bytes also supports prebuffered transports.
    async for chunk in response.aiter_bytes():
        if total + len(chunk) > _COMPAT_MAX_RAW_BYTES:
            raise _refusal("wire bound")
        total += len(chunk)
        start = 0
        while start < len(chunk):
            index = chunk.find(b"\n", start)
            end = len(chunk) if index < 0 else index
            size = len(line_buf) + end - start
            last_cr = (chunk[end - 1] == 13) if end > start else line_buf[-1:] == b"\r"
            # Keep at most one extra trailing CR until its LF arrives. CRLF
            # delimiters do not count toward the raw line's inclusive bound.
            if size - int(last_cr) > _COMPAT_MAX_LINE_BYTES:
                raise _refusal("line bound")
            line_buf.extend(chunk[start:end])
            if index < 0:
                break
            if line_buf[-1:] == b"\r":
                line_buf.pop()
            event = feed_line(bytes(line_buf))
            line_buf.clear()
            if event is not None:
                yield event
            start = index + 1
    if line_buf:
        # An EOF comment is harmless; an unfinished data event is not a
        # dispatched terminal. Never turn EOF into an implicit blank line.
        if len(line_buf) > _COMPAT_MAX_LINE_BYTES:
            raise _refusal("line bound")
        feed_line(bytes(line_buf))
    if data_lines or not (seen_stop and seen_done):
        raise _refusal("incomplete stream")


async def _iter_compatible_stream(response, *, trailing_usage_choice=False) -> AsyncIterator[str]:
    """Yield text, then one `ChatToolCalls` if this reply offered tools and got a request."""
    assembler = ToolCallAssembler() if offered_tools() is not None else None
    async for event in _iter_compatible_events(
        response, assembler, trailing_usage_choice=trailing_usage_choice
    ):
        if event.text:
            yield event.text
    if assembler is not None and assembler.parts:
        try:
            calls = assembler.calls()
        except ToolCallError as exc:
            raise _refusal(str(exc)) from exc
        yield calls


class CompatibleTextProvider:
    chat_tools = True
    trailing_usage_choice = False

    def __init__(
        self,
        base_url: str,
        model: str,
        *,
        api_key: str = "",
        allow_cloud=False,
        max_tokens=2048,
        reasoning_effort=None,
        timeout=90,
        transport=None,
    ):
        if reasoning_effort is not None and (
            type(reasoning_effort) is not str
            or reasoning_effort not in {"none", "minimal", "low", "medium", "high", "xhigh"}
        ):
            raise ProviderError("Unsupported compatible provider reasoning effort")
        local = _authorize_endpoint(base_url, allow_cloud)
        self.info = ProviderInfo(
            provider="openai-compatible", model=model, local=local, streaming=True
        )
        self.model, self.max_tokens = model, max_tokens
        self.reasoning_effort = reasoning_effort
        headers = {"Accept-Encoding": "identity"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        from packages.providers.complete_http import RequestBoundAsyncClient

        self.http = RequestBoundAsyncClient(
            base_url=base_url.rstrip("/") + "/",
            headers=headers,
            timeout=timeout,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    def _body(self, messages, stream):
        body = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "stream": stream,
        }
        if self.reasoning_effort is not None:
            body["reasoning_effort"] = self.reasoning_effort
        offered = offered_tools() if stream else None
        if offered is not None:
            body["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": copy.deepcopy(tool.parameters),
                    },
                }
                for tool in offered.tools
            ]
            body["tool_choice"] = offered.choice
        return body

    async def _http_refusal(self, response):
        return ProviderError(f"Provider HTTP {response.status_code}")

    async def complete(self, messages):
        from packages.providers.decision_capture import (
            capture_error_response,
            capture_request,
            capture_response,
        )

        body = copy.deepcopy(self._body(messages, False))
        client, info, headers = self.http, self.info.model_dump(), dict(self.http.headers)
        origin = str(client.base_url)
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        await capture_request(self, body, "chat_completions")
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        if (
            self.http is not client
            or self.info.model_dump() != info
            or dict(client.headers) != headers
            or str(client.base_url) != origin
        ):
            raise ProviderRefusal("Compatible capture transport binding changed")
        try:
            async with self.http.stream("POST", "chat/completions", json=body) as response:
                if _http_cleanup_owned.get():
                    response.stream = _OwnedHTTPStream(response.stream)
                if not response.is_success:
                    await capture_error_response(response, _COMPAT_MAX_RAW_BYTES)
                    raise ProviderError(f"Provider HTTP {response.status_code}")
                _reject_compressed_response(response)
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > _COMPAT_MAX_RAW_BYTES:
                        raise _refusal("wire bound")
                    raw.extend(chunk)
                capture_response(bytes(raw))
                return _validate_complete_payload(bytes(raw))
        except httpx.HTTPError as exc:
            raise ProviderError("Compatible provider transport failure") from exc

    async def stream(self, messages) -> AsyncIterator[str]:
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        try:
            async with self.http.stream(
                "POST", "chat/completions", json=self._body(messages, True)
            ) as response:
                if _http_cleanup_owned.get():
                    response.stream = _OwnedHTTPStream(response.stream)
                if not response.is_success:
                    raise await self._http_refusal(response)
                _reject_compressed_response(response)
                async for text in _iter_compatible_stream(
                    response, trailing_usage_choice=self.trailing_usage_choice
                ):
                    yield text
        except httpx.HTTPError as exc:
            raise ProviderError("Compatible provider transport failure") from exc

    async def close(self):
        await self.http.aclose()


@dataclass(frozen=True)
class _MetaPromptTicket:
    client: httpx.AsyncClient
    headers_sha256: str
    binding: tuple
    measurement: object


class MetaResponsesProvider:
    """Meta Responses API; explicit Contributor disclosure, scoped secret reference.

    `secret_ref='muse'` deliberately reads only the existing Meta credential; no
    profile names, email, settings, private history or other provider credentials.
    The development demo uses synthetic/public data and the budget proxy.
    """

    def __init__(
        self,
        *,
        base_url="https://api.meta.ai/v1",
        api_key="",
        secret_ref=None,
        model="muse-spark-1.3-contributor",
        allow_cloud=False,
        max_tokens=2048,
        reasoning_effort="xhigh",
        structured_actions=False,
        action_format="flat-v1",
        context_tokens=None,
        timeout=600,
        transport=None,
        pre_generation_proofs=False,
    ):
        from packages.providers.complete_http import RequestBoundAsyncClient

        if not allow_cloud:
            raise ProviderError("Meta requires explicit cloud disclosure authorization")
        if (
            type(timeout) not in (int, float)
            or not 1 <= timeout <= 1800
            or not math.isfinite(timeout)
        ):
            raise ProviderError("Meta timeout must be between 1 and 1800 seconds")
        self._request_timeout_s = float(timeout)
        if type(pre_generation_proofs) is not bool:
            raise ProviderError("Invalid native pre-generation proof configuration")
        if type(action_format) is not str or action_format not in {"flat-v1", "typed-v2"}:
            raise ProviderError("Unknown Meta action wire format")
        if action_format == "typed-v2" and structured_actions is not True:
            raise ProviderError("Typed Meta actions require structured action generation")
        _authorize_endpoint(base_url, True)
        if secret_ref == "muse":
            api_key = _meta_credential()
        elif secret_ref is not None:
            raise ProviderError("Unknown Meta credential reference")
        if not api_key:
            raise ProviderError("Meta credential is unavailable")
        from packages.providers.meta_policy import WONDER_STANDARD_MODEL, meta_reasoning_options

        if (reasoning_effort == "max" and model != WONDER_STANDARD_MODEL) or (
            model == WONDER_STANDARD_MODEL and reasoning_effort not in meta_reasoning_options(model)
        ):
            raise ProviderError("Invalid Wonder Standard reasoning effort")
        self.info = ProviderInfo(provider="meta", model=model, local=False, streaming=True)
        self.model, self.max_tokens, self.effort = model, max_tokens, reasoning_effort
        self.structured_actions = structured_actions
        self.action_format = action_format
        if context_tokens is not None and (
            type(context_tokens) is not int
            or not 64 <= context_tokens <= 2**53 - 1
            or type(max_tokens) is not int
            or not 16 <= max_tokens <= 65536
            or max_tokens >= context_tokens
        ):
            raise ProviderError("Invalid explicit Meta context budget")
        # An owner-provided/catalog-verified limit, never inferred from /models ids.
        self.context_tokens = context_tokens
        self._pre_generation_proofs = pre_generation_proofs
        self._count_cleanup_failed = False
        self._measurement_required = False
        self._measurement = None
        self._count_generation = 0
        headers = {"Authorization": f"Bearer {api_key}", "x-tbh-contributor-mode": "true"}
        if model == WONDER_STANDARD_MODEL:
            del headers["x-tbh-contributor-mode"]
        self.http = RequestBoundAsyncClient(
            base_url=base_url.rstrip("/") + "/",
            timeout=httpx.Timeout(
                self._request_timeout_s,
                connect=min(10.0, self._request_timeout_s),
                pool=min(10.0, self._request_timeout_s),
                write=min(60.0, self._request_timeout_s),
            ),
            headers=headers,
            transport=transport,
            trust_env=False,
            follow_redirects=False,
        )

    @property
    def cloud_prompt_measurement(self):
        return self.context_tokens is not None

    def _count_binding(self):
        from packages.providers.prompt_budget import request_digest

        return (
            str(self.http.base_url),
            self.model,
            self.max_tokens,
            self.effort,
            self.structured_actions,
            self.action_format,
            self.context_tokens,
            self._request_timeout_s,
            request_digest(self.info.model_dump()),
        ) + (("pre-generation-proofs-v1",) if self._pre_generation_proofs else ())

    @asynccontextmanager
    async def _generation_deadline(self):
        # A logical deadline does not release an owned HTTP close. The existing
        # stream owner still settles actual close before this error escapes.
        owner = asyncio.current_task()
        cancellations = owner.cancelling()
        deadline = asyncio.timeout(self._request_timeout_s)
        try:
            async with deadline:
                yield
        except httpx.TimeoutException as exc:
            if owner.cancelling() > cancellations:
                raise asyncio.CancelledError from None
            reason = (
                "total_timeout"
                if deadline.expired()
                else next(
                    (
                        label
                        for kind, label in (
                            (httpx.ConnectTimeout, "connect_timeout"),
                            (httpx.ReadTimeout, "read_timeout"),
                            (httpx.WriteTimeout, "write_timeout"),
                            (httpx.PoolTimeout, "pool_timeout"),
                        )
                        if isinstance(exc, kind)
                    ),
                    "transport_timeout",
                )
            )
            raise MetaTransportError(reason) from None
        except TimeoutError:
            if owner.cancelling() > cancellations:
                raise asyncio.CancelledError from None
            reason = "total_timeout" if deadline.expired() else "transport_timeout"
            raise MetaTransportError(reason) from None
        except httpx.HTTPError:
            if owner.cancelling() > cancellations:
                raise asyncio.CancelledError from None
            reason = "total_timeout" if deadline.expired() else "transport_error"
            raise MetaTransportError(reason) from None
        # A transport may suppress cancellation while settling its real work.
        # The original close settles first; no canceled/expired success escapes.
        # A raised cleanup failure bypasses these success fences and stays sticky.
        if owner.cancelling() > cancellations:
            raise asyncio.CancelledError
        if deadline.expired():
            raise MetaTransportError("total_timeout")

    async def _input_tokens(self, client, body, check=None, admission=None):
        """One actual count response, owned through EOF and real HTTP close."""
        from packages.providers.complete_http import complete_stream
        from packages.providers.pre_generation import PreGenerationUnavailable
        from packages.providers.prompt_budget import (
            MAX_SAFE_COUNT,
            PromptCountUnavailable,
            request_digest,
        )
        from packages.providers.whistle_ipc import decode_json

        unavailable = None
        async with asyncio.timeout(10):
            context = (
                client.stream("POST", "responses/input_tokens", json=body)
                if check is None
                else complete_stream(
                    client,
                    "responses/input_tokens",
                    body,
                    check,
                    _OwnedHTTPStream,
                    admission=admission,
                    purpose="complete_count",
                )
            )
            async with context as response:
                if check is None:
                    response.stream = _OwnedHTTPStream(response.stream)
                if (
                    self._pre_generation_proofs
                    and check is not None
                    and response.status_code in {429, 503}
                ):
                    unavailable = (
                        "count_rate_limited" if response.status_code == 429 else "count_unavailable"
                    )
                elif response.status_code != 200:
                    raise PromptCountUnavailable("Meta prompt measurement is unavailable")
                raw = bytearray()
                if unavailable is None:
                    _reject_compressed_response(response)
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > 4096:
                            raise PromptCountUnavailable("Meta prompt measurement is invalid")
                        raw.extend(chunk)
        if check is not None:
            check()
        if unavailable is not None:
            # The exact count endpoint cannot generate. Export/count may have
            # occurred; this is not a claim of zero usage or a refunded charge.
            # The owned response/socket has settled before this proof escapes.
            raise PreGenerationUnavailable(unavailable, request_digest(body))
        value = decode_json(bytes(raw), 4096)
        if (
            type(value) is not dict
            or set(value) != {"object", "input_tokens"}
            or value["object"] != "response.input_tokens"
            or type(value["input_tokens"]) is not int
            or not 1 <= value["input_tokens"] <= MAX_SAFE_COUNT
        ):
            raise PromptCountUnavailable("Meta prompt measurement is invalid")
        return value["input_tokens"]

    async def prepare_complete(self, messages):
        """Count one exact nonstreaming request, with no shared Agent ticket."""
        from packages.providers.completion_budget import PreparedComplete
        from packages.providers.pre_generation import PreGenerationUnavailable
        from packages.providers.prompt_budget import (
            MAX_SAFE_COUNT,
            PromptCountUnavailable,
            PromptTokenCount,
            request_digest,
        )

        def limits_current():
            return (
                type(self.context_tokens) is int
                and 64 <= self.context_tokens <= MAX_SAFE_COUNT
                and type(self.max_tokens) is int
                and 16 <= self.max_tokens <= 65536
                and self.max_tokens < self.context_tokens
            )

        if not limits_current():
            raise PromptCountUnavailable("Explicit Meta complete context limit is required")
        owner, snapshot = asyncio.current_task(), current_agent_tools()
        captured = capture_agent_export_check()
        admission = capture_agent_export_admission()
        request_tools = (
            snapshot.available_tools if snapshot is not None else LEGACY_NATIVE_TOOL_ORDER
        )
        try:
            body = json.loads(json.dumps(self.body(messages, False), allow_nan=False))
            stamp, binding = request_digest(body), self._count_binding()
            binding_stamp = request_digest(binding)
            client = self.http
            headers = request_digest(dict(client.headers))
            transport, mounts = client._transport, tuple(client._mounts.items())

            def configuration():
                return (
                    client.follow_redirects,
                    client.trust_env,
                    client.timeout.as_dict(),
                    client._auth,
                    tuple(client.params.multi_items()),
                    tuple(
                        (
                            cookie.domain,
                            cookie.path,
                            cookie.name,
                            cookie.value,
                            cookie.secure,
                            cookie.expires,
                        )
                        for cookie in client.cookies.jar
                    ),
                    tuple(
                        (kind, tuple(hooks)) for kind, hooks in sorted(client.event_hooks.items())
                    ),
                )

            client_config = configuration()
        except Exception as exc:
            raise PromptCountUnavailable("Meta complete prompt admission is invalid") from exc

        def current(candidate=body):
            if not captured() or not agent_export_permitted():
                raise ProviderRefusal("Agent tool metadata disclosure changed")
            try:
                if (
                    asyncio.current_task() is not owner
                    or current_agent_tools() is not snapshot
                    or not limits_current()
                    or self.http is not client
                    or client.is_closed
                    or client._transport is not transport
                    or tuple(client._mounts.items()) != mounts
                    or configuration() != client_config
                    or request_digest(dict(client.headers)) != headers
                    or request_digest(self._count_binding()) != binding_stamp
                    or request_digest(self.body(messages, False)) != stamp
                    or request_digest(candidate) != stamp
                ):
                    raise PromptCountUnavailable("Meta complete prompt admission changed")
            except PromptCountUnavailable:
                raise
            except Exception as exc:
                raise PromptCountUnavailable("Meta complete prompt admission changed") from exc

        try:
            tokens = await self._input_tokens(client, body, current, admission)
            current()
            measured = PromptTokenCount(
                tokens,
                self.context_tokens,
                self.max_tokens,
                stamp,
                request_digest(
                    {
                        "provider": "meta",
                        "contract": "responses-complete-count-v1",
                        "configuration": binding,
                    }
                ),
            )
        except (
            ProviderCleanupError,
            ProviderRefusal,
            PreGenerationUnavailable,
            asyncio.CancelledError,
        ):
            raise
        except Exception as exc:
            raise PromptCountUnavailable("Meta complete prompt measurement is unavailable") from exc

        async def generate():
            current()
            return await self._complete_request(
                client, body, request_tools, check=current, admission=admission
            )

        return PreparedComplete(measured, generate)

    async def measure_prompt(self, messages):
        """Count this exact Responses request; this operation never generates."""
        from packages.providers.prompt_budget import (
            PromptCountUnavailable,
            PromptTokenCount,
            request_digest,
        )

        # A failed/replaced count cannot leave a prior ticket usable. Ordinary
        # Agent calls that never opted into measurement retain their interface.
        self._measurement_required = True
        self._measurement = None
        self._count_generation += 1
        generation = self._count_generation
        if self.context_tokens is None or self._count_cleanup_failed:
            raise PromptCountUnavailable("Explicit Meta context limit is required")
        try:
            # The count schema accepts the generation fields, including stream,
            # reasoning and structured text. Detach before the first await.
            body = json.loads(json.dumps(self.body(messages, True), allow_nan=False))
            stamp = request_digest(body)
            client, headers = self.http, dict(self.http.headers)
            binding = self._count_binding()
            tokens = await self._input_tokens(client, body)
            if (
                self.http is not client
                or client.is_closed
                or dict(client.headers) != headers
                or self._count_generation != generation
                or binding != self._count_binding()
                or request_digest(self.body(messages, True)) != stamp
            ):
                raise PromptCountUnavailable("Meta prompt measurement is invalid or stale")
            measured = PromptTokenCount(
                tokens,
                self.context_tokens,
                self.max_tokens,
                stamp,
                request_digest(
                    {"provider": "meta", "contract": "responses-count-v1", "configuration": binding}
                ),
            )
            self._measurement = _MetaPromptTicket(
                client, request_digest(headers), binding, measured
            )
            return measured
        except ProviderCleanupError:
            self._count_cleanup_failed = True
            raise
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise PromptCountUnavailable("Meta prompt measurement is unavailable") from exc

    def _generation_request(self, messages, stream):
        if not self._measurement_required:
            return self.http, self.body(messages, stream)
        from packages.providers.prompt_budget import PromptCountUnavailable, request_digest

        # Consume once before the first transport await, including on refusal.
        # Context assembly performs native awaits after its final count; only
        # this synchronous check binds the actual outgoing generation to it.
        ticket, self._measurement = self._measurement, None
        try:
            body = json.loads(json.dumps(self.body(messages, stream), allow_nan=False))
            if (
                ticket is None
                or self._count_cleanup_failed
                or self.http is not ticket.client
                or ticket.client.is_closed
                or request_digest(dict(ticket.client.headers)) != ticket.headers_sha256
                or self._count_binding() != ticket.binding
                or request_digest(body) != ticket.measurement.request_sha256
                or not ticket.measurement.fits
            ):
                raise PromptCountUnavailable("Meta generation measurement is missing or stale")
            return ticket.client, body
        except PromptCountUnavailable:
            raise
        except Exception as exc:
            raise PromptCountUnavailable("Meta generation measurement is missing or stale") from exc

    def _typed_body(self, messages, stream, tools):
        from packages.providers.meta_action_wire import action_schema, encode_action

        messages = [dict(message) for message in messages]
        wire = (
            "\nTyped response wire serialization v2: Reply with exactly one object "
            '{"action":{"tool":"<selected operation>","arguments":{...}}}. '
            "Each operation has its own closed argument shape in the response schema. "
            "Set declared optional fields to null when unused. Continue only work "
            "the objective still requires; finish proposes completion with its current "
            "objective_revision and actual verification evidence."
        )
        if "publish_ui" in tools:
            wire += (
                " For publish_ui, supply the create or update argument object directly; "
                "do not JSON-encode it as a string. Publication accepts no task, session, "
                "evidence or objective_revision metadata. Its native receipt proves "
                "publication only."
            )
        if "mcp_call" in tools:
            wire += (
                " For mcp_call, use server_id, mcp_tool and the target input object encoded "
                "in mcp_arguments_json. For mcp_list use nullable server_id, after, mcp_tool."
            )
        if "plugin_call" in tools:
            wire += " For plugin_call use plugin_id and JSON-encode input in plugin_arguments_json."
        if "run_task_harness" in tools:
            wire += " For run_task_harness use source_path, source_sha256 and input encoded in harness_input_json."
        if "run_task_program" in tools:
            wire += " For run_task_program supply the declared literal argv array including separate {input} and {output} placeholders; native code pins the executable and input bytes."
        if messages and messages[0].get("role") == "system":
            messages[0]["content"] += wire
        else:
            messages.insert(0, {"role": "system", "content": wire.strip()})
        for message in messages:
            if message.get("role") != "assistant":
                continue
            try:
                action = json.loads(message["content"])
                args = action["arguments"]
                if action["tool"] == "run_task_harness":
                    action["arguments"] = {
                        "source_path": args["source_path"],
                        "source_sha256": args["source_sha256"],
                        "harness_input_json": json.dumps(args["input"], allow_nan=False),
                    }
                elif action["tool"] == "mcp_call":
                    if type(args) is not dict or set(args) != {"server_id", "tool", "arguments"}:
                        raise ValueError("Malformed historical MCP arguments")
                    action["arguments"] = {
                        "server_id": args["server_id"],
                        "mcp_tool": args["tool"],
                        "mcp_arguments_json": json.dumps(args["arguments"]),
                    }
                elif action["tool"] == "mcp_list":
                    if type(args) is not dict or set(args) - {"server_id", "after", "tool"}:
                        raise ValueError("Malformed historical MCP listing arguments")
                    if "tool" in args:
                        args["mcp_tool"] = args.pop("tool")
                elif action["tool"] == "plugin_call":
                    if type(args) is not dict or set(args) != {"plugin_id", "arguments"}:
                        raise ValueError("Malformed historical plugin arguments")
                    action["arguments"] = {
                        "plugin_id": args["plugin_id"],
                        "plugin_arguments_json": json.dumps(args["arguments"], allow_nan=False),
                    }
                elif action["tool"] == "publish_ui":
                    _ui_spec_object(json.dumps(args, ensure_ascii=False, allow_nan=False))
                message["content"] = json.dumps(encode_action(action, tools=tools))
            except (ValueError, KeyError, TypeError, ProviderError):
                # A historical clipped/refused action remains opaque history;
                # never invent missing arguments or a successful tool result.
                pass
        return {
            "model": self.model,
            "input": messages,
            "stream": stream,
            "max_output_tokens": self.max_tokens,
            "reasoning": {"effort": self.effort},
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "kinaiya_tool_action_v2",
                    "strict": True,
                    "schema": action_schema(tools),
                }
            },
        }

    @property
    def chat_tools(self):
        # Structured actions are Agent's protocol and own the whole response.
        return not self.structured_actions

    @staticmethod
    def _responses_items(messages):
        """Map a reply's chat-style tool turns onto Responses input items."""
        items = []
        for message in messages:
            if message.get("role") == "tool":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": message["tool_call_id"],
                        "output": message["content"],
                    }
                )
            elif message.get("tool_calls"):
                if message.get("content"):
                    items.append({"role": "assistant", "content": message["content"]})
                items.extend(
                    {
                        "type": "function_call",
                        "call_id": call["id"],
                        "name": call["function"]["name"],
                        "arguments": call["function"]["arguments"],
                    }
                    for call in message["tool_calls"]
                )
            else:
                items.append(message)
        return items

    def body(self, messages, stream):
        from packages.providers.meta_policy import WONDER_STANDARD_MODEL

        offered = offered_tools() if stream and self.chat_tools else None
        if offered is not None:
            messages = self._responses_items(messages)
        result = self._body(messages, stream)
        if offered is not None:
            result["tools"] = [
                {
                    "type": "function",
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": copy.deepcopy(tool.parameters),
                    # Optional parameters are not expressible in strict schemas.
                    "strict": False,
                }
                for tool in offered.tools
            ]
            result["tool_choice"] = offered.choice
        if self.model == WONDER_STANDARD_MODEL:
            result["store"] = False
        return result

    def _body(self, messages, stream):
        snapshot = current_agent_tools()
        tools = snapshot.available_tools if snapshot is not None else LEGACY_NATIVE_TOOL_ORDER
        if self.structured_actions and self.action_format == "typed-v2":
            return self._typed_body(messages, stream, tools)
        if self.structured_actions:
            messages = [dict(message) for message in messages]
            wire = (
                "\nStrict response wire serialization: "
                "The adapter converts these fields into the logical tool arguments. Set unused "
                "nullable fields to null. For finish, summary and objective_revision are required "
                "and the revision must equal the current objective revision. Continue tool work "
                "until the objective has actual verification evidence."
            )
            if "plugin_call" in tools:
                wire += (
                    "\nFor plugin_call, put the approved id in plugin_id and JSON-encode "
                    "the input object in plugin_arguments_json."
                )
            if "run_task_harness" in tools:
                wire += " For run_task_harness use source_path, source_sha256 and input encoded in harness_input_json."
            if "run_task_program" in tools:
                wire += " For run_task_program use interpreter, source_path/source_sha256, entrypoint_path/entrypoint_sha256, input_path/input_sha256, fresh output_path, literal argv array and timeout_s; set unrelated fields null."
            if snapshot is not None and snapshot.decisions_advice:
                wire += (
                    " For consult_model, set purpose and prompt and leave unrelated fields null."
                )
            if "publish_ui" in tools:
                wire += (
                    "\nFor publish_ui, JSON-encode the complete logical publication argument object "
                    "into arguments.ui_spec_json (at most 48 KiB in UTF-8). Create uses title, "
                    "summary, components and optional layout; update uses artifact_id, expected_revision "
                    "and updates. Put no native metadata or evidence in that object. All other "
                    "arguments fields must be null for publish_ui."
                )
            if "mcp_call" in tools:
                wire += (
                    "\nFor mcp_call, put the configured server id in arguments.server_id, "
                    "the exact tool name in arguments.mcp_tool, and JSON-encode the target "
                    "argument object into arguments.mcp_arguments_json. For mcp_list, use "
                    "server_id, optional after and optional mcp_tool for schema selection."
                )
            if "tool_catalog" in tools:
                wire += (
                    "\nFor tool_catalog, only kind, name, server_id, query and after may be non-null. "
                    "Set every other argument field, including objective_revision, to null. "
                    "Its native result acknowledges inspection; then continue the actual requested work."
                )
            if messages and messages[0].get("role") == "system":
                messages[0]["content"] += wire
            else:
                messages.insert(0, {"role": "system", "content": wire.strip()})
            for message in messages:
                if message.get("role") != "assistant":
                    continue
                try:
                    action = json.loads(message["content"])
                    args = action["arguments"]
                    if action["tool"] == "run_task_harness":
                        action["arguments"] = {
                            "source_path": args["source_path"],
                            "source_sha256": args["source_sha256"],
                            "harness_input_json": json.dumps(args["input"], allow_nan=False),
                        }
                    elif action["tool"] == "mcp_call":
                        action["arguments"] = {
                            "server_id": args["server_id"],
                            "mcp_tool": args["tool"],
                            "mcp_arguments_json": json.dumps(args["arguments"]),
                        }
                    elif action["tool"] == "mcp_list" and "tool" in args:
                        args["mcp_tool"] = args.pop("tool")
                    elif action["tool"] == "plugin_call":
                        action["arguments"] = {
                            "plugin_id": args["plugin_id"],
                            "plugin_arguments_json": json.dumps(args["arguments"], allow_nan=False),
                        }
                    elif action["tool"] == "publish_ui":
                        encoded = json.dumps(
                            args, ensure_ascii=False, allow_nan=False, separators=(",", ":")
                        )
                        _ui_spec_object(encoded)
                        action["arguments"] = {"ui_spec_json": encoded}
                    message["content"] = json.dumps(action)
                except (ValueError, KeyError, TypeError, ProviderError):
                    pass
        body = {
            "model": self.model,
            "input": messages,
            "stream": stream,
            "max_output_tokens": self.max_tokens,
            "reasoning": {"effort": self.effort},
        }
        if self.structured_actions:
            fields = {
                key: {"type": ["string", "null"]}
                for key in (
                    "path",
                    "content",
                    "pattern",
                    "command",
                    "summary",
                    "skill_id",
                    "resource",
                    "plugin_id",
                    "plugin_arguments_json",
                )
            }
            fields.update(
                {
                    key: {"type": ["integer", "null"]}
                    for key in ("objective_revision", "max_bytes", "after", "limit", "max_chars")
                }
            )
            fields["timeout_s"] = {"type": ["number", "null"]}
            if snapshot is not None and snapshot.decisions_advice:
                fields["purpose"] = {"type": ["string", "null"]}
                fields["prompt"] = {"type": ["string", "null"], "maxLength": 8000}
            fields["event_ids"] = {"type": ["array", "null"], "items": {"type": "string"}}
            fields["server_id"] = {"type": ["string", "null"]}
            fields["mcp_tool"] = {
                "type": ["string", "null"],
                "description": "Exact MCP tool name for mcp_call or selected-schema mcp_list.",
            }
            fields["mcp_arguments_json"] = {
                "type": ["string", "null"],
                "description": "For mcp_call: JSON-encode the target tool's full argument object in this string. The adapter decodes it into arguments.",
            }
            fields["ui_spec_json"] = {
                "type": ["string", "null"],
                "maxLength": _UI_SPEC_MAX_BYTES,
                "description": "For publish_ui only: JSON-encode its complete create or update argument object, at most 48 KiB UTF-8. All other argument fields must be null. Native storage validates the publication schema.",
            }
            if "run_task_harness" in tools:
                fields.update(
                    {
                        "source_path": {"type": ["string", "null"]},
                        "source_sha256": {"type": ["string", "null"]},
                        "harness_input_json": {"type": ["string", "null"], "maxLength": 65536},
                    }
                )
            if "run_task_program" in tools:
                fields.update(
                    {
                        key: {"type": ["string", "null"]}
                        for key in (
                            "interpreter",
                            "source_path",
                            "source_sha256",
                            "entrypoint_path",
                            "entrypoint_sha256",
                            "input_path",
                            "input_sha256",
                            "output_path",
                        )
                    }
                )
                fields["argv"] = {
                    "type": ["array", "null"],
                    "items": {"type": "string"},
                    "minItems": 2,
                    "maxItems": 32,
                }
            for action, optional_fields in (
                ("select_context", ("max_chars",)),
                ("skill_load", ("skill_id", "resource")),
                ("plugin_call", ("plugin_id", "plugin_arguments_json")),
                ("mcp_call", ("server_id", "mcp_tool", "mcp_arguments_json")),
                ("publish_ui", ("ui_spec_json",)),
            ):
                if action not in tools:
                    for name in optional_fields:
                        fields.pop(name)
            if "tool_catalog" in tools:
                fields.update(
                    {
                        "kind": {
                            "type": ["string", "null"],
                            "enum": ["native", "mcp", "skill", "plugin", None],
                        },
                        "name": {"type": ["string", "null"], "minLength": 1, "maxLength": 512},
                        "query": {"type": ["string", "null"], "maxLength": 80},
                        "server_id": {"type": ["string", "null"]},
                    }
                )
            schema = {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "tool": {
                        "type": "string",
                        "enum": list(tools),
                    },
                    "arguments": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": fields,
                        "required": list(fields),
                    },
                },
                "required": ["tool", "arguments"],
            }
            body["text"] = {
                "format": {
                    "type": "json_schema",
                    "name": "kinaiya_tool_action",
                    "strict": True,
                    "schema": schema,
                }
            }
        return body

    async def complete(self, messages):
        snapshot = current_agent_tools()
        request_tools = (
            snapshot.available_tools if snapshot is not None else LEGACY_NATIVE_TOOL_ORDER
        )
        client, body = self._generation_request(messages, False)
        return await self._complete_request(client, body, request_tools)

    async def _complete_request(self, client, body, request_tools, *, check=None, admission=None):
        from packages.providers.complete_http import complete_stream
        from packages.providers.decision_capture import capture_request, capture_response

        wire_name = body.get("text", {}).get("format", {}).get("name")
        body = copy.deepcopy(body)
        binding, headers, origin = self._count_binding(), dict(client.headers), str(client.base_url)
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        if check is not None:
            check(body)
        await capture_request(self, body, "responses")
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        if (
            self.http is not client
            or self._count_binding() != binding
            or dict(client.headers) != headers
            or str(client.base_url) != origin
        ):
            raise ProviderRefusal("Meta capture transport binding changed")
        async with self._generation_deadline():
            if check is not None:
                check(body)
            # Both measured and legacy complete requests use the same original
            # stream owner, including response-hook waits and EOF close. A new
            # total deadline must not interrupt an unowned legacy close.
            async with complete_stream(
                client,
                "responses",
                body,
                (lambda: check(body)) if check is not None else (lambda: None),
                _OwnedHTTPStream,
                admission=admission,
                purpose="complete_generation",
            ) as response:
                _reject_compressed_response(response)
                collected = bytearray()
                # Real HTTP streams are read as raw entity bytes. A preloaded
                # response is supported for in-process transport fixtures.
                chunks = (
                    response.aiter_bytes() if response.is_stream_consumed else response.aiter_raw()
                )
                async for chunk in chunks:
                    if len(collected) + len(chunk) > _COMPLETE_MAX_RAW_BYTES:
                        raise ProviderError("Meta complete response exceeds its native byte bound")
                    collected.extend(chunk)
                raw = bytes(collected)
            if check is not None:
                check(body)
        capture_response(raw)
        if response.is_error:
            raise ProviderError(f"Meta HTTP {response.status_code}; no automatic provider fallback")
        try:
            data = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            raise ProviderError("Meta returned invalid response JSON") from exc
        if type(data) is dict and data.get("status") in ("failed", "incomplete"):
            from packages.providers.prompt_budget import request_digest
            from packages.providers.response_diagnostics import (
                meta_failure_diagnostic,
                settled_output_budget_diagnostic,
            )

            request_sha256 = request_digest(body)
            attempt = _output_budget_attempt.get()
            if (
                check is not None
                and type(self) is MetaResponsesProvider
                and type(attempt) is _OutputBudgetAttempt
                and attempt.provider is self
                and attempt.owner is asyncio.current_task()
                and not attempt.consumed
                and attempt.request_sha256 == request_sha256
                and 200 <= response.status_code < 300
                and response.is_stream_consumed
                and response.is_closed
                and (
                    diagnostic := settled_output_budget_diagnostic(
                        raw, request_sha256, body.get("max_output_tokens")
                    )
                )
                is not None
            ):
                # EOF, the original owned close, and total-deadline success
                # fences already completed. The stricter full-object parser
                # grants no authority to ambiguous/partial output or actions.
                check(body)
                raise SettledOutputBudgetExhaustion(
                    diagnostic,
                    attempt,
                    capture_agent_export_check(),
                    _proof=_SETTLED_OUTPUT_BUDGET,
                ) from None
            raise MetaResponseError(meta_failure_diagnostic(data, request_sha256))
        messages = [item for item in data.get("output", []) if item.get("type") == "message"]
        final_messages = [
            item for item in messages if item.get("phase") in {"final", "final_answer"}
        ]
        texts = [
            part["text"]
            for item in final_messages or messages
            if item.get("phase") != "commentary"
            for part in item.get("content", [])
            if part.get("type") == "output_text"
        ]
        if not texts:
            raise ProviderError("Meta returned no output text")
        text = "".join(texts)
        if wire_name == "kinaiya_tool_action_v2":
            from packages.providers.meta_action_wire import TypedWireError, decode_action

            envelope = _closed_json_object(text, _TYPED_WIRE_MAX_BYTES, "typed_wire")
            try:
                action = decode_action(envelope, request_tools)
            except TypedWireError as exc:
                raise ActionDecodeError("typed_wire", "schema") from exc
            if action["tool"] not in request_tools:
                # Preserve the existing native membership refusal without
                # interpreting an unavailable gateway's argument payload.
                return json.dumps(action)
            if action["tool"] == "publish_ui":
                action["arguments"] = _ui_spec_object(
                    json.dumps(
                        action["arguments"],
                        ensure_ascii=False,
                        allow_nan=False,
                        separators=(",", ":"),
                    )
                )
            # Foreign JSON-input strings retain their existing decoder and
            # serialization semantics; native gateway validation still applies.
            return json.dumps(_gateway_action_object(action))
        if self.structured_actions:
            try:
                action = json.loads(text)
            except (ValueError, RecursionError) as exc:
                raise ProviderError("Meta returned invalid structured action JSON") from exc
            if not isinstance(action, dict) or not isinstance(action.get("arguments"), dict):
                raise ProviderError("Meta structured action requires an arguments object")
            allowed = body["text"]["format"]["schema"]["properties"]["tool"]["enum"]
            if action.get("tool") in NATIVE_TOOL_ORDER and action["tool"] not in allowed:
                # This is a rejection envelope for the native membership fence,
                # never a decoded executable action. Do not process unavailable
                # gateway arguments or accidentally turn them into other tools.
                rejected = _closed_json_object(text, _UI_WIRE_MAX_BYTES, "unavailable_action")
                if set(rejected) != {"tool", "arguments"}:
                    raise ActionDecodeError("unavailable_action", "field_shape")
                return json.dumps({"tool": rejected["tool"], "arguments": {}})
            if isinstance(action, dict) and action.get("tool") == "publish_ui":
                action = _closed_json_object(text, _UI_WIRE_MAX_BYTES, "ui_wire")
                if set(action) != {"tool", "arguments"} or type(action["arguments"]) is not dict:
                    raise ActionDecodeError("ui_wire", "field_shape")
                wire_args = action["arguments"]
                fields = body["text"]["format"]["schema"]["properties"]["arguments"]["properties"]
                if set(wire_args) - set(fields):
                    raise ActionDecodeError("ui_wire", "unknown_fields")
                active = {key: value for key, value in wire_args.items() if value is not None}
                if set(active) != {"ui_spec_json"}:
                    raise ActionDecodeError("ui_wire", "argument_fields")
                try:
                    action["arguments"] = _ui_spec_object(active["ui_spec_json"])
                except ActionDecodeError as exc:
                    if (
                        type(exc) is ActionDecodeError
                        and exc.stage == "ui_arguments"
                        and exc.reason == "json_syntax"
                        and check is not None
                        and data.get("status") == "completed"
                        and "publish_ui" in request_tools
                    ):
                        # The prepared path drained the original response and
                        # confirmed owned close before parsing. No native tool
                        # has received these rejected arguments. Never retry
                        # this consumed request or repair its JSON here.
                        from packages.providers.prompt_budget import request_digest

                        check(body)
                        raise SettledPublicationRejection(request_digest(body)) from None
                    raise
                return json.dumps(action, ensure_ascii=False, allow_nan=False)
            if action.get("tool") == "tool_catalog":
                action = _closed_json_object(text, 16384, "catalog_wire")
                fields = body["text"]["format"]["schema"]["properties"]["arguments"]["properties"]
                if (
                    set(action) != {"tool", "arguments"}
                    or type(action["arguments"]) is not dict
                    or set(action["arguments"]) - set(fields)
                    or any(
                        value is not None
                        and key not in {"kind", "name", "server_id", "query", "after"}
                        for key, value in action["arguments"].items()
                    )
                ):
                    raise ActionDecodeError("catalog_wire", "schema")
                action["arguments"] = {
                    key: value for key, value in action["arguments"].items() if value is not None
                }
                # The shared strict parser validates combinations and real
                # integer kinds at the native inspection boundary.
                return json.dumps(action, ensure_ascii=False, allow_nan=False)
            if (
                isinstance(action, dict)
                and isinstance(action.get("arguments"), dict)
                and action["arguments"].get("ui_spec_json") is not None
            ):
                raise ActionDecodeError("ui_wire", "unexpected_ui_field")
            action["arguments"] = {
                key: value for key, value in action["arguments"].items() if value is not None
            }
            return json.dumps(_gateway_action_object(action))
        return text

    async def stream(self, messages):
        client, body = self._generation_request(messages, True)
        if not agent_export_permitted():
            raise ProviderRefusal("Agent tool metadata disclosure changed")
        terminal = False
        assembler = ToolCallAssembler() if self.chat_tools and offered_tools() is not None else None
        async with client.stream("POST", "responses", json=body) as response:
            if _http_cleanup_owned.get():
                response.stream = _OwnedHTTPStream(response.stream)
            if response.is_error:
                raise ProviderError(f"Meta HTTP {response.status_code}")
            async for line in response.aiter_lines():
                if not line.startswith("data: ") or line[6:] == "[DONE]":
                    continue
                event = json.loads(line[6:])
                if event.get("type") == "response.output_text.delta":
                    yield event["delta"]
                elif (
                    assembler is not None
                    and event.get("type") == "response.output_item.done"
                    and isinstance(event.get("item"), dict)
                    and event["item"].get("type") == "function_call"
                ):
                    item = event["item"]
                    try:
                        assembler.add(
                            len(assembler.parts),
                            call_id=item.get("call_id"),
                            name=item.get("name"),
                            arguments=item.get("arguments"),
                        )
                    except ToolCallError as exc:
                        raise ProviderRefusal(f"Meta response refused: {exc}") from exc
                elif event.get("type") == "response.completed":
                    terminal = True
                elif event.get("type") in {"response.failed", "response.incomplete", "error"}:
                    # A stream failure alone does not establish output exhaustion.
                    message = {
                        "response.failed": "Meta streaming response failed",
                        "response.incomplete": "Meta streaming response did not complete",
                        "error": "Meta streaming response error",
                    }[event["type"]]
                    raise ProviderError(message)
        if not terminal:
            raise ProviderError("Meta stream disconnected before completion")
        if assembler is not None and assembler.parts:
            try:
                calls = assembler.calls()
            except ToolCallError as exc:
                raise ProviderRefusal(f"Meta response refused: {exc}") from exc
            yield calls

    async def close(self):
        await self.http.aclose()
