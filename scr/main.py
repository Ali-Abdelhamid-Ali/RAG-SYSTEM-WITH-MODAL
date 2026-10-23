"""A0 composition: private typed one-way exchange and operational health only."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException

from contracts.assistant_v2.models import ErrorCode
from scr.DB.database import create_session_factory
from scr.DB.models.permit_window import PERMIT_SCHEMA_REVISION, validate_permit_schema
from scr.exchange.collector_store import CollectorStore
from scr.exchange.http import refusal_response, router, signed_response
from scr.exchange.keys import load_keys
from scr.exchange.library import LibraryPush
from scr.exchange.metrics import SafeRequestMetricsMiddleware
from scr.exchange.service import ExchangeService
from scr.integrations.service_auth import SignedServiceAuthMiddleware, close_service_auth, initialize_service_auth
from scr.operational_metrics import configure_private_exporter, shutdown_private_exporter
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose
from scr.stores.library.sql_v2 import resource_evidence
from scr.stores.library.tuple_schema import RetrievalRefused
from scr.trace_export import refuse_trace_configuration

LOGGER = logging.getLogger("rag.api")
SCHEMA_REVISION = PERMIT_SCHEMA_REVISION


async def collector_retention(store):
    while True:
        await asyncio.to_thread(store.expire)
        await asyncio.sleep(60)


@asynccontextmanager
async def _lifespan(app):
    refuse_trace_configuration()
    if not getattr(app.state, "assistant_injected", False):
        await initialize_service_auth(app)
        try:
            incoming = app.state.raven_service_auth_settings
            if incoming.mode != "signed" or any(k.purpose not in {ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA, ServicePurpose.LIBRARY_ADMIN, ServicePurpose.EVIDENCE} for k in incoming.keys):
                raise RuntimeError("inbound_keyring_scope_invalid")
            app.state.assistant_response_settings = ServiceAuthSettings.from_keyring_file(
                environment=incoming.environment, authority=incoming.authority,
                keyring_file=os.environ["ASSISTANT_RESPONSE_KEYRING_FILE"], replay_redis_url=incoming.replay_redis_url)
            if any(k.purpose != ServicePurpose.RESULT_WRITE for k in app.state.assistant_response_settings.keys):
                raise RuntimeError("response_keyring_scope_invalid")
            response_keys = app.state.assistant_response_settings.keys
            if any(a.secret == b.secret for a in incoming.keys for b in response_keys):
                raise RuntimeError("response_key_material_must_be_separate")
            cursor_path = Path(os.environ["ASSISTANT_CURSOR_KEY_FILE"])
            if cursor_path.stat().st_mode & 0o077:
                raise RuntimeError("cursor_key_permissions_invalid")
            sessions = create_session_factory()
            app.state.assistant_sessions = sessions
            with sessions() as session:
                validate_permit_schema(session.connection())
            library = LibraryPush(sessions, key_lookup=load_keys(os.environ["ASSISTANT_FILES_KEY_FILE"]))
            app.state.assistant_library = library
            app.state.assistant_exchange = ExchangeService(sessions, cursor_key=cursor_path.read_bytes(), library=library)
            app.state.assistant_sessions = sessions
            configure_private_exporter()
            collectors = CollectorStore.configured()
            retention = asyncio.create_task(collector_retention(collectors)) if collectors else None
            try:
                yield
            finally:
                if retention:
                    retention.cancel()
                    with suppress(asyncio.CancelledError):
                        await retention
        finally:
            shutdown_private_exporter()
            await close_service_auth(app)
            sessions = getattr(app.state, "assistant_sessions", None)
            if sessions is not None:
                sessions.kw["bind"].dispose()
    else:
        yield


def create_app(*, exchange=None, library=None, auth_settings=None, replay_store=None, response_settings=None):
    app = FastAPI(title="University Assistant", version="2.0.0", lifespan=_lifespan,
                  docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(SignedServiceAuthMiddleware)
    app.add_middleware(SafeRequestMetricsMiddleware)
    app.state.assistant_injected = exchange is not None
    if exchange is not None:
        app.state.assistant_exchange = exchange
        app.state.assistant_library = library
        app.state.raven_service_auth_settings = auth_settings
        app.state.raven_service_auth_replay_store = replay_store
        app.state.assistant_response_settings = response_settings
    app.include_router(router)

    @app.get('/v2/bridge/evidence/library/{resource_id}')
    async def evidence_library(request: Request, resource_id: str):
        if request.query_params or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', resource_id):
            return signed_response(request, code=ErrorCode.INVALID_CONTRACT)
        try:
            payload = await run_in_threadpool(resource_evidence, request.app.state.assistant_exchange.sessions,
                site=request.state.raven_service_auth_principal.site, resource_id=resource_id)
            return signed_response(request, payload)
        except RetrievalRefused:
            return signed_response(request, code=ErrorCode.NOT_AUTHORIZED)

    @app.exception_handler(HTTPException)
    async def http_error(_request, error):
        return refusal_response(ErrorCode.RETIRED_ROUTE, error.status_code)

    @app.exception_handler(Exception)
    async def unexpected(request: Request, error):
        LOGGER.error("assistant_request_failed type=%s", type(error).__name__)
        if getattr(request.state, "assistant_request_facts", None) is not None:
            return signed_response(request, code=ErrorCode.UNAVAILABLE)
        return refusal_response(ErrorCode.UNAVAILABLE)

    @app.get("/v1/health/live")
    @app.get("/v1/health/chat/live")
    async def live():
        return {"status": "ok"}

    @app.get("/v1/health/ready")
    @app.get("/v1/health/chat/ready")
    async def ready():
        service = getattr(app.state, "assistant_exchange", None)
        if service is None:
            return refusal_response(ErrorCode.UNAVAILABLE)
        try:
            def probe_schema():
                with service.sessions() as session:
                    revision = session.execute(text("SELECT version_num FROM rag_alembic_version")).scalar_one()
                    if revision != SCHEMA_REVISION:
                        raise RuntimeError("schema_not_ready")
            await run_in_threadpool(probe_schema)
            replay = getattr(app.state, "raven_service_auth_replay_store", None)
            if replay is None:
                raise RuntimeError("replay_not_ready")
            # Establish/check replay continuity, without accepting any client
            # credential. A fresh replay store remains unavailable through its
            # full quarantine window while liveness stays operational.
            await replay.consume(key="readiness-" + secrets.token_hex(24), ttl_seconds=420)
            return {"status": "ready"}
        except Exception:  # noqa: BLE001 -- fail closed at the public boundary
            return refusal_response(ErrorCode.UNAVAILABLE)
    return app


app = create_app()
