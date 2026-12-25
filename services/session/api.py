import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from packages.contracts.agent_control import (
    AgentModeChange,
    AgentSteerAdmissionRequest,
)
from packages.contracts.agent_export import (
    MAX_AGENT_EXPORT_BYTES,
    AgentExportAdmission,
    AgentExportRequest,
    agent_export_json,
)
from packages.contracts.agent_submit import (
    MAX_AGENT_SUBMIT_BYTES,
    MAX_AGENT_SUBMIT_LOOKUP_BYTES,
    MAX_AGENT_SUBMIT_RESPONSE_BYTES,
    AgentSubmitConflict,
    AgentSubmitLookupRequest,
    AgentSubmitUnavailable,
    agent_submit_json,
    submit_request,
)
from packages.contracts.agent_workspace import AgentSessionPageRequest
from packages.contracts.context import (
    MAX_CONTEXT_REQUEST_BYTES,
    ContextHistoryPage,
    ContextQualificationPage,
    ContextQualificationRequest,
    context_json,
)
from packages.contracts.interfaces import (
    AgentControlConflict,
    AgentControlUnavailable,
    AgentModeOff,
)
from packages.contracts.models import AppendRequest, PlaybackGeneration, SessionRequest
from packages.contracts.standing_work import StandingConflict, StandingUnavailable
from packages.contracts.stt_settlement import STTPublication
from services.common.auth import Auth
from services.session.agent_control import AgentControl
from services.session.legacy_events import serve_legacy_events
from services.session.standing_admission import StandingTaskOwner
from services.session.standing_dispatch import StandingDispatchOwner
from services.session.standing_execution import StandingExecutionOwner
from services.session.standing_resource_finalization import StandingResourceFinalizationOwner
from services.session.standing_resource_finalization_api import (
    install_standing_resource_finalization_routes,
)
from services.session.standing_resources import StandingResourceOwner
from services.session.standing_work import StandingOwner
from services.session.standing_work_api import install_standing_owner_routes
from services.session.store import JournalError, Store


