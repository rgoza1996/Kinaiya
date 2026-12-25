"""Provider-neutral function calling for one conversational reply.

An adapter offers tools only when the current task opted in with `offer_tools`.
Without that, requests are byte-for-byte what they were, and any tool output
from a model is still refused.
"""

import json
from contextvars import ContextVar
from dataclasses import dataclass, field

MAX_CALLS = 4
MAX_ARGUMENT_BYTES = 4096
MAX_ID_CHARS = 256


@dataclass(frozen=True)
class ChatTool:
    name: str
    description: str
    parameters: dict


@dataclass(frozen=True)
class ChatToolCall:
    """One untrusted request. `arguments` is None when it is not a JSON object."""

    call_id: str
    name: str
    arguments_json: str

    @property
    def arguments(self):
        try:
            value = json.loads(self.arguments_json or "{}")
        except (ValueError, RecursionError):
            return None
        return value if type(value) is dict else None


@dataclass(frozen=True)
class ChatToolCalls:
    """The last item of a stream that ended by asking for tools."""

    calls: tuple[ChatToolCall, ...]


@dataclass
class OfferedTools:
    tools: tuple[ChatTool, ...]
    choice: str = field(default="auto")


_offered: ContextVar[OfferedTools | None] = ContextVar("kinaiya_chat_tools", default=None)


def offer_tools(tools) -> OfferedTools:
    """Offer tools for the rest of the current task. Call from the task that owns the reply."""
    offered = OfferedTools(tuple(tools))
    _offered.set(offered)
    return offered


def offered_tools() -> OfferedTools | None:
    return _offered.get()


def supports_chat_tools(provider) -> bool:
    """See through resource wrappers; never infer support from a model name."""
    for _ in range(4):
        if getattr(provider, "chat_tools", False) is True:
            return True
        provider = getattr(provider, "provider", None)
        if provider is None:
            return False
    return False


class ToolCallError(ValueError):
    pass


class ToolCallAssembler:
    """Bound and join streamed call fragments, keyed by the provider's index."""

    def __init__(self):
        self.parts = {}

    def add(self, index, *, call_id=None, name=None, arguments=None):
        if type(index) is not int or not 0 <= index < MAX_CALLS:
            raise ToolCallError("tool call index")
        part = self.parts.setdefault(index, {"id": "", "name": "", "arguments": ""})
        for key, value in (("id", call_id), ("name", name)):
            if value is None or value == "":
                continue
            if type(value) is not str or len(value) > MAX_ID_CHARS:
                raise ToolCallError("tool call identity")
            if part[key] and part[key] != value:
                raise ToolCallError("tool call identity changed")
            part[key] = value
        if arguments is not None:
            if type(arguments) is not str:
                raise ToolCallError("tool call arguments")
            part["arguments"] += arguments
            if len(part["arguments"].encode("utf-8", "surrogatepass")) > MAX_ARGUMENT_BYTES:
                raise ToolCallError("tool call argument bound")

    def calls(self):
        result = []
        for index in sorted(self.parts):
            part = self.parts[index]
            if not part["id"] or not part["name"]:
                raise ToolCallError("incomplete tool call")
            result.append(ChatToolCall(part["id"], part["name"], part["arguments"]))
        if len({call.call_id for call in result}) != len(result):
            raise ToolCallError("duplicate tool call identity")
        return ChatToolCalls(tuple(result))
