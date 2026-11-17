"""Trusted API-facing library operations, without extraction or vector access."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import base64
from datetime import UTC, datetime
import json
from io import BytesIO
import logging
from pathlib import Path
import re
import socket
from urllib.parse import urlsplit
from typing import Any
from uuid import UUID, uuid4
import zipfile

from fastapi import HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from sqlalchemy import func, select

from scr.shared.retirement_http_admission import acquire_http_identity, HttpIdentityUnavailable, retirement_http_enabled
from scr.controllers.basecontroller import BadRequest, DependencyUnavailable
from scr.integrations.library_access import (
    IsolatedLibraryRuntime,
    LibraryIdentityDenied,
    LibraryIdentityUnavailable,
)
from scr.integrations.service_auth import error_code_for_status, error_envelope, require_service_request
from scr.stores.library.contracts import (
    INDEX_PROFILE,
    LMS_SYNC_APPROVER,
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    LibraryError,
    LibraryCorrelation,
    LibraryNotFound,
    LibraryPrivateResourcePage,
    ResourceDraft,
    SourceVersionDraft,
    canonical_lms_course_ref,
    is_lms_course_ref,
    private_content_key,
)
from scr.stores.documents.safe_web import SafeWebFetchError, validate_public_url
from scr.stores.library.core import LibraryRepository, run_retried_transaction
from scr.stores.library.management import LibraryManagementService, StudentFileState
from scr.DB.schemas.native_library import NativeLibraryCourseSelection
from scr.shared.service_auth import ServicePurpose
from scr.shared.student_file import STUDENT_FILE_STATUSES, StudentFileStatus
from scr.DB.models.rag_library import (
    RagLibraryNode, RagLibraryResource, RagLibraryVersion,
)
from scr.helper import MAX_UPLOAD_BYTES
from scr.observability import current_correlation_context


_SUPPORTED_FILES: dict[str, tuple[str, ...]] = {
    ".txt": ("text/plain",),
    ".pdf": ("application/pdf",),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ),
    ".pptx": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ),
    # Legacy PowerPoint 97-2003 (2026-11-16, owner): read by ``legacy_ppt``.
    ".ppt": ("application/vnd.ms-powerpoint",),
}
#: The first eight bytes of an OLE compound file (a legacy ``.ppt``).
_OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
logger = logging.getLogger("rag.library.api")


@dataclass(frozen=True, slots=True)
class LibraryJobAcceptance:
    job_id: UUID
    resource_id: UUID
    version_id: UUID
    status: str


@dataclass(frozen=True, slots=True)
class ResolvedLibraryActor:
    actor: LibraryActor
    runtime: IsolatedLibraryRuntime


async def resolve_library_actor_for_owner(
    request: Request, *, owner_user_id: str, fresh_identity: bool = False
) -> ResolvedLibraryActor:
    """Resolve fresh library grants after another trusted adapter proved owner identity."""

    if not isinstance(owner_user_id, str) or not owner_user_id:
        raise HTTPException(status_code=401, detail="unauthorized")
    if owner_user_id == LMS_SYNC_APPROVER:
        raise HTTPException(status_code=403, detail="forbidden")
    runtime = _runtime(request)
    try:
        resolve = runtime.identity_resolver.resolve_fresh if fresh_identity else runtime.identity_resolver.resolve
        actor = await run_in_threadpool(resolve, owner_user_id=owner_user_id)
    except LibraryIdentityUnavailable as error:
        raise HTTPException(status_code=503, detail="library_identity_unavailable") from error
    except LibraryIdentityDenied as error:
        raise HTTPException(status_code=403, detail="forbidden") from error
    return ResolvedLibraryActor(actor=actor, runtime=runtime)


async def resolve_library_actor(
    request: Request, *, purpose: ServicePurpose
) -> ResolvedLibraryActor:
    """Verify the scoped service caller then fresh Frappe identity evidence."""

    settings = getattr(request.app.state, "raven_chat_settings", None)
    site = getattr(settings, "site", None)
    if not isinstance(site, str) or not site:
        raise HTTPException(status_code=503, detail="library_not_configured")
    principal = await require_service_request(
        request,
        purpose=purpose,
        expected_site=site,
        legacy_token=getattr(settings, "service_token", None),
        require_owner_channel=False,
        require_owner=True,
        allow_owner_without_channel=True,
    )
    owner = principal.owner_user_id
    if not isinstance(owner, str):
        raise HTTPException(status_code=401, detail="unauthorized")
    resolved = await resolve_library_actor_for_owner(request, owner_user_id=owner)
    if purpose is ServicePurpose.LIBRARY and retirement_http_enabled(request.scope):
        try:
            await acquire_http_identity(request.scope, owner=owner, epoch=resolved.actor.identity_epoch)
        except HttpIdentityUnavailable as error:
            raise HTTPException(status_code=503, detail="identity_unavailable") from error
    if purpose is ServicePurpose.LIBRARY_ADMIN and not resolved.actor.is_moderator():
        raise HTTPException(status_code=403, detail="forbidden")
    return resolved


# ---------------------------------------------------------------------------
# The manual-upload fallback gate (M13, the owner's decision of 2026-10-13)
# ---------------------------------------------------------------------------
#
# «خلي الأساسي هو المزامنة من الـLMS مش إن حد يرفع»: the LMS sync is the
# library's primary source, and uploading by hand is a fallback that
# production keeps closed (``RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED``,
# ``scr.shared.env_flags.library_manual_upload_enabled_from_environment``).
# The LMS sync stages inside the library worker (``scr/stores/library/
# lms_sync.py``), never through these routes, so closing them cannot stop it.

#: The fixed ``detail`` of a closed manual upload (503).
MANUAL_UPLOAD_DISABLED = "manual_upload_disabled"
#: Where the composition root puts the parsed switch (``scr/main.py`` lifespan).
MANUAL_UPLOAD_STATE = "rag_library_manual_upload_enabled"
#: The rendered operations the gate closes: everything that stages a new file
#: or URL by hand, or re-indexes a resource by hand.  Reading, chapters,
#: renames, publication and deletion are not here and stay open.
MANUAL_UPLOAD_OPERATIONS = frozenset(
    {
        ("POST", "/v1/data/documents"),
        ("POST", "/v1/admin/academic-resources"),
        ("POST", "/v1/admin/academic-resources/web"),
        ("POST", "/v1/admin/academic-resources/{resource_id}/reindex"),
    }
)
_MANUAL_UPLOAD_PATHS = frozenset(
    path for method, path in MANUAL_UPLOAD_OPERATIONS if "{" not in path
)
_MANUAL_REINDEX_PATH = re.compile(r"/v1/admin/academic-resources/[^/]+/reindex")


def is_manual_upload_request(method: str, path: str) -> bool:
    """Whether ``method path`` is one of ``MANUAL_UPLOAD_OPERATIONS``."""

    if str(method).upper() != "POST":
        return False
    return path in _MANUAL_UPLOAD_PATHS or _MANUAL_REINDEX_PATH.fullmatch(path) is not None


class ManualUploadGateMiddleware:
    """Refuse a manual upload with 503 ``manual_upload_disabled`` while the switch is off.

    Installed by the composition root *inside* ``SignedServiceAuthMiddleware``,
    so a request reaches it only after its signature was verified (an
    unsigned or forged one is still 401), and it answers before FastAPI
    decodes the multipart or JSON body and before any identity lookup: it
    never calls ``receive`` and never calls the route.  The switch is read
    from ``app.state`` (set once at startup); a state without it is closed,
    so a process that skipped that step fails closed rather than open.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] == "http"
            and is_manual_upload_request(scope.get("method", ""), scope.get("path", ""))
            and not _manual_uploads_open(scope)
        ):
            request_id = scope.get("state", {}).get("request_id")
            response = JSONResponse(
                error_envelope(error=error_code_for_status(503), detail=MANUAL_UPLOAD_DISABLED, request_id=request_id),
                status_code=503,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _manual_uploads_open(scope) -> bool:
    state = getattr(scope.get("app"), "state", None)
    return getattr(state, MANUAL_UPLOAD_STATE, False) is True


async def resolve_native_library_selection(
    request: Request,
    *,
    owner_user_id: str,
    course_ref: str | None = None,
    chapter_refs: tuple[str, ...] | list[str] = (),
    lesson_refs: tuple[str, ...] | list[str] = (),
    private_resource_ids: tuple[UUID, ...] | list[UUID] = (),
    course_selections: tuple[NativeLibraryCourseSelection, ...] | list[NativeLibraryCourseSelection] = (),
    images=(),
    fresh_identity: bool = False,
):
    """Build a server-authorized immutable selection for native Raven acceptance."""

    resolved = await resolve_library_actor_for_owner(request, owner_user_id=owner_user_id, **({"fresh_identity": True} if fresh_identity else {}))
    service = LibraryManagementService(resolved.runtime.session_factory)
    try:
        if course_selections:
            if course_ref is not None or chapter_refs or lesson_refs or private_resource_ids:
                raise ValueError("library selection cannot mix legacy and multi-course fields")
            return await run_in_threadpool(
                service.validate_native_raven_multi_selection,
                actor=resolved.actor, course_selections=tuple(course_selections), images=images,
            )
        if course_ref is None:
            raise ValueError("library selection course is required")
        return await run_in_threadpool(service.validate_native_raven_selection, actor=resolved.actor,
            course_ref=course_ref, chapter_refs=chapter_refs, lesson_refs=lesson_refs,
            private_resource_ids=private_resource_ids, images=images)
    except ValueError as error:
        raise HTTPException(status_code=422, detail="invalid_library_selection") from error
    except Exception as error:
        raise library_error_http(error) from error


async def resolve_saved_course_selection(
    request: Request,
    *,
    owner_user_id: str,
    course_keys: tuple[str, ...],
    images=(),
    fresh_identity: bool = False,
):
    """Rebuild a question's selection from the courses its chat chose (M13 T15).

    The student picked whole courses with chat commands; the conversation
    stores only their menu keys.  Each key expands to every chapter of every
    authorized course behind it, and the result is authorized by the same
    validator a bridge-sent selection passes.  Returns ``None`` -- never a
    narrower or wider selection -- when the choice cannot be honoured as it
    stands: the library runtime is absent, the identity is denied, a chosen
    course is no longer selectable, or the courses exceed one selection's
    bounds.  The caller then accepts the question as an assistant turn and
    the dispatcher tells the student what changed.  An identity outage is
    still the retryable 503.
    """

    if getattr(request.app.state, "rag_library_runtime", None) is None:
        return None
    try:
        resolved = await resolve_library_actor_for_owner(request, owner_user_id=owner_user_id, **({"fresh_identity": True} if fresh_identity else {}))
    except HTTPException as error:
        if error.status_code == 403:
            return None
        raise
    service = LibraryManagementService(resolved.runtime.session_factory)
    try:
        plan = await run_in_threadpool(
            service.plan_whole_course_selection, actor=resolved.actor, course_keys=tuple(course_keys),
        )
        if plan.dropped_refs or plan.over_limit or not plan.course_selections:
            return None
        return await run_in_threadpool(
            service.validate_native_raven_multi_selection,
            actor=resolved.actor, course_selections=plan.course_selections, images=images,
        )
    except (ValueError, LibraryAccessDenied, LibraryNotFound):
        return None
    except Exception as error:
        raise library_error_http(error) from error


async def resolve_saved_book_selection(
    request: Request,
    *,
    owner_user_id: str,
    book_refs: tuple[str, ...],
    images=(),
    fresh_identity: bool = False,
):
    """Rebuild a question's selection from the books its chat chose (M13 T20).

    The student picked single books with ``/كتب``; the conversation stores
    their resource ids.  They are grouped by course into ``public_resource_ids``
    and authorized by the same validator a bridge-sent selection passes: each
    book must still be published, its version active, and its course one the
    student is enrolled in.  Returns ``None`` -- never a narrower or wider
    selection -- when that cannot be honoured as it stands, exactly like
    :func:`resolve_saved_course_selection`; an identity outage is still the
    retryable 503.
    """

    if getattr(request.app.state, "rag_library_runtime", None) is None:
        return None
    try:
        resolved = await resolve_library_actor_for_owner(request, owner_user_id=owner_user_id, **({"fresh_identity": True} if fresh_identity else {}))
    except HTTPException as error:
        if error.status_code == 403:
            return None
        raise
    service = LibraryManagementService(resolved.runtime.session_factory)
    try:
        plan = await run_in_threadpool(
            service.plan_book_selection, actor=resolved.actor, book_refs=tuple(book_refs),
        )
        if plan.dropped_refs or plan.over_limit or not plan.course_selections:
            return None
        return await run_in_threadpool(
            service.validate_native_raven_multi_selection,
            actor=resolved.actor, course_selections=plan.course_selections, images=images,
        )
    except (ValueError, LibraryAccessDenied, LibraryNotFound):
        return None
    except Exception as error:
        raise library_error_http(error) from error


async def resolve_lms_course_preselection(request: Request, *, owner_user_id: str, lms_course: str) -> str:
    """The course-menu key of one LMS Course this student may pick (M13 T16).

    The LMS course button (``raven_chat_bridge.lms_entry``) asks for the
    course whose page the student opened.  The answer is the same key a
    ``/مادة`` command stores (``SelectableCourse.ref``): the LMS course key
    ``canonical_lms_course_ref(lms_course)``, offered only when the course is
    in the student's fresh grants *and* holds retrievable content
    (``list_selectable_courses``).  Raises the canonical errors: 422 for a
    name no LMS Course can have, 403 when the student holds no grant for it,
    409 when it is granted but has nothing indexed yet, and the actor
    resolution's own 503 (no runtime, identity outage) or 403 (identity
    denied).  The question that later uses the key is authorized again by
    ``resolve_saved_course_selection``; this check only refuses a choice that
    could never be honoured.
    """

    try:
        key = canonical_lms_course_ref(lms_course)
    except LibraryConflict as error:
        raise HTTPException(status_code=422, detail="invalid_lms_course") from error
    resolved = await resolve_library_actor_for_owner(request, owner_user_id=owner_user_id)
    service = LibraryManagementService(resolved.runtime.session_factory)
    try:
        offered = await run_in_threadpool(service.list_selectable_courses, actor=resolved.actor)
    except Exception as error:
        raise library_error_http(error) from error
    if key in {course.ref for course in offered}:
        return key
    if key in resolved.actor.allowed_course_refs:
        raise HTTPException(status_code=409, detail="course_not_selectable")
    raise HTTPException(status_code=403, detail="course_not_allowed")


from scr.shared.retirement_contract import RetirementOperationConflict
from scr.stores.library.private_upload_identity import require_fresh_private_identity
from scr.stores.library.private_upload_reservation import reserve_private_upload, private_upload_writer, recover_private_upload


class LibraryApiService:
    """Stages file bytes only after the signed, server-derived actor is known."""

    def __init__(self, runtime: IsolatedLibraryRuntime) -> None:
        self._runtime = runtime
        self.management = LibraryManagementService(runtime.session_factory)

    def stage_file(
        self,
        *,
        actor: LibraryActor,
        scope: str,
        course_ref: str,
        chapter_ref: str | None,
        title: str | None,
        filename: str,
        content_type: str | None,
        content: bytes,
        idempotency_key: str,
        resource_id: UUID | None = None,
        authorize_before_stage=None,
        lesson_ref: str | None = None,
    ) -> LibraryJobAcceptance:
        if authorize_before_stage is not None and not callable(authorize_before_stage):
            raise BadRequest("stage authorization callback is invalid")
        original_owner = actor.owner_user_id
        def current_actor():
            fresh = actor if authorize_before_stage is None else authorize_before_stage()
            if (not isinstance(fresh, LibraryActor) or fresh.owner_user_id != original_owner
                    or not fresh.permits_course(course_ref) or (scope == "private" and fresh.identity_epoch != actor.identity_epoch)):
                raise LibraryAccessDenied("private source access changed")
            return fresh
        index_profile = INDEX_PROFILE  # the only writable profile (D1)
        media_type = _validate_file(filename=filename, content_type=content_type, content=content)
        if scope not in {"private", "public"}:
            raise BadRequest("library scope is invalid")
        digest = sha256(content).hexdigest()
        display_title = _title(title, filename)
        key = _idempotency_key(idempotency_key)
        request_digest = _request_digest(
            actor=actor,
            scope=scope,
            course_ref=course_ref,
            chapter_ref=chapter_ref,
            lesson_ref=lesson_ref,
            resource_id=resource_id,
            title=display_title,
            filename=Path(filename).name,
            media_type=media_type,
            original_digest=digest,
        )
        # Private writes use a durable reservation and retain the subject lock
        # through the bounded file write and staging transaction. This protects
        # retirement at the cost of holding that lock during filesystem I/O.
        #
        #   1. resolve or create the resource  (short transaction)
        #   2. reserve a private path, then write under the subject fence
        #   3. stage the version + queue work in the same guarded transaction
        # Public originals retain their independent write-before-stage path.
        #
        # Writing before staging is what makes the split safe: a committed
        # version row therefore always has its original on disk.  The reverse
        # order would leave a retry unable to tell "staged, bytes written" from
        # "staged, process died before the write".
        version_id = uuid4()
        retention = "private" if scope == "private" else "academic_ephemeral"
        written_path: str | None = None
        committed = False
        resource, created_resource, replayed_version_id, replay_acceptance = self._staged_resource(
            actor=actor,
            scope=scope,
            course_ref=course_ref,
            chapter_ref=chapter_ref,
            lesson_ref=lesson_ref,
            title=display_title,
            digest=digest,
            key=key,
            request_digest=request_digest,
            resource_id=resource_id,
            index_profile=index_profile,
        )
        planned_path = self._runtime.original_store.relative_path_for(
            retention=retention,
            resource_id=resource.id,
            version_id=version_id,
            filename=filename,
        )
        # Keep the filename/path validation above even for a replay: the
        # request digest binds its basename, not arbitrary path components.
        if replay_acceptance is not None:
            if authorize_before_stage is not None:
                current_actor()
            if scope == "private":
                with self._runtime.session_factory() as session:
                    with session.begin():
                        require_fresh_private_identity(session, site=self._runtime.site,
                            owner_user_id=actor.owner_user_id, identity_epoch=actor.identity_epoch,
                            resolver=self._runtime.account_epoch_resolver)
            return replay_acceptance
        private = scope == "private"
        reservation_needed = private and replayed_version_id is None
        try:
            if authorize_before_stage is not None:
                actor = current_actor()
            if reservation_needed:
                with self._runtime.session_factory() as session:
                    with session.begin():
                        reserve_private_upload(session, site=self._runtime.site, owner_user_id=actor.owner_user_id,
                            identity_epoch=actor.identity_epoch, resource_id=resource.id,
                            version_id=version_id, relative_path=planned_path)

            if not private and replayed_version_id is None:
                written_path, stored_digest = self._runtime.original_store.write_academic_original(
                    resource_id=resource.id, version_id=version_id, filename=filename, content=content)
                if written_path != planned_path or stored_digest != digest:
                    raise LibraryConflict("staged original digest does not match accepted bytes")

            def stage(session, reservation=None):
                nonlocal written_path
                if private and replayed_version_id is None:
                    written_path, stored_digest = self._runtime.original_store.write_private_original(
                        resource_id=resource.id, version_id=version_id, filename=filename, content=content)
                    if written_path != planned_path or stored_digest != digest:
                        raise LibraryConflict("staged original digest does not match accepted bytes")
                # Course access can change during the file write even while
                # the retirement subject lock keeps this identity admitted.
                stage_actor = current_actor()
                repository = LibraryRepository(session)
                version = repository.stage_source_version(index_profile=index_profile, actor=stage_actor,
                    resource_id=resource.id, version_id=version_id, idempotency_key=key,
                    request_digest=request_digest, draft=SourceVersionDraft(
                        original_relative_path=planned_path, original_digest=digest,
                        source_name=Path(filename).name, source_media_type=media_type))
                job = repository.accept_index_job(actor=stage_actor, resource_id=resource.id, version_id=version.id,
                                                  correlation=_library_correlation())
                if reservation is not None and version.id == version_id:
                    reservation.state = "attached"
                return version.id == version_id, LibraryJobAcceptance(job.id, resource.id, version.id, job.state)

            if reservation_needed:
                with private_upload_writer(self._runtime.session_factory, root=str(self._runtime.original_store.root),
                        site=self._runtime.site, owner_user_id=actor.owner_user_id,
                        identity_epoch=actor.identity_epoch, version_id=version_id,
                        identity_resolver=self._runtime.account_epoch_resolver) as (session, reservation):
                    committed, acceptance = stage(session, reservation)
            else:
                with self._runtime.session_factory() as session:
                    with session.begin():
                        if private:
                            require_fresh_private_identity(session, site=self._runtime.site,
                                owner_user_id=actor.owner_user_id, identity_epoch=actor.identity_epoch,
                                resolver=self._runtime.account_epoch_resolver)
                        committed, acceptance = stage(session)
            if reservation_needed and not committed:
                recover_private_upload(self._runtime.session_factory, original_store=self._runtime.original_store,
                    root=str(self._runtime.original_store.root), version_id=version_id)
            elif not private:
                self._discard_unreferenced_original(committed=committed, relative_path=written_path,
                    resource_id=resource.id, version_id=version_id)
            return acceptance
        except BaseException:
            if reservation_needed:
                try:
                    recover_private_upload(self._runtime.session_factory, original_store=self._runtime.original_store,
                        root=str(self._runtime.original_store.root), version_id=version_id)
                except Exception:
                    logger.warning("library_upload_recovery_pending version_id=%s", version_id)
            elif not private:
                self._discard_unreferenced_original(committed=committed, relative_path=written_path,
                    resource_id=resource.id, version_id=version_id)
            self._discard_empty_resource(actor=actor, resource_id=resource.id, created_resource=created_resource)
            raise

    def _staged_resource(
        self,
        *,
        actor: LibraryActor,
        scope: str,
        course_ref: str,
        chapter_ref: str | None,
        title: str,
        digest: str,
        key: str,
        request_digest: str,
        resource_id: UUID | None,
        index_profile: str,
        lesson_ref: str | None = None,
    ) -> tuple[Any, bool, UUID | None, LibraryJobAcceptance | None]:
        """Resolve or create the owning resource in one short transaction.

        Returns the resource, whether this call created it, and the id of an
        already-staged version bound to this scoped idempotency key, and a
        scalar acceptance snapshot if its index job already exists.

        ``create_resource`` is idempotent under ``(owner, scope, key)`` and
        refuses a key already bound to a different request digest, so a retry
        of an upload that failed later in the flow resolves to the same row
        instead of creating a second one.  Reporting the replayed version here
        lets a retry skip rewriting bytes that are already on disk.
        """

        # B2: a first upload that loses a deadlock to a concurrent one under
        # the same key runs this short transaction again; the second run
        # finds the winner's row and replays it.
        def resolve(session):
            if scope == "private":
                require_fresh_private_identity(session, site=self._runtime.site, owner_user_id=actor.owner_user_id,
                                          identity_epoch=actor.identity_epoch, resolver=self._runtime.account_epoch_resolver)
            repository = LibraryRepository(session)
            existing_count = 0
            if resource_id is None:
                _validate_chapter(
                    session, scope=scope, course_ref=course_ref, chapter_ref=chapter_ref, lesson_ref=lesson_ref,
                )
                # B3: the same private file under another key (a Raven message
                # and the mobile app, or one chat twice) resolves to the first
                # resource: no bytes are written and no index job is queued.
                content_key = (
                    private_content_key(owner_user_id=actor.owner_user_id, course_ref=course_ref, original_digest=digest)
                    if scope == "private" else None
                )
                duplicate = (
                    repository.find_private_duplicate(
                        actor=actor, course_ref=course_ref, content_key=content_key, idempotency_key=key,
                    )
                    if content_key is not None else None
                )
                if duplicate is not None and duplicate.idempotency_key != key:
                    resource = duplicate
                else:
                    resource = repository.create_resource(
                        actor=actor,
                        draft=ResourceDraft(
                            scope=scope,
                            course_ref=course_ref,
                            chapter_ref=chapter_ref,
                            lesson_ref=lesson_ref,
                            title=title,
                            original_digest=digest,
                            retention="private" if scope == "private" else "academic_ephemeral",
                            idempotency_key=key,
                            request_digest=request_digest,
                            private_content_key=content_key,
                        ),
                    )
                if content_key is not None and resource.idempotency_key != key:
                    accepted = repository.alias_private_duplicate(
                        actor=actor, resource_id=resource.id, idempotency_key=key,
                    )
                    return resource, False, None, LibraryJobAcceptance(
                        accepted.job_id, accepted.resource_id, accepted.version_id, accepted.status,
                    )
            else:
                resource = repository.get_resource_metadata(actor=actor, resource_id=resource_id)
                if (resource.scope, resource.course_ref, resource.chapter_ref, resource.lesson_ref) != (
                    scope,
                    course_ref,
                    chapter_ref,
                    lesson_ref,
                ):
                    raise LibraryConflict(
                        "replacement version cannot change resource scope or catalog location"
                    )
                if scope == "private":
                    # B11: the replaced file now stands for the new content (B3).
                    repository.rebind_private_content_key(
                        actor=actor, resource_id=resource.id,
                        content_key=private_content_key(
                            owner_user_id=actor.owner_user_id, course_ref=course_ref, original_digest=digest),
                    )
            existing_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(RagLibraryVersion)
                    .where(RagLibraryVersion.resource_id == resource.id)
                )
                or 0
            )
            replay_acceptance = None
            replayed = session.scalar(
                select(RagLibraryVersion.id).where(
                    RagLibraryVersion.resource_id == resource.id,
                    RagLibraryVersion.idempotency_key == key,
                    RagLibraryVersion.request_digest == request_digest,
                )
            )
            if replayed is not None:
                existing = repository.read_existing_upload_acceptance(
                    actor=actor, resource_id=resource.id, version_id=replayed,
                    idempotency_key=key, request_digest=request_digest, index_profile=index_profile,
                )
                if existing is not None:
                    replay_acceptance = LibraryJobAcceptance(
                        existing.job_id, existing.resource_id, existing.version_id, existing.status,
                    )
            # ``created_resource`` is true only for a resource this call brought
            # into existence with no versions at all; an idempotent hit on an
            # existing row must never be compensated away.
            return resource, resource_id is None and existing_count == 0, replayed, replay_acceptance

        return run_retried_transaction(self._runtime.session_factory, resolve)

    def _discard_empty_resource(
        self, *, actor: LibraryActor, resource_id: UUID, created_resource: bool
    ) -> None:
        """Undo a phase-1 resource that never acquired a version.

        The row is locked before the check so a concurrent retry that has just
        staged a version cannot have its resource deleted underneath it.  The
        audit row recorded by ``create_resource`` is intentionally preserved:
        its foreign key is ``ON DELETE SET NULL``.
        """

        if not created_resource:
            return
        try:
            with self._runtime.session_factory() as session:
                with session.begin():
                    locked = session.scalar(
                        select(RagLibraryResource)
                        .where(
                            RagLibraryResource.id == resource_id,
                            RagLibraryResource.created_by_user_id == actor.owner_user_id,
                            RagLibraryResource.active_version_id.is_(None),
                        )
                        .with_for_update()
                    )
                    if locked is None:
                        return
                    versions = int(
                        session.scalar(
                            select(func.count())
                            .select_from(RagLibraryVersion)
                            .where(RagLibraryVersion.resource_id == resource_id)
                        )
                        or 0
                    )
                    if versions:
                        return
                    session.delete(locked)
        except Exception:
            # The original exception stays authoritative.  A surviving empty
            # resource is recoverable: the same idempotency key resolves to it.
            logger.warning("library_staged_resource_compensation_failed resource_id=%s", resource_id)

    def _discard_unreferenced_original(
        self,
        *,
        committed: bool,
        relative_path: str | None,
        resource_id: UUID,
        version_id: UUID,
    ) -> None:
        """Remove only the exact original this attempt wrote, if nothing uses it."""

        if committed or relative_path is None:
            return
        try:
            self._runtime.original_store.remove_uncommitted_original(
                relative_path=relative_path,
                resource_id=resource_id,
                version_id=version_id,
            )
        except Exception:
            # The original exception remains authoritative. The store accepts
            # only the exact resource/version path, so this best-effort
            # compensation cannot remove a prior version.
            logger.warning("library_staged_original_compensation_failed version_id=%s", version_id)

    def stage_web(
        self, *, actor: LibraryActor, scope: str, course_ref: str, chapter_ref: str | None, title: str,
        source_url: str, idempotency_key: str, resource_id: UUID | None = None, lesson_ref: str | None = None,
    ) -> LibraryJobAcceptance:
        """Durably stage private or public URL metadata; only the worker fetches it."""

        index_profile = INDEX_PROFILE  # the only writable profile (D1)
        url = _validate_web_url(source_url)
        # Front-line SSRF refusal, before anything is staged.  Defence in
        # depth only: the worker's fetch-time check stays authoritative (see
        # ``_refuse_non_public_web_url`` for why it must never be removed).
        _refuse_non_public_web_url(url)
        key = _idempotency_key(idempotency_key)
        display_title = _title(title, "web-source")
        url_digest = sha256(url.encode("utf-8")).hexdigest()
        request_digest = _request_digest(
            actor=actor, scope=scope, course_ref=course_ref, chapter_ref=chapter_ref, lesson_ref=lesson_ref,
            resource_id=resource_id, title=display_title, filename=url,
            media_type="text/html", original_digest=url_digest,
        )
        version_id = uuid4()
        with self._runtime.session_factory() as session:
            with session.begin():
                if scope == "private":
                    require_fresh_private_identity(session, site=self._runtime.site, owner_user_id=actor.owner_user_id,
                                              identity_epoch=actor.identity_epoch, resolver=self._runtime.account_epoch_resolver)
                repository = LibraryRepository(session)
                if scope not in {"private", "public"}:
                    raise BadRequest("library scope is invalid")
                if resource_id is None:
                    _validate_chapter(
                        session, scope=scope, course_ref=course_ref, chapter_ref=chapter_ref, lesson_ref=lesson_ref,
                    )
                    resource = repository.create_resource(
                        actor=actor,
                        draft=ResourceDraft(
                            scope=scope, course_ref=course_ref, chapter_ref=chapter_ref, lesson_ref=lesson_ref,
                            title=display_title, original_digest=url_digest,
                            retention="private" if scope == "private" else "academic_ephemeral",
                            idempotency_key=key, request_digest=request_digest,
                        ),
                    )
                else:
                    resource = repository.get_resource_metadata(actor=actor, resource_id=resource_id)
                    if (resource.scope, resource.course_ref, resource.chapter_ref, resource.lesson_ref) != (
                        scope, course_ref, chapter_ref, lesson_ref,
                    ):
                        raise LibraryConflict("replacement version cannot change resource scope or catalog location")
                version = repository.stage_source_version(
                    index_profile=index_profile,
                    actor=actor, resource_id=resource.id, version_id=version_id,
                    idempotency_key=key, request_digest=request_digest,
                    draft=SourceVersionDraft(
                        original_relative_path=None, original_digest=None, source_name=url,
                        source_media_type="text/html", source_kind="url", source_url=url,
                    ),
                )
                job = repository.accept_index_job(
                    actor=actor, resource_id=resource.id, version_id=version.id,
                    correlation=_library_correlation(),
                )
        return LibraryJobAcceptance(job.id, resource.id, version.id, job.state)


    def retry_active_resource(self, *, actor: LibraryActor, resource_id: UUID) -> LibraryJobAcceptance:
        active = self.management.active_version(actor=actor, resource_id=resource_id)
        accepted = self.management.retry_index(
            actor=actor,
            resource_id=resource_id,
            version_id=active.id,
            correlation=_library_correlation(),
        )
        return LibraryJobAcceptance(
            job_id=accepted.job_id,
            resource_id=resource_id,
            version_id=accepted.version_id,
            status=accepted.status,
        )

    def approve_public_version(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID):
        return self.management.approve_public_version(
            actor=actor, resource_id=resource_id, version_id=version_id
        )


    def list_private_resources_page(self, *, actor: LibraryActor, course_ref: str, cursor, limit: int):
        page = self.management.list_private_resources_page(
            actor=actor, course_ref=course_ref, cursor=cursor, limit=limit
        )
        if not page.items:
            return page
        sizes = self._listed_original_sizes(page.items)
        return replace(
            page,
            items=tuple(
                replace(item, original_size_bytes=sizes.get(item.resource_id)) for item in page.items
            ),
        )

    def _listed_original_sizes(self, items) -> dict[UUID, int]:
        """Byte size of the stored original each listed file shows.

        The size is not a database column; the retained private original is
        the only record of it, written byte-for-byte from the upload (or the
        worker's web snapshot).  The listing has already authorized every
        item for this actor, so this reads nothing it did not return: one
        query for the DB-recorded original path of the version the listing
        names (the active one, else the latest, exactly as the listing picks
        ``source_name``), then one ``stat`` per item through the store's own
        path guard.  No content is read.  A version with no private original
        yet (a web source before its fetch) or a missing file answers
        ``None`` rather than a guess.
        """

        active_by_resource = {item.resource_id: item.active_version_id for item in items}
        with self._runtime.session_factory() as session:
            rows = session.execute(
                select(
                    RagLibraryVersion.resource_id,
                    RagLibraryVersion.id,
                    RagLibraryVersion.version_number,
                    RagLibraryVersion.original_retention,
                    RagLibraryVersion.original_relative_path,
                ).where(RagLibraryVersion.resource_id.in_(tuple(active_by_resource)))
            ).all()
        shown: dict[UUID, Any] = {}
        for row in rows:
            active_id = active_by_resource.get(row.resource_id)
            if active_id is not None:
                if row.id == active_id:
                    shown[row.resource_id] = row
                continue
            current = shown.get(row.resource_id)
            if current is None or row.version_number > current.version_number:
                shown[row.resource_id] = row
        sizes: dict[UUID, int] = {}
        for resource_id, row in shown.items():
            path = row.original_relative_path
            if row.original_retention != "private" or not isinstance(path, str) or not path.startswith("private/"):
                continue
            size = self._original_size(path)
            if size is not None:
                sizes[resource_id] = size
        return sizes

    def _original_size(self, relative_path: str) -> int | None:
        # ``LibraryOriginalStore`` exposes reads and writes but no size query,
        # so this resolves through its private path guard -- the same
        # traversal check every read and write uses -- rather than rebuilding
        # the root.  A public ``original_size`` on the store is the cleaner
        # home; until it exists, this is the only caller.
        try:
            size = self._runtime.original_store._resolve(relative_path).stat().st_size
        except (LibraryError, OSError):
            return None
        return size if size > 0 else None


    def job_status(self, *, actor: LibraryActor, job_id: UUID):
        return self.management.job_status(actor=actor, job_id=job_id)


    def request_resource_deletion(self, *, actor: LibraryActor, resource_id: UUID) -> tuple[LibraryJobAcceptance, ...]:
        jobs = self.management.request_resource_deletion(actor=actor, resource_id=resource_id)
        return tuple(
            LibraryJobAcceptance(
                job_id=job.id,
                resource_id=job.resource_id,
                version_id=job.version_id,
                status=job.state,
            )
            for job in jobs
        )


