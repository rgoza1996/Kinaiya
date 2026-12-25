import asyncio
import copy
import json

import httpx

from packages.contracts.agent_advice import (
    MAX_ADVICE_EXPORT_RESPONSE_BYTES,
    AgentAdviceExportAdmission,
    AgentAdviceExportRequest,
)
from packages.contracts.agent_control import (
    AgentControlSnapshot,
    AgentSteerAdmissionRequest,
    AgentSteerLookupResult,
    AgentSteerReceipt,
)
from packages.contracts.agent_export import (
    MAX_AGENT_EXPORT_BYTES,
    AgentExportAdmission,
    AgentExportRequest,
    agent_export_json,
)
from packages.contracts.agent_submit import (
    AGENT_SUBMIT_ADMISSION_TIMEOUT_S,
    AGENT_SUBMIT_LOOKUP_TIMEOUT_S,
    MAX_AGENT_SUBMIT_BYTES,
    MAX_AGENT_SUBMIT_LOOKUP_BYTES,
    MAX_AGENT_SUBMIT_RESPONSE_BYTES,
    AgentSubmitConflict,
    AgentSubmitLookupRequest,
    AgentSubmitLookupResult,
    AgentSubmitReceipt,
    AgentSubmitUnavailable,
    agent_submit_json,
    submit_request,
)
from packages.contracts.agent_workspace import AgentSessionPage, AgentSessionPageRequest
from packages.contracts.context import (
    MAX_CONTEXT_RESPONSE_BYTES,
    ContextHistoryPage,
    ContextHistoryRequest,
    ContextQualificationPage,
    ContextQualificationRequest,
    context_json,
)
from packages.contracts.interfaces import (
    AgentControlConflict,
    AgentControlUnavailable,
    AgentModeOff,
)
from packages.contracts.models import AppendRequest, JournalEntry, PlaybackGeneration, Session
from packages.contracts.operation_ownership import current_owner

AGENT_EXPORT_TIMEOUT_S = 15
_SUBMIT_CLOSE_DRAIN_S = 1.0
_RESOURCE_PUBLICATION_BYTES = 1024 * 1024


class _SubmitExchange:
    """Keep late acquisition and actual response cleanup owned after public refusal."""

    def __init__(self, owner, request, proposal, result_type, deadline):
        if len(owner._submit_exchanges) >= 64:
            raise AgentSubmitUnavailable
        self.owner = owner
        self.response = None
        self.close_task = None
        self.close_started = False
        self.abandoned = False
        self.work_cancel_requested = False
        self.close_cancel_requested = False
        self.actual_owner = current_owner()
        if self.actual_owner is not None:
            self.actual_owner.hold(self)
        owner._submit_exchanges.add(self)
        self.task = asyncio.create_task(self._run(request, proposal, result_type, deadline))
        self.task.add_done_callback(self._settled)

    def _settled(self, task):
        if not task.cancelled():
            task.exception()
        if (
            self.close_task is not None
            and self.close_task.done()
            and (self.close_task.cancelled() or self.close_task.exception() is not None)
        ):
            # Preserve actual close uncertainty before the bounded exchange
            # entry disappears. Ordinary HTTP/admission failures do not set it.
            self.owner._submit_cleanup_failed = True
        if self.task.done() and (self.close_task is None or self.close_task.done()):
            self.owner._submit_exchanges.discard(self)
            if self.actual_owner is not None:
                self.actual_owner.release(self, failed=self.owner._submit_cleanup_failed)

    def abandon(self):
        self.abandoned = True
        if not self.task.done() and not self.work_cancel_requested:
            self.work_cancel_requested = True
            self.task.cancel()
        # Never cancel a close before its coroutine has actually acquired the
        # response. A close scheduled for a late arrival must still run once.
        if self.close_started and not self.close_task.done() and not self.close_cancel_requested:
            self.close_cancel_requested = True
            self.close_task.cancel()

    async def _close(self):
        self.close_started = True
        await self.response.aclose()

    async def _run(self, request, proposal, result_type, deadline):
        try:
            if self.abandoned or asyncio.get_running_loop().time() >= deadline:
                raise AgentSubmitUnavailable()
            self.response = await self.owner.http.send(request, stream=True, follow_redirects=False)
            if self.abandoned:
                raise AgentSubmitUnavailable()
            response = self.response
            if response.status_code == 409:
                raise AgentSubmitConflict()
            if response.status_code not in {200, 403}:
                raise AgentSubmitUnavailable()
            if (
                response.headers.get("content-encoding", "identity").strip(" \t").lower()
                != "identity"
                or response.headers.get("content-type", "").split(";", 1)[0].strip(" \t").lower()
                != "application/json"
            ):
                raise AgentSubmitUnavailable()
            declared = response.headers.get("content-length")
            length = None
            if declared is not None:
                declared = declared.strip(" \t")
                if (
                    "transfer-encoding" in response.headers
                    or not declared.isascii()
                    or not declared.isdigit()
                    or len(declared) > 8
                    or int(declared) > MAX_AGENT_SUBMIT_RESPONSE_BYTES
                ):
                    raise AgentSubmitUnavailable()
                length = int(declared)
            raw = bytearray()
            # HTTPX aiter_raw/aiter_bytes auto-close at EOF. Reading the raw
            # identity stream keeps the sole close in our independently owned
            # task, whose completion (not response.is_closed) proves cleanup.
            async for chunk in response.stream:
                if (
                    not isinstance(chunk, bytes)
                    or len(raw) + len(chunk) > MAX_AGENT_SUBMIT_RESPONSE_BYTES
                ):
                    raise AgentSubmitUnavailable()
                raw.extend(chunk)
            if length is not None and length != len(raw):
                raise AgentSubmitUnavailable()
            if self.abandoned or asyncio.get_running_loop().time() >= deadline:
                raise AgentSubmitUnavailable()
            parsed = agent_submit_json(bytes(raw), maximum=MAX_AGENT_SUBMIT_RESPONSE_BYTES)
            if response.status_code == 403:
                if result_type is AgentSubmitReceipt and parsed == {"detail": str(AgentModeOff())}:
                    raise AgentModeOff
                raise AgentSubmitUnavailable
            return result_type.model_validate(parsed).validate_request(proposal)
        finally:
            if self.response is not None:
                self.close_task = asyncio.create_task(self._close())
                self.close_task.add_done_callback(self._settled)
                await asyncio.shield(self.close_task)


