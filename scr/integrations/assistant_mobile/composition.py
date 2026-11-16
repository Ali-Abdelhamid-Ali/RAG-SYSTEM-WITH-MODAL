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

import os

from datetime import UTC, datetime
import hmac
import logging
from collections.abc import Callable
from functools import partial
from typing import Any
from uuid import UUID

from fastapi import FastAPI, HTTPException, Request
from starlette.concurrency import run_in_threadpool

from scr.integrations.frappe_rest.job_identity_epoch import job_identity_epoch
from scr.integrations.assistant_mobile.question_image_reservation import GuardedQuestionImageStager
from scr.DB.schemas.native_library import cited_source_lines, strip_cited_sources_block, NativeLibrarySelection
from scr.integrations.assistant_mobile.auth import (
    BearerIdentityVerifier,
    BearerVerificationPolicy,
    MobileAuthDenied,
    MobileAuthThrottled,
    MobileAuthUnavailable,
)
from scr.integrations.assistant_mobile.shared_auth_state import SharedAuthStateSettings, bearer_auth_state
from scr.integrations.assistant_mobile.channel import mobile_question_source
from scr.integrations.assistant_mobile.citations import MobileTurnCitationReader
from scr.integrations.assistant_mobile.routes import ASSISTANT_MOBILE_FILES_STATE, ASSISTANT_MOBILE_SERVICE_STATE, router
from scr.integrations.assistant_mobile.service import AssistantMobileService, MobileRefusal, MobileUnavailable
from scr.integrations.assistant_mobile.settings import AssistantMobileSettings
from scr.integrations.assistant_mobile.store import MobileTurnStore
from scr.integrations.dev_identity import StaticStudentIdentity
from scr.integrations.job_done_notify import JobDoneNotifySettings, RedisJobDoneListener, redis_client
from scr.shared.student_principal import StudentPrincipal
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.composition import raven_integration_for
from scr.integrations.frappe_rest.errors import FrappeRestError
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.library_access import LibraryIdentityDenied
from scr.integrations.library_api import (
    LibraryApiService,
    StudentFileCursorInvalid,
    StudentFiles,
    decode_file_cursor,
    encode_file_cursor,
    library_error_http,
    resolve_library_actor_for_owner,
    resolve_native_library_selection,
    resolve_saved_course_selection,
    student_file_status,
)
from scr.integrations.assistant_mobile.courses import MobileChapter, MobileCourse, MobileLesson
from scr.integrations.assistant_mobile.files import MobileFile, MobileFiles
from scr.integrations.assistant_mobile.question_images import MobileImageStager
from scr.shared.image_input import ImageInputSettings
from scr.DB.crud.memory import ChatMemoryRepository
from scr.integrations.raven_job_service import RavenJobQueueFull, RavenJobServiceError
from scr.stores.access import StudentAccessContext
from scr.integrations.raven_native_source import (
    RavenNativeJobLifecycle,
    RavenNativeSourceAdapter,
    RavenNativeSourceError,
    deterministic_native_conversation_state_id,
    VerifiedRavenSource,
)
from scr.stores.library.contracts import LibraryConflict, LibraryConflictCode, canonical_lms_course_ref
from scr.stores.library.lms_import import lms_node_alias