def library_error_http(error: Exception) -> HTTPException:
    """Map only durable library errors to safe route statuses."""

    if isinstance(error, LibraryAccessDenied):
        return HTTPException(status_code=403, detail="forbidden")
    if isinstance(error, LibraryNotFound):
        return HTTPException(status_code=404, detail="not_found")
    if isinstance(error, (LibraryConflict, BadRequest, RetirementOperationConflict)):
        return HTTPException(status_code=400 if isinstance(error, BadRequest) else 409, detail="library_conflict")
    if isinstance(error, LibraryError):
        return HTTPException(status_code=409, detail="library_conflict")
    if isinstance(error, DependencyUnavailable):
        return HTTPException(status_code=503, detail="library_unavailable")
    return HTTPException(status_code=503, detail="library_unavailable")


def _runtime(request: Request) -> IsolatedLibraryRuntime:
    runtime = getattr(request.app.state, "rag_library_runtime", None)
    if not isinstance(runtime, IsolatedLibraryRuntime):
        raise HTTPException(status_code=503, detail="library_not_configured")
    return runtime


def _validate_file(*, filename: str, content_type: str | None, content: bytes) -> str:
    if not isinstance(content, bytes) or not content:
        raise BadRequest("library file is empty")
    if len(content) > MAX_UPLOAD_BYTES:
        raise BadRequest("library file exceeds upload limit")
    safe_name = Path(filename).name
    suffix = Path(safe_name).suffix.lower()
    accepted = _SUPPORTED_FILES.get(suffix)
    normalized_type = (content_type or "").split(";", 1)[0].strip().lower()
    if not safe_name or safe_name != filename.replace("\\", "/").split("/")[-1] or accepted is None:
        raise BadRequest("library file type is unsupported")
    if normalized_type not in accepted:
        raise BadRequest("library media type is unsupported")
    if suffix == ".txt":
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise BadRequest("library text must be UTF-8") from error
        if b"\x00" in content:
            raise BadRequest("library text contains a NUL byte")
    elif suffix == ".pdf":
        if not content.startswith(b"%PDF-"):
            raise BadRequest("library PDF signature is invalid")
    elif suffix in {".docx", ".pptx"} and not zipfile.is_zipfile(BytesIO(content)):
        raise BadRequest("library Office Open XML container is invalid")
    elif suffix == ".ppt" and not content.startswith(_OLE_SIGNATURE):
        raise BadRequest("library PowerPoint 97-2003 signature is invalid")
    return normalized_type


