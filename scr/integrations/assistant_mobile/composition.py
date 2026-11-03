"""Composition root of the mobile assistant API (WS3; split out of ``routes.py`` in review-fix-a).

The use case (``service.py``), its ledger (``store.py``), contract, settings
and HTTP handlers (``routes.py``) are ``answering``; the bearer check
(``auth.py``) is ``raven``.  This module is the one place they meet the other
slices, so it is mapped to the composition root
(``test/inventory/non_rag_inventory.py``).  It owns no behaviour: each class
below adapts one existing piece to one port of ``service.py`` and turns its
errors into ``MobileRefusal`` / ``MobileUnavailable``.

* ``BearerTokenIdentity`` -- ``TokenIdentity`` over ``auth.BearerIdentityVerifier``
  (introspection + ``frappe.auth.get_logged_user``, the caches and the
  failed-check budget; ``mobile_bearer_verifier`` builds it from settings);
* ``FrappeEnrollmentReader`` -- ``EnrollmentReader``: one live ``LMS
  Enrollment`` row with the service account;
* ``RequestSelectionResolver`` -- ``SelectionResolver`` over the library's own
  selection validators;
* ``LifecycleJobAcceptor`` -- ``JobAcceptor``: the native acceptance use case;
* ``MobileQuestionSources`` -- ``SourceFactory`` over
  ``channel.mobile_question_source``;
* ``citations.MobileTurnCitationReader`` -- ``TurnCitationReader``;
* ``DevStaticTokenIdentity`` / ``DevStaticEnrollmentReader`` -- the two
  Frappe-backed ports answered from the local identity file when
  ``LIBRARY_IDENTITY_SOURCE=dev_static`` (the local backend, 2026-11-01).

``install_assistant_mobile_service`` runs in the lifespan, after the chat
runtime, the native lifecycle and the library runtime exist.  It installs the
service only in ``RAVEN_INTEGRATION_MODE=rest`` (the token check, the
enrolments and the dispatcher's mobile delivery all use the Frappe REST
integration) with the library runtime mounted; otherwise the routes answer
503 ``ServiceUnavailableError`` and one error line at startup says why.
``install_assistant_mobile_routes`` mounts the router (``create_app``, behind
``ASSISTANT_MOBILE_API_ENABLED``).
"""

from __future__ import annotations

import hmac
import logging
from collections.abc import Callable
from functools import partial
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request

from scr.DB.schemas.native_library import strip_cited_sources_block
from scr.integrations.assistant_mobile.auth import (
    BearerIdentityVerifier,
    BearerVerificationPolicy,
    MobileAuthDenied,
    MobileAuthThrottled,
    MobileAuthUnavailable,
)
from scr.integrations.assistant_mobile.failed_auth_limit import InProcessFailedAuthLimiter
from scr.integrations.assistant_mobile.channel import mobile_question_source
from scr.integrations.assistant_mobile.citations import MobileTurnCitationReader
from scr.integrations.assistant_mobile.routes import ASSISTANT_MOBILE_SERVICE_STATE, router
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.integrations.dev_identity import StaticStudentIdentity
from scr.shared.student_principal import StudentPrincipal
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.errors import FrappeRestError
from scr.integrations.library_access import LibraryIdentityDenied
from scr.integrations.library_api import resolve_native_library_selection, resolve_saved_course_selection
from scr.integrations.raven_job_service import RavenJobQueueFull, RavenJobServiceError
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceError,
    VerifiedRavenSource,
)
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias

__all__ = [
    "BearerTokenIdentity",
    "DevStaticEnrollmentReader",
    "DevStaticTokenIdentity",
    "FrappeEnrollmentReader",
    "LifecycleJobAcceptor",
    "MobileQuestionSources",
    "RequestSelectionResolver",
    "build_assistant_mobile_service",
    "install_assistant_mobile_routes",
    "install_assistant_mobile_service",
    "mobile_bearer_verifier",
]

#: ``client_id`` of a local development principal (no OAuth client issued it).
DEV_STATIC_CLIENT_ID = "dev_static"

LOGGER = logging.getLogger("rag.assistant.mobile")


