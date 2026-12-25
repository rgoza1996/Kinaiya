"""Explicit in-memory submit semantics for downstream Agent test doubles.

These fixtures do not qualify SQLite transactions, authentication or persistence.
Their recorded entry lists are the truth; a separate empty cache cannot establish
absence after a test copies journal history into a recovered fixture.
"""

import asyncio
import copy

import pytest

from packages.contracts.agent_submit import (
    AgentSubmitConflict,
    AgentSubmitLookupRequest,
    AgentSubmitLookupResult,
    AgentSubmitReceipt,
    AgentSubmitUnavailable,
    submit_entry,
    submit_request,
)
from packages.contracts.models import AppendRequest, Session
from packages.providers import decision_capture
from services.decisions import runtime as decisions_runtime


class CaptureClock:
    """Stand in for `asyncio` where Decisions capture limits a journal call to 0.5 s.

    A stalled machine must not reach that limit in a test about something else (#771).
    A test that holds a call to reach the limit expires it at that moment instead.
    """

    def __init__(self):
        self.limits = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    def timeout(self, delay):
        if delay != 0.5:
            return asyncio.timeout(delay)
        self.limits.append(asyncio.timeout(30))
        return self.limits[-1]

    def expire(self):
        """End the limit that is running now, exactly as if its time had passed."""
        self.limits[-1].reschedule(asyncio.get_running_loop().time())


@pytest.fixture
def real_capture_limits():
    """Request this to keep the real 0.5 s limits."""


@pytest.fixture(autouse=True)
def capture_clock(request, monkeypatch):
    clock = CaptureClock()
    if "real_capture_limits" not in request.fixturenames:
        monkeypatch.setattr(decision_capture, "asyncio", clock)
        monkeypatch.setattr(decisions_runtime, "asyncio", clock)
    return clock


def _snapshot(value):
    if isinstance(value, (AppendRequest, AgentSubmitLookupRequest)):
        value = value.model_dump(mode="python", warnings="error")
    return copy.deepcopy(value)


class InMemorySubmitProtocol:
    """Test-only native protocol over the subclass's actual append/entries state."""

    def __init__(self):
        self._submit_lock = asyncio.Lock()

    def _recorded_submits(self):
        recorded = {}
        event_ids, sequences, native_keys = set(), set(), set()
        for value in self.entries:
            raw = _snapshot(value)
            if type(raw) is not dict:
                raise AgentSubmitUnavailable()
            payload = raw.get("payload")
            command = raw.get("kind") == "agent.command"
            if command and (
                type(payload) is not dict
                or payload.get("op")
                not in {
                    "submit",
                    "steer-requested",
                    "steer-rejected",
                    "steer-applied",
                    "interrupt",
                    "disclosure-narrowed",
                }
            ):
                raise AgentSubmitUnavailable()
            native_key = raw.get("idempotency_key")
            submit_key = (
                type(native_key) is str
                and native_key.startswith("agent:")
                and native_key.endswith(":agent.command:1")
            )
            if not submit_key and (type(payload) is not dict or payload.get("op") != "submit"):
                continue
            entry = submit_entry(raw)
            # The MCP fixture separately retains authenticated adapter writers.
            writers = getattr(self, "_writers", None)
            if writers is not None and writers.get(entry.event_id) != "agent":
                raise AgentSubmitUnavailable()
            key = entry.session_id, entry.payload["idempotency_key"]
            if (
                key in recorded
                or entry.event_id in event_ids
                or entry.sequence in sequences
                or entry.idempotency_key in native_keys
            ):
                raise AgentSubmitUnavailable()
            recorded[key] = entry
            event_ids.add(entry.event_id)
            sequences.add(entry.sequence)
            native_keys.add(entry.idempotency_key)
        return recorded

    async def admit_submit(self, request):
        try:
            proposal = submit_request(_snapshot(request))
            key = proposal.session_id, proposal.payload["idempotency_key"]
            async with self._submit_lock:
                recorded = self._recorded_submits()
                if key in recorded:
                    receipt = AgentSubmitReceipt(disposition="retained", entry=recorded[key])
                    try:
                        return receipt.validate_request(proposal)
                    except ValueError:
                        raise AgentSubmitConflict() from None
                if any(
                    entry.idempotency_key == proposal.idempotency_key for entry in recorded.values()
                ):
                    raise AgentSubmitConflict()
                acknowledged = submit_entry(
                    _snapshot(await self.append(proposal.model_copy(deep=True)))
                )
                canonical = self._recorded_submits().get(key)
                if canonical is None or canonical != acknowledged:
                    raise AgentSubmitUnavailable()
                return AgentSubmitReceipt(disposition="created", entry=canonical).validate_request(
                    proposal
                )
        except AgentSubmitConflict:
            raise
        except Exception:
            raise AgentSubmitUnavailable() from None

    async def lookup_submit(self, request):
        try:
            query = AgentSubmitLookupRequest.model_validate(_snapshot(request), strict=True)
            async with self._submit_lock:
                entry = self._recorded_submits().get((query.session_id, query.idempotency_key))
                result = AgentSubmitLookupResult(
                    status="unobserved" if entry is None else "recorded", entry=entry
                )
                try:
                    return result.validate_request(query)
                except ValueError:
                    raise AgentSubmitConflict() from None
        except AgentSubmitConflict:
            raise
        except Exception:
            raise AgentSubmitUnavailable() from None


@pytest.fixture
def native_agent_journal(tmp_path, request):
    """Real SQLite setup for downstream steering, not mode qualification."""
    from services.session.store import LocalJournal, Store

    session = Session.model_validate(
        request.module.SESSION.model_dump(mode="python", warnings="error"), strict=True
    )
    store = Store(tmp_path / "native-session.sqlite")
    try:
        with store.lock, store.db:
            store.db.execute(
                "INSERT INTO sessions(session_id,value) VALUES (?,?)",
                (session.session_id, session.model_dump_json()),
            )
        yield LocalJournal(store, "agent")
    finally:
        store.close()