def _validate_web_url(value: str) -> str:
    """Validate only stable URL syntax; DNS and fetching are worker-owned."""

    if not isinstance(value, str) or len(value) > 2_048 or not value.isascii():
        raise BadRequest("library web URL is invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise BadRequest("library web URL is invalid") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or (port is not None and port not in {80, 443})
        or parsed.fragment
    ):
        raise BadRequest("library web URL is invalid")
    return value


def _refuse_non_public_web_url(url: str) -> None:
    """Refuse a URL that is not public at submit time, reusing the one validator.

    ``scr.stores.documents.safe_web.validate_public_url`` is the system's only
    SSRF validator.  It is *called* here, never re-implemented: two validators
    that can disagree about what "public" means are how bypasses happen.  It
    refuses ``localhost``, credentialed URLs, and any host whose resolved
    addresses are not all ``ip.is_global`` -- loopback, RFC 1918 private,
    link-local (including the cloud metadata address), CGNAT, reserved and
    IPv4-mapped loopback alike, whether written as a literal or reached by a
    DNS name.

    This check is defence in depth and does NOT make the fetch-time check
    redundant.  DNS is resolved here at submit time and again by the worker
    when it fetches, which can be much later and can get a different answer:
    a name that resolves to a public address now can resolve to 127.0.0.1 or
    169.254.169.254 at fetch time (DNS rebinding, or a short-TTL record that
    changed after acceptance).  ``safe_web.load_public_webpage`` re-validates
    at fetch time and pins the connection to the addresses it resolved
    itself, so the fetch-time check is the authoritative one.  Never remove it
    as a duplicate of this one.

    The refusal is a fixed message: it never echoes the URL or the
    validator's reason.  A *temporary* resolver failure (``EAI_AGAIN``) says
    nothing about the URL, so it is a 503 rather than a 4xx refusal.
    """

    try:
        validate_public_url(url)
    except SafeWebFetchError as error:
        cause = error.__cause__
        if isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_AGAIN:
            raise DependencyUnavailable("library web URL could not be checked") from None
        raise BadRequest("library web URL is not allowed") from None