__all__ = [
    "BearerTokenIdentity",
    "DevStaticEnrollmentReader",
    "DevStaticTokenIdentity",
    "FrappeEnrollmentReader",
    "LifecycleJobAcceptor",
    "MobileQuestionSources",
    "RequestSelectionResolver",
    "RequestStudentFiles",
    "build_assistant_mobile_service",
    "close_assistant_mobile_service",
    "job_done_listener",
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

    def verify(self, token: str, *, client_ip: str, require_epoch: bool = False) -> StudentPrincipal:
        try:
            return self._verifier.verify(token, client_ip=client_ip, require_epoch=require_epoch)
        except MobileAuthDenied as denied:
            raise MobileRefusal(401, "Not permitted", reason=denied.reason) from None
        except MobileAuthThrottled:
            raise MobileRefusal(
                429, "Too many failed attempts. Please wait and try again.", reason="auth_throttled",
            ) from None
        except MobileAuthUnavailable:
            raise MobileUnavailable("identity unavailable", reason="frappe_unavailable") from None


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

    def verify(self, token: str, *, client_ip: str, require_epoch: bool = False) -> StudentPrincipal:
        if require_epoch:
            raise MobileUnavailable("identity epoch unavailable", reason="frappe_unavailable")
        del client_ip  # the local backend has no failed-check budget
        secret, separator, user = token.partition(":")
        if not separator or not hmac.compare_digest(secret.encode("utf-8"), self._secret):
            raise MobileRefusal(401, "Not permitted", reason="dev_token_refused")
        try:
            self._identities.fetch(user)
        except LibraryIdentityDenied:
            raise MobileRefusal(401, "Not permitted", reason="dev_identity_unknown") from None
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
    """``EnrollmentReader``: one ``LMS Enrollment`` row read with the service account.

    Capacity plan 2026-11-09: a "yes" is remembered in ``cache`` for the same
    window the Raven identity uses (``FRAPPE_REST_IDENTITY_CACHE_SECONDS``),
    so 300 questions at once do not send 300 reads to the university's Frappe.
    Like that cache it is positive-only: a "no" and an outage are never
    remembered, so a student enrolled a minute ago is not refused.  Without a
    cache every question reads live, as before.
    """

    def __init__(self, client: FrappeRestClient, *, cache: TtlCache[tuple[str, str], bool] | None = None) -> None:
        self._client = client
        self._cache = cache

    def is_enrolled(self, *, owner_user_id: str, course: str) -> bool:
        key = (owner_user_id, course)
        if self._cache is not None and self._cache.get(key):
            return True
        try:
            enrolled = bool(self._client.list_enrollments(owner_user_id, course=course, limit=1))
        except FrappeRestError:
            raise MobileUnavailable("enrolment source unavailable", reason="frappe_unavailable") from None
        if enrolled and self._cache is not None:
            self._cache.put(key, True)
        return enrolled


class RequestSelectionResolver:
    """``SelectionResolver`` over the library's own selection validators.

    A whole course is resolved exactly like a course a Raven student chose
    (``resolve_saved_course_selection`` with the LMS course key); a lesson
    like a bridge-sent ``course_ref`` + ``lesson_refs`` selection
    (``resolve_native_library_selection``, the lesson's ``lms_node_alias``).
    """

    def __init__(self, request: Request) -> None:
        self._request = request

    def for_images(self, *, images: tuple[Any, ...]) -> Any:
        """A question with images: the images only, no material (student-modes plan 2026-11-09)."""

        return NativeLibrarySelection.for_images(images=images)

    async def resolve(
        self, *, owner_user_id: str, course: str, lesson: str | None, images: tuple[Any, ...] = (),
        lessons: tuple[str, ...] = (), files: tuple[UUID, ...] = (),
    ) -> Any | None:
        """The whole course, or exactly the named lessons and the student's own files.

        Everything is already indexed: a selection only narrows which chunks
        are searched (no re-embedding).  ``lesson`` is the older single-lesson
        field; ``lessons`` (2026-11-04) already includes it.
        """

        lesson_names = lessons or ((lesson,) if lesson is not None else ())
        try:
            course_ref = canonical_lms_course_ref(course)
            if not lesson_names and not files:
                return await resolve_saved_course_selection(
                    self._request, owner_user_id=owner_user_id, course_keys=(course_ref,), images=images
                )
            return await resolve_native_library_selection(
                self._request, owner_user_id=owner_user_id, course_ref=course_ref,
                lesson_refs=tuple(lms_node_alias("lesson", name) for name in lesson_names),
                private_resource_ids=tuple(files), images=images,
            )
        except HTTPException as error:
            # A named file that is not this student's (or not in this course)
            # is refused like an unavailable one: never "not enrolled", which
            # would tell the asker another student's file exists.
            if error.status_code == 403 and files:
                raise MobileRefusal(417, "A chosen lesson or file is not available.", reason="foreign_file") from None
            if error.status_code == 403:
                raise MobileRefusal(403, "You are not enrolled in this course.", reason="not_enrolled") from None
            if error.status_code in {400, 404, 409, 422}:
                raise MobileRefusal(
                    417, "A chosen lesson or file is not available.", reason="invalid_selection",
                ) from None
            raise MobileUnavailable("library unavailable", reason="library_unavailable") from None
        except ValueError:
            raise MobileRefusal(417, "Invalid course or lesson.", reason="invalid_selection") from None


class RequestStudentFiles:
    """``StudentFileGateway`` over ``library_api.StudentFiles`` for one HTTP request.

    The student's library actor is resolved from the e-mail the bearer proved
    (``resolve_library_actor_for_owner``); library errors become the contract's:
    403 not enrolled, 417 a refused file or request, 404 a file that is not
    the student's (never 403, so no one learns another student's file exists),
    503 otherwise.  A repeated delete (plan 1.2, 2026-11-10) is the same 202
    while the file is still being deleted and 404 once it is gone; a reused
    ``request_id`` with different files (plan 1.4) is a 417 that says so.
    """

    def __init__(self, request: Request) -> None:
        self._request = request

    async def validate(self, *, filename: str, content_type: str | None, content: bytes) -> None:
        await self._library(StudentFiles.validate, filename=filename, content_type=content_type, content=content)

    async def stage(
        self, *, owner_user_id: str, course: str, filename: str, content_type: str | None, content: bytes,
        idempotency_key: str,
    ) -> MobileFile:
        principal = getattr(self._request.state, "mobile_upload_principal", None)
        if not isinstance(principal, StudentPrincipal) or principal.sub != owner_user_id or principal.identity_epoch is None:
            raise MobileUnavailable("identity epoch unavailable", reason="frappe_unavailable")
        resolved = await self._actor(owner_user_id, fresh_identity=True)
        if resolved.actor.owner_user_id != owner_user_id or resolved.actor.identity_epoch != principal.identity_epoch:
            raise MobileUnavailable("identity epoch unavailable", reason="frappe_unavailable")
        accepted = await self._library(
            StudentFiles(resolved.runtime).stage, actor=resolved.actor, course_ref=canonical_lms_course_ref(course),
            filename=filename, content_type=content_type, content=content, idempotency_key=idempotency_key,
        )
        return MobileFile(
            file_id=str(accepted.resource_id), filename=filename, content_type=content_type,
            size_bytes=len(content), status="processing", created_at=datetime.now(UTC),
        )

    async def page(
        self, *, owner_user_id: str, course: str, limit: int, before: str | None
    ) -> tuple[list[MobileFile], str | None]:
        try:
            cursor = decode_file_cursor(before) if before else None
        except StudentFileCursorInvalid:
            raise MobileRefusal(417, "before is invalid.", reason="invalid_cursor") from None
        resolved = await self._actor(owner_user_id)
        page = await self._library(
            StudentFiles(resolved.runtime).page, actor=resolved.actor, course_ref=canonical_lms_course_ref(course),
            cursor=cursor, limit=limit,
        )
        files = [
            MobileFile(
                file_id=str(item.resource_id), filename=item.source_name or item.title,
                content_type=item.source_media_type, size_bytes=item.original_size_bytes,
                status=student_file_status(item.state), created_at=item.created_at,
            )
            for item in page.items
        ]
        return files, encode_file_cursor(page.next_cursor) if page.next_cursor else None

    async def delete(self, *, owner_user_id: str, file_id: str) -> None:
        resolved = await self._actor(owner_user_id)
        try:
            await self._library(
                StudentFiles(resolved.runtime).delete, actor=resolved.actor, file_id=UUID(file_id),
                passed_conflicts=_DELETE_STATE_CONFLICTS,
            )
        except LibraryConflict as conflict:
            # The library checked ownership first, so these are the student's own file.
            if conflict.code == _FILE_DELETED:
                raise MobileRefusal(404, "File not found.", reason="file_deleted") from None
            return  # still being deleted: the first delete's answer again
        except MobileRefusal as refusal:
            if refusal.status_code == 403:
                raise MobileRefusal(404, "File not found.", reason="foreign_file") from None
            raise

    async def _actor(self, owner_user_id: str, *, fresh_identity: bool = False) -> Any:
        try:
            return await resolve_library_actor_for_owner(self._request, owner_user_id=owner_user_id, fresh_identity=fresh_identity)
        except HTTPException as error:
            raise _mobile_error(error) from None

    @staticmethod
    async def _library(
        call: Callable[..., Any], *, passed_conflicts: frozenset[str] = frozenset(), **arguments: Any
    ) -> Any:
        """Run one library call; its errors become the contract's, except the conflicts the caller handles."""

        try:
            return await run_in_threadpool(call, **arguments)
        except HTTPException as error:
            raise _mobile_error(error) from None
        except LibraryConflict as conflict:
            if conflict.code in passed_conflicts:
                raise
            if conflict.code == _REQUEST_ID_REUSED:
                raise MobileRefusal(
                    417, "request_id was already used with different files.", reason="request_id_reused",
                ) from None
            raise _mobile_error(library_error_http(conflict)) from None
        except Exception as error:  # noqa: BLE001 - the library's typed errors, mapped once
            raise _mobile_error(library_error_http(error)) from None


#: ``LibraryConflict.code`` values the files adapter answers on its own (``contracts.LibraryConflictCode``).
_FILE_BEING_DELETED: LibraryConflictCode = "resource_being_deleted"
_FILE_DELETED: LibraryConflictCode = "resource_deleted"
_REQUEST_ID_REUSED: LibraryConflictCode = "idempotency_key_reused"
_DELETE_STATE_CONFLICTS = frozenset({_FILE_BEING_DELETED, _FILE_DELETED})


def _mobile_error(error: HTTPException) -> Exception:
    if error.status_code == 403:
        return MobileRefusal(403, "You are not enrolled in this course.", reason="not_enrolled")
    if error.status_code == 404:
        return MobileRefusal(404, "File not found.", reason="file_not_found")
    if error.status_code in {400, 409, 413, 415, 422}:
        return MobileRefusal(417, "The file was refused (type, size or name).", reason="unsupported_file")
    return MobileUnavailable("library unavailable", reason="library_unavailable")


class RequestCourseCatalog:
    """``CourseCatalog`` over the library's own course menu (``list_selectable_courses``).

    The same menu a Raven student picks from: enrolled courses with ready
    material.  A line the LMS does not hold has no LMS name, so the app (which
    names courses by it) is not offered it.
    """

    def __init__(self, request: Request) -> None:
        self._request = request

    async def courses(self, *, owner_user_id: str) -> tuple[MobileCourse, ...]:
        try:
            resolved = await resolve_library_actor_for_owner(self._request, owner_user_id=owner_user_id)
        except HTTPException as error:
            if error.status_code == 403:
                return ()  # not a student, or enrolled nowhere: an empty menu
            raise MobileUnavailable("library identity unavailable", reason="library_identity_unavailable") from None
        try:
            offered = await run_in_threadpool(
                LibraryApiService(resolved.runtime).management.list_selectable_courses, actor=resolved.actor
            )
        except Exception:  # noqa: BLE001 - a menu that cannot be read is unavailable, never empty
            raise MobileUnavailable("library course menu unavailable", reason="course_menu_unavailable") from None
        return tuple(
            MobileCourse(course=line.lms_course, title=line.title, chapter_count=line.chapter_count)
            for line in offered
            if line.lms_course
        )

    async def lessons(self, *, owner_user_id: str, course: str) -> tuple[MobileChapter, ...]:
        try:
            resolved = await resolve_library_actor_for_owner(self._request, owner_user_id=owner_user_id)
        except HTTPException as error:
            if error.status_code == 403:
                raise MobileRefusal(404, "Course not found.", reason="course_not_found") from None
            raise MobileUnavailable("library identity unavailable", reason="library_identity_unavailable") from None
        try:
            chapters = await run_in_threadpool(
                LibraryApiService(resolved.runtime).management.list_course_lessons,
                actor=resolved.actor, course_key=canonical_lms_course_ref(course),
            )
        except Exception:  # noqa: BLE001 - a list that cannot be read is unavailable, never empty
            raise MobileUnavailable("library lesson list unavailable", reason="lesson_list_unavailable") from None
        if chapters is None:
            # Not one of this student's selectable courses: the same answer for
            # "not enrolled" and "no such course", so nothing about another
            # course is revealed.
            raise MobileRefusal(404, "Course not found.", reason="course_not_found")
        return tuple(
            MobileChapter(
                chapter=chapter.chapter, title=chapter.title, chapter_number=chapter.chapter_number,
                lessons=tuple(
                    MobileLesson(lesson=lesson.lesson, title=lesson.title, lesson_number=lesson.lesson_number,
                                 has_material=lesson.has_material)
                    for lesson in chapter.lessons
                ),
            )
            for chapter in chapters
        )


class NativeMaterialRelease:
    """``release_material`` over the conversation memory (``release_native_library_binding``)."""

    def __init__(self, session_factory: Callable[[], Any]) -> None:
        self._session_factory = session_factory

    def __call__(self, *, owner_user_id: str, site: str, channel_id: str, identity_epoch: str | None = None) -> None:
        with self._session_factory() as session, session.begin():
            ChatMemoryRepository(session).release_native_library_binding(
                access=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=(), identity_epoch=identity_epoch),
                state_id=deterministic_native_conversation_state_id(site, channel_id),
                site=site, channel_id=channel_id,
            )


