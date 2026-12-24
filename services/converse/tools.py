"""Experimental read-only tools a Converse model may call during its own reply.

Off unless the owner turns it on. Converse still grants no permission, performs
no work and contacts no service here: Agent keeps files, network, shell and
approvals. A tool result is untrusted context for the reply, never authority.
"""

import json
from contextlib import aclosing
from dataclasses import dataclass
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from packages.contracts.models import AppendRequest
from packages.providers.chat_tools import (
    ChatTool,
    ChatToolCalls,
    offer_tools,
    supports_chat_tools,
)
from packages.providers.disclosure import combine_scopes, scope_allowed
from packages.providers.prompt_budget import endpoint_checks_context
from packages.providers.text import ProviderRefusal
from services.converse.context_budget import ContextBudgetBuilder, ContextBudgetOverflow
from services.converse.intent import ConverseIntent

MAX_ROUNDS = 2
MAX_MATCHES = 5
MAX_SNIPPET = 300
MAX_QUERY = 200

TOOLS = (
    ChatTool(
        "get_current_time",
        "Get the current date and time. Use it for questions about today, now or the time "
        "in another place.",
        {
            "type": "object",
            "properties": {
                "timezone": {
                    "type": "string",
                    "description": "Optional IANA time zone, for example America/Los_Angeles.",
                }
            },
            "additionalProperties": False,
        },
    ),
    ChatTool(
        "search_conversation",
        "Search earlier messages in this conversation by keyword. Use it when the user refers "
        "to something you cannot see.",
        {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "A few keywords to look for."}
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    ),
)
_NAMES = {tool.name for tool in TOOLS}


@dataclass(frozen=True)
class ToolResult:
    outcome: str  # completed | refused | failed
    content: dict
    scopes: tuple = ("public_synthetic",)


def _refused(reason):
    return ToolResult("refused", {"error": reason})


class ConverseTools:
    """The durable owner switch. Anything unreadable means off."""

    def __init__(self, path=None):
        self.setting = ConverseIntent(path, initial_enabled=False)

    def enabled(self):
        try:
            return self.setting.read().enabled
        except (OSError, ValueError):
            return False


def current_time(arguments, *, now=None):
    if set(arguments) - {"timezone"}:
        return _refused("Only timezone is accepted.")
    now = now or datetime.now(UTC)
    name = arguments.get("timezone")
    if name in (None, ""):
        local = now.astimezone()
    elif type(name) is not str or len(name) > 64:
        return _refused("Unknown time zone.")
    else:
        try:
            local = now.astimezone(ZoneInfo(name))
        except (ZoneInfoNotFoundError, ValueError, OSError):
            return _refused("Unknown time zone.")
    return ToolResult(
        "completed",
        {
            "local_time": local.strftime("%Y-%m-%d %H:%M"),
            "weekday": local.strftime("%A"),
            "time_zone": str(local.tzname()),
            "utc_offset": local.strftime("%z"),
        },
    )