class BearerTokenIdentity:
    """``TokenIdentity``: the bearer check, its errors as the contract's 401 / 503."""

    def __init__(self, verifier: BearerIdentityVerifier) -> None:
        self._verifier = verifier

    def verify(self, token: str, *, client_ip: str) -> StudentPrincipal:
        try:
            return self._verifier.verify(token, client_ip=client_ip)
        except MobileAuthDenied:
            raise MobileRefusal(401, "Not permitted") from None
        except MobileAuthThrottled:
            raise MobileRefusal(429, "Too many failed attempts. Please wait and try again.") from None
        except MobileAuthUnavailable:
            raise MobileUnavailable("identity unavailable") from None


class DevStaticTokenIdentity:
    """``TokenIdentity`` for the local backend: ``Bearer <development token>:<user>``.

    The development token is the chat service token (``RAVEN_CHAT_SERVICE_TOKEN``,
    compared in constant time); the user must be in the dev identity file.
    Composed only with ``LIBRARY_IDENTITY_SOURCE=dev_static``, which itself
    refuses any environment but isolated/development.
    """

    def __init__(self, *, secret: str, identities: StaticStudentIdentity) -> None:
        self._secret = secret.encode("utf-8")
        self._identities = identities

    def verify(self, token: str, *, client_ip: str) -> StudentPrincipal:
        del client_ip  # the local backend has no failed-check budget
        secret, separator, user = token.partition(":")
        if not separator or not hmac.compare_digest(secret.encode("utf-8"), self._secret):
            raise MobileRefusal(401, "Not permitted")
        try:
            self._identities.fetch(user)
        except LibraryIdentityDenied:
            raise MobileRefusal(401, "Not permitted") from None
        return StudentPrincipal(
            sub=user, role="student", channel="mobile", client_id=DEV_STATIC_CLIENT_ID, expires_at=None
        )


class DevStaticEnrollmentReader:
    """``EnrollmentReader``: the ``lms_courses`` of the dev identity file."""

    def __init__(self, identities: StaticStudentIdentity) -> None:
        self._identities = identities

    def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
        try:
            return course in self._identities.fetch(owner_user_id).lms_course_ids
        except LibraryIdentityDenied:
            return False


class FrappeEnrollmentReader:
    """``EnrollmentReader``: one live ``LMS Enrollment`` row read with the service account."""

    def __init__(self, client: FrappeRestClient) -> None:
        self._client = client

    def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
        try:
            return bool(self._client.list_enrollments(owner_user_id, course=course, limit=1))
        except FrappeRestError:
            raise MobileUnavailable("enrolment source unavailable") from None


class RequestSelectionResolver:
    """``SelectionResolver`` over the library's own selection validators.

    A whole course is resolved exactly like a course a Raven student chose
    (``resolve_saved_course_selection`` with the LMS course key); a lesson
    like a bridge-sent ``course_ref`` + ``lesson_refs`` selection
    (``resolve_native_library_selection``, the lesson's ``lms_node_alias``).
    """

    def __init__(self, request: Request) -> None:
        self._request = request

    async def resolve(self, *, owner_user_id: str, course: str, lesson: str | None) -> Any | None:
        try:
            course_ref = canonical_lms_course_ref(course)
            if lesson is None:
                return await resolve_saved_course_selection(
                    self._request, owner_user_id=owner_user_id, course_keys=(course_ref,)
                )
            return await resolve_native_library_selection(
                self._request, owner_user_id=owner_user_id, course_ref=course_ref,
                lesson_refs=(lms_node_alias("lesson", lesson),),
            )
        except HTTPException as error:
            if error.status_code == 403:
                raise MobileRefusal(403, "You are not enrolled in this course.") from None
            if error.status_code in {400, 404, 409, 422}:
                raise MobileRefusal(417, "This lesson is not available.") from None
            raise MobileUnavailable("library unavailable") from None
        except ValueError:
            raise MobileRefusal(417, "Invalid course or lesson.") from None


class LifecycleJobAcceptor:
    """``JobAcceptor``: the native acceptance use case and its queue limits."""

    def __init__(self, job_service: Any) -> None:
        self._job_service = job_service

    async def accept(self, source: VerifiedRavenSource, *, library_selection: Any) -> UUID:
        lifecycle = RavenNativeJobLifecycle(source_adapter=None, job_service=self._job_service)  # type: ignore[arg-type]
        try:
            accepted = await lifecycle.accept_verified_source(source, library_selection=library_selection)
        except RavenJobQueueFull:
            raise MobileUnavailable("job queue full") from None
        except (RavenJobServiceError, RavenNativeSourceError, ValueError):
            raise MobileRefusal(417, "The question could not be accepted.") from None
        return accepted.job_id