def create_app(
    store: Store,
    auth: Auth,
    *,
    companion_clock=None,
    converse_memory: bool = False,
    agent_enabled: bool | None = None,
    standing_clock=None,
    standing_monotonic_ms=None,
    media_owner=None,
    subsystem_settings=None,
) -> FastAPI:
    if auth is None or not hasattr(auth, "require"):
        raise RuntimeError("Session control requires configured authentication")
    if agent_enabled is not None and type(agent_enabled) is not bool:
        raise ValueError("Legacy Agent bootstrap must be an explicit boolean")
    if media_owner is not None:
        # Original object custody is retained before registration can fail.
        # Admission still requires binding to this app's actual controller.
        store.register_media_owner(media_owner)
    # This app owns its registration; another app using the same Store never
    # upgrades this object's generation or acquires its write authority.
    control = AgentControl(store, new_store=store.agent_control.new_store)
    try:
        control.register(legacy_agent_enabled=agent_enabled)
        control_ready = True
    except AgentControlUnavailable:
        control_ready = False
    media_initialized = False
    if media_owner is not None and control_ready:
        from services.session.media_clients import MediaSessionError

        try:
            media_owner.bind_app(control, auth)
            media_initialized = True
        except MediaSessionError:
            # Preserve ordinary Session operations; media admission stays
            # unavailable, with original cleanup/recovery custody retained.
            pass

    standing_owner = StandingOwner(store, control, clock=standing_clock)
    standing_initialized = False
    if control_ready:
        try:
            standing_owner.register()
            standing_initialized = True
        except StandingUnavailable:
            # The independently registered mode controller remains usable.
            # Standing reads/writes fail closed rather than repairing state.
            pass
    standing_dispatch_owner = StandingDispatchOwner(
        store, control, monotonic_ms=standing_monotonic_ms
    )
    standing_dispatch_initialized = False
    try:
        # Established healthy dispatch authority remains readable/stoppable
        # even when no further ordinary controller generation can be issued.
        standing_dispatch_owner.register()
        standing_dispatch_initialized = True
    except StandingUnavailable:
        pass
    standing_execution_owner = StandingExecutionOwner(
        store, control, standing_owner, standing_dispatch_owner, clock=standing_clock
    )
    standing_execution_initialized = False
    try:
        standing_execution_owner.register()
        standing_execution_initialized = True
    except (StandingConflict, StandingUnavailable):
        pass
    standing_task_owner = StandingTaskOwner(
        store, control, standing_owner, standing_dispatch_owner, standing_execution_owner
    )
    standing_task_initialized = False
    try:
        standing_task_owner.register()
        standing_task_initialized = True
    except (StandingConflict, StandingUnavailable):
        pass
    standing_resource_owner = StandingResourceOwner(store, control, standing_task_owner)
    standing_resource_initialized = False
    try:
        standing_resource_owner.register()
        standing_resource_initialized = True
    except (StandingConflict, StandingUnavailable):
        pass
    standing_resource_finalization_owner = StandingResourceFinalizationOwner(
        store, control, standing_task_owner, standing_resource_owner
    )
    standing_resource_owner.register_finalization_owner(standing_resource_finalization_owner)
    standing_resource_finalization_initialized = False
    try:
        standing_resource_finalization_owner.register()
        standing_resource_finalization_initialized = True
    except (StandingConflict, StandingUnavailable):
        pass
    standing_operations = None
    standing_resource_finalization_operations = None
    transcript_scan_operations = None
    media_operations = None

    @asynccontextmanager
    async def journal_lifespan(_app):
        try:
            yield
        finally:
            media_shutdown_confirmed = store.media_close_confirmed()

            async def close_operations():
                nonlocal media_shutdown_confirmed
                # Fence every entry point before waiting for an actual
                # operation owner; their shared registry stays globally bounded.
                standing_operations._closed = True
                standing_resource_finalization_operations._closed = True
                transcript_scan_operations._closed = True
                for event in standing_operations._operations.values():
                    event.set()
                media_operations_positive = media_operations is None
                media_owner_positive = media_owner is None
                try:
                    try:
                        if media_operations is not None:
                            media_operations_positive = await media_operations.close() is True
                    finally:
                        try:
                            await transcript_scan_operations.close()
                        finally:
                            try:
                                await standing_resource_finalization_operations.close()
                            finally:
                                await standing_operations.close()
                finally:
                    try:
                        if media_owner is not None:
                            media_owner_positive = await media_owner.close() is True
                    finally:
                        media_shutdown_confirmed = (
                            media_operations_positive
                            and media_owner_positive
                            and store.media_close_confirmed() is True
                        )
                        if not media_shutdown_confirmed:
                            app.state.media_owner_shutdown_unconfirmed = True
                if not media_shutdown_confirmed:
                    raise RuntimeError("Original media shutdown is unconfirmed")

            shutdown = asyncio.create_task(close_operations())
            interrupted = False
            try:
                while not shutdown.done():
                    try:
                        await asyncio.shield(shutdown)
                    except asyncio.CancelledError:
                        # Retiring the Session controller before a real native
                        # operation settles would confuse cancellation with
                        # cleanup. Propagate cancellation after the join.
                        interrupted = True
                shutdown.result()
            except BaseException:
                app.state.standing_owner_shutdown_unconfirmed = True
                if not media_shutdown_confirmed:
                    app.state.media_owner_shutdown_unconfirmed = True
                raise
            finally:
                try:
                    try:
                        try:
                            standing_resource_finalization_owner.close()
                        finally:
                            standing_resource_owner.close()
                    finally:
                        standing_task_owner.close()
                finally:
                    try:
                        standing_execution_owner.close()
                    finally:
                        try:
                            standing_owner.close()
                        finally:
                            try:
                                standing_dispatch_owner.close()
                            finally:
                                if not media_shutdown_confirmed:
                                    app.state.agent_control_shutdown_unconfirmed = True
                                else:
                                    try:
                                        control.close()
                                    except AgentControlUnavailable:
                                        # A poisoned connection has already failed closed.
                                        # Retirement remains unconfirmed after shutdown.
                                        app.state.agent_control_shutdown_unconfirmed = True
                                        logging.getLogger(__name__).warning(
                                            "Agent control shutdown could not confirm native generation retirement"
                                        )
            if interrupted:
                raise asyncio.CancelledError

    @asynccontextmanager
    async def lifespan(_app):
        try:
            async with journal_lifespan(_app):
                yield
        finally:
            if subsystem_settings is not None:
                try:
                    subsystem_settings.close()
                except BaseException:
                    _app.state.core_subsystems_shutdown_unconfirmed = True
                    raise

    app = FastAPI(title="Kinaiya shared session journal", version="1.0", lifespan=lifespan)
    # Explicit trusted startup owns live permission; Store readers remain passive.
    store.live_captures.activate()
    from services.session.journal_wake_api import install_journal_wake

    install_journal_wake(app, store, auth)
    from services.session.live_window_api import install_live_windows

    install_live_windows(app, store, auth)
    from services.session.live_capture_api import install_live_captures

    install_live_captures(app, store, auth)
    from services.session.live_decisions_api import install_live_decisions

    install_live_decisions(app, store, auth)
    from services.session.live_effect_api import install_live_effects

    install_live_effects(app, store, auth)
    from services.settings.subsystem_api import router as subsystem_router

    app.include_router(subsystem_router(subsystem_settings, auth))
    from services.session.external_agent_api import router as external_agent_router

    app.include_router(external_agent_router(store, auth))
    from services.session.agent_advice_api import router as agent_advice_router

    app.include_router(agent_advice_router(store, auth))
    app.state.core_subsystem_settings = subsystem_settings
    app.state.core_subsystems_shutdown_unconfirmed = False
    app.state.agent_control = control
    app.state.agent_control_shutdown_unconfirmed = False
    app.state.media_owner = media_owner
    app.state.media_owner_initialized = media_initialized
    app.state.media_owner_shutdown_unconfirmed = False
    if media_owner is not None and (media_initialized or store._media_operations is None):
        from services.session.media_api import install_media_routes

        media_operations = install_media_routes(app, store, auth, media_owner)
        store.register_media_operations(media_operations)
    elif store._media_owner is not None:
        # A disabled optional adapter cannot turn retained native errors into
        # unhandled exceptions or renew the prior owner's authority.
        from services.session.media_api import install_media_exception_handler

        install_media_exception_handler(app)
    app.state.media_operations = media_operations
    app.state.standing_owner = standing_owner
    app.state.standing_owner_initialized = standing_initialized
    app.state.standing_owner_shutdown_unconfirmed = False
    app.state.standing_dispatch_owner = standing_dispatch_owner
    app.state.standing_dispatch_initialized = standing_dispatch_initialized
    app.state.standing_execution_owner = standing_execution_owner
    app.state.standing_execution_initialized = standing_execution_initialized
    app.state.standing_task_owner = standing_task_owner
    app.state.standing_task_initialized = standing_task_initialized
    app.state.standing_resource_owner = standing_resource_owner
    app.state.standing_resource_initialized = standing_resource_initialized
    app.state.standing_resource_finalization_owner = standing_resource_finalization_owner
    app.state.standing_resource_finalization_initialized = (
        standing_resource_finalization_initialized
    )
    standing_operations = install_standing_owner_routes(
        app,
        standing_owner,
        auth,
        dispatch=standing_dispatch_owner,
        execution=standing_execution_owner,
        tasks=standing_task_owner,
        resources=standing_resource_owner,
    )
    app.state.standing_owner_operations = standing_operations
    standing_resource_finalization_operations = install_standing_resource_finalization_routes(
        app, standing_resource_finalization_owner, auth, shared=standing_operations
    )
    app.state.standing_resource_finalization_operations = standing_resource_finalization_operations
    from services.session.transcript_scan_api import install_transcript_scan_routes

    transcript_scan_operations = install_transcript_scan_routes(
        app, store, auth, shared=standing_operations
    )
    app.state.transcript_scan_operations = transcript_scan_operations
    authenticated = Depends(auth.require())
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(auth.allowed_origins),
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type"]
        + (
            ["X-Kinaiya-Media-Bootstrap-Nonce", "X-Kinaiya-Media-Client-Capability"]
            if media_owner is not None
            else []
        ),
        expose_headers=["X-Kinaiya-Media-Client-Capability"] if media_owner is not None else [],
    )

    @app.middleware("http")
    async def control_no_store(request, call_next):
        response = await call_next(request)
        path = request.url.path
        if (
            path.startswith(
                ("/v1/agent-control", "/v1/transcript/agent-steers", "/v1/transcript/agent-submits")
            )
            or path in {"/v1/standing", "/v1/transcript/scan"}
            or path.startswith("/v1/standing/")
            or path.startswith("/v1/media/")
        ):
            # This outer layer also sees CORS preflights, which can finish
            # before the standing route middleware is entered.
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(AgentControlConflict)
    async def control_conflict(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=409,
            content={"detail": str(AgentControlConflict())},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(AgentControlUnavailable)
    async def control_unavailable(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=503,
            content={"detail": str(AgentControlUnavailable())},
            headers={"Cache-Control": "no-store"},
        )

    @app.exception_handler(AgentModeOff)
    async def agent_off(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=403,
            content={"detail": str(AgentModeOff())},
            headers={"Cache-Control": "no-store"},
        )

    async def control_body(request, cls):
        if request.headers.get("content-type", "").split(";", 1)[
            0
        ].strip().lower() != "application/json" or request.headers.get(
            "content-encoding", "identity"
        ).strip().lower() not in {"", "identity"}:
            raise HTTPException(415, "Agent control requires identity JSON")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > cls.wire_bytes:
                raise HTTPException(422, "Invalid Agent control request")
            raw.extend(chunk)
        try:
            return cls.from_json(bytes(raw))
        except ValueError:
            raise HTTPException(422, "Invalid Agent control request") from None

    def control_response(result):
        from fastapi.responses import Response

        return Response(
            result.canonical_bytes(),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    def registered_control():
        if not control_ready:
            raise AgentControlUnavailable
        return control

    @app.get("/v1/agent-control/state", dependencies=[Depends(auth.require("owner", "agent"))])
    async def agent_control_state():
        return control_response(registered_control().snapshot())

    @app.post("/v1/agent-control/changes", dependencies=[Depends(auth.require("owner"))])
    async def agent_mode_change(request: Request):
        body = await control_body(request, AgentModeChange)
        return control_response(registered_control().change(body))

    @app.post("/v1/agent-control/changes/lookup", dependencies=[Depends(auth.require("owner"))])
    async def agent_mode_lookup(request: Request):
        body = await control_body(request, AgentModeChange)
        return control_response(registered_control().lookup(body))

    @app.post("/v1/transcript/agent-steers", dependencies=[Depends(auth.require("agent"))])
    async def agent_steer_admission(request: Request):
        body = await control_body(request, AgentSteerAdmissionRequest)
        return control_response(store.agent_control.admit_steer(body))

    @app.post("/v1/transcript/agent-steers/lookup", dependencies=[Depends(auth.require("agent"))])
    async def agent_steer_lookup(request: Request):
        body = await control_body(request, AgentSteerAdmissionRequest)
        return control_response(store.agent_control.lookup_steer(body))

    @app.exception_handler(JournalError)
    async def conflict(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=409, content={"detail": str(exc)})

    @app.exception_handler(KeyError)
    async def missing(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=404, content={"detail": "Unknown journal reference"})

    @app.exception_handler(PermissionError)
    async def denied(_, exc):
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=403, content={"detail": str(exc)})

    @app.get("/health")
    async def health():
        return {"service": "session", "schema_version": "1.0", "status": "ready"}

    @app.post("/v1/auth/local-exchange")
    async def local_auth_exchange(request: Request):
        from fastapi.responses import JSONResponse

        from services.common.owner_signin import (
            LocalOwnerSignInBroker,
            LocalSignInError,
            parse_handoff_cookie,
        )

        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 4096:
                raise HTTPException(
                    413,
                    "Local exchange request exceeds byte bound",
                    headers={"Cache-Control": "no-store"},
                )
            raw.extend(chunk)
        payload = {}
        if raw:
            if (
                request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                != "application/json"
            ):
                raise HTTPException(
                    415,
                    "Local exchange requires JSON",
                    headers={"Cache-Control": "no-store"},
                )
            try:
                payload = agent_submit_json(bytes(raw), maximum=4096)
            except (ValueError, RecursionError):
                raise HTTPException(
                    422,
                    "Invalid local exchange JSON",
                    headers={"Cache-Control": "no-store"},
                ) from None
            if not isinstance(payload, dict):
                raise HTTPException(
                    422,
                    "Invalid local exchange JSON",
                    headers={"Cache-Control": "no-store"},
                )

        csrf = request.headers.get("x-kinaiya-local-handoff") or request.headers.get(
            "x-kinaiya-local-ui"
        )
        origin = request.headers.get("origin") or (
            payload.get("origin") if isinstance(payload.get("origin"), str) else None
        )
        store_path = getattr(auth, "token_store_path", None)
        data_dir = Path(store_path).parent if store_path else None
        cookie_seal = parse_handoff_cookie(request.headers.get("cookie"), data_dir=data_dir) or (
            payload.get("cookie_seal") if isinstance(payload.get("cookie_seal"), str) else None
        )
        client_host = request.client.host if request.client is not None else None
        expected_gen = (
            payload.get("host_generation")
            if isinstance(payload.get("host_generation"), str)
            else None
        )
        try:
            broker = LocalOwnerSignInBroker.from_auth(auth)
            result = broker.consume_handoff(
                cookie_seal=cookie_seal,
                origin=origin,
                csrf_header=csrf,
                client_host=client_host,
                sec_fetch_site=request.headers.get("sec-fetch-site"),
                expected_host_generation=expected_gen,
            )
        except LocalSignInError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": str(exc)},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(status_code=200, content=result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/auth/refresh-session")
    async def local_auth_refresh(request: Request):
        from fastapi.responses import JSONResponse

        from services.common.owner_signin import (
            LocalOwnerSignInBroker,
            LocalSignInError,
        )

        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > 4096:
                raise HTTPException(
                    413,
                    "Refresh request exceeds byte bound",
                    headers={"Cache-Control": "no-store"},
                )
            raw.extend(chunk)
        payload = {}
        if raw:
            try:
                payload = json.loads(bytes(raw).decode("utf-8"))
            except Exception:
                raise HTTPException(
                    422,
                    "Invalid JSON in refresh request",
                    headers={"Cache-Control": "no-store"},
                ) from None
        csrf = request.headers.get("x-kinaiya-local-handoff") or request.headers.get(
            "x-kinaiya-local-ui"
        )
        origin = request.headers.get("origin")
        client_host = request.client.host if request.client is not None else None
        refresh_token = (
            str(payload.get("refresh_token", "")).strip() if isinstance(payload, dict) else ""
        )
        try:
            broker = LocalOwnerSignInBroker.from_auth(auth)
            result = broker.refresh_session(
                refresh_token=refresh_token,
                client_host=client_host,
                origin=origin,
                csrf_header=csrf,
                sec_fetch_site=request.headers.get("sec-fetch-site"),
            )
        except LocalSignInError as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"detail": str(exc)},
                headers={"Cache-Control": "no-store"},
            )
        return JSONResponse(status_code=200, content=result, headers={"Cache-Control": "no-store"})

    @app.post("/v1/sessions", dependencies=[Depends(auth.require("owner"))])
    async def create(request: SessionRequest):
        return store.create_session(request)

    @app.get("/v1/sessions", dependencies=[Depends(auth.require("owner", "resources"))])
    async def sessions():
        return store.sessions()

    @app.get("/v1/sessions/page", dependencies=[Depends(auth.require("owner"))])
    async def sessions_page(query: Annotated[AgentSessionPageRequest, Depends()]):
        try:
            return store.sessions_page(**query.model_dump(exclude={"schema_version"}))
        except ValueError as exc:
            raise HTTPException(422, "Invalid Agent session page") from exc

    @app.get("/v1/sessions/{session_id}", dependencies=[Depends(auth.require())])
    async def session(session_id: str):
        return store.session(session_id)

    @app.post("/v1/sessions/{session_id}/reset", dependencies=[Depends(auth.require("owner"))])
    async def reset(session_id: str):
        original_owner = store._media_owner
        if original_owner is not None:
            change = original_owner.begin_session_change(session_id, "reset")
            return await original_owner.apply_session_change(change)
        return store.reset(session_id)

    @app.delete("/v1/sessions/{session_id}", dependencies=[Depends(auth.require("owner"))])
    async def delete(session_id: str):
        original_owner = store._media_owner
        if original_owner is not None:
            change = original_owner.begin_session_change(session_id, "deleted")
            await original_owner.apply_session_change(change)
        else:
            store.delete(session_id)
        return {"deleted": True}

    @app.post("/v1/transcript/entries")
    async def append(request: AppendRequest, role=authenticated):
        return store.append(request, role)

    @app.post(
        "/v1/transcript/authorization-revocations/lookup",
        dependencies=[Depends(auth.require("agent"))],
    )
    async def authorization_revocation_lookup(request: Request):
        from fastapi.responses import JSONResponse

        from packages.contracts.authorizations import AuthorizationRevoke
        from services.session.authorizations import lookup_revocation

        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 8192:
                        raise HTTPException(
                            413,
                            "Authorization lookup exceeds its bound",
                            headers={"Cache-Control": "no-store"},
                        )
                    raw.extend(chunk)
            original = AuthorizationRevoke.model_validate(
                agent_submit_json(bytes(raw), maximum=8192)
            )
            return JSONResponse(
                lookup_revocation(store, original).model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        except TimeoutError:
            raise HTTPException(
                408, "Authorization lookup deadline expired", headers={"Cache-Control": "no-store"}
            ) from None
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(
                503,
                "Exact authorization journal proof is unavailable",
                headers={"Cache-Control": "no-store"},
            ) from None

    @app.post(
        "/v1/transcript/stt-publications/lookup", dependencies=[Depends(auth.require("converse"))]
    )
    async def stt_publication_lookup(request: Request):
        from fastapi.responses import JSONResponse

        from packages.providers.whistle_ipc import decode_json
        from services.session.stt_publications import lookup_publication

        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 4096:
                        raise HTTPException(
                            413,
                            "STT publication identity exceeds its bound",
                            headers={"Cache-Control": "no-store"},
                        )
                    raw.extend(chunk)
        except TimeoutError:
            raise HTTPException(
                408,
                "STT publication lookup deadline expired",
                headers={"Cache-Control": "no-store"},
            ) from None
        try:
            original = STTPublication.model_validate(decode_json(bytes(raw), 4096))
            return JSONResponse(
                lookup_publication(store, original), headers={"Cache-Control": "no-store"}
            )
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(
                503,
                "Original STT publication proof is unavailable",
                headers={"Cache-Control": "no-store"},
            ) from None

    @app.post(
        "/v1/transcript/stream-publications/lookup",
        dependencies=[Depends(auth.require("converse"))],
    )
    async def stream_publication_lookup(request: Request):
        from fastapi.responses import JSONResponse

        from packages.contracts.whistle_stream_owner import StreamPublication
        from packages.providers.whistle_ipc import decode_json
        from services.session.stream_publications import lookup_publication

        if request.query_params or any(
            len(request.headers.getlist(name)) > 1
            for name in ("content-type", "content-length", "content-encoding")
        ):
            raise HTTPException(400, "Invalid stream publication lookup envelope")
        if request.headers.get("content-type", "").split(";")[
            0
        ].strip().lower() != "application/json" or request.headers.get(
            "content-encoding", "identity"
        ).strip().lower() not in {"", "identity"}:
            raise HTTPException(415, "Stream publication lookup requires identity JSON")
        raw = bytearray()
        try:
            async with asyncio.timeout(5):
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > 4096:
                        raise HTTPException(413, "Stream publication identity exceeds its bound")
                    raw.extend(chunk)
            original = StreamPublication.model_validate(decode_json(bytes(raw), 4096))
            return JSONResponse(
                lookup_publication(store, original), headers={"Cache-Control": "no-store"}
            )
        except TimeoutError:
            raise HTTPException(408, "Stream publication lookup deadline expired") from None
        except (ValueError, TypeError, RecursionError):
            raise HTTPException(503, "Exact stream publication proof is unavailable") from None

    @app.post(
        "/v1/transcript/agent-export-admission",
        response_model=AgentExportAdmission,
        dependencies=[Depends(auth.require("agent"))],
    )
    async def agent_export_admission(request: Request):
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "Agent export admission requires JSON")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_AGENT_EXPORT_BYTES:
                raise HTTPException(413, "Agent export admission exceeds its byte bound")
            raw.extend(chunk)
        try:
            body = AgentExportRequest.model_validate(agent_export_json(bytes(raw)))
        except (ValueError, RecursionError):
            raise HTTPException(422, "Invalid Agent export admission request") from None
        return store.agent_export_admission(body)

    @app.post("/v1/transcript/agent-submits")
    async def agent_submits(request: Request, role: str = Depends(auth.require("agent"))):
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "Agent submit admission requires JSON")
        encoding = request.headers.get("content-encoding", "")
        if encoding and encoding.strip().lower() not in ("", "identity"):
            raise HTTPException(415, "Agent submit admission encoding is not supported")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_AGENT_SUBMIT_BYTES:
                raise HTTPException(422, "Invalid Agent submit request") from None
            raw.extend(chunk)
        try:
            data = agent_submit_json(bytes(raw), maximum=MAX_AGENT_SUBMIT_BYTES)
            proposal = submit_request(data)
        except (ValueError, RecursionError):
            raise HTTPException(422, "Invalid Agent submit request") from None
        try:
            receipt = store.admit_submit(proposal, role)
        except AgentSubmitConflict:
            raise HTTPException(
                409, "Agent submission key conflicts with retained scope or content"
            ) from None
        except AgentSubmitUnavailable:
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        except AgentModeOff:
            raise
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        try:
            if len(receipt.model_dump_json().encode("utf-8")) > MAX_AGENT_SUBMIT_RESPONSE_BYTES:
                raise ValueError
        except (ValueError, RecursionError):
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        return receipt

    @app.post("/v1/transcript/agent-submits/lookup")
    async def agent_submit_lookup(request: Request, role: str = Depends(auth.require("agent"))):
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "Agent submit lookup requires JSON")
        encoding = request.headers.get("content-encoding", "")
        if encoding and encoding.strip().lower() not in ("", "identity"):
            raise HTTPException(415, "Agent submit lookup encoding is not supported")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_AGENT_SUBMIT_LOOKUP_BYTES:
                raise HTTPException(422, "Invalid Agent submit lookup request") from None
            raw.extend(chunk)
        try:
            data = agent_submit_json(bytes(raw), maximum=MAX_AGENT_SUBMIT_LOOKUP_BYTES)
            body = AgentSubmitLookupRequest.model_validate(data)
        except (ValueError, RecursionError):
            raise HTTPException(422, "Invalid Agent submit lookup request") from None
        try:
            result = store.lookup_submit(body, role)
        except AgentSubmitConflict:
            raise HTTPException(
                409, "Agent submission key conflicts with retained scope or content"
            ) from None
        except AgentSubmitUnavailable:
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        try:
            if len(result.model_dump_json().encode("utf-8")) > MAX_AGENT_SUBMIT_RESPONSE_BYTES:
                raise ValueError
        except (ValueError, RecursionError):
            raise HTTPException(503, "Agent submission admission is unavailable") from None
        return result

    @app.get("/v1/transcript", dependencies=[Depends(auth.require())])
    async def read(
        request: Request,
        after: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=200),
        session_id: str | None = None,
        thread_id: str | None = None,
        kinds: str | None = None,
        task_id: str | None = None,
        search: str | None = None,
        epoch: int | None = Query(default=None, ge=1, le=9_007_199_254_740_991),
        utterance_id: str | None = Query(default=None, pattern=r"^[A-Za-z0-9_-]{1,128}$"),
        window_index: int | None = Query(default=None, ge=0, le=1_000_000),
    ):
        for key in ("epoch", "utterance_id", "window_index"):
            if len(request.query_params.getlist(key)) > 1:
                raise HTTPException(422, "Ambiguous exact window query")
        for key in ("epoch", "window_index"):
            if key in request.query_params:
                raw = request.query_params[key]
                if not raw.isascii() or not raw.isdigit() or (len(raw) > 1 and raw.startswith("0")):
                    raise HTTPException(422, "Invalid exact window counter")
        return store.read(
            after=after,
            limit=limit,
            session_id=session_id,
            thread_id=thread_id,
            kinds=kinds.split(",") if kinds else None,
            task_id=task_id,
            search=search,
            epoch=epoch,
            utterance_id=utterance_id,
            window_index=window_index,
        )

    @app.get("/v1/transcript/entries/{event_id}", dependencies=[Depends(auth.require())])
    async def entry(event_id: str, resolve: bool = False):
        return store.resolve(event_id) if resolve else store.entry(event_id)

    @app.get("/v1/transcript/windows/latest", dependencies=[Depends(auth.require())])
    async def latest_window(
        session_id: str,
        epoch: int = Query(ge=1),
        utterance_id: str = Query(min_length=1, max_length=128),
        window_index: int | None = Query(default=None, ge=0),
    ):
        return store.latest_window(session_id, epoch, utterance_id, window_index)

    @app.get(
        "/v1/transcript/windows/pending",
        dependencies=[Depends(auth.require("owner", "decisions"))],
    )
    async def pending_windows(limit: int = Query(100, ge=1, le=200), ordered: bool = False):
        return store.pending_windows(limit=limit, ordered=ordered)

    @app.get(
        "/v1/transcript/speech/directed",
        dependencies=[Depends(auth.require("owner", "decisions"))],
    )
    async def speech_directed(source_event_id: str = Query(min_length=1, max_length=128)):
        return store.speech_directed(source_event_id)

    @app.get(
        "/v1/transcript/speech/pending",
        dependencies=[Depends(auth.require("owner", "decisions"))],
    )
    async def pending_speech_directives(limit: int = Query(100, ge=1, le=200)):
        return store.pending_speech_directives(limit=limit)

    @app.get(
        "/v1/transcript/speech/route-state",
        dependencies=[Depends(auth.require("owner", "decisions"))],
    )
    async def speech_route_state(directive_event_id: str = Query(min_length=1, max_length=128)):
        return store.speech_route_state(directive_event_id)

    @app.get(
        "/v1/transcript/windows/attempts",
        dependencies=[Depends(auth.require("owner", "decisions"))],
    )
    async def window_attempts(source_event_id: str = Query(min_length=1, max_length=128)):
        return {"attempts": store.window_classification_attempts(source_event_id)}

    @app.get(
        "/v1/transcript/windows/{source_event_id}/decision", dependencies=[Depends(auth.require())]
    )
    async def window_decision(source_event_id: str):
        return store.window_decision(source_event_id)

    @app.get("/v1/transcript/windows/response", dependencies=[Depends(auth.require())])
    async def window_response(
        session_id: str,
        epoch: int = Query(ge=1),
        utterance_id: str = Query(min_length=1, max_length=128),
    ):
        return store.window_response(session_id, epoch, utterance_id)

    @app.get("/v1/transcript/recent", dependencies=[Depends(auth.require())])
    async def recent(session_id: str, limit: int = Query(100, ge=1, le=200)):
        return store.recent(session_id=session_id, limit=limit)

    @app.get(
        "/v1/transcript/context-history",
        response_model=ContextHistoryPage,
        dependencies=[Depends(auth.require("owner", "converse"))],
    )
    async def context_history(
        request: Request,
        source_event_id: str = Query(min_length=1, max_length=128),
        through_sequence: int | None = Query(default=None, ge=1),
        before_sequence: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=200),
    ):
        allowed = {"source_event_id", "through_sequence", "before_sequence", "limit"}
        if any(
            key not in allowed or len(request.query_params.getlist(key)) != 1
            for key in request.query_params
        ):
            raise HTTPException(422, "Ambiguous native context history query")
        for key in allowed - {"source_event_id"}:
            raw = request.query_params.get(key)
            if raw is not None and (not raw.isascii() or not raw.isdigit() or raw.startswith("0")):
                raise HTTPException(
                    422, "Native context counters require positive decimal integers"
                )
        return store.context_history(
            source_event_id=source_event_id,
            through_sequence=through_sequence,
            before_sequence=before_sequence,
            limit=limit,
        )

    @app.post(
        "/v1/transcript/context-qualifications",
        response_model=ContextQualificationPage,
        dependencies=[Depends(auth.require("owner", "converse"))],
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": ContextQualificationRequest.model_json_schema()}
                },
            }
        },
    )
    async def context_qualifications(request: Request):
        if (
            request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            raise HTTPException(415, "Native context qualifications require JSON")
        raw = bytearray()
        async for chunk in request.stream():
            if len(raw) + len(chunk) > MAX_CONTEXT_REQUEST_BYTES:
                raise HTTPException(413, "Native context request exceeds its byte limit")
            raw.extend(chunk)
        try:
            data = context_json(raw, maximum=MAX_CONTEXT_REQUEST_BYTES)
            body = ContextQualificationRequest.model_validate(data)
        except (ValueError, RecursionError) as exc:
            raise HTTPException(422, "Invalid native context qualification JSON") from exc
        return store.context_qualifications(**body.model_dump(exclude={"schema_version"}))

    @app.get(
        "/v1/transcript/playback/generation",
        response_model=PlaybackGeneration,
        dependencies=[Depends(auth.require("owner", "converse"))],
    )
    async def playback_generation(
        session_id: str = Query(min_length=1, max_length=128),
        thread_id: str = Query(min_length=1, max_length=128),
        epoch: int = Query(ge=1),
    ):
        return store.playback_generation(session_id, thread_id, epoch)

    @app.get("/v1/transcript/windows/dispatches", dependencies=[Depends(auth.require())])
    async def window_dispatches(
        session_id: str | None = None,
        decision_id: str | None = None,
        semantic_key: str | None = None,
        pending_only: bool = False,
        interrupt_only: bool = False,
        after: int = Query(0, ge=0),
        limit: int = Query(100, ge=1, le=200),
    ):
        return store.window_dispatches(
            session_id=session_id,
            decision_id=decision_id,
            semantic_key=semantic_key,
            pending_only=pending_only,
            interrupt_only=interrupt_only,
            after=after,
            limit=limit,
        )

    @app.get("/v1/transcript/windows/control", dependencies=[Depends(auth.require())])
    async def window_control(
        session_id: str, epoch: int = Query(ge=1), agent_interrupt: bool = False
    ):
        return store.window_control(session_id, epoch, agent_interrupt)

    @app.get("/v1/cursors/{consumer}")
    async def cursor(consumer: str, role=authenticated):
        return {"sequence": store.cursor(role, consumer)}

    class CursorAck(BaseModel):
        sequence: int = Field(ge=0)

    @app.post("/v1/cursors/{consumer}")
    async def acknowledge(consumer: str, request: CursorAck, role=authenticated):
        store.acknowledge(role, consumer, request.sequence)
        return {"sequence": request.sequence}

    @app.websocket("/v1/events")
    async def events(ws: WebSocket):
        origin = ws.headers.get("origin")
        if origin and origin not in auth.allowed_origins:
            await ws.close(code=1008)
            return
        await ws.accept()
        try:
            # A first frame supports web clients without putting credentials in URLs.
            hello = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if type(hello) is not dict:
                raise ValueError("Invalid event handshake")
            token = hello.get("token", "")
            role = auth.authenticate(token)
            initial_epoch = getattr(auth, "owner_epoch", 1)
            if "media" in hello:
                if media_owner is None or not media_initialized:
                    await ws.close(code=1008)
                    return
                # The media hub owns its original sender, sole receiver and
                # disconnect fencing. The legacy polling loop stays separate.
                await media_owner.event_hub.serve_authenticated(ws, hello)
                return
            after = int(hello.get("after", 0))
            session_id = hello.get("session_id")

            def _check_owner_epoch():
                if role == "owner":
                    auth.authenticate(token)
                    if getattr(auth, "owner_epoch", 1) != initial_epoch:
                        raise HTTPException(401, "Owner credential rotated")

            await serve_legacy_events(
                ws,
                store,
                after=after,
                session_id=session_id,
                before_poll=_check_owner_epoch,
            )
        except (WebSocketDisconnect, TimeoutError, HTTPException, ValueError):
            await ws.close(code=1008)

    from services.session.companion_api import install_companion

    install_companion(app, store, auth, clock=companion_clock)
    from services.session.owner_devices_api import install_owner_devices

    install_owner_devices(app, auth)
    from services.session.decisions_api import install_decisions

    install_decisions(app, store, auth)
    if converse_memory:
        from services.session.memory_api import install_memory

        install_memory(app, store, auth)
    return app
