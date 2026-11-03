"""Mountable FastAPI application factory for the RAG module."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from uuid import uuid4

from dotenv import load_dotenv

# Settings modules read environment values during import, so this must happen
# before importing controllers, graph code, or Modal/Qdrant adapters.
load_dotenv()

from fastapi import FastAPI, Request
from fastapi.openapi.utils import get_openapi
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.utils import is_body_allowed_for_status_code
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import Response


from scr.controllers.basecontroller import DomainError
from scr.DB.crud.answer_read_model import AnswerReadModel
from scr.integrations.browser_auth.composition import install_browser_auth, initialize_browser_auth, close_browser_auth
from scr.integrations.raven_chat_app import (
    close_model_wake_on_open,
    initialize_raven_chat_service,
    install_raven_chat_health_routes,
    install_raven_job_routes,
)
from scr.integrations.api_documentation import install_scalar_documentation
from scr.integrations.assistant_mobile.composition import (
    install_assistant_mobile_routes,
    install_assistant_mobile_service,
)
from scr.integrations.assistant_mobile.routes import ASSISTANT_MOBILE_TAG, assistant_error_response
from scr.integrations.assistant_mobile.settings import ASSISTANT_MOBILE_API_VARIABLE
from scr.integrations.chat_access import ChatApiAuthSettings, ChatBearerGateMiddleware
from scr.integrations.chat_api import install_chat_api_routes
from scr.integrations.chat_bearer_composition import install_chat_bearer_authenticator
from scr.integrations.chat_memory_api import install_chat_memory_routes
from scr.integrations.chat_metadata_api import install_chat_metadata_routes
from scr.integrations.raven_chat_service import install_library_selection_routes
from scr.integrations.library_access import initialize_isolated_library_runtime
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.library_api import MANUAL_UPLOAD_STATE, ManualUploadGateMiddleware
from scr.integrations.lms_sync_api import install_lms_sync_routes
from scr.integrations.lms_sync_app import install_lms_sync_requester
from scr.stores.access.identity_retirement import install_identity_retirement_route
from scr.stores.library.search_pipeline import (
    HybridLibraryPipelineReadiness,
    LibraryPipelineReadiness,
)
from scr.stores.library.qdrant import LibraryQdrantStore
from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.integrations.streaming import RavenStreamPublisher, RavenStreamSettings, RedisRavenStreamEventStore
from scr.integrations.streaming.websocket_api import install_raven_stream_routes
from scr.integrations.service_auth import (
    CHAT_BEARER_AUTH_STATE,
    LMS_SYNC_ROUTE_PREFIX,
    SignedServiceAuthMiddleware,
    close_service_auth,
    documentation_urls,
    error_code_for_status,
    error_envelope,
    initialize_service_auth,
)
from scr.shared.env_flags import (
    library_hybrid_enabled_from_environment,
    library_manual_upload_enabled_from_environment,
    strict_boolean,
)
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES
from scr.routes import register_rag_routes
from scr.observability import (
    SafeStageTimer,
    configure_observability_identity,
    configure_safe_namespace_logging,
    start_observability_span,
    suppress_unsafe_transport_loggers,
)

logger = logging.getLogger("rag.api")
_HTTP_METHODS = frozenset({"GET", "POST", "PATCH", "DELETE"})

LOCAL_ANONYMOUS_FLAG = "RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS"

LEGACY_BRIDGE_ROUTES_VARIABLE = "LEGACY_BRIDGE_ROUTES_ENABLED"
RAVEN_STREAM_VARIABLE = "RAVEN_STREAM_ENABLED"
API_SURFACE_STATE = "api_surface_settings"
#: review-fix-a: ``ChatApiAuthSettings`` on ``app.state`` (``CHAT_API_AUTH_MODE``).
CHAT_API_AUTH_SETTINGS_STATE = "chat_api_auth_settings"


@dataclass(frozen=True, slots=True)
class ApiSurfaceSettings:
    """Which surfaces of the retired Raven bridge this API mounts (WS4).

    Nothing is deleted; each surface is mounted only when its flag is on, and
    both default to off now that the bridge is gone (2026-10-29).  Read once,
    by ``create_app``, strictly (``true``/``false``, blank means the default,
    anything else refuses startup), and kept on ``app.state``.

    ``legacy_bridge_routes_enabled`` (``LEGACY_BRIDGE_ROUTES_ENABLED``)
        The bridge's own operations: every ``/v1/raven/jobs*`` route,
        ``POST /v1/admin/lms-sync/notify`` and
        ``POST /v1/admin/identity-retirements``.
    ``raven_stream_enabled`` (``RAVEN_STREAM_ENABLED``)
        The ``/v1/raven/stream`` relay WebSocket.  The same variable also arms
        the stream store in the lifespan (``RavenStreamSettings``), so a
        mounted route always has its store.
    ``assistant_mobile_api_enabled`` (``ASSISTANT_MOBILE_API_ENABLED``, WS3)
        The mobile assistant's three ``/v1/assistant`` operations (the
        ``eye_college`` contract).  Its other settings are read by the
        lifespan (``AssistantMobileSettings``).
    """

    legacy_bridge_routes_enabled: bool = False
    raven_stream_enabled: bool = False
    assistant_mobile_api_enabled: bool = False

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "ApiSurfaceSettings":
        env = os.environ if environ is None else environ
        return cls(
            legacy_bridge_routes_enabled=strict_boolean(
                LEGACY_BRIDGE_ROUTES_VARIABLE, env.get(LEGACY_BRIDGE_ROUTES_VARIABLE), default=False
            ),
            raven_stream_enabled=strict_boolean(RAVEN_STREAM_VARIABLE, env.get(RAVEN_STREAM_VARIABLE), default=False),
            assistant_mobile_api_enabled=strict_boolean(
                ASSISTANT_MOBILE_API_VARIABLE, env.get(ASSISTANT_MOBILE_API_VARIABLE), default=False
            ),
        )


def _local_anonymous_requested() -> bool:
    """Report whether the environment still asks for the retired local chat.

    The loopback local-anonymous development chat was retired with the legacy
    (non-native) persistence mode: it stored into the ``chats``/``messages``
    projection, which no Alembic revision a process can serve still has.  The
    variable is read only so that a deployment which still turns it on is
    refused at startup rather than silently started without the routes its
    environment promises.  ``1`` and ``true`` are the spellings the retired
    reader accepted, so exactly those are refused; anything else (including
    the ``0`` every compose and k8s file in the tree sets) means off.
    """

    return os.getenv(LOCAL_ANONYMOUS_FLAG, "").strip().lower() in {"1", "true"}


def _library_hybrid_enabled() -> bool:
    """Return the explicit, server-owned hybrid-profile switch.

    Library uploads and browser requests never select an index profile.  This
    gate controls only which already-verified profile the isolated API can
    query.  A malformed deployment value is a startup error rather than an
    implicit switch to either collection family.

    The parse itself lives in ``scr.shared.env_flags`` so that this process,
    the ingestion worker and both job-service composition paths accept exactly
    the same input and fail with exactly the same error.  See that module for
    why ``true``/``false`` is the whole accepted set.
    """

    return library_hybrid_enabled_from_environment()



class _LibraryProfileReadiness:
    """Own both non-mutating profile readiness checks and their shutdown."""

    def __init__(self, *, dense: object, hybrid: object | None = None) -> None:
        self._dense = dense
        self._hybrid = hybrid

    def check_ready(self) -> None:
        self._dense.check_ready()
        if self._hybrid is not None:
            self._hybrid.check_ready()

    def close(self) -> None:
        first_error: BaseException | None = None
        for resource in (self._hybrid, self._dense):
            if resource is None:
                continue
            try:
                resource.close()
            except BaseException as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


def _initialize_library_search_pipeline(service_auth_settings: object) -> object:
    """Build the dense readiness check and, only when enabled, the hybrid one.

    The API process serves no retrieval route of its own: the answer path
    builds its own search pipelines in the job dispatcher.  This returns only
    the readiness the orchestrator probes.  A deployment flag may add the
    hybrid check, but can neither turn dense uploads into hybrid versions nor
    make a mixed selection comparable.  Both readiness checks are
    non-mutating; no model request is made here.
    """

    dense_readiness = LibraryPipelineReadiness(
        qdrant=LibraryQdrantStore(),
        embedder=ModalBGEEmbeddingProvider(service_auth_settings=service_auth_settings),
    )
    hybrid_readiness = None
    try:
        if _library_hybrid_enabled():
            hybrid_readiness = HybridLibraryPipelineReadiness(
                qdrant=LibraryHybridQdrantStore(),
                embedder=ModalBGEHybridEmbeddingProvider(service_auth_settings=service_auth_settings),
            )
        readiness = _LibraryProfileReadiness(dense=dense_readiness, hybrid=hybrid_readiness)
        readiness.check_ready()
        return readiness
    except BaseException:
        for resource in (hybrid_readiness, dense_readiness):
            if resource is None:
                continue
            try:
                resource.close()
            except BaseException:
                pass
        raise


_SWAGGER_UI_PARAMETERS = {
    # Keep the inspection surface usable when deferred RAG routes are mounted:
    # operations start collapsed and the built-in tag/operation filter remains
    # available.  This is presentation only; it does not add an authority.
    "docExpansion": "none",
    "filter": True,
    "displayOperationId": True,
}


def _request_route_label(path: str) -> str:
    """Classify a request without ever retaining an untrusted URL segment.

    A route template is useful operationally; a raw path can contain student
    identifiers and must not be put in a log.  This intentionally returns a
    small fixed vocabulary, including ``unknown`` for every unlisted route.
    """

    exact = {
        "/v1/raven/jobs": "raven_jobs",
        "/v1/raven/jobs/status": "raven_job_status",
        "/v1/raven/jobs/cancel-uncertain": "raven_job_cancel",
        "/v1/raven/jobs/citations": "raven_job_citations",
        "/v1/raven/stream": "raven_stream",
        "/v1/health/chat/live": "chat_live",
        "/v1/health/chat/ready": "chat_ready",
        "/v1/chats": "chats_collection",
    }
    if path in exact:
        return exact[path]
    if path.startswith("/v1/chats/"):
        if path.endswith("/memory/facts"):
            return "chat_memory_facts"
        if "/memory/facts/" in path:
            return "chat_memory_fact"
        if path.endswith("/events"):
            return "chat_events"
        if "/messages/" in path and path.endswith("/feedback"):
            return "chat_feedback"
        if path.endswith("/messages"):
            return "chat_messages"
        return "chat_header"
    if path.startswith("/v1/data/"):
        return "rag_data"
    if path.startswith("/v1/processes/"):
        return "rag_processes"
    if path.startswith("/v1/admin/academic-resources"):
        return "rag_academic_admin"
    if path.startswith(LMS_SYNC_ROUTE_PREFIX):
        return "rag_lms_sync"
    if path.startswith("/v1/health/"):
        return "rag_health"
    return "unknown"

# Presentation order only: the manual-acceptance walk-through sequence, so a
# reader meets every tag in the order they can actually exercise it.  It never
# changes routing, a security requirement, route visibility, or a tag's
# deferred/active status.  The flat order is the order of the groups below, so
# Swagger UI (which ignores ``x-tagGroups``) walks the same sequence as Scalar.
OPENAPI_TAGS = [
    {"name": "chat-health", "description": "Check Raven chat liveness and native-schema readiness before a trusted service flow."},
    {"name": "data", "description": "Deferred RAG data and private-file operations; outside the isolated Raven chat flow."},
    {"name": "admin-academic-resources", "description": "Deferred RAG academic-resource administration."},
    {"name": "processes", "description": "Deferred RAG process status."},
    {"name": "admin-lms-sync", "description": "Bridge-only notice that LMS content changed; the API merges notices into one later sync and reads nothing in the request."},
    {"name": "chat-jobs", "description": "Trusted service job acceptance, status, and uncertain-job recovery."},
    {"name": "chats", "description": "Canonical conversation header and manual title operations."},
    {"name": "chat-messages", "description": "Canonical message history. Raven message submission happens in Raven before job acceptance."},
    {"name": "chat-memory", "description": "Explicit approved-memory operations using a verified conversation source."},
    {"name": "chat-feedback", "description": "Feedback for a verified assistant reply."},
    {"name": "chat-activity", "description": "Bounded UI activity events for an authorized conversation."},
    {"name": ASSISTANT_MOBILE_TAG, "description": "The mobile app's course assistant (eye_college contract): ask, then read the turn by request_id. Authenticated by the student's OAuth bearer token, not a service signature."},
    {"name": "health", "description": "API process liveness, and the readiness an orchestrator probes: chat wiring, the database and, when mounted, the library. It never contacts a model."},
    {"name": "admin-identity", "description": "Separate administrator authority that retires a departed student's identity and data. Destructive, so the walk-through runs it last."},
]

# Documentation labels only.  Each entry names the walk-through step a tag
# belongs to and the precondition that step needs, so a reader can tell what
# to run first.  A label states a prerequisite; it does not create one, and it
# never changes a route, a security requirement, or what is visible.
_TAG_TEST_STEP: dict[str, str] = {
    "chat-health": "Step 0a · runnable from this page without a credential",
    "data": "Step 1a · needs step 0 ready",
    "admin-academic-resources": "Step 1b · needs step 0 ready",
    "processes": "Step 1c · needs a job from step 1a or 1b",
    "admin-lms-sync": "Step 1d · bridge-only, signed by the LMS sync principal; needs the library runtime's sync requester",
    "chat-jobs": "Step 3 · needs a published, index-verified version from step 1 and a Raven selection snapshot",
    "chats": "Step 4a · needs a delivered reply from step 3",
    "chat-messages": "Step 4b · needs a delivered reply from step 3",
    "chat-memory": "Step 5a · needs a resolver-proven message from step 4b",
    "chat-feedback": "Step 5b · needs an assistant reply from step 4b",
    "chat-activity": "Step 5c · needs an owner-scoped conversation from step 4a",
    ASSISTANT_MOBILE_TAG: "Step 6 · needs a student bearer token and an LMS course with a published, index-verified source",
    "health": "Step 7 · runnable without a credential; never contacts a model",
    "admin-identity": "Step 9 · destructive: retires a student's identity and data, so it runs last",
}

# Sidebar sections for the same walk-through.  The grouping is presentation
# only: it never adds a tag the flat list omits, never reveals a hidden route,
# and never alters a security requirement.
_OPENAPI_TAG_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("0 · Readiness", ("chat-health", )),
    ("1 · Library ingestion", ("data", "admin-academic-resources", "processes", "admin-lms-sync", )),
    # Group 2 was "Retrieval" (the retrieval-only ``/v1/nlp/search`` route,
    # removed on 2026-10-11 with no caller).  The remaining numbers are kept
    # as they were, as when group 8 (local development) was retired below.
    ("3 · Ask a question", ("chat-jobs", )),
    ("4 · Conversation readback", ("chats", "chat-messages", )),
    ("5 · Memory, feedback, activity", ("chat-memory", "chat-feedback", "chat-activity", )),
    # Group 6 was "Administrator authorities" (analytics report and training
    # drafts), removed with their tables in M8.2 (2026-10-12).  WS3 reuses the
    # number for the mobile assistant, rendered only behind its flag.
    ("6 · Mobile assistant", (ASSISTANT_MOBILE_TAG, )),
    ("7 · API health", ("health", )),
    # Group 8 was "Local development only" (the retired local-anonymous chat
    # analytics).  The remaining numbers are kept as they were: the signed
    # bridge never rendered group 8, so its walk-through is unchanged.
    ("9 · Identity retirement", ("admin-identity", )),
)

# Documentation order only. It never changes routing precedence or access
# checks, and it never moves a route between the deferred and active runtimes.
# The sequence is the manual-acceptance journey, step by step.
OPENAPI_PATH_ORDER = (
    # Step 0a - readiness, runnable without a credential.
    "/v1/health/chat/live",
    "/v1/health/chat/ready",
    # Steps 1a-1c - library ingestion, then the job that proves it landed.
    "/v1/data/library/tree",
    "/v1/admin/academic-resources/tree",
    "/v1/admin/academic-resources/chapters",
    "/v1/admin/academic-resources",
    "/v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview",
    "/v1/admin/academic-resources/{resource_id}/publication",
    "/v1/admin/academic-resources/{resource_id}/reindex",
    "/v1/admin/academic-resources/{resource_id}",
    "/v1/data/documents",
    "/v1/data/my-files",
    "/v1/data/my-files/{file_id}",
    "/v1/processes/{job_id}",
    # Step 1d - the bridge's LMS change notice.
    "/v1/admin/lms-sync/notify",
    # Step 3 - ask a question through the signed bridge.
    "/v1/raven/jobs",
    "/v1/raven/jobs/status",
    "/v1/raven/jobs/cancel-uncertain",
    "/v1/raven/jobs/citations",
    # Steps 4a-4b - read the conversation back.
    "/v1/chats/{chat_id}",
    "/v1/chats/{chat_id}/messages",
    # Steps 5a-5c - memory, feedback, and activity for a proven conversation.
    "/v1/chats/{chat_id}/memory/facts",
    "/v1/chats/{chat_id}/memory/facts/{fact_id}",
    "/v1/chats/{chat_id}/messages/{message_id}/feedback",
    "/v1/chats/{chat_id}/events",
    # Step 6 - the mobile assistant (WS3, behind its flag).
    "/v1/assistant/ask",
    "/v1/assistant/turns/{request_id}",
    "/v1/assistant/turns",
    # Step 7 - API health; runnable without a credential.
    "/v1/health/live",
    "/v1/health/ready",
    # Step 9 - destructive, last.
    "/v1/admin/identity-retirements",
)

_JOBS_TAGS = frozenset({"chat-jobs"})
_METADATA_TAGS = frozenset({"chats", "chat-messages", "chat-memory", "chat-feedback", "chat-activity"})
# ``admin-analytics`` and ``admin-training`` left with their routes (M8.2).
_ADMIN_TAGS = frozenset({"admin-identity"})


def _library_openapi_enabled(app: FastAPI) -> bool:
    """Report whether the isolated library runtime mounted, for wording only.

    It no longer gates a security requirement.  The signed middleware applies
    the isolated-library purposes to these paths unconditionally, so gating the
    documented scheme on the runtime made the schema advertise an unauthenticated
    route that the middleware rejects.
    """


    return getattr(app.state, "rag_library_runtime", None) is not None


def _render_openapi_for_runtime(app: FastAPI) -> dict:
    """Present enabled Raven operations first without changing any route."""

    schema = get_openapi(title=app.title, version=app.version, routes=app.routes, tags=OPENAPI_TAGS)
    library = _library_openapi_enabled(app)
    paths = schema.get("paths", {})
    # Native persistence is the only mode, so this is the only presentation.
    # The legacy (non-native) arm that used to render here -- one combined
    # ``RavenServiceSignature`` scheme, the local-development cookie scheme
    # and filtering of the local operations -- was retired with that mode and
    # with the local-anonymous routes it documented.
    # Canonical resource routes declare this combined scheme in their
    # static router metadata.  The presentation replaces it with a
    # purpose-specific service scheme below.
    schema.setdefault("components", {}).setdefault("securitySchemes", {}).pop("RavenServiceSignature", None)
    for path, methods in paths.items():
        for operation in methods.values():
            if not isinstance(operation, dict):
                continue
            tags = set(operation.get("tags", []))
            if ASSISTANT_MOBILE_TAG in tags:
                # WS3: the student's own OAuth bearer token, checked by the
                # route (``frappe.auth.get_logged_user``), not a signature.
                operation["security"] = [{"AssistantMobileBearer": []}]
            elif tags & _JOBS_TAGS:
                operation["security"] = [{"RavenJobsSignature": []}]
            elif tags & _METADATA_TAGS:
                operation["security"] = [{"RavenMetadataSignature": []}]
            elif (
                tags & {"admin-academic-resources", "admin-lms-sync"}
                or path.startswith("/v1/admin/academic-resources")
                or path.startswith(LMS_SYNC_ROUTE_PREFIX)
            ):
                # Tested before the generic administrator case below, and
                # widened to the prefix, mirroring ``_route_policy``, which
                # also matches the isolated-library administrator prefix
                # before its generic ``/v1/admin/`` case.  Moving this arm
                # up changes no existing declaration -- every path it now
                # catches first is one the arm below would have classified
                # identically -- and it keeps the prefix widening below
                # from stealing a library-administrator route.
                operation["security"] = [{"RavenLibraryAdminSignature": []}]
            elif tags & _ADMIN_TAGS or path.startswith("/v1/admin/"):
                # The prefix, not only the tag allow-list.  A tag allow-list
                # does not fail safe: a new ``/v1/admin/*`` route carrying a
                # tag ``_ADMIN_TAGS`` does not know fell through to the
                # empty-requirement arm below and documented "no credential
                # needed" for a route the middleware enforces with the
                # separate administrator purpose.  That is the same
                # documentation-truthfulness defect as above, and
                # ``/v1/admin/identity-retirements`` (tag
                # ``admin-identity``) was a live instance of it.
                # ``_route_policy`` classifies these on the prefix, so this
                # does too, and a newly added administrator route is now
                # truthful by default rather than silently unauthenticated
                # in the schema.
                operation["security"] = [{"RavenAdminSignature": []}]
            elif (
                tags & {"data", "processes"}
                or path.startswith("/v1/data/")
                or path.startswith("/v1/processes/")
            ):
                # No ``library`` guard.  The signed middleware demands an
                # isolated-library signature on these paths whether or not
                # the library runtime mounted, so hiding the requirement
                # until it mounts documented "no credential needed" for a
                # request the middleware then rejects with 401.  The
                # prefixes are read alongside the tags for the same
                # fail-safe reason as the administrator arm above.
                operation["security"] = [{"RavenLibrarySignature": []}]
            elif "security" not in operation:
                # Stated, not implied.  What is left is the operations the
                # signed middleware does not intercept at all, so an empty
                # requirement list is the truthful reading of an absent
                # block under a schema that declares no global security.
                # Guarded on absence so this can only ever add a block,
                # never replace or remove a scheme a router declared.
                operation["security"] = []
            for parameter in operation.get("parameters", []):
                if parameter.get("name") in {"X-Chat-Owner", "X-Raven-Channel"}:
                    parameter["description"] = "Bridge-only signed routing claim. Swagger cannot create this credential."

    order = {path: index for index, path in enumerate(OPENAPI_PATH_ORDER)}
    def path_key(item: tuple[str, dict]) -> tuple[int, str]:
        # Sequence comes from the walk-through list alone.  It reads no tag, so
        # it cannot reclassify a route as deferred or active, cannot hide one,
        # and cannot touch a security requirement.  An unlisted path sorts last.
        path, _methods = item
        return (order.get(path, len(order)), path)

    schema["paths"] = dict(sorted(paths.items(), key=path_key))
    visible_tags = {
        tag
        for methods in paths.values()
        for operation in methods.values()
        if isinstance(operation, dict)
        for tag in operation.get("tags", [])
    }
    descriptions = {
        "chat-health": "Check isolated Raven chat liveness and native-schema readiness before bridge work.",
        "chat-jobs": "Bridge-only: durably accept a verified Raven question, inspect or cancel its owner-scoped job, and read display-safe delivered citations.",
        "chats": "Bridge-only native conversation header and manual title operations.",
        "chat-messages": "Bridge-only native message history. A student sends or edits in Raven; the bridge then accepts work here.",
        "chat-memory": "Bridge-only explicit approved-memory operations using resolver-proven native messages.",
        "chat-feedback": "Bridge-only feedback for a resolver-proven assistant reply.",
        "chat-activity": "Bridge-only bounded UI activity events for an owner-scoped Raven conversation.",
    }
    if library:
        descriptions.update(
            {
                "data": "Bridge-only isolated-library private source staging and list operations. Uploads create a durable pending job; they do not extract or embed in HTTP.",
                "admin-academic-resources": "Bridge-only isolated-library moderator staging, publication, and reindex operations. A service signature alone never proves moderator authority.",
                "processes": "Bridge-only isolated-library job status operations; extraction and vector work remain worker-owned.",
            }
        )
    presented_tags: list[dict] = []
    for tag in OPENAPI_TAGS:
        if tag["name"] not in visible_tags:
            continue
        description = descriptions.get(tag["name"], tag["description"])
        step = _TAG_TEST_STEP.get(tag["name"])
        # The step label is additive and applied last, so the runtime-specific
        # native/library wording chosen above survives behind it
        # rather than being replaced.  A tag absent from the step map keeps its
        # description unchanged.
        if step is not None:
            description = f"[{step}] {description}"
        presented_tags.append({**tag, "description": description})
    schema["tags"] = presented_tags
    # Scalar renders x-tagGroups as sidebar sections.  Swagger UI ignores the
    # extension and falls back to the flat tag order above, which carries the
    # same sequence, so neither reader loses the journey.  The extension never
    # adds a tag, never reveals a hidden route, and never alters a security
    # requirement; a group with no visible tag is omitted rather than shown
    # empty.
    schema["x-tagGroups"] = [
        {"name": name, "tags": [tag for tag in tags if tag in visible_tags]}
        for name, tags in _OPENAPI_TAG_GROUPS
        if any(tag in visible_tags for tag in tags)
    ]
    schema.setdefault("info", {})["description"] = (
        "Isolated Raven native chat flow. A student sends or edits messages in Raven; "
        "the trusted bridge submits verified work here. Swagger is an inspection tool: "
        "it cannot mint a Raven session, an RFC 9421 service signature, or a student authority."
    )
    components = schema.setdefault("components", {})
    schemes = components.setdefault("securitySchemes", {})
    # No router declares the retired local-development cookie scheme any
    # more; the pop is kept so the presentation stays signature-only even if
    # a stale declaration ever reappears.
    schemes.pop("LocalAnonymousCookie", None)
    schemes["RavenJobsSignature"] = {
        "type": "http",
        "scheme": "signature",
        "description": "RFC 9421 service signature with the jobs purpose. Swagger cannot mint or replace it, and browser callers do not hold it.",
    }
    schemes["RavenMetadataSignature"] = {
        "type": "http",
        "scheme": "signature",
        "description": "RFC 9421 service signature with the chat-metadata purpose. Swagger cannot mint or replace it, and browser callers do not hold it.",
    }
    schemes["RavenAdminSignature"] = {
        "type": "http",
        "scheme": "signature",
        "description": "RFC 9421 service signature with the separate administrator purpose. Swagger cannot mint or replace it.",
    }
    # Defined with no ``library`` guard, because the operations above
    # reference them whether or not the library runtime mounted.
    # The middleware's purpose for these paths does not depend on whether
    # the isolated library runtime mounted, so neither may the scheme.
    schemes["RavenLibrarySignature"] = {
        "type": "http",
        "scheme": "signature",
        "description": "RFC 9421 service signature with the isolated-library purpose. Swagger cannot mint or replace it, and browser callers do not hold it.",
    }
    if ASSISTANT_MOBILE_TAG in visible_tags:
        # Only when the mobile routes are mounted, so the default schema is unchanged.
        schemes["AssistantMobileBearer"] = {
            "type": "http",
            "scheme": "bearer",
            "description": "The student's OAuth access token from the eye_college_mobile client (Frappe OAuth2 + PKCE). The API asks the site who it belongs to; no body field names a student.",
        }
    schemes["RavenLibraryAdminSignature"] = {
        "type": "http",
        "scheme": "signature",
        "description": "RFC 9421 service signature with the separate isolated-library administrator purpose. The API also verifies the actor's live Moderator role.",
    }
    return schema


def _install_openapi_metadata(app: FastAPI) -> None:
    """Install a runtime-aware, documentation-only OpenAPI presentation."""

    def documented_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        app.openapi_schema = _render_openapi_for_runtime(app)
        return app.openapi_schema

    app.openapi = documented_openapi  # type: ignore[method-assign]


def _safe_request_id(value: str | None) -> str:
    """Create server-owned correlation identity; incoming values are ignored."""
    return str(uuid4())


class _NoopObservabilitySpan:
    """Fallback when optional telemetry construction itself is unavailable."""

    trace_id = uuid4().hex

    def mark_error(self, _error: BaseException) -> None:
        return None

    def end(self) -> None:
        return None


def _safe_span_mark_error(span: object, error: BaseException) -> None:
    try:
        span.mark_error(error)  # type: ignore[attr-defined]
    except Exception:
        return None


def _safe_span_end(span: object) -> None:
    try:
        span.end()  # type: ignore[attr-defined]
    except Exception:
        return None


class RequestObservabilityMiddleware:
    """Pure ASGI timing through final body, disconnect, or application error.

    No request or response body is read.  The middleware records only a fixed
    route label and opaque correlation id, and is therefore safe for streamed
    medical responses as well as regular JSON routes.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        # The API owns correlation identifiers.  A browser/client header is
        # never accepted as a cross-request correlation capability.
        request_id = _safe_request_id(None)
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope.get("method") if scope.get("method") in _HTTP_METHODS else "unknown"
        route_label = _request_route_label(scope.get("path", ""))
        source_id = f"{method}_{route_label}"
        try:
            span = start_observability_span("http_request", request_id=request_id)
        except Exception:
            span = _NoopObservabilitySpan()
        trace_id = span.trace_id
        timer = SafeStageTimer.begin("http_request", trace_id=trace_id, request_id=request_id, source_id=source_id)
        response_status: int | None = None
        response_completed = False
        disconnected = False
        terminal_recorded = False

        def finish_response() -> None:
            nonlocal terminal_recorded
            if terminal_recorded:
                return
            terminal_recorded = True
            outcome = "success" if isinstance(response_status, int) and response_status < 400 else "failure"
            timer.end(source_id=source_id, http_status=response_status, outcome=outcome)
            if outcome == "failure":
                _safe_span_mark_error(span, RuntimeError("http_response_error"))

        async def receive_wrapped():
            nonlocal disconnected
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
            return message

        async def send_wrapped(message) -> None:
            nonlocal response_status, response_completed
            if message.get("type") == "http.response.start":
                raw_headers = list(message.get("headers", ()))
                raw_headers.append((b"x-request-id", request_id.encode("ascii")))
                message = {**message, "headers": raw_headers}
                response_status = message.get("status")
            await send(message)
            if message.get("type") == "http.response.body" and not message.get("more_body", False):
                response_completed = True
                # This is the measured boundary: bytes were successfully
                # handed to ASGI transport.  Background tasks are excluded.
                finish_response()

        try:
            await self.app(scope, receive_wrapped, send_wrapped)
        except asyncio.CancelledError:
            if not terminal_recorded:
                timer.end(outcome="cancelled", source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, asyncio.CancelledError())
            raise
        except Exception as error:
            if not terminal_recorded:
                timer.fail(error, source_id=source_id, http_status=response_status)
            _safe_span_mark_error(span, error)
            raise
        else:
            if response_completed:
                # A disconnect after final delivery cannot retroactively turn
                # an already-sent response into a cancelled request.
                pass
            elif disconnected:
                timer.end(outcome="cancelled", source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, asyncio.CancelledError())
            else:
                error = RuntimeError("incomplete_asgi_response")
                timer.fail(error, source_id=source_id, http_status=response_status)
                _safe_span_mark_error(span, error)
        finally:
            _safe_span_end(span)