class MobileQuestionSources:
    """``SourceFactory``: a refused source (``RavenNativeSourceError``) is a 417."""

    def __init__(self, build: Callable[..., VerifiedRavenSource]) -> None:
        self._build = build

    def __call__(self, **arguments: Any) -> VerifiedRavenSource:
        try:
            return self._build(**arguments)
        except RavenNativeSourceError:
            raise MobileRefusal(417, "The question could not be accepted.") from None


def mobile_bearer_verifier(client: Any, settings: AssistantMobileSettings) -> BearerIdentityVerifier:
    """The mobile API's token check, its bounds from the typed settings."""

    return BearerIdentityVerifier(
        client,
        policy=BearerVerificationPolicy(
            allowed_client_ids=frozenset(settings.allowed_client_ids),
            cache_seconds=settings.token_cache_seconds,
            negative_cache_seconds=settings.token_negative_cache_seconds,
            channel="mobile",
        ),
        limiter=InProcessFailedAuthLimiter(per_minute=settings.failed_auth_per_minute),
    )


def build_assistant_mobile_service(
    app: FastAPI, *, settings: AssistantMobileSettings | None = None
) -> AssistantMobileService | None:
    """The service over this started app's runtime, or ``None`` (and why, logged)."""

    settings = settings if settings is not None else AssistantMobileSettings.from_environment()
    integration = raven_integration_for(app)
    chat_settings = getattr(app.state, "raven_chat_settings", None)
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    job_service = getattr(app.state, "raven_job_service", None)
    if integration.mode != "rest":
        LOGGER.error("assistant_mobile_unavailable reason=requires_rest_integration RAVEN_INTEGRATION_MODE=rest")
        return None
    if chat_settings is None or session_factory is None or job_service is None:
        LOGGER.error("assistant_mobile_unavailable reason=native_chat_runtime_missing")
        return None
    if getattr(app.state, "rag_library_runtime", None) is None:
        LOGGER.error("assistant_mobile_unavailable reason=library_runtime_missing")
        return None
    adapter = RavenNativeSourceAdapter(site=chat_settings.site, resolver=None)  # type: ignore[arg-type]
    if integration.identity_source.source == "dev_static":
        identities = integration.library_identity_client()
        verifier: Any = DevStaticTokenIdentity(secret=chat_settings.service_token, identities=identities)
        if settings.dev_token_site:
            # A real mobile token, checked against the real site; enrolments stay local.
            verifier = BearerTokenIdentity(
                mobile_bearer_verifier(FrappeRestClient.for_token_checks(settings.dev_token_site), settings)
            )
            LOGGER.warning("assistant_mobile_dev_real_tokens site=%s", settings.dev_token_site)
        enrollments: Any = DevStaticEnrollmentReader(identities)
    else:
        client = integration.rest_client()
        verifier = BearerTokenIdentity(mobile_bearer_verifier(client, settings))
        enrollments = FrappeEnrollmentReader(client)
    return AssistantMobileService(
        settings=settings,
        verifier=verifier,
        enrollments=enrollments,
        store=MobileTurnStore(session_factory),
        acceptor=LifecycleJobAcceptor(job_service),
        source_factory=MobileQuestionSources(partial(mobile_question_source, adapter=adapter)),
        citation_reader=MobileTurnCitationReader(session_factory),
        answer_text=strip_cited_sources_block,
        selection_factory=RequestSelectionResolver,
        site=chat_settings.site,
        present_text=integration.bidi_settings.present,
    )


def install_assistant_mobile_service(app: FastAPI) -> None:
    """Lifespan step: put the service (or ``None``) on ``app.state``."""

    setattr(app.state, ASSISTANT_MOBILE_SERVICE_STATE, build_assistant_mobile_service(app))


def install_assistant_mobile_routes(app: FastAPI) -> None:
    """Mount the three ``/v1/assistant`` operations (``create_app``, behind its flag)."""

    app.include_router(router)
