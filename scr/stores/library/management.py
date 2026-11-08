"""Short-transaction application operations for the durable RAG library.

HTTP adapters call this service only after constructing a trusted
:class:`LibraryActor`.  It deliberately has no request, browser, or embedding
concerns: source staging/indexing belongs to the API adapter and worker.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import os
from uuid import UUID, uuid4

from scr.shared.lms_access import native_lms_name
from scr.shared.student_file import StudentFileStatus

from sqlalchemy import and_, false, or_, select
from sqlalchemy.orm import Session, aliased

from scr.DB.models.rag_library import (
    RagLibraryJob, RagLibraryNode, RagLibraryResource, RagLibraryResourceKeyAlias, RagLibraryVersion,
)
from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection

from .audit_log import queue_library_audit
from .contracts import (
    INDEX_PROFILE,
    StoredIndexProfile,
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    LibraryCorrelation,
    LibraryNotFound,
    LibraryVersionPreview,
    SearchLease,
    LMS_SOURCE_SYSTEM,
    canonical_lms_course_ref,
    is_lms_course_ref,
)
from .core import LibraryRepository, SearchCaptureChunkProvenance, private_epoch_filter


@dataclass(frozen=True, slots=True)
class StudentFileState:
    """Where one staged private file stands (W6): its status and, when failed, the job's code."""

    status: StudentFileStatus
    failure_code: str | None = None
    #: The private resource the key staged (B9: a question waiting for its
    #: file adds this id to its selection once the file is ready).
    resource_id: UUID | None = None


#: Library job states as the student's file status (``rag_library_jobs.state``).
_STUDENT_FILE_STATUS_BY_JOB_STATE: dict[str, StudentFileStatus] = {
    "pending": "processing",
    "processing": "processing",
    "completed": "ready",
    "failed": "failed",
    "cancelled": "failed",
}


@dataclass(frozen=True, slots=True)
class LibrarySearchCandidate:
    """An access-checked active version with a short deletion-prevention lease."""

    resource_id: UUID
    version_id: UUID
    course_ref: str
    chapter_ref: str | None
    scope: str
    lease: SearchLease
    # The active version, rather than the client, selects the physical index
    # policy.  Search backends must reject an unknown value instead of mapping
    # a route parameter to a collection.
    index_profile: StoredIndexProfile = INDEX_PROFILE
    chapter_title: str | None = None
    native_lms_course_id: str | None = None
    native_lms_lesson_id: str | None = None


#: The bounds of one ``NativeLibrarySelection`` (``scr/DB/schemas/native_library.py``
#: ``_MAX_SELECTION_COURSES`` / ``_MAX_SELECTION_ITEMS``), restated so a whole-
#: course plan is refused before it is built rather than by the validator.
#: ``test_management_selectable_courses.py`` pins them equal.
WHOLE_COURSE_MAX_COURSE_REFS = 8
WHOLE_COURSE_MAX_CHAPTERS = 50


@dataclass(frozen=True, slots=True)
class SelectableLesson:
    """One LMS lesson of a selectable course (the mobile lesson list, 2026-11-04).

    ``lesson`` is the LMS ``Course Lesson`` name -- the value a selection
    names; ``lesson_number`` its LMS ``idx``; ``has_material`` whether a
    search can return anything from it yet.
    """

    lesson: str
    title: str
    lesson_number: int | None
    has_material: bool
    #: The library alias of the lesson (``lms:lesson:...``), what a native
    #: selection names (2026-11-05, Raven ``/درس``).  Not part of equality.
    ref: str = field(default="", compare=False)


@dataclass(frozen=True, slots=True)
class SelectableChapter:
    chapter: str
    title: str
    chapter_number: int | None
    lessons: tuple[SelectableLesson, ...]


@dataclass(frozen=True, slots=True)
class SelectableCourse:
    """One line of the course menu a student picks from (M13 T15).

    ``ref`` is the menu key: the LMS course key (``lms_course_ref``) when the
    catalogue links the course to one, otherwise its own ``course_ref``.  One
    LMS course listed by several programmes is therefore one line.
    ``course_refs`` are the authorized course references behind it that hold
    retrievable content; choosing the line selects every chapter of each.
    """

    ref: str
    title: str
    course_refs: tuple[str, ...]
    chapter_count: int
    #: The LMS Course ``name`` the line stands for (the mobile ``course``);
    #: ``None`` for a course the LMS does not hold.  Not part of equality.
    lms_course: str | None = field(default=None, compare=False)


@dataclass(frozen=True, slots=True)
class WholeCourseSelectionPlan:
    """Which chosen menu keys still resolve, and the selection they expand to."""

    kept: tuple[SelectableCourse, ...]
    dropped_refs: tuple[str, ...]
    course_selections: tuple[NativeLibraryCourseSelection, ...]
    over_limit: bool


#: The longest book menu (M13 T20); also the most books one selection takes,
#: since each chosen book is one of a native selection's fifty source entries.
MAX_SELECTABLE_BOOKS = 50


@dataclass(frozen=True, slots=True)
class SelectableBook:
    """One line of the book menu a student picks from (M13 T20).

    A *book* is a public resource a search can return (published, in a
    chapter, its active version's index verified for its text).  ``ref`` is
    its resource id; ``course_key`` is the course-menu key it was listed
    under (its ``course_ref`` in a plan), and ``course_ref`` the authorized
    course it belongs to.
    """

    ref: str
    title: str
    course_key: str
    course_ref: str
    course_title: str


@dataclass(frozen=True, slots=True)
class BookSelectionPlan:
    """Which chosen books still resolve, and the selection they expand to."""

    kept: tuple[SelectableBook, ...]
    dropped_refs: tuple[str, ...]
    course_selections: tuple[NativeLibraryCourseSelection, ...]
    over_limit: bool


@dataclass(frozen=True, slots=True)
class LibraryReindexAcceptance:
    """A replacement version and its pending immutable reindex job."""

    version_id: UUID
    job_id: UUID
    status: str


SEARCH_MAX_RESOURCES_ENV = "RAVEN_LIBRARY_SEARCH_MAX_RESOURCES"
CATALOG_MAX_COURSES_ENV = "RAVEN_LIBRARY_CATALOG_MAX_COURSES"
SEARCH_MAX_RESOURCES_RANGE = (1, 5_000)
CATALOG_MAX_COURSES_RANGE = (1, 500)