# The composition this process installs in ``_lifespan`` and needs before it
# can serve the signed bridge.  ``initialize_raven_chat_service`` writes the
# first group; ``install_native_raven_job_lifecycle`` writes the second (the
# native training resolver left with the training routes in M8.2).  Native persistence is the only mode, so both
# groups are always required.
_READINESS_CHAT_WIRING = ("chat_store", "raven_chat_session_factory", "raven_job_service", "raven_metadata_service")
_READINESS_NATIVE_WIRING = (
    "raven_native_job_lifecycle",
    "raven_native_read_facade",
    "raven_native_history_provider",
)


class ReadinessNotMet(RuntimeError):
    """One not-ready reason from a fixed vocabulary; it never carries a value.

    The message is the reason code alone, so neither a log line nor (through
    ``routes/base.py``) a response can carry a URL, a credential or a student
    identifier from the dependency that failed.
    """


def _readiness_probe(app: FastAPI) -> None:
    """Report whether this API process can serve, without waking a model.

    ``/v1/health/ready`` is the orchestrator's readiness probe, polled every
    few seconds for the life of every pod.  It therefore checks exactly what
    the deployed runtime needs, and nothing that costs money:

    1. **Chat wiring** -- the chat store, session factory, job and metadata
       services the lifespan installs, plus the native lifecycle, read facade,
       history reader.
    2. **Database** -- one ``SELECT 1`` and the read-only native schema check
       (``information_schema`` plus the migration revision).  It never creates
       or migrates anything, and a schema older than the native head is
       reported not ready.
    3. **Library** -- only when the isolated library runtime mounted: the
       readiness object built at startup re-runs its existing non-provisioning
       check, Qdrant ``verify_ready()`` (collections and payload indexes are
       read, never created; the worker provisions them) and a local signing
       check of the embedding client that sends nothing.

    **No model and no GPU.**  Nothing here dispatches to the model gateway:
    the embedding client's ``validate_configuration`` signs a request body in
    memory and does not send it, and no MedMo, reranker or embedding call is
    made.  A readiness probe that reached a scale-to-zero GPU would keep a
    paid container warm for as long as the pod runs.
    """

    state = app.state
    missing = [
        name for name in (*_READINESS_CHAT_WIRING, *_READINESS_NATIVE_WIRING)
        if getattr(state, name, None) is None
    ]
    if missing:
        logger.error("rag_readiness_failed reason=chat_wiring_missing dependencies=%s", ",".join(missing))
        raise ReadinessNotMet("chat_wiring_missing")
    store = state.chat_store
    try:
        store.ping()
        store.verify_schema()
    except Exception as error:
        logger.error("rag_readiness_failed reason=database_not_ready error_type=%s", type(error).__name__)
        raise ReadinessNotMet("database_not_ready") from error
    if getattr(state, "rag_library_runtime", None) is None:
        return
    library_readiness = getattr(state, "rag_library_pipeline_readiness", None)
    if library_readiness is None:
        logger.error("rag_readiness_failed reason=library_wiring_missing")
        raise ReadinessNotMet("library_wiring_missing")
    try:
        library_readiness.check_ready()
    except Exception as error:
        logger.error("rag_readiness_failed reason=library_not_ready error_type=%s", type(error).__name__)
        raise ReadinessNotMet("library_not_ready") from error