def _snippet(text, terms):
    lowered = text.lower()
    first = min((at for term in terms if (at := lowered.find(term)) >= 0), default=0)
    start = max(0, first - MAX_SNIPPET // 3)
    part = text[start : start + MAX_SNIPPET]
    return ("…" if start else "") + part + ("…" if start + MAX_SNIPPET < len(text) else "")


def match_messages(messages, query):
    """Rank by distinct matching words, then recency; answer in spoken order."""
    terms = list(dict.fromkeys(query.lower().split()))[:16]
    ranked = []
    for position, message in enumerate(messages):
        text = message.get("content")
        if message.get("role") not in {"user", "assistant"} or not isinstance(text, str):
            continue
        score = sum(term in text.lower() for term in terms)
        if score:
            ranked.append((score, position, message["role"], text))
    best = sorted(ranked, key=lambda row: (-row[0], -row[1]))[:MAX_MATCHES]
    return [
        {"speaker": "user" if role == "user" else "you", "text": _snippet(text, terms)}
        for _, _, role, text in sorted(best, key=lambda row: row[1])
    ]


class ToolTurn:
    """Tools for one reply. Create it inside the task that measures and streams it."""

    def __init__(self, runtime, source, provider, *, current, check, on_scopes, native=None):
        self.runtime, self.source, self.provider = runtime, source, provider
        self.current, self.check, self.on_scopes = current, check, on_scopes
        self.native = native
        self.offered = offer_tools(TOOLS)

    async def _append(self, request):
        if self.native is not None:
            return await self.native("append", request)
        return await self.runtime.journal.append(request)

    async def _search(self, arguments):
        query = arguments.get("query")
        if set(arguments) != {"query"} or type(query) is not str or not query.strip():
            return _refused("A query is required.")
        if len(query) > MAX_QUERY:
            return _refused("The query is too long.")
        # The reply's own history rules apply: corrections, disclosure scope and
        # delivery are already folded in, so a search cannot reveal more.
        builder = ContextBudgetBuilder(
            self.runtime.journal,
            self.source,
            self.provider,
            personality="",
            runtime_id=self.runtime._runtime_id,
            current=self.current,
            native=self.native,
        )
        projection = await builder.complete_unmeasured()
        return ToolResult(
            "completed",
            {"matches": match_messages(projection.messages[:-1], query)},
            tuple(projection.consumed_scopes) or ("public_synthetic",),
        )

    async def _run(self, call):
        arguments = call.arguments
        if call.name not in _NAMES:
            return _refused("This tool does not exist.")
        if arguments is None:
            return _refused("Arguments must be a JSON object.")
        if call.name == "get_current_time":
            return current_time(arguments)
        try:
            return await self._search(arguments)
        except Exception:
            if not self.current():
                raise
            return ToolResult("failed", {"error": "The search is unavailable right now."})

    async def _record(self, call, result, position):
        """Leave evidence that a tool ran, without its arguments or its result."""
        await self._append(
            AppendRequest(
                session_id=self.source.session_id,
                thread_id=self.source.thread_id,
                epoch=self.source.epoch,
                kind="converse.tool_call",
                causes=[self.source.event_id],
                payload={
                    "source_event_id": self.source.event_id,
                    "tool": call.name if call.name in _NAMES else "unknown",
                    "outcome": result.outcome,
                },
                idempotency_key=f"converse-tool:{self.source.event_id}:{position}",
            )
        )

    async def _measured(self, messages):
        await self.check()
        if endpoint_checks_context(self.provider):
            return  # The endpoint refuses a request that does not fit.
        measure = getattr(self.provider, "measure_prompt", None)
        if callable(measure) and not (await measure(messages)).fits:
            raise ContextBudgetOverflow()

    async def stream(self, messages):
        """Yield only spoken text; run at most MAX_ROUNDS rounds of tools."""
        spoken, position = False, 0
        for remaining in range(MAX_ROUNDS, -1, -1):
            requested, text, joined = None, [], not spoken
            async with aclosing(self.provider.stream(messages)) as source:
                async for item in source:
                    if type(item) is ChatToolCalls:
                        requested = item
                        continue
                    if not joined and item.strip():
                        yield " "
                        joined = True
                    spoken = spoken or bool(item.strip())
                    text.append(item)
                    yield item
            if requested is None:
                return
            if not remaining:
                raise ProviderRefusal("The model kept asking for tools instead of answering")
            if not self.current():
                return
            results = []
            for call in requested.calls:
                result = await self._run(call)
                scope = combine_scopes(*result.scopes)
                if not scope_allowed(self.provider.info, scope):
                    result = _refused("That information cannot be shared with this model.")
                    scope = "public_synthetic"
                if not self.current():
                    return
                await self._record(call, result, position)
                position += 1
                self.on_scopes((scope,))
                results.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.call_id,
                        "content": json.dumps(result.content, ensure_ascii=False),
                    }
                )
            messages = [
                *messages,
                {
                    "role": "assistant",
                    "content": "".join(text),
                    "tool_calls": [
                        {
                            "id": call.call_id,
                            "type": "function",
                            "function": {
                                "name": call.name,
                                "arguments": call.arguments_json or "{}",
                            },
                        }
                        for call in requested.calls
                    ],
                },
                *results,
            ]
            if remaining == 1:
                self.offered.choice = "none"  # The last request must answer.
            await self._measured(messages)
            if not self.current():
                return


def begin_tools(runtime, source, provider, **bindings):
    settings = getattr(runtime, "tools", None)
    if settings is None or not supports_chat_tools(provider) or not settings.enabled():
        return None
    return ToolTurn(runtime, source, provider, **bindings)