class _ControlExchange(_SubmitExchange):
    async def _run(self, request, proposal, result_type, deadline):
        try:
            loop = asyncio.get_running_loop()
            if self.abandoned or loop.time() >= deadline:
                raise AgentControlUnavailable
            self.response = await self.owner.http.send(request, stream=True, follow_redirects=False)
            if self.abandoned:
                raise AgentControlUnavailable
            response = self.response
            if response.status_code == 409:
                raise AgentControlConflict
            if response.status_code not in {200, 403}:
                raise AgentControlUnavailable
            if (
                response.headers.get("content-encoding", "identity").strip().lower() != "identity"
                or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise AgentControlUnavailable
            maximum = result_type.wire_bytes
            declared = response.headers.get("content-length")
            length = None
            if declared is not None:
                declared = declared.strip(" \t")
                if (
                    "transfer-encoding" in response.headers
                    or not declared.isascii()
                    or not declared.isdigit()
                    or len(declared) > 8
                    or int(declared) > maximum
                ):
                    raise AgentControlUnavailable
                length = int(declared)
            raw = bytearray()
            async for chunk in response.stream:
                if not isinstance(chunk, bytes) or len(raw) + len(chunk) > maximum:
                    raise AgentControlUnavailable
                raw.extend(chunk)
            if (
                (length is not None and length != len(raw))
                or self.abandoned
                or loop.time() >= deadline
            ):
                raise AgentControlUnavailable
            if response.status_code == 403:
                from packages.contracts.agent_control import agent_control_json

                if result_type is AgentSteerReceipt and agent_control_json(
                    bytes(raw), maximum=maximum
                ) == {"detail": str(AgentModeOff())}:
                    raise AgentModeOff
                raise AgentControlUnavailable
            result = result_type.from_json(bytes(raw))
            return result.validate_request(proposal) if proposal is not None else result
        finally:
            if self.response is not None:
                self.close_task = asyncio.create_task(self._close())
                self.close_task.add_done_callback(self._settled)
                await asyncio.shield(self.close_task)


class _JournalMetadataExchange(_SubmitExchange):
    """Scoped Resources publication, on the same actual exchange registry.

    A publication timeout says nothing about notification delivery and is not
    cleanup proof. Its original raw read and sole close remain enrolled even
    after the best-effort publication facade is cancelled.
    """

    def __init__(self, *args, maximum=_RESOURCE_PUBLICATION_BYTES, raw=False):
        self.maximum, self.raw = maximum, raw
        super().__init__(*args)

    async def _run(self, request, proposal, result_type, deadline):
        try:
            self.response = await self.owner.http.send(request, stream=True, follow_redirects=False)
            if self.abandoned:
                raise AgentSubmitUnavailable
            self.response.raise_for_status()
            if (
                self.response.headers.get("content-encoding", "identity").strip().lower()
                != "identity"
            ):
                raise AgentSubmitUnavailable
            raw = bytearray()
            async for chunk in self.response.stream:
                if type(chunk) is not bytes or len(raw) + len(chunk) > self.maximum:
                    raise AgentSubmitUnavailable
                raw.extend(chunk)
            return bytes(raw) if self.raw else json.loads(bytes(raw))
        finally:
            if self.response is not None:
                self.close_task = asyncio.create_task(self._close())
                self.close_task.add_done_callback(self._settled)
                await asyncio.shield(self.close_task)


class _AdviceMetadataExchange(_SubmitExchange):
    """Retain the original bounded proof read and its sole response close."""

    async def _run(self, request, proposal, result_type, deadline):
        try:
            self.response = await self.owner.http.send(request, stream=True, follow_redirects=False)
            response = self.response
            response.raise_for_status()
            if (
                response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}
                or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise ValueError("Invalid Agent advice export response")
            declared = response.headers.get("content-length")
            if declared is not None and (
                not declared.isascii()
                or not declared.isdigit()
                or len(declared) > 8
                or int(declared) > MAX_ADVICE_EXPORT_RESPONSE_BYTES
            ):
                raise ValueError("Invalid Agent advice export response")
            raw = bytearray()
            # Raw iteration avoids HTTPX's implicit EOF close: one retained
            # task below owns actual cleanup even if the observer goes away.
            async for chunk in response.stream:
                if (
                    type(chunk) is not bytes
                    or len(raw) + len(chunk) > MAX_ADVICE_EXPORT_RESPONSE_BYTES
                ):
                    raise ValueError("Agent advice export response exceeds its bound")
                raw.extend(chunk)
            if declared is not None and len(raw) != int(declared):
                raise ValueError("Invalid Agent advice export response")
            return AgentAdviceExportAdmission.from_json(bytes(raw)).validate_request(proposal)
        finally:
            if self.response is not None:
                self.close_task = asyncio.create_task(self._close())
                self.close_task.add_done_callback(self._settled)
                await asyncio.shield(self.close_task)


class JournalClient:
    actual_ownership_supported = True

    def __init__(self, url: str, token: str, *, transport=None):
        self.http = httpx.AsyncClient(
            base_url=url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
            transport=transport,
        )
        self._submit_exchanges = set()
        self._submit_stt_closes = set()
        self._submit_cleanup_failed = False
        self._submit_closed = False

    async def _owned_metadata(
        self, method, path, *, maximum=_RESOURCE_PUBLICATION_BYTES, raw=False, **kwargs
    ):
        if self._submit_closed or self._submit_cleanup_failed:
            raise AgentSubmitUnavailable
        request = self.http.build_request(
            method, path, headers={"Accept-Encoding": "identity"}, **kwargs
        )
        exchange = _JournalMetadataExchange(
            self, request, None, None, None, maximum=maximum, raw=raw
        )
        return await asyncio.shield(exchange.task)

    async def standing_renew(self, request):
        from packages.contracts.standing_client import standing_renew

        return await standing_renew(self, request)

    async def publish_live_window(self, original):
        from packages.contracts.live_window_client import publish

        return await publish(self, original)

    async def lookup_live_window(self, reference):
        from packages.contracts.live_window_client import lookup

        return await lookup(self, reference)

    async def latest_live_window(self, scope):
        from packages.contracts.live_window_client import latest

        return await latest(self, scope)

    async def live_capture_backend(self):
        from packages.contracts.live_capture_client import backend

        return await backend(self)

    async def register_live_capture(self, original):
        from packages.contracts.live_capture_client import state

        return await state(self, "register", original)

    async def lookup_live_capture(self, original):
        from packages.contracts.live_capture_client import state

        return await state(self, "lookup", original)

    async def recover_live_capture(self, query):
        from packages.contracts.live_capture_client import recover

        return await recover(self, query)

    async def fence_live_capture(self, request):
        from packages.contracts.live_capture_client import fence

        return await fence(self, request)

    async def live_capture_for_source(self, reference):
        from packages.contracts.live_capture_client import source

        return await source(self, reference)

    async def live_decisions_attempt_lookup(self, request):
        from packages.contracts.live_decisions_client import lookup

        return await lookup(self, request)

    async def live_effect_lookup(self, request):
        from packages.contracts.live_effect_client import lookup

        return await lookup(self, request)

    async def pending_live_effects(self, request):
        from packages.contracts.live_effect_client import pending

        return await pending(self, request)

    async def live_effect_evidence(self, request):
        from packages.contracts.live_effect_client import evidence

        return await evidence(self, request)

    async def live_agent_source_authority(self, request):
        from packages.contracts.live_effect_client import source_authority

        return await source_authority(self, request)

    async def live_effect_admit(self, request):
        from packages.contracts.live_effect_client import admit

        return await admit(self, request)

    async def live_effect_finish(self, request):
        from packages.contracts.live_effect_client import finish

        return await finish(self, request)

    async def live_effect_start(self, request):
        from packages.contracts.live_effect_client import start

        return await start(self, request)

    async def pending_live_decisions(self, request):
        from packages.contracts.live_decisions_client import exchange
        from packages.contracts.live_decisions_pending import (
            LiveDecisionsPendingPage,
            LiveDecisionsPendingQuery,
        )

        request = LiveDecisionsPendingQuery.model_validate(request, strict=True)
        result = await exchange(self, "/pending", request, LiveDecisionsPendingPage)
        if result.original != request:
            raise ValueError("Pending live page changed its original query")
        return result

    async def live_decisions_attempt_admit(self, request):
        from packages.contracts.live_decisions_client import admit

        return await admit(self, request)

    async def live_decisions_attempt_finish(self, request):
        from packages.contracts.live_decisions_client import finish

        return await finish(self, request)

    async def publish_live_decision(self, request):
        from packages.contracts.live_decisions_client import publication

        return await publication(self, "publish", request)

    async def lookup_live_decision(self, request):
        from packages.contracts.live_decisions_client import publication

        return await publication(self, "publication", request)

    async def journal_wake_cursor(self):
        from packages.contracts.journal_wake import MAX_BYTES, JournalWakeCursor, wake_json

        return JournalWakeCursor.model_validate(
            wake_json(
                await self._owned_metadata(
                    "GET",
                    "/v1/transcript/wake",
                    maximum=MAX_BYTES,
                    raw=True,
                )
            )
        )

    async def wait_for_journal_change(self, cursor, *, wait_ms=1000):
        from packages.contracts.journal_wake import (
            MAX_BYTES,
            JournalWakeObservation,
            JournalWakeWait,
            wake_json,
        )

        original = JournalWakeWait(
            schema_version="1.0", protocol="journal_wake_v1", cursor=cursor, wait_ms=wait_ms
        )
        observed = JournalWakeObservation.model_validate(
            wake_json(
                await self._owned_metadata(
                    "POST",
                    "/v1/transcript/wake/wait",
                    maximum=MAX_BYTES,
                    raw=True,
                    json=original.model_dump(mode="json"),
                )
            )
        )
        if observed.original != original:
            raise ValueError("Journal wake response changed its original wait")
        return observed

    async def standing_prepare(self, request):
        from packages.contracts.standing_client import standing_prepare

        return await standing_prepare(self, request)

    async def standing_claim_lookup(self, request):
        from packages.contracts.standing_client import standing_claim_lookup

        return await standing_claim_lookup(self, request)

    async def standing_unresolved(self):
        from packages.contracts.standing_client import standing_unresolved

        return await standing_unresolved(self)

    async def standing_admit(self, request, *, capability=None):
        from packages.contracts.standing_client import standing_admit

        return await standing_admit(self, request, capability=capability)

    async def standing_task_lookup(self, request):
        from packages.contracts.standing_client import standing_task_lookup

        return await standing_task_lookup(self, request)

    async def standing_export_admission(self, request):
        from packages.contracts.standing_client import standing_export_admission

        return await standing_export_admission(self, request)

    async def standing_close_admission(self, request, *, capability=None):
        from packages.contracts.standing_client import standing_close_admission

        return await standing_close_admission(self, request, capability=capability)

    async def standing_closure_lookup(self, request):
        from packages.contracts.standing_client import standing_closure_lookup

        return await standing_closure_lookup(self, request)

    async def resource_task_context(self, request):
        from packages.contracts.standing_client import resource_task_context

        return await resource_task_context(self, request)

    async def standing_resource_reserve(self, request):
        from packages.contracts.standing_client import standing_resource_reserve

        return await standing_resource_reserve(self, request)

    async def standing_resource_observe(self, request):
        from packages.contracts.standing_client import standing_resource_observe

        return await standing_resource_observe(self, request)

    async def standing_resource_bind(self, request):
        from packages.contracts.standing_finalization_client import standing_resource_bind

        return await standing_resource_bind(self, request)

    async def standing_resource_binding_lookup(self, request):
        from packages.contracts.standing_finalization_client import standing_resource_binding_lookup

        return await standing_resource_binding_lookup(self, request)

    async def standing_resource_finalize_context(self, request):
        from packages.contracts.standing_finalization_client import (
            standing_resource_finalize_context,
        )

        return await standing_resource_finalize_context(self, request)

    async def standing_resource_report(self, report):
        from packages.contracts.standing_finalization_client import standing_resource_report

        return await standing_resource_report(self, report)

    async def standing_resource_finalization_lookup(self, request):
        from packages.contracts.standing_finalization_client import (
            standing_resource_finalization_lookup,
        )

        return await standing_resource_finalization_lookup(self, request)

    async def admit_submit(self, request: AppendRequest) -> AgentSubmitReceipt:
        deadline = asyncio.get_running_loop().time() + AGENT_SUBMIT_ADMISSION_TIMEOUT_S
        try:
            proposal = submit_request(request)
        except Exception:
            raise AgentSubmitUnavailable() from None
        return await self._submit(
            "/v1/transcript/agent-submits",
            proposal,
            AgentSubmitReceipt,
            MAX_AGENT_SUBMIT_BYTES,
            deadline,
        )

    async def lookup_submit(self, request: AgentSubmitLookupRequest) -> AgentSubmitLookupResult:
        deadline = asyncio.get_running_loop().time() + AGENT_SUBMIT_LOOKUP_TIMEOUT_S
        try:
            if isinstance(request, AgentSubmitLookupRequest):
                request = request.model_dump(mode="python")
            proposal = AgentSubmitLookupRequest.model_validate(copy.deepcopy(request), strict=True)
        except Exception:
            raise AgentSubmitUnavailable() from None
        return await self._submit(
            "/v1/transcript/agent-submits/lookup",
            proposal,
            AgentSubmitLookupResult,
            MAX_AGENT_SUBMIT_LOOKUP_BYTES,
            deadline,
        )

    async def _submit(self, path, proposal, result_type, maximum, deadline):
        exchange = None
        try:
            loop = asyncio.get_running_loop()
            wire = proposal.model_dump_json().encode("utf-8")
            if self._submit_closed or len(wire) > maximum or loop.time() >= deadline:
                raise AgentSubmitUnavailable()
            request = self.http.build_request(
                "POST",
                path,
                content=wire,
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            )
            exchange = _SubmitExchange(self, request, proposal, result_type, deadline)
            finished, _pending = await asyncio.wait(
                {exchange.task}, timeout=max(0, deadline - loop.time())
            )
            if not finished or exchange.abandoned or loop.time() >= deadline:
                raise AgentSubmitUnavailable()
            return exchange.task.result()
        except asyncio.CancelledError:
            if exchange is not None:
                exchange.abandon()
            raise
        except AgentSubmitConflict:
            raise AgentSubmitConflict() from None
        except AgentModeOff:
            raise AgentModeOff() from None
        except Exception:
            if exchange is not None:
                exchange.abandon()
            raise AgentSubmitUnavailable() from None

    async def agent_control_state(self):
        return await self._control(
            "GET", "/v1/agent-control/state", None, AgentControlSnapshot, 5.0
        )

    async def agent_control_backend(self):
        return (await self.agent_control_state()).backend_id

    async def admit_steer(self, request):
        proposal = AgentSteerAdmissionRequest.model_validate(request)
        return await self._control(
            "POST", "/v1/transcript/agent-steers", proposal, AgentSteerReceipt, 15.0
        )

    async def lookup_steer(self, request):
        proposal = AgentSteerAdmissionRequest.model_validate(request)
        return await self._control(
            "POST", "/v1/transcript/agent-steers/lookup", proposal, AgentSteerLookupResult, 5.0
        )

    async def _control(self, method, path, proposal, result_type, timeout):
        exchange = None
        try:
            loop = asyncio.get_running_loop()
            deadline = loop.time() + timeout
            if self._submit_closed or len(self._submit_exchanges) >= 64:
                raise AgentControlUnavailable
            body = None if proposal is None else proposal.canonical_bytes()
            request = self.http.build_request(
                method,
                path,
                content=body,
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            )
            exchange = _ControlExchange(self, request, proposal, result_type, deadline)
            done, _ = await asyncio.wait({exchange.task}, timeout=max(0, deadline - loop.time()))
            if not done or exchange.abandoned or loop.time() >= deadline:
                raise AgentControlUnavailable
            return exchange.task.result()
        except asyncio.CancelledError:
            if exchange is not None:
                exchange.abandon()
            raise
        except (AgentControlConflict, AgentModeOff):
            raise
        except Exception:
            if exchange is not None:
                exchange.abandon()
            raise AgentControlUnavailable from None

    async def agent_export_admission(self, request):
        request = AgentExportRequest.model_validate(request)
        async with (
            asyncio.timeout(AGENT_EXPORT_TIMEOUT_S),
            self.http.stream(
                "POST",
                "/v1/transcript/agent-export-admission",
                content=request.model_dump_json().encode("utf-8"),
                headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
            ) as response,
        ):
            response.raise_for_status()
            if (
                response.headers.get("content-encoding", "identity").lower() not in {"", "identity"}
                or response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise ValueError("Invalid Agent export admission response")
            declared = response.headers.get("content-length")
            if declared is not None and (
                not declared.isascii()
                or not declared.isdigit()
                or len(declared) > 8
                or int(declared) > MAX_AGENT_EXPORT_BYTES
            ):
                raise ValueError("Invalid Agent export admission response")
            raw = bytearray()
            async for chunk in response.aiter_bytes():
                if len(raw) + len(chunk) > MAX_AGENT_EXPORT_BYTES:
                    raise ValueError("Agent export admission exceeds its byte bound")
                raw.extend(chunk)
            if declared is not None and len(raw) != int(declared):
                raise ValueError("Invalid Agent export admission response")
        return AgentExportAdmission.model_validate(agent_export_json(bytes(raw))).validate_request(
            request
        )

    async def agent_advice_export_admission(self, request):
        request = AgentAdviceExportRequest.model_validate(request)
        if self._submit_closed or self._submit_cleanup_failed:
            raise AgentSubmitUnavailable
        native = self.http.build_request(
            "POST",
            "/v1/transcript/agent-advice-export-admission",
            content=request.canonical_bytes(),
            headers={"Content-Type": "application/json", "Accept-Encoding": "identity"},
        )
        exchange = _AdviceMetadataExchange(self, native, request, None, None)
        async with asyncio.timeout(AGENT_EXPORT_TIMEOUT_S):
            return await asyncio.shield(exchange.task)

    async def append(self, request):
        if current_owner() is not None:
            result = await self._owned_metadata(
                "POST", "/v1/transcript/entries", json=request.model_dump(mode="json")
            )
            return JournalEntry.model_validate(result)
        response = await self.http.post(
            "/v1/transcript/entries", json=request.model_dump(mode="json")
        )
        response.raise_for_status()
        return JournalEntry.model_validate(response.json())

    async def lookup_stt_publication(self, original):
        """Narrow bounded metadata exchange; an absent row is never settlement."""
        from packages.contracts.stt_settlement import STTPublication, validate_publication_proof
        from packages.providers.whistle_ipc import decode_json

        original = STTPublication.model_validate(original)
        response = None
        try:
            async with asyncio.timeout(5):
                response = await self.http.send(
                    self.http.build_request(
                        "POST", "/v1/transcript/stt-publications/lookup", json=original.model_dump()
                    ),
                    stream=True,
                )
                response.raise_for_status()
                raw = bytearray()
                async for part in response.aiter_bytes():
                    if len(raw) + len(part) > 4096:
                        raise ValueError("STT publication proof exceeds its bound")
                    raw.extend(part)
                return validate_publication_proof(decode_json(bytes(raw), 4096), original)
        finally:
            if response is not None:
                closing = asyncio.create_task(response.aclose())
                self._submit_stt_closes.add(closing)

                def settled(task):
                    self._submit_stt_closes.discard(task)
                    if task.cancelled() or task.exception() is not None:
                        self._submit_cleanup_failed = True

                closing.add_done_callback(settled)
                await asyncio.shield(closing)

    async def lookup_stream_publication(self, original):
        from packages.contracts.whistle_stream_owner import (
            StreamPublication,
            StreamPublicationProof,
        )

        original = StreamPublication.model_validate(original)
        result = StreamPublicationProof.model_validate(
            await self._owned_metadata(
                "POST",
                "/v1/transcript/stream-publications/lookup",
                maximum=132 * 1024,
                json=original.model_dump(),
            )
        )
        if result.original != original:
            raise ValueError("Stream publication proof changed its original identity")
        return result.model_dump(mode="json")

    async def lookup_authorization_revocation(self, original):
        """Strict retained exchange for a positive metadata-only original event."""
        from packages.contracts.authorizations import AuthorizationJournalProof, AuthorizationRevoke

        original = AuthorizationRevoke.model_validate(original)
        return await self._submit(
            "/v1/transcript/authorization-revocations/lookup",
            original,
            AuthorizationJournalProof,
            8192,
            asyncio.get_running_loop().time() + 5,
        )

    async def _decisions_attempt(self, operation, request, result_type):
        from packages.contracts.decisions_attempts import MAX_ATTEMPT_BYTES, digest

        # Keep the original exchange, response and sole close enrolled if this
        # facade times out or is cancelled. A lost ACK is not non-admission.
        async with asyncio.timeout(2):
            payload = await self._owned_metadata(
                "POST",
                f"/v1/decisions/attempts/{operation}",
                json=request.model_dump(mode="json"),
                maximum=MAX_ATTEMPT_BYTES,
                raw=True,
            )
        result = result_type.model_validate(context_json(payload, maximum=MAX_ATTEMPT_BYTES))
        if operation == "lookup":
            if result.source != request.source:
                raise ValueError("Decisions recovery source mismatch")
        elif operation == "admit":
            if result.admission != request or result.admission_sha256 != digest(
                request.model_dump(mode="json")
            ):
                raise ValueError("Decisions admission receipt mismatch")
        elif result.completion != request:
            raise ValueError("Decisions completion receipt mismatch")
        return result

    async def decisions_attempt_lookup(self, request):
        from packages.contracts.decisions_attempts import (
            DecisionsAttemptLookup,
            DecisionsAttemptState,
        )

        return await self._decisions_attempt(
            "lookup", DecisionsAttemptLookup.model_validate(request), DecisionsAttemptState
        )

    async def decisions_attempt_admit(self, request):
        from packages.contracts.decisions_attempts import DecisionsAttempt, DecisionsAttemptAdmit

        return await self._decisions_attempt(
            "admit", DecisionsAttemptAdmit.model_validate(request), DecisionsAttempt
        )

    async def decisions_attempt_finish(self, request):
        from packages.contracts.decisions_attempts import DecisionsAttempt, DecisionsAttemptFinish

        return await self._decisions_attempt(
            "finish", DecisionsAttemptFinish.model_validate(request), DecisionsAttempt
        )

    async def decisions_call_start(self, request):
        response = await self.http.post(
            "/v1/decisions/calls/start", json=request.model_dump(mode="json")
        )
        response.raise_for_status()
        return response.json()

    async def decisions_call_finish(self, call_id, request):
        from packages.contracts.decisions import MAX_CAPTURE_BYTES

        # The observational half-second facade may expire after inference has
        # already completed. Keep its original write/read/sole close owned so
        # a slow native acknowledgment cannot discard that observed response.
        return await self._owned_metadata(
            "POST",
            f"/v1/decisions/calls/{call_id}/finish",
            maximum=MAX_CAPTURE_BYTES,
            json=request.model_dump(mode="json"),
        )

    async def decisions_calls(
        self,
        *,
        source_event_id: str,
        session_id: str | None = None,
        thread_id: str | None = None,
        epoch: int | None = None,
    ):
        params = {
            k: v
            for k, v in {
                "source_event_id": source_event_id,
                "session_id": session_id,
                "thread_id": thread_id,
                "epoch": epoch,
            }.items()
            if v is not None
        }
        response = await self.http.get("/v1/decisions/calls", params=params)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("calls"), list):
            raise ValueError("Invalid Decisions call recovery payload")
        return payload["calls"]

    async def read(self, **kwargs):
        params = {k: v for k, v in kwargs.items() if v is not None}
        if "kinds" in params:
            params["kinds"] = ",".join(params["kinds"])
        if current_owner() is not None:
            result = await self._owned_metadata("GET", "/v1/transcript", params=params)
            return [JournalEntry.model_validate(value) for value in result]
        response = await self.http.get("/v1/transcript", params=params)
        response.raise_for_status()
        return [JournalEntry.model_validate(value) for value in response.json()]

    async def transcript_scan(self, request):
        from packages.contracts.transcript_scan_client import transcript_scan

        return await transcript_scan(self, request)

    async def recent(self, **kwargs):
        response = await self.http.get("/v1/transcript/recent", params=kwargs)
        response.raise_for_status()
        return [JournalEntry.model_validate(value) for value in response.json()]

    async def context_history(
        self, *, source_event_id, through_sequence=None, before_sequence=None, limit=100
    ) -> ContextHistoryPage:
        request = ContextHistoryRequest(
            source_event_id=source_event_id,
            through_sequence=through_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )
        params = request.model_dump(exclude_none=True, exclude={"schema_version"})
        if current_owner() is not None:
            raw = await self._owned_metadata(
                "GET",
                "/v1/transcript/context-history",
                params=params,
                maximum=MAX_CONTEXT_RESPONSE_BYTES,
                raw=True,
            )
        else:
            response = await self.http.get("/v1/transcript/context-history", params=params)
            response.raise_for_status()
            raw = response.content
        # JSON-mode strict validation accepts native ISO timestamps while rejecting
        # coerced identities, booleans and counters, including nested entries.
        context_json(raw, maximum=MAX_CONTEXT_RESPONSE_BYTES)
        page = ContextHistoryPage.model_validate_json(raw, strict=True)
        return page.validate_request(request)

    async def context_qualifications(
        self, *, source_event_id, through_sequence, base_event_ids, before_sequence=None, limit=100
    ) -> ContextQualificationPage:
        request = ContextQualificationRequest(
            source_event_id=source_event_id,
            through_sequence=through_sequence,
            base_event_ids=base_event_ids,
            before_sequence=before_sequence,
            limit=limit,
        )
        if current_owner() is not None:
            raw = await self._owned_metadata(
                "POST",
                "/v1/transcript/context-qualifications",
                json=request.model_dump(mode="json"),
                maximum=MAX_CONTEXT_RESPONSE_BYTES,
                raw=True,
            )
        else:
            response = await self.http.post(
                "/v1/transcript/context-qualifications", json=request.model_dump(mode="json")
            )
            response.raise_for_status()
            raw = response.content
        context_json(raw, maximum=MAX_CONTEXT_RESPONSE_BYTES)
        page = ContextQualificationPage.model_validate_json(raw, strict=True)
        return page.validate_request(request)

    async def session(self, session_id):
        if current_owner() is not None:
            return Session.model_validate(
                await self._owned_metadata("GET", f"/v1/sessions/{session_id}")
            )
        response = await self.http.get(f"/v1/sessions/{session_id}")
        response.raise_for_status()
        return Session.model_validate(response.json())

    async def sessions_page(self, **kwargs) -> AgentSessionPage:
        request = AgentSessionPageRequest(**kwargs)
        response = await self.http.get(
            "/v1/sessions/page",
            params=request.model_dump(exclude_none=True, exclude={"schema_version"}),
        )
        response.raise_for_status()
        if len(response.content) > 256_000:
            raise ValueError("Agent session page exceeds response bound")
        return AgentSessionPage.model_validate_json(response.content).validate_request(request)

    async def playback_generation(self, session_id, thread_id, epoch) -> PlaybackGeneration:
        response = await self.http.get(
            "/v1/transcript/playback/generation",
            params={"session_id": session_id, "thread_id": thread_id, "epoch": epoch},
        )
        response.raise_for_status()
        maximum = PlaybackGeneration.model_validate(response.json())
        if (maximum.session_id, maximum.thread_id, maximum.epoch) != (session_id, thread_id, epoch):
            raise ValueError("Native playback generation has a different scope")
        return maximum

    async def sessions(self):
        if current_owner() is not None:
            return [
                Session.model_validate(s) for s in await self._owned_metadata("GET", "/v1/sessions")
            ]
        response = await self.http.get("/v1/sessions")
        response.raise_for_status()
        return [Session.model_validate(s) for s in response.json()]

    async def create_session(self, request):
        response = await self.http.post("/v1/sessions", json=request.model_dump(exclude_none=True))
        response.raise_for_status()
        return Session.model_validate(response.json())

    async def entry(self, event_id):
        if current_owner() is not None:
            return JournalEntry.model_validate(
                await self._owned_metadata("GET", f"/v1/transcript/entries/{event_id}")
            )
        response = await self.http.get(f"/v1/transcript/entries/{event_id}")
        response.raise_for_status()
        return JournalEntry.model_validate(response.json())

    async def resolve(self, event_id):
        if current_owner() is not None:
            return JournalEntry.model_validate(
                await self._owned_metadata(
                    "GET", f"/v1/transcript/entries/{event_id}", params={"resolve": True}
                )
            )
        response = await self.http.get(
            f"/v1/transcript/entries/{event_id}", params={"resolve": True}
        )
        response.raise_for_status()
        return JournalEntry.model_validate(response.json())

    async def latest_window(self, session_id, epoch, utterance_id, window_index=None):
        params = {"session_id": session_id, "epoch": epoch, "utterance_id": utterance_id}
        if window_index is not None:
            params["window_index"] = window_index
        if current_owner() is not None:
            value = await self._owned_metadata(
                "GET", "/v1/transcript/windows/latest", params=params
            )
            return JournalEntry.model_validate(value) if value is not None else None
        response = await self.http.get("/v1/transcript/windows/latest", params=params)
        response.raise_for_status()
        return JournalEntry.model_validate(response.json()) if response.json() is not None else None

    async def window_decision(self, source_event_id):
        response = await self.http.get(f"/v1/transcript/windows/{source_event_id}/decision")
        response.raise_for_status()
        return JournalEntry.model_validate(response.json()) if response.json() is not None else None

    async def pending_windows(self, *, limit=100, ordered=False):
        response = await self.http.get(
            "/v1/transcript/windows/pending",
            params={"limit": limit, **({"ordered": True} if ordered else {})},
        )
        response.raise_for_status()
        return [JournalEntry.model_validate(value) for value in response.json()]

    async def speech_directed(self, source_event_id):
        response = await self.http.get(
            "/v1/transcript/speech/directed", params={"source_event_id": source_event_id}
        )
        response.raise_for_status()
        return JournalEntry.model_validate(response.json()) if response.json() is not None else None

    async def pending_speech_directives(self, *, limit=100):
        response = await self.http.get("/v1/transcript/speech/pending", params={"limit": limit})
        response.raise_for_status()
        return [JournalEntry.model_validate(value) for value in response.json()]

    async def speech_route_state(self, directive_event_id):
        response = await self.http.get(
            "/v1/transcript/speech/route-state",
            params={"directive_event_id": directive_event_id},
        )
        response.raise_for_status()
        state = response.json()
        for name in ("window", "result"):
            if state[name] is not None:
                state[name] = JournalEntry.model_validate(state[name])
        state["replies"] = [JournalEntry.model_validate(value) for value in state["replies"]]
        if type(state["superseded"]) is not bool or type(state["duplicate"]) is not bool:
            raise ValueError("Invalid native speech routing state")
        return state

    async def window_classification_attempts(self, source_event_id):
        response = await self.http.get(
            "/v1/transcript/windows/attempts", params={"source_event_id": source_event_id}
        )
        response.raise_for_status()
        attempts = response.json()["attempts"]
        if type(attempts) is not int or not 0 <= attempts <= 2:
            raise ValueError("Invalid native window-attempt count")
        return attempts

    async def window_response(self, session_id, epoch, utterance_id):
        response = await self.http.get(
            "/v1/transcript/windows/response",
            params={"session_id": session_id, "epoch": epoch, "utterance_id": utterance_id},
        )
        response.raise_for_status()
        return JournalEntry.model_validate(response.json()) if response.json() is not None else None

    async def window_dispatches(self, **query):
        response = await self.http.get(
            "/v1/transcript/windows/dispatches",
            params={k: v for k, v in query.items() if v is not None},
        )
        response.raise_for_status()
        return [JournalEntry.model_validate(e) for e in response.json()]

    async def window_control(self, session_id, epoch, agent_interrupt=False):
        if current_owner() is not None:
            value = await self._owned_metadata(
                "GET",
                "/v1/transcript/windows/control",
                params={
                    "session_id": session_id,
                    "epoch": epoch,
                    "agent_interrupt": agent_interrupt,
                },
            )
            return JournalEntry.model_validate(value) if value is not None else None
        response = await self.http.get(
            "/v1/transcript/windows/control",
            params={"session_id": session_id, "epoch": epoch, "agent_interrupt": agent_interrupt},
        )
        response.raise_for_status()
        return JournalEntry.model_validate(response.json()) if response.json() is not None else None

    async def cursor(self, consumer):
        response = await self.http.get(f"/v1/cursors/{consumer}")
        response.raise_for_status()
        return response.json()["sequence"]

    async def acknowledge(self, consumer, sequence):
        response = await self.http.post(f"/v1/cursors/{consumer}", json={"sequence": sequence})
        response.raise_for_status()

    async def close(self):
        self._submit_closed = True
        for exchange in tuple(self._submit_exchanges):
            exchange.abandon()
        try:
            await self.http.aclose()
        finally:
            pending = {
                task
                for exchange in self._submit_exchanges
                for task in (exchange.task, exchange.close_task)
                if task is not None and not task.done()
            }
            if pending:
                await asyncio.wait(pending, timeout=_SUBMIT_CLOSE_DRAIN_S)