@asynccontextmanager
async def _lifespan(app: FastAPI):
    configure_observability_identity(
        service_name="rag-chat-api",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("rag", "raven")
    suppress_unsafe_transport_loggers()
    # Analytics-backed RAG telemetry is installed only after the Raven DB
    # factory exists; this does not run inference or create a second session.
    stream_store = None
    resources = None
    library_readiness = None
    body_error: BaseException | None = None
    try:
        stream_settings = RavenStreamSettings.from_environment()
        # WS4: the store exists only while the route is mounted (the same
        # variable, read once by ``create_app`` into ``ApiSurfaceSettings``).
        surface = getattr(app.state, API_SURFACE_STATE, None) or ApiSurfaceSettings()
        stream_store = (
            RedisRavenStreamEventStore(stream_settings)
            if stream_settings.enabled and surface.raven_stream_enabled
            else None
        )
        if stream_store is not None:
            await stream_store.ping()
        app.state.raven_stream_settings = stream_settings
        app.state.raven_stream_store = stream_store
        app.state.raven_stream_publisher = RavenStreamPublisher(stream_store) if stream_store is not None else None
        await initialize_service_auth(app)
        if _local_anonymous_requested():
            # Refused in every auth mode now, not only under signed auth: the
            # routes this flag used to mount no longer exist.
            raise RuntimeError(
                f"{LOCAL_ANONYMOUS_FLAG}: the local-anonymous development chat was retired with the "
                "legacy persistence mode; unset it"
            )
        resources = initialize_raven_chat_service(app)
        # M13 (the owner's decision of 2026-10-13): the LMS sync is the
        # library's primary source and uploading by hand is a fallback.  Read
        # once, strictly (a typo refuses startup), and kept on ``app.state``
        # for ``ManualUploadGateMiddleware``; until this line runs the gate
        # treats uploads as closed.
        setattr(app.state, MANUAL_UPLOAD_STATE, library_manual_upload_enabled_from_environment())
        # WS1: the bridge identity client stays the default; in
        # ``RAVEN_INTEGRATION_MODE=rest`` the composition root hands the
        # library its Frappe REST identity client instead.
        raven_integration = raven_integration_for(app)
        library_runtime = (
            initialize_isolated_library_runtime(app)
            if raven_integration.mode == "legacy_bridge"
            else initialize_isolated_library_runtime(
                app,
                identity_client_factory=raven_integration.library_identity_client,
                integration_mode=raven_integration.mode,
            )
        )
        # M13 T12: the LMS change-notice requester the notify route (T13,
        # ``scr/integrations/lms_sync_api.py``) reads from
        # ``app.state.lms_sync_requester``.  Installed after the library
        # runtime because it needs it: ``None`` while the runtime is not
        # mounted or ``RAVEN_LMS_SYNC_ENABLED`` is not ``true``, so the route
        # answers 503 ``lms_sync_unavailable``.  ``request`` opens a
        # synchronous database transaction (a debounced ``lms_sync`` job), so
        # the route calls it through ``run_in_threadpool``, never on the loop.
        install_lms_sync_requester(app)
        if library_runtime is not None:
            library_settings = getattr(app.state, "raven_service_auth_settings", None)
            library_readiness = _initialize_library_search_pipeline(library_settings)
            app.state.rag_library_pipeline_readiness = library_readiness
        else:
            app.state.rag_library_pipeline_readiness = None
        # Installed last, once everything it inspects has been composed.  It
        # reads ``app.state`` at request time, so a resource closed during
        # shutdown is reported not ready rather than served.
        app.state.rag_readiness_probe = lambda: _readiness_probe(app)
        await initialize_browser_auth(app)
        # review-fix-a: ``CHAT_API_AUTH_MODE=frappe_bearer`` -- the chat routes'
        # token check over the Frappe REST integration (``rest`` mode only;
        # any other mode refuses startup).  ``service_signature`` (the
        # default) installs nothing and the signed gate stays the authority.
        install_chat_bearer_authenticator(
            app, getattr(app.state, CHAT_API_AUTH_SETTINGS_STATE, None) or ChatApiAuthSettings()
        )
        # WS3: the mobile assistant's service, once everything it joins (the
        # chat runtime, the native lifecycle, the library and the Frappe REST
        # integration) exists.  ``None`` -- the routes answer 503 -- when the
        # routes are not mounted or the runtime cannot serve them.
        if surface.assistant_mobile_api_enabled:
            install_assistant_mobile_service(app)
        yield
    except BaseException as error:
        # Keep application shutdown/cancellation semantics intact.  Cleanup
        # failures are logged below but must never replace this original error.
        body_error = error
        raise
    finally:
        await _close_lifespan_resources(
            app,
            stream_store=stream_store,
            resources=resources,
            library_readiness=library_readiness,
            preserve_error=body_error,
        )


async def _close_lifespan_resources(
    app: FastAPI,
    *,
    stream_store: object | None,
    resources: tuple[object, object] | None,
    library_readiness: object | None = None,
    preserve_error: BaseException | None = None,
) -> None:
    """Attempt every owned shutdown step without hiding an earlier failure."""

    closers: list[tuple[str, object]] = [
        ("browser_auth", lambda: close_browser_auth(app)),
        ("service_auth", lambda: close_service_auth(app)),
        ("model_wake_on_open", lambda: close_model_wake_on_open(app)),
    ]
    if library_readiness is not None:
        closers.append(("library_readiness", library_readiness.close))
    if stream_store is not None:
        closers.append(("stream_store", stream_store.close))
    if resources is not None:
        llm, leases = resources
        closers.extend((("raven_llm", llm.close), ("raven_leases", leases.close)))
    raven_integration = getattr(app.state, "raven_integration", None)
    if raven_integration is not None:
        # WS1: the shared Frappe REST pool (a no-op in legacy_bridge mode).
        closers.append(("raven_integration", lambda: run_in_threadpool(raven_integration.close)))

    first_error: BaseException | None = None
    for name, close in closers:
        try:
            if name.startswith("library_"):
                await run_in_threadpool(close)
            else:
                await close()
        except BaseException as error:
            # A shutdown path can include cancellation.  Record it, still give
            # the remaining independently owned clients a chance to close, and
            # re-raise it after cleanup when there was no earlier body failure.
            logger.error("rag_shutdown_close_failed resource=%s error_type=%s", name, type(error).__name__)
            if first_error is None:
                first_error = error
    app.state.rag_library_pipeline_readiness = None
    if first_error is not None and preserve_error is None:
        raise first_error


def _error_payload(request: Request, *, error: str, detail: str) -> dict[str, str | None]:
    return error_envelope(error=error, detail=detail, request_id=getattr(request.state, "request_id", None))


def _documentation_urls() -> dict[str, str | None]:
    """Compatibility wrapper for the shared FastAPI auth documentation policy."""

    return documentation_urls()


def create_app() -> FastAPI:
    """Create an app containing assembly/configuration only, never endpoints."""
    app = FastAPI(
        title="Student Assistant API",
        version="1.0.0",
        lifespan=_lifespan,
        swagger_ui_parameters=_SWAGGER_UI_PARAMETERS,
        **_documentation_urls(),
    )
    # Innermost of the three (Starlette wraps the last added outermost): the
    # manual-upload gate sees a request only after the signed gate verified
    # it, and refuses a closed upload before FastAPI decodes its body.
    app.add_middleware(ManualUploadGateMiddleware)
    app.add_middleware(SignedServiceAuthMiddleware, maximum_bytes=MAX_SIGNED_BODY_BYTES)
    # review-fix-a: a no-op unless ``CHAT_API_AUTH_MODE=frappe_bearer``; then it
    # proves the bearer token of a ``/v1/chats*`` request before any body
    # byte, and the signed gate (inside it) leaves those paths alone.
    app.add_middleware(ChatBearerGateMiddleware)
    app.add_middleware(RequestObservabilityMiddleware)
    chat_auth = ChatApiAuthSettings.from_environment()
    setattr(app.state, CHAT_API_AUTH_SETTINGS_STATE, chat_auth)
    setattr(app.state, CHAT_BEARER_AUTH_STATE, chat_auth.bearer)

    @app.exception_handler(DomainError)
    async def handle_domain_error(request: Request, error: DomainError) -> JSONResponse:
        return JSONResponse(
            status_code=error.status_code,
            content=_error_payload(request, error=error.error_code, detail=error.message),
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, error: StarletteHTTPException) -> Response:
        # Every ``HTTPException`` a route raises -- and Starlette's own 404 and
        # 405 -- in the same envelope as a domain error.  Headers pass through
        # unchanged, so ``Retry-After`` (and any ``X-RAG-Dispatch-State``) a
        # route set survives.  ``detail`` is the fixed code the route chose;
        # anything that is not a plain string is replaced by the status's own
        # code rather than serialized, so a structured detail can never carry
        # a request value into the body.
        headers = getattr(error, "headers", None)
        if not is_body_allowed_for_status_code(error.status_code):
            return Response(status_code=error.status_code, headers=headers)
        # The app speaks one error shape (Frappe's) on every /v1/assistant/ path.
        assistant = assistant_error_response(request.url.path, error.status_code)
        if assistant is not None:
            return assistant
        code = error_code_for_status(error.status_code)
        detail = error.detail if isinstance(error.detail, str) and error.detail else code
        return JSONResponse(
            status_code=error.status_code,
            content=_error_payload(request, error=code, detail=detail),
            headers=headers,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, error: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=_error_payload(request, error="validation_error", detail="Invalid request"),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, error: Exception) -> JSONResponse:
        logger.error(
            "rag_unhandled_error request_id=%s type=%s",
            getattr(request.state, "request_id", None),
            type(error).__name__,
        )
        assistant = assistant_error_response(request.url.path, 500)
        if assistant is not None:
            return assistant
        return JSONResponse(
            status_code=500,
            content=_error_payload(request, error="internal_error", detail="Unexpected server error"),
        )
    # WS4: the retired bridge's surfaces are mounted only behind their flags,
    # read once here.  Nothing is deleted; the flags default to off.
    surface = ApiSurfaceSettings.from_environment()
    setattr(app.state, API_SURFACE_STATE, surface)
    register_rag_routes(app)
    if surface.legacy_bridge_routes_enabled:
        install_raven_job_routes(app)
    install_raven_chat_health_routes(app)
    install_browser_auth(app)
    if surface.raven_stream_enabled:
        install_raven_stream_routes(app)
    install_chat_api_routes(app)
    # Feedback is accepted only on a delivered answer; ``answering`` proves it.
    install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)
    install_chat_memory_routes(app)
    # M13 T16: the LMS course button's selection.  Only this app mounts it:
    # it needs the isolated library, which the standalone chat app never has.
    install_library_selection_routes(app)
    # The one endpoint that can act on a retired identity.  It is mounted
    # here, in the composition root, and never from inside the lifespan:
    # a route added once startup has begun is a route some requests have
    # already been refused by, and the OpenAPI schema is built from the
    # table this function leaves behind.  It is also mounted
    # unconditionally rather than behind the isolated-library runtime,
    # which it does not use.  Its own handler reads
    # ``raven_chat_settings`` and ``raven_chat_session_factory`` from app
    # state and answers 404 when either is absent, so an uninitialised
    # deployment gets an absent endpoint rather than a 500 from a missing
    # dependency.  The path lands under the existing
    # ``/v1/admin/`` -> ADMIN purpose policy, so it is signed by the
    # keyring that already exists and adds no auth configuration.
    # WS4: a bridge-only operation, mounted only behind
    # ``LEGACY_BRIDGE_ROUTES_ENABLED``.
    if surface.legacy_bridge_routes_enabled:
        install_identity_retirement_route(app)
    # M13 T13: the bridge's LMS change notice.  Mounted here, like every
    # route, and not from the lifespan; it is in both runtimes because the
    # signed middleware gates its path in both.  The handler answers 503
    # ``lms_sync_unavailable`` unless the lifespan put the library runtime's
    # sync requester on ``app.state.lms_sync_requester``
    # (``install_lms_sync_requester``, T12), so a runtime without the library
    # or with the sync disabled accepts nothing.  WS4: the notice came from the
    # retired bridge, so it is mounted only behind
    # ``LEGACY_BRIDGE_ROUTES_ENABLED``.
    if surface.legacy_bridge_routes_enabled:
        install_lms_sync_routes(app)
    # WS3: the mobile app's ``eye_college`` contract, behind its own flag
    # (default off).  The routes authenticate the student's bearer token
    # themselves; the signed gate does not intercept ``/v1/assistant/``.
    if surface.assistant_mobile_api_enabled:
        install_assistant_mobile_routes(app)
    # The interactive reference follows the documentation policy rather than
    # registering itself.  The installer returns early when ``openapi_url`` is
    # None, so an unset auth environment -- which means production -- exposes
    # no /scalar surface at all.  It never adds a route to the schema and never
    # relaxes a security requirement.
    install_scalar_documentation(app)
    _install_openapi_metadata(app)
    return app


app = create_app()