def _title(value: str | None, filename: str) -> str:
    title = value.strip() if isinstance(value, str) else Path(filename).stem.strip()
    if not title or len(title) > 512:
        raise BadRequest("library title is invalid")
    return title


def _idempotency_key(value: str) -> str:
    """Return a bounded opaque key that arrived in the signed multipart body."""

    if (
        not isinstance(value, str)
        or not value.isascii()
        or not 16 <= len(value) <= 128
        or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._~" for character in value)
    ):
        raise BadRequest("library idempotency_key is invalid")
    return value


def _request_digest(
    *,
    actor: LibraryActor,
    scope: str,
    course_ref: str,
    chapter_ref: str | None,
    resource_id: UUID | None,
    title: str,
    filename: str,
    media_type: str,
    original_digest: str,
    lesson_ref: str | None = None,
) -> str:
    """Bind one idempotency key to its exact actor, target, metadata, and bytes.

    ``lesson_ref`` is bound only when present, so every digest computed
    before it existed (an in-flight retry) is unchanged.
    """

    lesson = {"lesson_ref": lesson_ref} if lesson_ref is not None else {}
    canonical = json.dumps(
        {
            **lesson,
            "actor": actor.owner_user_id,
            "scope": scope,
            "course_ref": course_ref,
            "chapter_ref": chapter_ref,
            "resource_id": str(resource_id) if resource_id is not None else None,
            "title": title,
            "filename": filename,
            "media_type": media_type,
            "original_digest": original_digest,
        },
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return sha256(canonical).hexdigest()


def _validate_chapter(
    session: Any, *, scope: str, course_ref: str, chapter_ref: str | None, lesson_ref: str | None = None,
) -> None:
    """Bind a staged resource to the imported course/chapter tree before I/O.

    In an LMS course every public source is lesson-bound (the live lesson
    check, ``scr/shared/lms_access.py``), so a public upload there must name
    one of the chapter's lessons; without it the file would be indexed but
    never searched.  The lesson's placement itself is checked by the core
    (``LibraryRepository._require_lesson_placement``).
    """

    if scope == "public" and not chapter_ref:
        raise BadRequest("public library resources require a chapter_ref")
    if scope == "public" and is_lms_course_ref(course_ref) and not lesson_ref:
        raise BadRequest("public library resources in an LMS course require a lesson_ref")
    if lesson_ref is not None and scope != "public":
        raise BadRequest("only public library resources take a lesson_ref")
    if chapter_ref is None:
        return
    node = session.scalar(
        select(RagLibraryNode).where(RagLibraryNode.local_alias == chapter_ref)
    )
    if node is None or node.kind != "chapter" or node.course_ref != course_ref:
        raise LibraryConflict("library chapter is not part of the verified course")


def _library_correlation() -> LibraryCorrelation:
    """Copy only server-established ambient lineage into a durable job."""

    context = current_correlation_context()
    return LibraryCorrelation(
        request_id=context.get("request_id"),
        trace_id=context.get("trace_id"),
        traceparent=context.get("traceparent"),
    )

# -- student files (2026-11-03): the one use case every channel calls -------------
#
# A student file is a *private* resource in one course: ``stage_file`` above
# checks and queues it, the worker indexes it once, and whole-course questions
# search it for its owner only.  ``/v1/data/*``, the mobile API and (later)
# Raven file messages call ``StudentFiles`` so ``scope="private"``, the status
# vocabulary and the page cursor are fixed once.  The caller resolves the
# actor (``resolve_library_actor_for_owner``).


#: ``core._private_resource_state`` -> the channel vocabulary.
_STATUS_BY_STATE: dict[str, StudentFileStatus] = {
    "pending": "processing",
    "processing": "processing",
    "active": "ready",
    "failed": "failed",
    "deletion_pending": "deleting",
    "deleted": "deleting",
}


class StudentFileCursorInvalid(ValueError):
    """A page cursor that this module did not write."""


def student_file_status(state: str) -> StudentFileStatus:
    """The student-facing status of a private resource state (unknown states read as processing)."""

    return _STATUS_BY_STATE.get(state, "processing")


def student_file_media_type(filename: str) -> str | None:
    """The media type the library takes for a file name's suffix (W6: a Raven file has no upload type)."""

    accepted = _SUPPORTED_FILES.get(Path(filename).suffix.lower())
    return accepted[0] if accepted else None


class StudentFiles:
    """Stage, page and delete one student's private files over the library runtime."""

    def __init__(self, runtime: IsolatedLibraryRuntime) -> None:
        self._runtime = runtime
        self._library = LibraryApiService(runtime)

    def state_by_key(self, *, actor: LibraryActor, idempotency_key: str) -> StudentFileState | None:
        """The state of the private file this student staged under ``idempotency_key``; ``None`` when none.

        W6 (2026-11-05): a channel that staged a file under a deterministic
        key (Raven: ``raven-<message id>``) learns from it whether the file is
        already in the library, so it never downloads the same file twice, and
        whether its newest index job finished.  The read itself is the
        library's (``LibraryManagementService.student_file_state_by_key``),
        which the waiting answer (B9) shares; only the actor's own file is read.
        """

        return LibraryManagementService(self._runtime.session_factory).student_file_state_by_key(
            actor=actor, idempotency_key=_idempotency_key(idempotency_key),
        )

    @staticmethod
    def validate(*, filename: str, content_type: str | None, content: bytes) -> str:
        """The file checks ``stage`` runs first (type, size, name, signature), with no write; the media type.

        Plan 1.3 (2026-11-10): a batch upload checks every file before it
        stages any, so one refused file leaves nothing staged.  It raises the
        same ``BadRequest`` as ``stage``.
        """

        return _validate_file(filename=filename, content_type=content_type, content=content)

    def stage(
        self,
        *,
        actor: LibraryActor,
        course_ref: str,
        filename: str,
        content_type: str | None,
        content: bytes,
        idempotency_key: str,
        chapter_ref: str | None = None,
        title: str | None = None,
        replace_file_id: UUID | None = None,
    ) -> LibraryJobAcceptance:
        """Stage one private file; ``replace_file_id`` (B11) names the student's own file it replaces.

        A replacement is explicit only (decision D6): it stages a new version
        of that file, which takes its place once indexed -- the old version
        answers until then, and its vectors and original are then cleaned up.
        A file is never replaced because a new one has the same name.
        """
        return self._library.stage_file(
            actor=actor,
            scope="private",
            course_ref=course_ref,
            chapter_ref=chapter_ref,
            title=title,
            filename=filename,
            content_type=content_type,
            content=content,
            idempotency_key=idempotency_key,
            resource_id=replace_file_id,
        )

    def page(
        self, *, actor: LibraryActor, course_ref: str, cursor: tuple[datetime, UUID] | None, limit: int
    ) -> LibraryPrivateResourcePage:
        return self._library.list_private_resources_page(actor=actor, course_ref=course_ref, cursor=cursor, limit=limit)

    def delete(self, *, actor: LibraryActor, file_id: UUID) -> tuple[LibraryJobAcceptance, ...]:
        return self._library.request_resource_deletion(actor=actor, resource_id=file_id)


def _file_cursor_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def encode_file_cursor(cursor: tuple[datetime, UUID]) -> str:
    created_at, resource_id = cursor
    payload = json.dumps(
        {"created_at": _file_cursor_utc(created_at).isoformat(), "resource_id": str(resource_id)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def decode_file_cursor(value: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        data = json.loads(raw.decode("utf-8"))
        if set(data) != {"created_at", "resource_id"}:
            raise ValueError
        created_at = datetime.fromisoformat(data["created_at"])
        resource_id = UUID(data["resource_id"])
        if created_at.tzinfo is None:
            raise ValueError
        return (_file_cursor_utc(created_at), resource_id)
    except (TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise StudentFileCursorInvalid("file cursor is invalid") from error
