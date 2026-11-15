"""Composition root for the Raven chat runtime.

``scr/main.py`` composes the shared API with ``initialize_raven_chat_service``
and ``install_raven_chat_routes``; ``create_raven_chat_app`` builds the
isolated standalone chat process.  Both used to live in
``raven_chat_service.py``, which made the ``raven`` slice import every other
slice and closed the ``analytics``, ``answering``, ``conversation`` and
``library`` cycles with it.  Moved here on 2026-10-06 (the user's decision:
app wiring goes to the composition root), together with the two pieces of
wiring the ``raven`` slice still held:

* ``install_native_raven_job_lifecycle`` (from ``frappe_native_reader.py``),
  which builds the ``answering`` job service around the Frappe reader; and
* ``SqlAlchemyNativeConversationStateReader`` (from ``raven_native_history.py``),
  the adapter that implements the ``raven`` read-facade port
  ``NativeConversationStateReader`` over the ``conversation`` slice's
  ``ChatMemoryRepository``.

``raven`` now holds identity and the Frappe/Raven anti-corruption layer only,
and imports no business slice.  This module is ``composition_root`` in
``MODULE_BY_PREFIX`` and is the only place these slices meet.  The function
bodies are unchanged except that their function-body imports are module-level
here, where no import cycle can form.

M8.2 (2026-10-12): the administrator analytics report and training-draft
routes, their service and the native training-pair resolver were removed
with the ``model_runs``, ``chat_events`` and ``training_examples`` tables
(the owner's decision: keep only product data in the database, trace to
LangSmith).  The API process traces no model call itself -- only the
dispatcher composes a trace sink -- so its client keeps the null recorder.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from functools import partial
import os
from typing import Any

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse

from scr.DB.config import DatabaseSettings
from scr.DB.crud.answer_read_model import AnswerReadModel
from scr.DB.crud.jobs import RagChatJobNativeStore
from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.database import create_session_factory
from scr.integrations.chat_api import install_chat_api_routes
from scr.integrations.chat_metadata_api import install_chat_metadata_routes
from scr.integrations.frappe_native_reader import NativeRavenRuntimePorts
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.account_epoch_composition import configure_account_epoch_evidence
from scr.integrations.library_browser import BrowserLibraryService
from scr.integrations.model_gateway_readiness import (
    ModelGatewayReadiness,
    ModelGatewayWarmer,
    WakeOnOpenSettings,
)
from scr.integrations.raven_chat_service import (
    LOGGER,
    AsyncMedMoClient,
    LeaseManager,
    MedMoHttpChatClient,
    RavenChatService,
    RavenChatServiceSettings,
    RavenChatStore,
    RedisLeaseManager,
    ServiceConfigurationError,
    raven_health_router,
    raven_jobs_router,
    raven_router,
    accept_native_job,
)
from scr.integrations.raven_job_service import (
    RavenJobRuntimeSettings,
    RavenJobService,
)
from scr.integrations.raven_metadata_service import RavenMetadataService
from scr.integrations.raven_native_history import NativeConversationState, NativeRavenReadFacade
from scr.integrations.raven_native_source import RavenNativeJobLifecycle, RavenNativeSourceDenied
from scr.integrations.raven_persistence import (
    RavenPersistenceAdapter,
    RavenPersistenceSettings,
    SQLAlchemyRavenChatCrud,
    require_native_persistence_mode,
)
from scr.integrations.service_auth import (
    PRE_PARSE_JOBS_PATHS,
    SignedServiceAuthMiddleware,
    close_service_auth,
    documentation_urls,
    error_envelope,
    initialize_service_auth,
)
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES
from scr.stores.access import StudentAccessContext
from scr.stores.access.identity_retirement import install_admin_bearer_settings, install_identity_retirement_route
from scr.stores.access.retirement_revocation_route import install_retirement_revocation_route
from scr.stores.access.retirement_raven_routes import install_retirement_raven_routes
from scr.stores.access.retirement_status import install_retirement_status_route


def create_raven_chat_app(
    settings: RavenChatServiceSettings | None = None,
    *,
    session_factory: Any | None = None,
    llm: AsyncMedMoClient | None = None,
    leases: LeaseManager | None = None,
) -> FastAPI:
    """Create the isolated service; no Qdrant/catalog/RAG imports occur."""

    # Refuse a ``RAVEN_NATIVE_PERSISTENCE_ENABLED=false`` environment before
    # anything is built: native persistence is the only mode left.
    require_native_persistence_mode()
    active = settings or RavenChatServiceSettings.from_environment()
    active.validate()
    if session_factory is None:
        # Use the database layer's environment factory so pool capacity and
        # timeout settings apply to this isolated service as well.  That
        # factory also hides bind values in SQLAlchemy diagnostics.
        session_factory = create_session_factory(DatabaseSettings.from_environment())
    production_leases = leases is None
    active_leases = leases or RedisLeaseManager(active.redis_url)
    active_llm = llm or MedMoHttpChatClient(active)
    crud = SQLAlchemyRavenChatCrud(session_factory)
    # The Frappe bridge has already checked the channel's member/user and
    # assistant exclusion before this S2S-only route is called; the adapter
    # only binds the site and derives deterministic identifiers.
    adapter = RavenPersistenceAdapter(settings=RavenPersistenceSettings(site=active.site))
    service = RavenChatService(
        adapter=adapter,
        store=RavenChatStore(crud),
        llm=active_llm,
        leases=active_leases,
        settings=active,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Settings validation plus a real Redis manager are mandatory in
        # production. Tests may inject an explicit lease manager.
        if production_leases and not isinstance(active_leases, RedisLeaseManager):
            raise ServiceConfigurationError("a distributed Redis lease manager is required")
        await initialize_service_auth(app)
        active_llm.set_service_auth_settings(getattr(app.state, "raven_service_auth_settings", None))
        if getattr(app.state.raven_service_auth_settings, "mode", None) == "signed" and len(active.cursor_secret.encode("utf-8")) < 32:
            await close_service_auth(app)
            raise ServiceConfigurationError("RAVEN_CHAT_CURSOR_SECRET is required in signed mode")
        try:
            yield
        finally:
            await close_service_auth(app)
            native_ports = getattr(app.state, "raven_native_runtime_ports", None)
            if native_ports is not None:
                native_ports.close()
            await close_model_wake_on_open(app)
            await active_llm.close()
            await active_leases.close()

    app = FastAPI(
        title="Raven chat service",
        version="1.0.0",
        lifespan=lifespan,
        **documentation_urls(),
    )
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    from scr.integrations.retirement_http_barrier import RetirementHttpBarrierMiddleware
    app.add_middleware(RetirementHttpBarrierMiddleware)
    app.state.chat_service = service
    app.state.chat_store = service._store
    app.state.raven_chat_session_factory = session_factory
    from scr.integrations.retirement_http_barrier import configure_retirement_http
    configure_retirement_http(app, session_factory)
    configure_account_epoch_evidence(app)
    app.state.lease_manager = active_leases
    app.state.raven_chat_settings = active
    job_runtime = RavenJobRuntimeSettings.from_environment()
    app.state.raven_job_service = RavenJobService(
        session_factory=session_factory,
        adapter=adapter,
        global_queue_limit=job_runtime.global_queue_limit,
        owner_queue_limit=job_runtime.owner_queue_limit,
        stream_publisher=getattr(app.state, "raven_stream_publisher", None),
    )
    app.state.raven_metadata_service = RavenMetadataService(
        session_factory=session_factory, adapter=adapter
    )
    install_native_raven_job_lifecycle(app)
    # The development-mode administrator bearer the identity-retirement route
    # reads (it was installed with the analytics service until M8.2).
    install_admin_bearer_settings(app)
    install_model_wake_on_open(app, active)
    app.include_router(raven_router)
    # The standalone service exposes the same canonical resource surface as
    # the shared app.  It does not mount a local-cookie runtime, so those
    # alternatives fail closed while trusted Raven bridge access still works.
    install_chat_api_routes(app)
    install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)
    # Install the authenticated legacy refusal and the signed revocation receipt.
    install_identity_retirement_route(app)
    install_retirement_revocation_route(app)
    install_retirement_raven_routes(app)
    from scr.integrations.retirement_erasure_composition import create_erasure_ports
    app.state.retirement_erasure_ports = create_erasure_ports()
    install_retirement_status_route(app)

    # The shared router also supports a local-cookie authority when mounted by
    # `scr.main`.  This standalone process has no local session runtime, so
    # publish only the actually supported Raven bridge alternative here.
    def standalone_openapi() -> dict[str, Any]:
        if app.openapi_schema:
            return app.openapi_schema
        schema = get_openapi(title=app.title, version=app.version, routes=app.routes)
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["RavenServiceSignature"] = {
            "type": "http",
            "scheme": "signature",
            "description": "RFC 9421 signed service envelope; this standalone app has no local-cookie authority.",
        }
        # The fourth and last instance of the documentation-truthfulness defect
        # ``scr.main``'s renderer fixes for the shared app.  This loop used to
        # skip every path outside ``/v1/chats/``, so 10 of this app's 15
        # operations rendered with no ``security`` block at all -- including
        # all seven ``/v1/raven/jobs*`` routes, every one of which the signed
        # middleware authenticates pre-parse, and
        # ``POST /v1/admin/identity-retirements``.  A reader took "no
        # credential needed" off this schema and the middleware then answered
        # 401.
        #
        # Documentation only, and per operation rather than blanket: what the
        # middleware does not intercept states an empty requirement list, which
        # is the truthful reading of an absent block under a schema that
        # declares no global security.  Assigning the scheme to all 10 would
        # document a credential requirement on the two health probes the
        # middleware never asks about -- a lie in the opposite direction.
        for path, methods in schema.get("paths", {}).items():
            for operation in methods.values():
                if not isinstance(operation, dict):
                    continue
                if path.startswith("/v1/chats/"):
                    # Unchanged behaviour, kept deliberately.  The canonical
                    # resource routers declare a combined cookie-or-signature
                    # requirement for the shared app; this process mounts no
                    # local session runtime, so the signature alone is the
                    # truthful reading and the cookie scheme is not even
                    # defined below.  This is the one replacement, and it names
                    # the same signed scheme those routers already named.
                    operation["security"] = [{"RavenServiceSignature": []}]
                    continue
                if "security" in operation:
                    # Guarded on absence, so the rule below can only ever add a
                    # block: it never replaces or removes a scheme a router
                    # declared.  Enforcement stays in the middleware.
                    continue
                operation["security"] = (
                    [{"RavenServiceSignature": []}]
                    if _standalone_signed_middleware_intercepts(path)
                    else []
                )
        app.openapi_schema = schema
        return schema

    app.openapi = standalone_openapi  # type: ignore[method-assign]

    @app.exception_handler(Exception)
    async def unexpected(request: Request, error: Exception) -> JSONResponse:
        # Avoid a traceback because database-driver diagnostics can contain SQL
        # parameters, including student content.  This service never logs body
        # fields, tokens, prompts, or model answers.
        LOGGER.error("raven_chat_request_failed type=%s", type(error).__name__)
        # WS5: the canonical ``ApiErrorResponse`` envelope.  ``detail`` keeps
        # the fixed code this app always returned, so a client reading it sees
        # no change; ``error`` and ``request_id`` are added.
        return JSONResponse(
            status_code=500,
            content=error_envelope(
                error="internal_error",
                detail="internal_error",
                request_id=getattr(request.state, "request_id", None),
            ),
        )

    return app


def _standalone_signed_middleware_intercepts(path: str) -> bool:
    """Report whether the signed middleware authenticates this path.

    Documentation only.  Enforcement lives entirely in
    ``SignedServiceAuthMiddleware``; this predicate exists so a rendered
    operation can state a requirement the middleware actually enforces, and it
    never decides whether a request is accepted.

    It mirrors the route families that middleware's ``_route_policy``
    classifies.  A mirror rather than a call into that private classifier: the
    schema must not depend on middleware internals, and ``private_name_import``
    is a boundary contract standing at zero.  ``PRE_PARSE_JOBS_PATHS`` is a
    public name in that module and so is imported rather than copied.  The two
    are pinned against each other operation by operation in the test suite,
    with ``_route_policy`` itself as the oracle, so they cannot drift silently.

    The request path alone is read, exactly as ``_route_policy`` reads it --
    no OpenAPI tag, because ``_route_policy`` reads none either.  A tag
    allow-list does not fail safe: a newly mounted ``/v1/admin/*`` route
    carrying a tag the list did not know would fall through and document "no
    credential needed" for a route the middleware enforces, which is the same
    documentation-truthfulness defect in a new place.  Matching the prefix
    absorbs such a route truthfully by construction.  ``/v1/chats`` is
    intercepted unconditionally, like every other family here, and the
    signature is the only authority this standalone process offers for it.
    """

    return bool(
        path in PRE_PARSE_JOBS_PATHS
        or path.startswith("/v1/data/")
        or path.startswith("/v1/processes/")
        # The isolated-library administrator prefix is a narrower case of this
        # one in ``_route_policy``; legacy presentation defines a single signed
        # scheme, so both answer the same way here.
        or path.startswith("/v1/admin/")
        or path == "/v1/chats"
        or path.startswith("/v1/chats/")
    )


def install_raven_chat_routes(app: FastAPI) -> None:
    """Expose unique Raven jobs, memory, and chat-health routes."""
    app.include_router(raven_router)


def install_raven_chat_health_routes(app: FastAPI) -> None:
    """Expose the two chat health probes only (WS4)."""
    app.include_router(raven_health_router)


def install_raven_job_routes(app: FastAPI) -> None:
    """Expose the retired bridge's ``/v1/raven/jobs*`` operations (WS4).

    ``scr.main`` calls this only while ``LEGACY_BRIDGE_ROUTES_ENABLED`` is on.
    """
    app.include_router(raven_jobs_router)


def initialize_raven_chat_service(app: FastAPI) -> tuple[AsyncMedMoClient, LeaseManager] | None:
    """Install runtime dependencies on a host lifespan without RAG readiness checks."""
    # Checked first, before the site check below, so that no process -- not
    # even one with no chat site configured -- starts while its environment
    # still asks for the retired legacy (non-native) persistence mode.
    require_native_persistence_mode()
    # Keep the base RAG application importable for deployments that have not
    # configured the separate Raven worker yet. Its mounted routes fail closed.
    if not os.getenv("RAVEN_CHAT_SITE", "").strip():
        return None
    active = RavenChatServiceSettings.from_environment()
    if getattr(getattr(app.state, "raven_service_auth_settings", None), "mode", None) == "signed" and len(active.cursor_secret.encode("utf-8")) < 32:
        raise ServiceConfigurationError("RAVEN_CHAT_CURSOR_SECRET is required in signed mode")
    leases = RedisLeaseManager(active.redis_url)
    session_factory = create_session_factory(DatabaseSettings.from_environment())
    llm = MedMoHttpChatClient(
        active,
        service_auth_settings=getattr(app.state, "raven_service_auth_settings", None),
    )
    crud = SQLAlchemyRavenChatCrud(session_factory)
    adapter = RavenPersistenceAdapter(settings=RavenPersistenceSettings(site=active.site))
    app.state.chat_service = RavenChatService(
        adapter=adapter,
        store=RavenChatStore(crud),
        llm=llm,
        leases=leases,
        settings=active,
    )
    app.state.chat_store = app.state.chat_service._store
    app.state.raven_chat_session_factory = session_factory
    from scr.integrations.retirement_http_barrier import configure_retirement_http
    configure_retirement_http(app, session_factory)
    configure_account_epoch_evidence(app)
    app.state.lease_manager = leases
    app.state.raven_chat_settings = active
    job_runtime = RavenJobRuntimeSettings.from_environment()
    app.state.raven_job_service = RavenJobService(
        session_factory=session_factory,
        adapter=adapter,
        global_queue_limit=job_runtime.global_queue_limit,
        owner_queue_limit=job_runtime.owner_queue_limit,
        stream_publisher=getattr(app.state, "raven_stream_publisher", None),
    )
    app.state.raven_metadata_service = RavenMetadataService(
        session_factory=session_factory, adapter=adapter
    )
    install_native_raven_job_lifecycle(app)
    # The development-mode administrator bearer the identity-retirement route
    # reads (it was installed with the analytics service until M8.2).
    install_admin_bearer_settings(app)
    install_model_wake_on_open(app, active)
    return llm, leases


def install_model_wake_on_open(app: Any, settings: RavenChatServiceSettings) -> ModelGatewayWarmer | None:
    """Warm the model while the student types (first-question fixes, 2026-10-11).

    A committed chat ``open`` event calls ``app.state.chat_conversation_opened``
    (``chat_metadata_api``), which sends at most one ledger-free ``GET /readyz``
    per conversation per cooldown to ``MODEL_GATEWAY_URL``: no body, no
    student text, no credential.  ``RAVEN_CHAT_WAKE_ON_OPEN=false`` turns it
    off; the hook is then absent and the route behaves exactly as before.
    """

    wake_settings = WakeOnOpenSettings.from_environment()
    if not wake_settings.enabled:
        app.state.chat_conversation_opened = None
        app.state.chat_model_warmer = None
        return None
    warmer = ModelGatewayWarmer(
        readiness=ModelGatewayReadiness(gateway_url=settings.model_gateway_url),
        settings=wake_settings,
    )
    app.state.chat_model_warmer = warmer
    app.state.chat_conversation_opened = warmer.wake
    return warmer


async def close_model_wake_on_open(app: Any) -> None:
    """Release the warmer's client; safe when none was installed."""

    warmer = getattr(app.state, "chat_model_warmer", None)
    app.state.chat_conversation_opened = None
    app.state.chat_model_warmer = None
    if warmer is not None:
        await warmer.close()


def install_native_raven_job_lifecycle(app: Any) -> NativeRavenRuntimePorts:
    """Install the native acceptance lifecycle on an already-composed chat runtime.

    The caller already constructed normal Raven dependencies. This replacement
    has no generic-owner fallback: all native acceptance first traverses the
    bridge callback-token reader.  Native persistence is the only mode, so
    there is no feature gate to consult here; the process entry points refuse
    a ``RAVEN_NATIVE_PERSISTENCE_ENABLED=false`` environment before calling it.
    """

    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    chat_service = getattr(app.state, "chat_service", None)
    settings = getattr(app.state, "raven_chat_settings", None)
    if session_factory is None or chat_service is None or settings is None:
        raise RuntimeError("native Raven lifecycle requires configured chat runtime")
    # WS1: ``RAVEN_INTEGRATION_MODE`` picks the bridge reader (the default,
    # built exactly as before) or the Frappe REST reader.
    ports = raven_integration_for(app).native_ports(
        site=settings.site,
        service_auth_settings=getattr(app.state, "raven_service_auth_settings", None),
    )
    runtime = RavenJobRuntimeSettings.from_environment()
    from scr.integrations.frappe_rest.job_identity_epoch import compose_job_account_resolver
    integration = raven_integration_for(app)
    identity_epoch_resolver = compose_job_account_resolver(integration)
    job_service = RavenJobService(
        session_factory=session_factory,
        adapter=chat_service._adapter,
        global_queue_limit=runtime.global_queue_limit,
        owner_queue_limit=runtime.owner_queue_limit,
        native_acceptor_factory=lambda: RagChatJobNativeStore(session_factory),
        stream_publisher=getattr(app.state, "raven_stream_publisher", None),
        # Capacity plan 2026-11-09: a burst waits for the quota locks.
        accept_lock_wait_seconds=runtime.capacity.accept_lock_wait_seconds,
        job_identity_epoch_resolver=identity_epoch_resolver,
    )
    app.state.raven_job_service = job_service
    app.state.raven_native_job_lifecycle = RavenNativeJobLifecycle(
        source_adapter=ports.source_adapter,
        job_service=job_service,
        image_resolver=ports.client,
    )
    # Canonical native routes consume this complete verified read facade.  It
    # has no projection-ID or browser-owner fallback and shares the same
    # callback-token bridge client as acceptance and worker context.
    app.state.raven_native_history_provider = ports.history_provider
    app.state.raven_native_read_facade = NativeRavenReadFacade(
        site=settings.site,
        conversation_provider=ports.history_provider,
        history_provider=ports.history_provider,
        state_reader=SqlAlchemyNativeConversationStateReader(session_factory),
    )
    # Native persistence has now installed the complete, callback-token-backed
    # reader used by the canonical chat resources.  Set this only after the
    # facade exists: a partially configured native runtime must fail closed
    # (503 ``native_read_not_configured``) -- there is no projection to read.
    app.state.raven_native_read_enabled = True
    app.state.raven_native_runtime_ports = ports
    app.state.raven_native_accept_job = partial(accept_native_job, fresh_library_identity=True)
    app.state.browser_library_factory = BrowserLibraryService
    return ports


class SqlAlchemyNativeConversationStateReader:
    """Thin adapter over A's typed ``conversation_state`` repository record."""

    def __init__(self, session_factory) -> None:
        self._session_factory = session_factory

    def get_state(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> NativeConversationState | None:
        with self._session_factory() as session:
            with session.begin():
                state = ChatMemoryRepository(session).get_native_conversation_state(
                    access=access, site=site, channel_id=channel_id
                )
                if state is None:
                    return None
                return NativeConversationState(
                    title=state.display_title,
                    title_source=state.title_source,
                )

    def set_manual_title(
        self, *, access: StudentAccessContext, site: str, channel_id: str, title: str
    ) -> NativeConversationState:
        with self._session_factory() as session:
            with session.begin():
                # Manual→manual is allowed.  A's repository rejects only an
                # automatic writer trying to replace an existing manual title.
                ChatMemoryRepository(session).set_native_title_if_not_manual(
                    access=access,
                    site=site,
                    channel_id=channel_id,
                    title=title,
                    title_source="manual",
                )
                state = ChatMemoryRepository(session).get_native_conversation_state(
                    access=access, site=site, channel_id=channel_id
                )
                if state is None:
                    raise RavenNativeSourceDenied("native conversation state is unavailable")
                return NativeConversationState(title=state.display_title, title_source=state.title_source)