@dataclass(frozen=True, slots=True)
class LibraryManagementSettings:
    """Bounds of the library's read paths (B1, release 2026-11-08).

    ``search_max_resources`` -- how many resources one search selection may
    lease (was a fixed 100; a 1,200-file LMS course refused every question).
    ``catalog_max_courses`` -- how many courses one catalogue listing reads.
    """

    search_max_resources: int = 1_000
    catalog_max_courses: int = 100

    def __post_init__(self) -> None:
        for name, value, (low, high) in (
            (SEARCH_MAX_RESOURCES_ENV, self.search_max_resources, SEARCH_MAX_RESOURCES_RANGE),
            (CATALOG_MAX_COURSES_ENV, self.catalog_max_courses, CATALOG_MAX_COURSES_RANGE),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise ValueError(f"{name} must be an integer {low}..{high}")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LibraryManagementSettings":
        env = os.environ if environ is None else environ
        defaults = cls()

        def integer(name: str, default: int) -> int:
            raw = (env.get(name) or "").strip()
            try:
                return int(raw) if raw else default
            except ValueError:
                raise ValueError(f"{name} must be an integer") from None

        return cls(
            search_max_resources=integer(SEARCH_MAX_RESOURCES_ENV, defaults.search_max_resources),
            catalog_max_courses=integer(CATALOG_MAX_COURSES_ENV, defaults.catalog_max_courses),
        )


class LibraryManagementService:
    """Compose guarded repository operations in short read/write transactions."""

    def __init__(
        self, session_factory: Callable[[], Session], settings: LibraryManagementSettings | None = None,
    ) -> None:
        self._session_factory = session_factory
        # A composition root passes the settings it read once; a caller that
        # does not reads the same environment variables here.
        self._settings = settings if settings is not None else LibraryManagementSettings.from_environment()

    def list_tree(
        self, *, actor: LibraryActor, course_ref: str, parent_alias: str | None = None
    ) -> list[RagLibraryNode]:
        def read(repository: LibraryRepository, session: Session) -> list[RagLibraryNode]:
            nodes = repository.list_nodes(actor=actor, course_ref=course_ref, parent_alias=parent_alias)
            if parent_alias is not None:
                return nodes
            # Course-scoped descendants alone omit program/year/semester
            # ancestors because those catalog nodes intentionally have no
            # course_ref.  Include the verified course path for a usable tree.
            by_id = {node.id: node for node in nodes}
            course_nodes = [node for node in nodes if node.kind == "course"]
            for course in course_nodes:
                parent_id = course.parent_id
                while parent_id is not None and parent_id not in by_id:
                    parent = session.scalar(select(RagLibraryNode).where(RagLibraryNode.id == parent_id))
                    if parent is None:
                        raise LibraryConflict("academic tree parent is unavailable")
                    by_id[parent.id] = parent
                    parent_id = parent.parent_id
            return _parent_first_nodes(by_id.values())

        return self._read(read)

    def list_tree_for_actor(self, *, actor: LibraryActor, max_courses: int | None = None) -> list[RagLibraryNode]:
        """List only the actor's known course trees without guessing opaque refs.

        ``max_courses`` defaults to ``RAVEN_LIBRARY_CATALOG_MAX_COURSES``.
        """

        limit = self._settings.catalog_max_courses if max_courses is None else max_courses
        refs = tuple(sorted(actor.allowed_course_refs))
        if len(refs) > limit:
            raise LibraryConflict("library catalog selection is too large", code="catalog_too_large")
        nodes: dict[UUID, RagLibraryNode] = {}
        for course_ref in refs:
            for node in self.list_tree(actor=actor, course_ref=course_ref):
                nodes[node.id] = node
        return _parent_first_nodes(nodes.values())

    def create_chapter(
        self, *, actor: LibraryActor, course_ref: str, parent_alias: str, title: str
    ) -> RagLibraryNode:
        """Create a local chapter beneath a verified course/catalog parent."""

        def write(repository: LibraryRepository, session: Session) -> RagLibraryNode:
            self._require_moderator(actor)
            _text(course_ref, "course reference", 255)
            _text(parent_alias, "parent alias", 255)
            _text(title, "chapter title", 512)
            if not actor.permits_course(course_ref):
                raise LibraryAccessDenied("course access is not verified")
            parent = session.scalar(
                select(RagLibraryNode)
                .where(RagLibraryNode.local_alias == parent_alias)
                .with_for_update()
            )
            if parent is None or parent.course_ref != course_ref or parent.kind != "course":
                raise LibraryNotFound("academic chapter parent is unavailable")
            node = RagLibraryNode(
                source_system="local",
                source_id=str(uuid4()),
                source_context=course_ref,
                local_alias=f"chapter:{uuid4()}",
                kind="chapter",
                title=title.strip(),
                parent_id=parent.id,
                course_ref=course_ref,
                study_level=parent.study_level,
                semester_ref=parent.semester_ref,
            )
            session.add(node)
            session.flush()
            _audit(session, actor=actor, node_id=node.id, action="local_chapter_created")
            return node

        return self._write(write)

    def rename_node_display(
        self, *, actor: LibraryActor, node_id: UUID, title: str
    ) -> RagLibraryNode:
        """Set a local display override without changing imported identity/title."""

        def write(repository: LibraryRepository, session: Session) -> RagLibraryNode:
            self._require_moderator(actor)
            _text(title, "display title", 512)
            node = session.scalar(
                select(RagLibraryNode).where(RagLibraryNode.id == node_id).with_for_update()
            )
            if node is None:
                raise LibraryNotFound("academic node is unavailable")
            node.display_title = title.strip()
            session.flush()
            _audit(session, actor=actor, node_id=node.id, action="local_display_renamed")
            return node

        return self._write(write)

    def delete_empty_local_chapter(self, *, actor: LibraryActor, node_id: UUID) -> None:
        """Delete only an unreferenced local chapter; imported structure is immutable."""

        def write(repository: LibraryRepository, session: Session) -> None:
            self._require_moderator(actor)
            node = session.scalar(
                select(RagLibraryNode).where(RagLibraryNode.id == node_id).with_for_update()
            )
            if node is None:
                raise LibraryNotFound("academic chapter is unavailable")
            if node.source_system != "local" or node.kind != "chapter":
                raise LibraryConflict("only an empty local chapter can be deleted")
            child = session.scalar(
                select(RagLibraryNode.id).where(RagLibraryNode.parent_id == node.id).limit(1)
            )
            resource = session.scalar(
                select(RagLibraryResource.id)
                .where(
                    RagLibraryResource.course_ref == node.course_ref,
                    RagLibraryResource.chapter_ref == node.local_alias,
                )
                .limit(1)
            )
            if child is not None or resource is not None:
                raise LibraryConflict("local chapter is not empty")
            _audit(session, actor=actor, node_id=node.id, action="local_chapter_deleted")
            session.delete(node)

        self._write(write)

    def list_resources(
        self, *, actor: LibraryActor, course_ref: str, scope: str | None = None
    ) -> list[RagLibraryResource]:
        return self._read(lambda repository, _session: repository.list_resources(
            actor=actor, course_ref=course_ref, scope=scope
        ))

    def list_private_resources_page(self, *, actor: LibraryActor, course_ref: str, cursor, limit: int):
        """Return the core-owned, owner/course-scoped keyset private-file page."""

        return self._read(lambda repository, _session: repository.list_private_resources_page(
            actor=actor, course_ref=course_ref, cursor=cursor, limit=limit
        ))

    def job_status(self, *, actor: LibraryActor, job_id: UUID):
        """Read a job only through core actor authorization."""

        return self._read(lambda repository, _session: repository.get_job(
            actor=actor, job_id=job_id
        ))

    def version_preview(
        self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID, limit: int = 4_000
    ) -> LibraryVersionPreview:
        return self._read(lambda repository, _session: repository.get_version_preview(
            actor=actor, resource_id=resource_id, version_id=version_id, limit=limit
        ))

    def get_resource_metadata(self, *, actor: LibraryActor, resource_id: UUID) -> RagLibraryResource:
        """Read the resource after a version operation without conflating its DTO."""

        return self._read(lambda repository, _session: repository.get_resource_metadata(
            actor=actor, resource_id=resource_id
        ))

    def active_version(self, *, actor: LibraryActor, resource_id: UUID):
        return self._read(lambda repository, _session: repository.get_active_version(
            actor=actor, resource_id=resource_id
        ))

    def list_versions(self, *, actor: LibraryActor, resource_id: UUID):
        return self._read(lambda repository, _session: repository.list_resource_versions(
            actor=actor, resource_id=resource_id
        ))

    def approve_public_version(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID):
        return self._write(lambda repository, _session: repository.activate_version(
            actor=actor, resource_id=resource_id, version_id=version_id
        ))

    def unpublish_public_resource(self, *, actor: LibraryActor, resource_id: UUID) -> RagLibraryResource:
        return self._write(lambda repository, _session: repository.unpublish_resource(
            actor=actor, resource_id=resource_id
        ))

    def request_resource_deletion(self, *, actor: LibraryActor, resource_id: UUID):
        """Withdraw a resource and return only its durable cleanup jobs."""

        return self._write(lambda repository, _session: repository.request_resource_deletion(
            actor=actor, resource_id=resource_id
        ))

    def retry_index(
        self,
        *,
        actor: LibraryActor,
        resource_id: UUID,
        version_id: UUID,
        max_attempts: int = 3,
        correlation: LibraryCorrelation | None = None,
    ) -> LibraryReindexAcceptance:
        """Stage a new immutable reindex version; never mutate an active one."""

        def write(repository: LibraryRepository, session: Session) -> LibraryReindexAcceptance:
            version = repository.stage_reindex_version(
                actor=actor,
                resource_id=resource_id,
                source_version_id=version_id,
                # One profile (D1): a reindex, even of a historical dense-v1
                # version, is staged as hybrid-v1 from the retained text.
                index_profile=INDEX_PROFILE,
            )
            job = repository.accept_index_job(
                actor=actor,
                resource_id=resource_id,
                version_id=version.id,
                max_attempts=max_attempts,
                correlation=correlation,
            )
            return LibraryReindexAcceptance(version.id, job.id, job.state)

        return self._write(write)

    def validate_native_raven_selection(
        self,
        *,
        actor: LibraryActor,
        course_ref: str,
        chapter_refs: tuple[str, ...] | list[str],
        private_resource_ids: tuple[UUID, ...] | list[UUID],
        images=(),
        public_resource_ids: tuple[UUID, ...] | list[UUID] = (),
        lesson_refs: tuple[str, ...] | list[str] = (),
    ) -> NativeLibrarySelection:
        """Resolve bridge IDs into a durable, actor-authorized source snapshot.

        Empty source lists are deliberate.  They preserve the selected course
        without broadening retrieval to every course resource.

        ``public_resource_ids`` (M13 T20) are books chosen by id.  Each must be
        a public resource of this course -- which the actor is enrolled in --
        that is published and whose active version's index is verified.  A
        selection naming any of them is a v2 snapshot (the v1 shape has no
        field for them).
        """

        def read(repository: LibraryRepository, session: Session) -> NativeLibrarySelection:
            if not actor.permits_course(course_ref):
                raise LibraryAccessDenied("selected library course is unavailable")
            aliases = tuple(chapter_refs)
            lessons = _authorized_lesson_aliases(session, actor=actor, course_ref=course_ref,
                lesson_refs=tuple(lesson_refs), chapter_refs=aliases)
            resource_ids = tuple(private_resource_ids)
            if aliases:
                chapters = list(session.scalars(
                    select(RagLibraryNode).where(
                        RagLibraryNode.local_alias.in_(aliases),
                        RagLibraryNode.course_ref == course_ref,
                        RagLibraryNode.kind == "chapter",
                    )
                ))
                if {chapter.local_alias for chapter in chapters} != set(aliases):
                    raise LibraryAccessDenied("selected library chapter is unavailable")
            for resource_id in resource_ids:
                try:
                    resource = repository.get_resource_metadata(actor=actor, resource_id=resource_id)
                    if resource.scope != "private" or resource.course_ref != course_ref:
                        raise LibraryAccessDenied("selected private resource is unavailable")
                    repository.get_active_version(actor=actor, resource_id=resource_id)
                except (LibraryAccessDenied, LibraryNotFound):
                    raise LibraryAccessDenied("selected private resource is unavailable") from None
            books = tuple(public_resource_ids)
            if books:
                retrievable = set(session.scalars(
                    select(RagLibraryResource.id)
                    .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
                    .where(
                        RagLibraryResource.id.in_(books),
                        RagLibraryResource.course_ref == course_ref,
                        *_retrievable_public_resource_filters(),
                    )
                ))
                if retrievable != set(books):
                    raise LibraryAccessDenied("selected library book is unavailable")
            if books or lessons:
                return NativeLibrarySelection.from_course_selections(
                    course_selections=(NativeLibraryCourseSelection.from_values(
                        course_ref=course_ref, chapter_refs=aliases,
                        private_resource_ids=resource_ids, public_resource_ids=books, lesson_refs=tuple(lessons),
                    ),),
                    images=images,
                )
            return NativeLibrarySelection.from_values(
                course_ref=course_ref,
                chapter_refs=aliases,
                private_resource_ids=resource_ids,
                images=images,
            )

        return self._read(read)

    def validate_native_raven_multi_selection(
        self, *, actor: LibraryActor, course_selections: tuple[NativeLibraryCourseSelection, ...], images=(),
    ) -> NativeLibrarySelection:
        """Authorize every v2 course entry before one immutable snapshot exists."""
        validated: list[NativeLibraryCourseSelection] = []
        for entry in course_selections:
            # Reuse the single-course authorization path.  It validates the
            # actor grant, catalog chapters, private ownership, and activity
            # of each private version independently.
            single = self.validate_native_raven_selection(
                actor=actor, course_ref=entry.course_ref, chapter_refs=entry.chapter_refs, lesson_refs=entry.lesson_refs,
                private_resource_ids=tuple(UUID(value) for value in entry.private_resource_ids),
                public_resource_ids=tuple(UUID(value) for value in entry.public_resource_ids),
            )
            validated.extend(single.course_entries)
        return NativeLibrarySelection.from_course_selections(course_selections=tuple(validated), images=images)

    def list_selectable_courses(self, *, actor: LibraryActor) -> tuple[SelectableCourse, ...]:
        """The courses this student may pick: enrolled and with indexed content.

        A course qualifies when its ``course_ref`` is in
        ``actor.allowed_course_refs`` and at least one *public* resource of it
        is ``published``, sits in a chapter, and has an active version whose
        index was verified for exactly its text -- or the actor *owns* a ready
        private file in it (``_owned_ready_private_resource_filters``); another
        student's private file never makes a course selectable.  Course nodes are grouped by
        their LMS course key (decision ق-W), so a course several programmes
        list appears once.  Ordered by title, then key.
        """

        def read(repository: LibraryRepository, session: Session) -> tuple[SelectableCourse, ...]:
            return _selectable_courses(session, actor=actor)

        return self._read(read)

    def list_course_lessons(
        self, *, actor: LibraryActor, course_key: str,
    ) -> tuple[SelectableChapter, ...] | None:
        """The LMS chapters and lessons of one course this student may pick, in LMS order.

        ``None`` when ``course_key`` is not one of the actor's selectable
        courses (``list_selectable_courses``): an unenrolled or empty course
        lists nothing, the same rule as the course menu.
        """

        def read(repository: LibraryRepository, session: Session) -> tuple[SelectableChapter, ...] | None:
            return _course_lessons(session, actor=actor, course_key=course_key)

        return self._read(read)

    def plan_whole_course_selection(
        self, *, actor: LibraryActor, course_keys: tuple[str, ...],
    ) -> WholeCourseSelectionPlan:
        """Expand chosen menu keys to whole-course selections, in one read.

        A key that is no longer selectable (enrolment ended, content withdrawn)
        is reported in ``dropped_refs`` and contributes nothing.  ``over_limit``
        is set, and no selection is built, when the kept courses exceed the
        eight-course or fifty-chapter bound of one native selection.

        Each course entry also names the actor's *own* ready private files in
        that course (``_owned_ready_private_resource_ids``): a whole-course
        question searches the student's uploads alongside the library, and
        never another user's.  They share the fifty-entry bound with the
        chapters; past it the newest files are kept.  The caller still
        authorizes the result with :meth:`validate_native_raven_multi_selection`,
        which re-checks each private file's owner, course and active version.
        """

        if not isinstance(course_keys, tuple) or not all(isinstance(value, str) for value in course_keys):
            raise LibraryConflict("course keys are invalid")

        def read(repository: LibraryRepository, session: Session) -> WholeCourseSelectionPlan:
            offered = {course.ref: course for course in _selectable_courses(session, actor=actor)}
            kept = tuple(offered[key] for key in dict.fromkeys(course_keys) if key in offered)
            dropped = tuple(key for key in dict.fromkeys(course_keys) if key not in offered)
            refs = tuple(dict.fromkeys(ref for course in kept for ref in course.course_refs))
            chapters = _course_chapter_aliases(session, course_refs=refs)
            chapter_total = sum(len(chapters.get(ref, ())) for ref in refs)
            if len(refs) > WHOLE_COURSE_MAX_COURSE_REFS or chapter_total > WHOLE_COURSE_MAX_CHAPTERS:
                return WholeCourseSelectionPlan(kept, dropped, (), True)
            # The student's own ready files in these courses fill what the
            # chapters leave of the one-selection bound, newest first.
            private = _owned_ready_private_resource_ids(
                session, actor=actor, course_refs=refs, limit=WHOLE_COURSE_MAX_CHAPTERS - chapter_total,
            )
            selections = tuple(
                NativeLibraryCourseSelection.from_values(
                    course_ref=ref, chapter_refs=chapters.get(ref, ()), private_resource_ids=private.get(ref, ()),
                )
                for ref in refs if chapters.get(ref) or private.get(ref)
            )
            return WholeCourseSelectionPlan(kept, dropped, selections, False)

        return self._read(read)

    def course_menu_titles(self, *, course_keys: tuple[str, ...]) -> dict[str, str]:
        """The menu title of each course-menu key, whether or not it is offered now.

        Display only, never an authorization input: a course chosen by the LMS
        button carries no menu snapshot, so when it later leaves the student's
        menu (enrolment ended, content withdrawn) the reply still names it
        (T17 §9-ز).  Named the way :meth:`list_selectable_courses` names a
        line, over every course node grouped under the key (their LMS key, else
        their own ``course_ref``) rather than only those with content: the one
        whose ``course_ref`` is the key, else the first by ``course_ref`` and
        ``id``.  A key no course node carries is absent.  At most
        ``WHOLE_COURSE_MAX_COURSE_REFS`` keys.
        """

        if (
            not isinstance(course_keys, tuple)
            or not all(isinstance(value, str) and value for value in course_keys)
            or len(course_keys) > WHOLE_COURSE_MAX_COURSE_REFS
        ):
            raise LibraryConflict("course keys are invalid")
        keys = tuple(dict.fromkeys(course_keys))
        if not keys:
            return {}

        def read(repository: LibraryRepository, session: Session) -> dict[str, str]:
            nodes = session.scalars(
                select(RagLibraryNode)
                .where(
                    RagLibraryNode.kind == "course",
                    or_(RagLibraryNode.course_ref.in_(keys), RagLibraryNode.lms_course_ref.in_(keys)),
                )
                .order_by(RagLibraryNode.course_ref, RagLibraryNode.id)
            )
            groups: dict[str, list[RagLibraryNode]] = {}
            for node in nodes:
                group = node.lms_course_ref or node.course_ref
                if group in keys:
                    groups.setdefault(group, []).append(node)
            titles: dict[str, str] = {}
            for key, members in groups.items():
                named = next((node for node in members if node.course_ref == key), members[0])
                titles[key] = named.display_title or named.title
            return titles

        return self._read(read)

    def list_selectable_books(
        self, *, actor: LibraryActor, course_keys: tuple[str, ...],
    ) -> tuple[SelectableBook, ...]:
        """The books of the chosen course-menu keys a student may pick (M13 T20).

        Only keys this actor is offered now (``list_selectable_courses``)
        contribute; within them, every public resource a search can return.
        Ordered by course title, then book title, then id; at most
        ``MAX_SELECTABLE_BOOKS``.
        """

        if not isinstance(course_keys, tuple) or not all(isinstance(value, str) for value in course_keys):
            raise LibraryConflict("course keys are invalid")

        def read(repository: LibraryRepository, session: Session) -> tuple[SelectableBook, ...]:
            return _selectable_books(session, actor=actor, course_keys=course_keys)

        return self._read(read)

    def plan_book_selection(
        self, *, actor: LibraryActor, book_refs: tuple[str, ...],
    ) -> BookSelectionPlan:
        """Group chosen books by course, in one read (M13 T20).

        A book that is no longer retrievable, or whose course this actor is no
        longer enrolled in, is reported in ``dropped_refs`` and contributes
        nothing.  ``over_limit`` is set, and no selection is built, past eight
        courses or fifty books.  The caller still authorizes the result with
        :meth:`validate_native_raven_multi_selection`.
        """

        if not isinstance(book_refs, tuple) or not all(isinstance(value, str) for value in book_refs):
            raise LibraryConflict("book references are invalid")

        def read(repository: LibraryRepository, session: Session) -> BookSelectionPlan:
            return _plan_book_selection(session, actor=actor, book_refs=book_refs)

        return self._read(read)

    def acquire_search_candidates(
        self, *, actor: LibraryActor, course_ref: str, holder: str,
        chapter_refs: frozenset[str], private_resource_ids: frozenset[UUID],
        lease_seconds: int = 180, public_resource_ids: frozenset[UUID] = frozenset(),
        lesson_refs: frozenset[str] = frozenset(),
    ) -> list[LibrarySearchCandidate]:
        """Acquire authoritative search leases, revalidating every selected resource."""
        return self._search_candidates(actor=actor, course_ref=course_ref, holder=holder,
            chapter_refs=chapter_refs, private_resource_ids=private_resource_ids,
            lease_seconds=lease_seconds, public_resource_ids=public_resource_ids, lesson_refs=lesson_refs)

    def has_search_candidates(
        self, *, actor: LibraryActor, course_ref: str, chapter_refs: frozenset[str],
        private_resource_ids: frozenset[UUID], public_resource_ids: frozenset[UUID] = frozenset(),
        lesson_refs: frozenset[str] = frozenset(),
    ) -> bool:
        """Metadata observation only, never a grant or substitute for search leases."""
        return bool(self._search_candidates(actor=actor, course_ref=course_ref,
            chapter_refs=chapter_refs, private_resource_ids=private_resource_ids,
            public_resource_ids=public_resource_ids, lesson_refs=lesson_refs,
            holder="metadata-preflight", inspect_only=True))

    def _search_candidates(
        self,
        *,
        actor: LibraryActor,
        course_ref: str,
        holder: str,
        chapter_refs: frozenset[str],
        private_resource_ids: frozenset[UUID],
        lease_seconds: int = 180,
        inspect_only: bool = False,
        public_resource_ids: frozenset[UUID] = frozenset(),
        lesson_refs: frozenset[str] = frozenset(),
    ) -> list[LibrarySearchCandidate] | bool:
        """Return only active, actor-readable candidates under short leases.

        The caller may pass these opaque identifiers to the worker-side vector
        search.  This service never opens Qdrant or embeds in an HTTP request.
        ``public_resource_ids`` (M13 T20) are books chosen by id: each must
        still be a published public resource of this course, and one that
        lost its active version refuses rather than being skipped, exactly
        like a chosen private resource.
        """

        def write(repository: LibraryRepository, session: Session) -> list[LibrarySearchCandidate] | bool:
            lesson_parents = _authorized_lesson_aliases(session, actor=actor, course_ref=course_ref,
                lesson_refs=tuple(lesson_refs), chapter_refs=tuple(chapter_refs))
            # A selected opaque alias/UUID must be usable by this actor and
            # course.  Silently skipping a bad selection would make a search
            # fall back to unrelated material, while a distinct 404 would
            # disclose catalog/private-resource existence.
            if chapter_refs:
                chapters = list(session.scalars(
                    select(RagLibraryNode).where(
                        RagLibraryNode.local_alias.in_(chapter_refs),
                        RagLibraryNode.course_ref == course_ref,
                        RagLibraryNode.kind == "chapter",
                    )
                ))
                if {chapter.local_alias for chapter in chapters} != set(chapter_refs):
                    raise LibraryAccessDenied("selected library chapter is unavailable")
            for selected_resource_id in private_resource_ids:
                try:
                    selected = repository.get_resource_metadata(
                        actor=actor, resource_id=selected_resource_id
                    )
                    if selected.scope != "private" or selected.course_ref != course_ref:
                        raise LibraryAccessDenied("selected private resource is unavailable")
                except (LibraryAccessDenied, LibraryNotFound):
                    raise LibraryAccessDenied("selected private resource is unavailable") from None
            if public_resource_ids:
                books = list(session.scalars(
                    select(RagLibraryResource).where(RagLibraryResource.id.in_(tuple(public_resource_ids)))
                ))
                if {book.id for book in books} != set(public_resource_ids) or any(
                    book.scope != "public"
                    or book.publication_state != "published"
                    or book.course_ref != course_ref
                    or book.chapter_ref is None
                    for book in books
                ):
                    raise LibraryAccessDenied("selected library book is unavailable")

            if not chapter_refs and not lesson_refs and not private_resource_ids and not public_resource_ids:
                return []
            public_filter = and_(
                RagLibraryResource.scope == "public",
                RagLibraryResource.publication_state == "published",
                RagLibraryResource.chapter_ref.in_(tuple(chapter_refs)),
            )
            private_filter = and_(
                RagLibraryResource.scope == "private",
                RagLibraryResource.id.in_(tuple(private_resource_ids)),
            )
            book_filter = and_(
                RagLibraryResource.scope == "public",
                RagLibraryResource.publication_state == "published",
                RagLibraryResource.id.in_(tuple(public_resource_ids)),
            )
            lesson_filter = and_(
                RagLibraryResource.scope == "public",
                RagLibraryResource.publication_state == "published",
                or_(false(), *(and_(RagLibraryResource.lesson_ref == alias,
                    RagLibraryResource.chapter_ref == parent)
                    for alias, parent in lesson_parents.items())),
            )
            selected_filters = [filter_ for filter_, selected in (
                (public_filter, chapter_refs if not lesson_refs else ()), (private_filter, private_resource_ids),
                (lesson_filter, lesson_refs),
                (book_filter, public_resource_ids),
            ) if selected]
            max_resources = self._settings.search_max_resources
            # B1: one statement reads each resource with its active version's
            # state/profile, its chapter title and its LMS lesson id, instead
            # of several queries per resource.  SQL stays the authority over
            # which versions a search may read.
            chapter_node = aliased(RagLibraryNode)
            lesson_node = aliased(RagLibraryNode)
            statement = (
                select(RagLibraryResource, RagLibraryVersion.state, RagLibraryVersion.index_profile,
                       chapter_node.title, lesson_node.source_id)
                .outerjoin(RagLibraryVersion, and_(
                    RagLibraryVersion.id == RagLibraryResource.active_version_id,
                    RagLibraryVersion.resource_id == RagLibraryResource.id))
                .outerjoin(chapter_node, and_(
                    chapter_node.local_alias == RagLibraryResource.chapter_ref,
                    chapter_node.course_ref == course_ref, chapter_node.kind == "chapter"))
                .outerjoin(lesson_node, and_(
                    lesson_node.source_system == LMS_SOURCE_SYSTEM, lesson_node.kind == "lesson",
                    lesson_node.source_context == "Course Lesson",
                    lesson_node.local_alias == RagLibraryResource.lesson_ref,
                    lesson_node.course_ref == RagLibraryResource.course_ref))
                .where(RagLibraryResource.course_ref == course_ref, or_(false(), *selected_filters))
                .order_by(RagLibraryResource.created_at.desc(), RagLibraryResource.id.desc())
                .limit(max_resources + 1)
            )
            rows = list(session.execute(statement))
            if len(rows) > max_resources:
                raise LibraryConflict("library search selection is too large", code="search_selection_too_large")
            native_courses: dict[str, str | None] = {}
            selected: list[tuple[RagLibraryResource, str, str | None, str | None]] = []
            for resource, version_state, index_profile, chapter_title, lesson_source_id in rows:
                if resource.active_version_id is None:
                    # Explicit selection of an inactive private source cannot
                    # be silently replaced with other material.
                    if resource.scope == "private":
                        raise LibraryConflict("selected private resource has no active version")
                    if resource.id in public_resource_ids:
                        raise LibraryConflict("selected library book has no active version")
                    continue
                if resource.publication_state == "deleted":
                    raise LibraryNotFound("library resource is deleted")
                repository.require_resource_reader(actor, resource)
                if version_state is None:
                    raise LibraryNotFound("library version is not part of this resource")
                if inspect_only:
                    if version_state != "active":
                        raise LibraryConflict("search requires the active version", code="search_inactive_version")
                    # Metadata preflight: the first available resource answers.
                    return True
                if resource.scope == "public" and (
                        resource.lms_source_key is not None or is_lms_course_ref(resource.course_ref)):
                    if course_ref not in native_courses:
                        native_courses[course_ref] = _native_lms_course_id(session, course_ref)
                    native_ids = _validated_native_lms_ids(resource, native_courses[course_ref], lesson_source_id)
                else:
                    native_ids = (None, None)
                selected.append((resource, index_profile, chapter_title, native_ids))
            if inspect_only:
                return False
            if not selected:
                return []
            leases = repository.acquire_search_leases(
                actor=actor, pairs=[(resource.id, resource.active_version_id) for resource, *_ in selected],
                holder=holder, seconds=lease_seconds,
            )
            return [
                LibrarySearchCandidate(
                    resource_id=resource.id,
                    version_id=resource.active_version_id,
                    native_lms_course_id=native_ids[0], native_lms_lesson_id=native_ids[1],
                    course_ref=resource.course_ref,
                    chapter_ref=resource.chapter_ref,
                    scope=resource.scope,
                    chapter_title=chapter_title,
                    index_profile=index_profile,
                    lease=leases[resource.id],
                )
                for resource, index_profile, chapter_title, native_ids in selected
            ]

        return self._read(write) if inspect_only else self._write(write)

    def release_search_candidate(self, *, lease_id: UUID, holder: str) -> None:
        self._write(lambda repository, _session: repository.release_search_lease(
            lease_id=lease_id, holder=holder
        ))

    def release_search_candidates(self, *, holder: str) -> int:
        """Release every lease of one search request in one statement (B1)."""
        return self._write(lambda repository, _session: repository.release_search_leases(holder=holder))

    def get_search_capture_chunk_provenance(
        self,
        *,
        candidate: LibrarySearchCandidate,
        holder: str,
        chunk_indices: tuple[int, ...],
    ) -> tuple[SearchCaptureChunkProvenance, ...] | None:
        """Read opaque manifest bindings before the candidate lease is released."""
        if not isinstance(candidate, LibrarySearchCandidate):
            raise LibraryConflict("search capture candidate is invalid")
        return self._write(lambda repository, _session: repository.get_search_capture_chunk_provenance(
            lease_id=candidate.lease.id,
            holder=holder,
            resource_id=candidate.resource_id,
            version_id=candidate.version_id,
            chunk_indices=chunk_indices,
        ))

    def student_file_state_by_key(self, *, actor: LibraryActor, idempotency_key: str) -> StudentFileState | None:
        """The state of the private file ``actor`` staged under ``idempotency_key``; ``None`` when none.

        W6 (2026-11-05): a channel that staged a file under a deterministic
        key (Raven: ``raven-<message id>``) learns from it whether the file is
        already in the library, and whether its newest index job finished.
        B9: the answer waiting for that file reads it the same way.  Only the
        actor's own private resource is read (owner and creator are the actor,
        of this account's identity epoch), so no one learns of another
        student's file.  The key's shape is the caller's to validate.
        """

        def read(repository: LibraryRepository, session: Session) -> StudentFileState | None:
            del repository
            owned = (
                RagLibraryResource.scope == "private",
                RagLibraryResource.owner_user_id == actor.owner_user_id,
                RagLibraryResource.created_by_user_id == actor.owner_user_id,
                private_epoch_filter(actor),  # B10: this account, not an older one of the same name
            )
            resource_id = session.scalar(
                select(RagLibraryResource.id).where(*owned, RagLibraryResource.idempotency_key == idempotency_key)
            )
            if resource_id is None:
                # B3: the key staged the same content as an earlier file.
                resource_id = session.scalar(
                    select(RagLibraryResource.id)
                    .join(RagLibraryResourceKeyAlias, RagLibraryResourceKeyAlias.resource_id == RagLibraryResource.id)
                    .where(*owned, RagLibraryResourceKeyAlias.idempotency_key == idempotency_key)
                    .order_by(RagLibraryResourceKeyAlias.created_at.desc()).limit(1)
                )
            if resource_id is None:
                return None
            job = session.execute(
                select(RagLibraryJob.state, RagLibraryJob.failure_code)
                .where(RagLibraryJob.resource_id == resource_id, RagLibraryJob.kind.in_(("index", "reindex")))
                .order_by(RagLibraryJob.created_at.desc(), RagLibraryJob.id.desc())
                .limit(1)
            ).first()
            if job is None:
                return StudentFileState("processing", resource_id=resource_id)
            status = _STUDENT_FILE_STATUS_BY_JOB_STATE.get(job.state, "processing")
            return StudentFileState(status, job.failure_code if status == "failed" else None, resource_id)

        return self._read(read)

    def _read(self, operation):
        with self._session_factory() as session:
            return operation(LibraryRepository(session), session)

    def _write(self, operation):
        with self._session_factory() as session:
            with session.begin():
                return operation(LibraryRepository(session), session)

    @staticmethod
    def _require_moderator(actor: LibraryActor) -> None:
        if not actor.is_moderator():
            raise LibraryAccessDenied("moderator approval is required")


def _retrievable_public_resource_filters() -> tuple:
    """A public resource a student's search can return: published, in a
    chapter, with an active version whose index was verified for its text."""

    return (
        RagLibraryResource.scope == "public",
        RagLibraryResource.publication_state == "published",
        RagLibraryResource.chapter_ref.is_not(None),
        RagLibraryVersion.resource_id == RagLibraryResource.id,
        RagLibraryVersion.state == "active",
        RagLibraryVersion.index_verified_at.is_not(None),
        RagLibraryVersion.indexed_text_digest == RagLibraryVersion.text_digest,
    )


def _owned_ready_private_resource_filters(actor: LibraryActor) -> tuple:
    """A private file the actor's own search can return: owned by exactly this
    actor, not withdrawn, with an active version whose index was verified for
    its text (the same readiness test a public resource passes)."""

    return (
        RagLibraryResource.scope == "private",
        RagLibraryResource.owner_user_id == actor.owner_user_id,
        private_epoch_filter(actor),
        RagLibraryResource.publication_state == "private",
        RagLibraryVersion.resource_id == RagLibraryResource.id,
        RagLibraryVersion.state == "active",
        RagLibraryVersion.index_verified_at.is_not(None),
        RagLibraryVersion.indexed_text_digest == RagLibraryVersion.text_digest,
    )


def _owned_ready_private_resource_ids(
    session: Session, *, actor: LibraryActor, course_refs: tuple[str, ...], limit: int = WHOLE_COURSE_MAX_CHAPTERS,
) -> dict[str, tuple[UUID, ...]]:
    """The actor's own ready private files in its granted ``course_refs``.

    At most ``limit`` in all, newest first (``created_at``, then ``id``), so a
    student with more files than one selection holds searches the latest.
    An actor without an owner id, or without a grant for a course, gets none.
    """

    refs = tuple(sorted(ref for ref in set(course_refs) if actor.permits_course(ref)))
    if not refs or limit <= 0 or not isinstance(actor.owner_user_id, str) or not actor.owner_user_id:
        return {}
    owned: dict[str, list[UUID]] = {}
    for resource_id, course_ref in session.execute(
        select(RagLibraryResource.id, RagLibraryResource.course_ref)
        .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
        .where(RagLibraryResource.course_ref.in_(refs), *_owned_ready_private_resource_filters(actor))
        .order_by(RagLibraryResource.created_at.desc(), RagLibraryResource.id.desc())
        .limit(limit)
    ):
        owned.setdefault(course_ref, []).append(resource_id)
    return {ref: tuple(ids) for ref, ids in owned.items()}


def _selectable_courses(session: Session, *, actor: LibraryActor) -> tuple[SelectableCourse, ...]:
    allowed = tuple(sorted(actor.allowed_course_refs))
    if not allowed:
        return ()
    with_content = set(session.scalars(
        select(RagLibraryResource.course_ref)
        .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
        .where(RagLibraryResource.course_ref.in_(allowed), *_retrievable_public_resource_filters())
        .distinct()
    ))
    if actor.owner_user_id:
        # The actor's own ready files make their course selectable for the
        # actor alone; the owner filter keeps every other student's out.
        with_content |= set(session.scalars(
            select(RagLibraryResource.course_ref)
            .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
            .where(RagLibraryResource.course_ref.in_(allowed), *_owned_ready_private_resource_filters(actor))
            .distinct()
        ))
    if not with_content:
        return ()
    nodes = list(session.scalars(
        select(RagLibraryNode)
        .where(RagLibraryNode.kind == "course", RagLibraryNode.course_ref.in_(tuple(sorted(with_content))))
        .order_by(RagLibraryNode.course_ref, RagLibraryNode.id)
    ))
    groups: dict[str, list[RagLibraryNode]] = {}
    for node in nodes:
        groups.setdefault(node.lms_course_ref or node.course_ref, []).append(node)
    chapter_counts = {
        ref: len(aliases)
        for ref, aliases in _course_chapter_aliases(
            session, course_refs=tuple(sorted({node.course_ref for node in nodes}))
        ).items()
    }
    courses: list[SelectableCourse] = []
    for key, members in groups.items():
        # The LMS course's own node names the line; otherwise the first member.
        named = next((node for node in members if node.course_ref == key), members[0])
        refs = tuple(sorted({node.course_ref for node in members}))
        chapter_count = sum(chapter_counts.get(ref, 0) for ref in refs)
        if len(refs) > WHOLE_COURSE_MAX_COURSE_REFS or chapter_count > WHOLE_COURSE_MAX_CHAPTERS:
            # Even chosen alone it would exceed one selection's bounds, so it
            # could never be picked: it is not offered at all.
            continue
        courses.append(SelectableCourse(
            ref=key,
            title=(named.display_title or named.title),
            course_refs=refs,
            chapter_count=chapter_count,
            lms_course=named.source_id if named.source_system == LMS_SOURCE_SYSTEM else None,
        ))
    return tuple(sorted(courses, key=lambda course: (course.title.casefold(), course.ref)))


def _position(node: RagLibraryNode) -> tuple:
    return (node.sort_order is None, node.sort_order or 0, (node.display_title or node.title).casefold(), node.source_id)


def _course_lessons(session: Session, *, actor: LibraryActor, course_key: str) -> tuple[SelectableChapter, ...] | None:
    offered = next((course for course in _selectable_courses(session, actor=actor) if course.ref == course_key), None)
    if offered is None:
        return None
    chapters = list(session.scalars(
        select(RagLibraryNode).where(
            RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "chapter",
            RagLibraryNode.course_ref.in_(offered.course_refs),
        )
    ))
    if not chapters:
        return ()
    lessons = list(session.scalars(
        select(RagLibraryNode).where(
            RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "lesson",
            RagLibraryNode.parent_id.in_([chapter.id for chapter in chapters]),
        )
    ))
    with_material = set(session.scalars(
        select(RagLibraryResource.lesson_ref)
        .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
        .where(
            RagLibraryResource.course_ref.in_(offered.course_refs),
            RagLibraryResource.lesson_ref.in_([lesson.local_alias for lesson in lessons] or [""]),
            *_retrievable_public_resource_filters(),
        )
        .distinct()
    )) if lessons else set()
    by_chapter: dict[UUID, list[RagLibraryNode]] = {}
    for lesson in lessons:
        by_chapter.setdefault(lesson.parent_id, []).append(lesson)
    return tuple(
        SelectableChapter(
            chapter=chapter.source_id,
            title=chapter.display_title or chapter.title,
            chapter_number=chapter.sort_order,
            lessons=tuple(
                SelectableLesson(
                    lesson=lesson.source_id, title=lesson.display_title or lesson.title,
                    lesson_number=lesson.sort_order, has_material=lesson.local_alias in with_material,
                    ref=lesson.local_alias,
                )
                for lesson in sorted(by_chapter.get(chapter.id, ()), key=_position)
            ),
        )
        for chapter in sorted(chapters, key=_position)
    )


def _selectable_books(
    session: Session, *, actor: LibraryActor, course_keys: tuple[str, ...],
) -> tuple[SelectableBook, ...]:
    offered = {course.ref: course for course in _selectable_courses(session, actor=actor)}
    keys = tuple(key for key in dict.fromkeys(course_keys) if key in offered)
    key_by_ref = {ref: key for key in keys for ref in offered[key].course_refs}
    if not key_by_ref:
        return ()
    rows = list(session.scalars(
        select(RagLibraryResource)
        .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
        .where(RagLibraryResource.course_ref.in_(tuple(sorted(key_by_ref))), *_retrievable_public_resource_filters())
    ))
    books = [
        SelectableBook(
            ref=str(resource.id),
            title=resource.title,
            course_key=key_by_ref[resource.course_ref],
            course_ref=resource.course_ref,
            course_title=offered[key_by_ref[resource.course_ref]].title,
        )
        for resource in rows
    ]
    books.sort(key=lambda book: (book.course_title.casefold(), book.course_key, book.title.casefold(), book.ref))
    return tuple(books[:MAX_SELECTABLE_BOOKS])


def _plan_book_selection(
    session: Session, *, actor: LibraryActor, book_refs: tuple[str, ...],
) -> BookSelectionPlan:
    wanted = tuple(dict.fromkeys(book_refs))
    parsed: dict[str, UUID] = {}
    for value in wanted:
        try:
            parsed[value] = UUID(value)
        except ValueError:
            continue
    allowed = tuple(sorted(actor.allowed_course_refs))
    rows: dict[UUID, RagLibraryResource] = {}
    if parsed and allowed:
        rows = {
            resource.id: resource
            for resource in session.scalars(
                select(RagLibraryResource)
                .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
                .where(
                    RagLibraryResource.id.in_(tuple(parsed.values())),
                    RagLibraryResource.course_ref.in_(allowed),
                    *_retrievable_public_resource_filters(),
                )
            )
        }
    kept = tuple(
        SelectableBook(
            ref=value, title=rows[parsed[value]].title, course_key=rows[parsed[value]].course_ref,
            course_ref=rows[parsed[value]].course_ref, course_title="",
        )
        for value in wanted if value in parsed and parsed[value] in rows
    )
    dropped = tuple(value for value in wanted if value not in parsed or parsed[value] not in rows)
    by_course: dict[str, list[str]] = {}
    for book in kept:
        by_course.setdefault(book.course_ref, []).append(book.ref)
    if len(by_course) > WHOLE_COURSE_MAX_COURSE_REFS or len(kept) > MAX_SELECTABLE_BOOKS:
        return BookSelectionPlan(kept, dropped, (), True)
    selections = tuple(
        NativeLibraryCourseSelection.from_values(course_ref=course_ref, public_resource_ids=refs)
        for course_ref, refs in sorted(by_course.items())
    )
    return BookSelectionPlan(kept, dropped, selections, False)


def _course_chapter_aliases(session: Session, *, course_refs: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
    """The chapter aliases of each course that hold retrievable content, sorted.

    Only a chapter with at least one public resource a search can return
    (``_retrievable_public_resource_filters``, the same test that makes a
    course selectable) is counted or selected: an empty chapter adds nothing
    to an answer, and counting it would push a large LMS course past the
    fifty-chapter bound of one selection.
    """

    if not course_refs:
        return {}
    aliases: dict[str, set[str]] = {}
    for course_ref, alias in session.execute(
        select(RagLibraryNode.course_ref, RagLibraryNode.local_alias)
        .join(
            RagLibraryResource,
            (RagLibraryResource.chapter_ref == RagLibraryNode.local_alias)
            & (RagLibraryResource.course_ref == RagLibraryNode.course_ref),
        )
        .join(RagLibraryVersion, RagLibraryVersion.id == RagLibraryResource.active_version_id)
        .where(
            RagLibraryNode.kind == "chapter",
            RagLibraryNode.course_ref.in_(course_refs),
            *_retrievable_public_resource_filters(),
        )
        .distinct()
    ):
        aliases.setdefault(course_ref, set()).add(alias)
    return {ref: tuple(sorted(values)) for ref, values in aliases.items()}


def _text(value: str, name: str, limit: int) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise LibraryConflict(f"{name} is invalid")


def _audit(session: Session, *, actor: LibraryActor, node_id: UUID, action: str) -> None:
    # A structured log line after commit since M8.2 (``rag_library_audit`` dropped).
    queue_library_audit(session, actor_user_id=actor.owner_user_id, action=action, node_id=node_id)


def _parent_first_nodes(nodes) -> list[RagLibraryNode]:
    """Order a finite parent tree deterministically without recursive ORM loads."""

    indexed = {node.id: node for node in nodes}
    result: list[RagLibraryNode] = []
    visiting: set[UUID] = set()
    emitted: set[UUID] = set()

    def emit(node: RagLibraryNode) -> None:
        if node.id in emitted:
            return
        if node.id in visiting:
            raise LibraryConflict("academic tree contains a cycle")
        visiting.add(node.id)
        if node.parent_id is not None and node.parent_id in indexed:
            emit(indexed[node.parent_id])
        visiting.remove(node.id)
        emitted.add(node.id)
        result.append(node)

    for node in sorted(indexed.values(), key=lambda value: (value.kind, value.title, str(value.id))):
        emit(node)
    return result


def _authorized_lesson_aliases(session, *, actor, course_ref, lesson_refs, chapter_refs=()):
    """Resolve imported catalog aliases and their parent, never raw LMS IDs."""
    if not actor.permits_course(course_ref):
        raise LibraryAccessDenied("selected library course is unavailable")
    aliases = tuple(lesson_refs)
    if len(aliases) > 50 or len(set(aliases)) != len(aliases):
        raise LibraryAccessDenied("selected library lesson is unavailable")
    if not aliases:
        return {}
    lessons = list(session.scalars(select(RagLibraryNode).where(
        RagLibraryNode.local_alias.in_(aliases), RagLibraryNode.kind == "lesson",
        RagLibraryNode.course_ref == course_ref,
    )))
    if {node.local_alias for node in lessons} != set(aliases):
        raise LibraryAccessDenied("selected library lesson is unavailable")
    parents = {node.id: node for node in session.scalars(select(RagLibraryNode).where(
        RagLibraryNode.id.in_(tuple(node.parent_id for node in lessons)),
        RagLibraryNode.kind == "chapter", RagLibraryNode.course_ref == course_ref,
    ))}
    if any(node.parent_id not in parents or (chapter_refs and
        parents[node.parent_id].local_alias not in chapter_refs) for node in lessons):
        raise LibraryAccessDenied("selected library lesson is unavailable")
    return {node.local_alias: parents[node.parent_id].local_alias for node in lessons}


def _native_lms_course_id(session: Session, course_ref: str) -> str | None:
    """The LMS Course name a course reference mirrors, from trusted SQL nodes."""
    return session.execute(select(RagLibraryNode.source_id).where(
        RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "course",
        RagLibraryNode.source_context == "LMS Course", RagLibraryNode.course_ref == course_ref,
    )).scalar_one_or_none()


def _validated_native_lms_ids(
    resource: RagLibraryResource, course: str | None, lesson: str | None,
) -> tuple[str | None, str | None]:
    """Check the mirrored native ids of one resource; never titles or vector payloads."""
    if resource.scope == "private":
        return None, None
    if resource.lms_source_key is None and not is_lms_course_ref(resource.course_ref):
        return None, None
    try:
        native_lms_name(course)
        native_lms_name(lesson)
        if canonical_lms_course_ref(course) != resource.course_ref:
            raise ValueError
    except ValueError:
        raise LibraryAccessDenied("native LMS resource provenance is unavailable") from None
    return course, lesson


def _native_lms_resource_ids(session: Session, resource: RagLibraryResource) -> tuple[str | None, str | None]:
    """Resolve original native IDs from trusted mirrored SQL nodes, never titles or vector payloads."""
    if resource.scope == "private":
        return None, None
    if resource.lms_source_key is None and not is_lms_course_ref(resource.course_ref):
        return None, None
    course = _native_lms_course_id(session, resource.course_ref)
    lesson = session.execute(select(RagLibraryNode.source_id).where(
        RagLibraryNode.source_system == LMS_SOURCE_SYSTEM, RagLibraryNode.kind == "lesson",
        RagLibraryNode.source_context == "Course Lesson", RagLibraryNode.local_alias == resource.lesson_ref,
        RagLibraryNode.course_ref == resource.course_ref,
    )).scalar_one_or_none()
    return _validated_native_lms_ids(resource, course, lesson)