class LifecycleJobAcceptor:
    """``JobAcceptor``: the native acceptance use case and its queue limits."""

    def __init__(self, job_service: Any) -> None:
        self._job_service = job_service

    async def accept(self, source: VerifiedRavenSource, *, library_selection: Any) -> UUID:
        lifecycle = RavenNativeJobLifecycle(source_adapter=None, job_service=self._job_service)  # type: ignore[arg-type]
        try:
            accepted = await lifecycle.accept_verified_source(source, library_selection=library_selection)
        except RavenJobQueueFull:
            raise MobileUnavailable("job queue full", reason="queue_full") from None
        except (RavenJobServiceError, RavenNativeSourceError, ValueError):
            raise MobileRefusal(417, "The question could not be accepted.", reason="job_not_accepted") from None
        return accepted.job_id


class MobileQuestionSources:
    """``SourceFactory``: a refused source (``RavenNativeSourceError``) is a 417."""

    def __init__(self, build: Callable[..., VerifiedRavenSource]) -> None:
        self._build = build

    def __call__(self, **arguments: Any) -> VerifiedRavenSource:
        try:
            return self._build(**arguments)
        except RavenNativeSourceError:
            raise MobileRefusal(417, "The question could not be accepted.", reason="source_refused") from None


def mobile_bearer_verifier(
    client: Any, settings: AssistantMobileSettings, *, redis_url: str = "",
    auth_state: SharedAuthStateSettings | None = None,
    identity_epoch_resolver: Callable[[str], str] | None = None,
    positive_cache_guard=None,
) -> BearerIdentityVerifier:
    """The mobile API's token check, its bounds from the typed settings.

    ``ASSISTANT_MOBILE_AUTH_STATE`` decides whether its caches and failed-check
    budget are this process's or shared through the chat Redis (B3).
    """

    state = bearer_auth_state(
        auth_state if auth_state is not None else SharedAuthStateSettings.from_environment(os.environ),
        channel="mobile", per_minute=settings.failed_auth_per_minute, redis_url=redis_url,
    )
    return BearerIdentityVerifier(
        client,
        policy=BearerVerificationPolicy(
            allowed_client_ids=frozenset(settings.allowed_client_ids),
            cache_seconds=settings.token_cache_seconds,
            negative_cache_seconds=settings.token_negative_cache_seconds,
            channel="mobile",
        ),
        limiter=state.limiter,
        positive_cache=state.positive,
        negative_cache=state.negative,
        identity_epoch_resolver=identity_epoch_resolver,
        positive_cache_guard=positive_cache_guard,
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
    def cache_guard_for_site():
        barrier = getattr(app.state, "retirement_http_barrier", None)
        return None if barrier is None else lambda owner, epoch: barrier.acquire_worker(site=chat_settings.site, owner_user_id=owner, identity_epoch=epoch)
    if integration.identity_source.source == "dev_static":
        identities = integration.library_identity_client()
        verifier: Any = DevStaticTokenIdentity(secret=chat_settings.service_token, identities=identities)
        if settings.dev_token_site:
            # A real mobile token, checked against the real site; enrolments stay local.
            verifier = BearerTokenIdentity(
                mobile_bearer_verifier(
                    FrappeRestClient.for_token_checks(settings.dev_token_site), settings,
                    redis_url=getattr(chat_settings, "redis_url", "") or "",
                    positive_cache_guard=cache_guard_for_site(),
                )
            )
            LOGGER.warning("assistant_mobile_dev_real_tokens site=%s", settings.dev_token_site)
        enrollments: Any = DevStaticEnrollmentReader(identities)
    else:
        client = integration.rest_client()
        verifier = BearerTokenIdentity(mobile_bearer_verifier(
            client, settings, redis_url=getattr(chat_settings, "redis_url", "") or "",
            identity_epoch_resolver=partial(job_identity_epoch, integration.admission_identity_client()
                if getattr(app.state, "retirement_http_barrier", None) is not None else client),
            positive_cache_guard=cache_guard_for_site(),
        ))
        enrollments = FrappeEnrollmentReader(client, cache=TtlCache(
            ttl_seconds=client.settings.identity_cache_seconds,
            max_entries=client.settings.identity_cache_entries,
        ))
    image_stager = _image_stager(integration, chat_settings, settings, session_factory)
    return AssistantMobileService(
        settings=settings,
        verifier=verifier,
        enrollments=enrollments,
        store=MobileTurnStore(session_factory),
        acceptor=LifecycleJobAcceptor(job_service),
        source_factory=MobileQuestionSources(partial(mobile_question_source, adapter=adapter)),
        citation_reader=MobileTurnCitationReader(session_factory),
        answer_text=strip_cited_sources_block,
        cited_lines=cited_source_lines,
        selection_factory=RequestSelectionResolver,
        site=chat_settings.site,
        present_text=integration.bidi_settings.present,
        image_stager=image_stager,
        request_scope_factory=image_stager.request_scope if image_stager is not None else None,
        course_catalog_factory=RequestCourseCatalog,
        release_material=NativeMaterialRelease(session_factory),
        job_done=job_done_listener(getattr(chat_settings, "redis_url", "") or ""),
    )


def job_done_listener(
    redis_url: str, *, settings: JobDoneNotifySettings | None = None,
) -> RedisJobDoneListener | None:
    """The held wait's "job ended" hints over the chat Redis; ``None`` (polling only) when off or no Redis."""

    settings = settings if settings is not None else JobDoneNotifySettings.from_environment()
    if not settings.enabled:
        return None
    if not redis_url:
        LOGGER.warning("assistant_mobile_job_done_unavailable reason=no_redis")
        return None
    return RedisJobDoneListener(settings, partial(redis_client, redis_url, pubsub=True))


def _image_stager(integration: Any, chat_settings: Any, settings: AssistantMobileSettings, session_factory: Any) -> MobileImageStager | None:
    """Question images wait in the chat Redis; without one configured, an image is refused (503)."""

    redis_url = getattr(chat_settings, "redis_url", "")
    store_factory = getattr(integration, "mobile_image_store", None)
    if not isinstance(redis_url, str) or not redis_url or store_factory is None:
        LOGGER.warning("assistant_mobile_images_unavailable reason=no_redis")
        return None
    if integration.mode != "rest":
        return None
    stager = MobileImageStager(
        store_factory(redis_url), ttl_seconds=settings.image_max_age_seconds,
        image_settings=ImageInputSettings.from_environment(),
    )
    try:
        return GuardedQuestionImageStager(stager=stager, session_factory=session_factory,
            site=chat_settings.site, identity_epoch_resolver=partial(job_identity_epoch, integration.rest_client()))
    except ValueError:
        LOGGER.warning("assistant_mobile_images_unavailable reason=unsupported_store")
        return None


def install_assistant_mobile_service(app: FastAPI) -> None:
    """Lifespan step: put the service (or ``None``) on ``app.state``."""

    service = build_assistant_mobile_service(app)
    setattr(app.state, ASSISTANT_MOBILE_SERVICE_STATE, service)
    files = None
    if service is not None:
        files = MobileFiles(settings=service.settings, enrollments=service.enrollments, gateway_factory=RequestStudentFiles)
    setattr(app.state, ASSISTANT_MOBILE_FILES_STATE, files)


async def close_assistant_mobile_service(app: FastAPI) -> None:
    """Lifespan shutdown: stop the service's job-done listener (if any)."""

    service = getattr(app.state, ASSISTANT_MOBILE_SERVICE_STATE, None)
    listener = getattr(service, "job_done", None)
    close = getattr(listener, "close", None)
    if callable(close):
        await close()


def install_assistant_mobile_routes(app: FastAPI) -> None:
    """Mount the ``/v1/assistant`` operations (``create_app``, behind its flag)."""

    app.include_router(router)
