"""Sync the university LMS into the library (M13, T12).

One ``lms_sync`` job (``rag_library_jobs.kind``) runs ``LmsSyncService.run``
inside the library worker, under the worker's lease fence, one at a time:

1. read the **complete** catalogue through ``LmsContentReader`` and import it
   (``import_lms_catalog``, T11) with the sync's system moderator actor;
2. withdraw (``request_resource_deletion``) every resource placed under a
   node the importer lists in ``withdraw`` -- a lesson, chapter or course the
   LMS no longer lists, moved, or unpublished.  A circuit breaker refuses
   the whole run (``lms_catalogue_suspicious``) when the catalogue is empty
   while LMS resources exist, or when it would withdraw more than
   ``LMS_SYNC_MASS_WITHDRAWAL_FLOOR`` resources and more than
   ``LMS_SYNC_MAX_WITHDRAWAL_FRACTION`` of the live ones, unless an operator
   confirms it;
3. for every lesson in scope, read its body and attachments and work out the
   resources it should have: ``notes`` (the body as ``notes.txt``, T9, when
   ``build_lesson_notes_file`` leaves any text -- every lesson is indexed,
   decision ق-E) and one per attachment (``slides`` for a PDF or PPTX,
   ``document`` for DOCX or TXT), keyed by ``lms_source_key``
   (``Course Lesson:<name>:body`` / ``File:<name>``);
4. stage a new version only where the LMS ``source_digest`` changed (or the
   last attempt failed for a reason worth retrying, or was refused by an
   older extraction policy, ``LMS_EXTRACTION_POLICY_VERSION``), through the same
   three-phase staging an upload uses: resource, original on disk, version +
   ``index`` job (``hybrid-v1``).  The worker then extracts it with the same
   loaders as an upload (decision ق-I), tolerantly (decision ق-K), and the
   core publishes it by itself once its index is verified (decision ق-D,
   ``approved_by = "lms-sync"``) and queues the superseded version's cleanup
   (T10);
5. withdraw the resources of a lesson that the lesson no longer has (a
   removed attachment, an emptied body);
6. reindex the active version of every resource whose lesson or course was
   renamed, so the payload titles follow the LMS.

What it never does
------------------
* No student data and no student identity: the actor is the sync's own
  ``lms-sync`` moderator, and nothing here reads a grant.
* No content in a log, an error or a trace: ``LmsSyncReport`` holds counts and
  closed failure codes only.
* No import of the ``raven`` slice: the reader is the generic library port
  (``lms_ports.LmsContentReader``), bound to the contract models by the
  composition root (``scr/integrations/lms_sync_app.py``), and the lesson and
  attachment shapes are local Protocols the contract models satisfy, exactly
  as ``lms_import`` does.  The reader's transient error types are injected
  (``transient_errors``) for the same reason.
"""
from __future__ import annotations

import json
import os
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from hashlib import md5, sha256
from contextlib import AbstractContextManager, nullcontext
from io import BytesIO
from typing import Protocol
from uuid import UUID, uuid4

from sqlalchemy.orm import Session, sessionmaker

from scr.shared.env_flags import strict_boolean
from scr.observability import SafeStageTimer, operational_stages_enabled, start_observability_span
from scr.stores.documents.html_text import (
    LESSON_NOTES_CONTENT_TYPE,
    LESSON_NOTES_FILENAME,
    LESSON_TEXT_VERSION,
    LessonBodyRejected,
    build_lesson_notes_file,
)

from .contracts import (
    LMS_EXTRACTION_FAILURE_CODES,
    LMS_EXTRACTION_POLICY_VERSION,
    LMS_SYNC_APPROVER,
    LibraryActor,
    LibraryConflict,
    LibraryError,
    LmsSyncOptions,
    LmsSyncTargets,
    ResourceDraft,
    SourceVersionDraft,
    canonical_lms_course_ref,
    is_lms_source_key,
)
from .core import LibraryRepository, LmsResourceState
from .lms_import import LmsCatalogPageLike, LmsImportSummary, LmsNodeRef, import_lms_catalog, lms_node_alias
from .lms_ports import LmsContentReader
from .storage import LibraryOriginalStore

__all__ = [
    "LMS_SYNC_FAILURE_CODES",
    "LMS_SYNC_INDEX_PROFILE",
    "LMS_SYNC_MASS_WITHDRAWAL_FLOOR",
    "LMS_SYNC_MAX_RESTAGES",
    "LMS_SYNC_MAX_WITHDRAWAL_FRACTION",
    "LMS_SYNC_NOTICE_DEBOUNCE_SECONDS",
    "LmsAttachmentLike",
    "LmsLessonContentLike",
    "LmsSyncError",
    "LmsSyncJobRequester",
    "LmsSyncNoticeLike",
    "LmsSyncRejected",
    "LmsSyncReport",
    "LmsSyncService",
    "LmsSyncSettings",
    "LmsSyncUnavailable",
    "lms_sync_actor",
    "notice_targets",
]

#: Every LMS version is indexed with the hybrid profile (T12 decision).
LMS_SYNC_INDEX_PROFILE = "hybrid-v1"
#: Notices inside this window after the first one become one sync job (T13).
LMS_SYNC_NOTICE_DEBOUNCE_SECONDS = 60
#: Why one lesson or one resource was not synced in a run.  Closed: these are
#: the only per-item codes a report or a trace carries.
LMS_SYNC_FAILURE_CODES = frozenset({
    "lesson_body_rejected",
    "lms_lesson_rejected",
    "lms_lesson_mismatch",
    "lms_file_rejected",
    "lms_file_invalid",
    "lms_invalid_source_key",
    "lms_source_conflict",
    "lms_withdrawal_pending",
    "lms_index_retry_exhausted",
})
# The last attempt of a staged version failed for one of these reasons: the
# source did not change, but a new attempt may succeed, so the next sync
# stages it again.  Every other failure (an extraction refusal, a contract
# violation, ``extraction_needs_review``) waits for the LMS content to change,
# with one exception (M13 F3, ``_extraction_retry_due``): an extraction
# refusal made under an older ``LMS_EXTRACTION_POLICY_VERSION``, or one an
# operator asked to retry (``tools/lms_sync run --retry-needs-review``), is
# staged again once by the next sync.
# The retry is bounded by ``LMS_SYNC_MAX_RESTAGES``: a "toxic" file whose
# attempts keep killing the worker (``lease_budget_exhausted``) is not staged
# again on every periodic sync.  The streak restarts after an extraction
# refusal, so an extraction retry gets its own transient retries.
_RETRYABLE_INDEX_FAILURES = frozenset({
    "embedding_unavailable", "qdrant_unavailable", "extraction_unavailable", "gateway_backpressure",
    "paid_budget_unavailable", "lease_budget_exhausted", "attempt_budget_exhausted", "cleanup_unavailable",
})
#: At most this many consecutive versions of the same original bytes are staged
#: for one LMS resource (the first attempt plus the retries).  After that the
#: failure is reported as ``lms_index_retry_exhausted`` and the resource waits
#: for its LMS content to change.
LMS_SYNC_MAX_RESTAGES = 3
#: Circuit breaker before a mass withdrawal (a bridge whose principal lost a
#: role, or an LMS that answers an empty catalogue, must not empty the library).
#: A run that would withdraw more than ``FLOOR`` resources *and* more than this
#: fraction of the live LMS resources is refused as ``lms_catalogue_suspicious``,
#: as is an empty catalogue while live LMS resources exist, unless the operator
#: confirms it (``confirm_mass_withdrawal``).
LMS_SYNC_MAX_WITHDRAWAL_FRACTION = 0.2
LMS_SYNC_MASS_WITHDRAWAL_FLOOR = 10
_COMPONENT_BY_TYPE: dict[str, tuple[str, str]] = {
    # content type -> (component, stored original suffix)
    # B7 (release 2026-11-08): a PDF is a ``document`` -- most LMS PDFs are
    # handouts and book chapters, not slide decks.  ``20261109_pdf_component``
    # moves the PDFs already mirrored, so their placement stays identical.
    "application/pdf": ("document", ".pdf"),
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ("slides", ".pptx"),
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ("document", ".docx"),
    "text/plain": ("document", ".txt"),
}
_NOTICE_FIELDS: dict[str, str] = {
    "LMS Course": "courses",
    "Course Chapter": "chapters",
    "Course Lesson": "lessons",
    "File": "files",
}


#: ``RAVEN_LMS_SYNC_INTERVAL_SECONDS``: how often the worker queues a full
#: reconciliation (reordering and chapter deletion write no LMS event, R1).
DEFAULT_LMS_SYNC_INTERVAL_SECONDS = 86_400
MIN_LMS_SYNC_INTERVAL_SECONDS = 300
MAX_LMS_SYNC_INTERVAL_SECONDS = 7 * 86_400


@dataclass(frozen=True, slots=True)
class LmsSyncSettings:
    """The worker's LMS sync switch and reconciliation interval (strict parse)."""

    enabled: bool
    interval_seconds: int = DEFAULT_LMS_SYNC_INTERVAL_SECONDS

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "LmsSyncSettings":
        """``RAVEN_LMS_SYNC_ENABLED`` is ``true``/``false`` (default ``false``);
        ``RAVEN_LMS_SYNC_INTERVAL_SECONDS`` a plain decimal integer in
        ``MIN..MAX`` (default 3600).  Anything else refuses to start, naming
        the variable and never echoing its value."""

        source = os.environ if environ is None else environ
        enabled = strict_boolean("RAVEN_LMS_SYNC_ENABLED", source.get("RAVEN_LMS_SYNC_ENABLED"), default=False)
        raw = source.get("RAVEN_LMS_SYNC_INTERVAL_SECONDS")
        if raw is None or raw == "":
            interval = DEFAULT_LMS_SYNC_INTERVAL_SECONDS
        else:
            if not raw.isascii() or not raw.isdigit():
                raise RuntimeError("RAVEN_LMS_SYNC_INTERVAL_SECONDS must be a whole number of seconds")
            interval = int(raw)
        if not MIN_LMS_SYNC_INTERVAL_SECONDS <= interval <= MAX_LMS_SYNC_INTERVAL_SECONDS:
            raise RuntimeError(
                f"RAVEN_LMS_SYNC_INTERVAL_SECONDS must be {MIN_LMS_SYNC_INTERVAL_SECONDS}..{MAX_LMS_SYNC_INTERVAL_SECONDS}"
            )
        return cls(enabled=enabled, interval_seconds=interval)


class LmsSyncError(RuntimeError):
    """A sync run failed as a whole.  ``code`` is closed; the message never quotes the LMS."""

    retryable = False

    def __init__(self, message: str, *, code: str) -> None:
        super().__init__(message)
        self.code = code


class LmsSyncUnavailable(LmsSyncError):
    """The bridge was unreachable or busy: the job is retried with backoff."""

    retryable = True


class LmsSyncRejected(LmsSyncError):
    """The bridge refused a read or answered outside the contract."""


class LmsAttachmentLike(Protocol):
    """The fields of ``lms_contract.LmsAttachment`` the sync reads."""

    @property
    def file(self) -> str: ...
    @property
    def file_name(self) -> str: ...
    @property
    def content_type(self) -> str: ...
    @property
    def size(self) -> int: ...
    @property
    def modified(self) -> datetime: ...
    @property
    def digest(self) -> str | None: ...


class LmsLessonContentLike(Protocol):
    """The fields of ``lms_contract.LmsLessonContent`` the sync reads."""

    @property
    def lesson(self) -> str: ...
    @property
    def course(self) -> str: ...
    @property
    def chapter(self) -> str: ...
    @property
    def modified(self) -> datetime: ...
    @property
    def body_html(self) -> str: ...
    @property
    def body_format(self) -> str: ...
    @property
    def attachments(self) -> Sequence[LmsAttachmentLike]: ...


class LmsSyncNoticeLike(Protocol):
    """The fields of ``lms_contract.LmsSyncNotice`` a requester reads."""

    @property
    def doctype(self) -> str: ...
    @property
    def name(self) -> str: ...


def lms_sync_actor() -> LibraryActor:
    """The sync's own system moderator: it grants nothing to any student."""

    return LibraryActor(owner_user_id=LMS_SYNC_APPROVER, roles=frozenset({"moderator"}), allowed_course_refs=frozenset())


def notice_targets(notice: LmsSyncNoticeLike) -> LmsSyncTargets | None:
    """The scope one change notice asks for; ``None`` (everything) when it names nothing usable.

    A course or chapter notice re-reads that course's or chapter's lessons, a
    lesson notice that lesson, a ``File`` notice the lesson the file is
    attached to (resolved at sync time).  Insert, update and delete are read
    the same way: the catalogue import decides what disappeared.
    """

    field_name = _NOTICE_FIELDS.get(getattr(notice, "doctype", None))
    name = getattr(notice, "name", None)
    if field_name is None:
        return None
    try:
        return LmsSyncTargets(**{field_name: frozenset({name})})
    except LibraryConflict:
        return None


class LmsSyncJobRequester:
    """Turns an LMS change notice into a debounced ``lms_sync`` job.

    Structurally satisfies the ``LmsSyncRequester`` Protocol the notify route
    (T13) reads from ``app.state.lms_sync_requester``: ``request(notice)``.
    Every notice inside ``debounce_seconds`` of the first one merges into the
    same pending job (``LibraryRepository.request_lms_sync``).  It writes one
    short transaction and never reads the LMS itself.
    """

    def __init__(
        self, session_factory: sessionmaker[Session] | Callable[[], Session], *,
        debounce_seconds: int = LMS_SYNC_NOTICE_DEBOUNCE_SECONDS,
    ) -> None:
        if isinstance(debounce_seconds, bool) or not isinstance(debounce_seconds, int) or not 0 <= debounce_seconds <= 3_600:
            raise ValueError("LMS sync debounce must be 0..3600 seconds")
        self._session_factory = session_factory
        self._debounce_seconds = debounce_seconds

    def request(self, notice: LmsSyncNoticeLike | None) -> None:
        targets = None if notice is None else notice_targets(notice)
        _transaction(
            self._session_factory,
            lambda repository: repository.request_lms_sync(targets=targets, delay_seconds=self._debounce_seconds),
        )


@dataclass(frozen=True)
class LmsSyncReport:
    """What one sync run did: counts and closed codes only, never content."""

    full: bool
    catalogue_courses: int
    catalogue_chapters: int
    catalogue_lessons: int
    lessons_read: int = 0
    staged: int = 0
    unchanged: int = 0
    reindexed: int = 0
    withdrawn: int = 0
    failed: int = 0
    failure_codes: tuple[tuple[str, int], ...] = ()
    import_summary: LmsImportSummary | None = field(default=None, repr=False)


@dataclass
class _Counters:
    lessons_read: int = 0
    staged: int = 0
    unchanged: int = 0
    reindexed: int = 0
    withdrawn: int = 0
    failures: dict[str, int] = field(default_factory=dict)
    #: C2: stage a resource again although its digest is unchanged.
    force_restage: bool = False
    #: Resources withdrawn in this run: the state snapshot does not know yet.
    withdrawn_ids: set[UUID] = field(default_factory=set)

    def fail(self, code: str) -> None:
        assert code in LMS_SYNC_FAILURE_CODES
        self.failures[code] = self.failures.get(code, 0) + 1


@dataclass(frozen=True)
class _Desired:
    """One resource a lesson should have, before its bytes are fetched."""

    key: str
    component: str
    title: str
    digest: str
    modified: datetime | None
    source_name: str
    media_type: str
    original_suffix: str
    fetch: Callable[[], bytes]
    #: An attachment's lesson title: its display title is worked out from the
    #: file name and the fetched bytes (``_attachment_title``).  ``None``: a
    #: lesson's notes, titled ``title``.
    lesson_title: str | None = None


def _sync_stage(name: str) -> AbstractContextManager:
    return SafeStageTimer.begin(name) if operational_stages_enabled() else nullcontext()


def _transaction(session_factory, operation: Callable[[LibraryRepository], object]):
    session = session_factory()
    try:
        result = operation(LibraryRepository(session))
        session.commit()
        return result
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()


def _validate_original(content: bytes, media_type: str) -> None:
    """The same byte-level gate an upload passes (``library_api._validate_file``)."""

    if not isinstance(content, bytes) or not content:
        raise LibraryConflict("LMS original is empty")
    if media_type == "text/plain":
        try:
            content.decode("utf-8")
        except UnicodeDecodeError as error:
            raise LibraryConflict("LMS text original is not UTF-8") from error
        if b"\x00" in content:
            raise LibraryConflict("LMS text original contains a NUL byte")
    elif media_type == "application/pdf":
        if not content.startswith(b"%PDF-"):
            raise LibraryConflict("LMS PDF signature is invalid")
    elif not zipfile.is_zipfile(BytesIO(content)):
        raise LibraryConflict("LMS Office Open XML container is invalid")


#: Frappe stores a second file under an existing name with the last six hex
#: digits of the content's MD5 appended to the stem (``File.content_hash`` is
#: that MD5; ``lecture.pdf`` becomes ``lecture108714.pdf``), and the File's
#: ``file_name`` takes the stored name.  The File doctype has no other title
#: field (``title_field`` is ``file_name``).
_FRAPPE_DEDUPE_SUFFIX_LENGTH = 6
_RESOURCE_TITLE_MAX_LENGTH = 512


def _attachment_stem(file_name: str) -> str:
    stem, dot, _extension = file_name.rpartition(".")
    return stem if dot else file_name


#: Part of a lesson note's ``source_digest`` beside ``LESSON_TEXT_VERSION``.
#: Bumped when every note must be staged again although its text did not
#: change: a reindex reuses the retained chunk manifest, so new chunk
#: boundaries reach a note only through a new staged version.
#: ``notes-index-v2`` (F9, 2026-11-05): a short note is one chunk
#: (``SemanticChunkPolicy.min_tokens_mode="merge"``) instead of a heading or
#: path line competing with its own content in the rerank.
#: ``notes-index-v3`` (B8, release 2026-11-08): the one full re-index of
#: this release -- Arabic sentence ends (B5), the embedding context header
#: (B6) and the page kind (B14) reach every note.
LESSON_NOTES_INDEX_REVISION = "notes-index-v3"
#: B8: the same for an LMS file attachment: part of ``_attachment_digest``, so
#: bumping it stages every attachment again although the LMS did not change.
LMS_ATTACHMENT_INDEX_REVISION = "attachments-index-v1"


def _lesson_notes_digest(text_digest: str) -> str:
    """The ``source_digest`` of a lesson's ``notes.txt``: text version, index revision, text."""

    material = f"{LESSON_TEXT_VERSION}\x1f{LESSON_NOTES_INDEX_REVISION}\x1f{text_digest}"
    return sha256(material.encode("utf-8")).hexdigest()


def _readable_title(stem: str, *, lesson_title: str, component: str) -> str:
    stem = " ".join(stem.replace("_", " ").split()).strip(" -.")
    if not any(character.isalpha() for character in stem):
        stem = f"{' '.join(lesson_title.split())} — {component}"
    return stem[:_RESOURCE_TITLE_MAX_LENGTH]


def _attachment_title(file_name: str, content: bytes, *, lesson_title: str, component: str) -> str:
    """The display title ("book") of one LMS attachment, from its file name.

    The name without its extension and without the suffix Frappe appended
    when it deduped the stored name -- removed only when it is exactly the
    tail of these bytes' MD5, so a stem that merely ends in digits keeps
    them.  Underscores read as spaces.  A name with no letter left
    (``2026.pdf``) falls back to ``"<lesson title> — <component>"``.
    Display only: the change key (``_attachment_digest``) still hashes the
    file name as the LMS lists it.
    """

    stem = _attachment_stem(file_name)
    suffix = md5(content, usedforsecurity=False).hexdigest()[-_FRAPPE_DEDUPE_SUFFIX_LENGTH:]
    if len(stem) > _FRAPPE_DEDUPE_SUFFIX_LENGTH and stem.endswith(suffix):
        stem = stem[:-_FRAPPE_DEDUPE_SUFFIX_LENGTH]
    return _readable_title(stem, lesson_title=lesson_title, component=component)


def _attachment_title_candidates(file_name: str, *, lesson_title: str, component: str) -> frozenset[str]:
    """Every title ``_attachment_title`` can give this name, whatever the bytes.

    Two at most: with and without a trailing six-hex-digit suffix.  A stored
    title outside this set was made by an older rule (before F5 the title was
    the raw file name) or from a lesson title that has since changed, so the
    sync works it out again from the bytes (``_retitle_unchanged_attachment``).
    """

    stem = _attachment_stem(file_name)
    titles = {_readable_title(stem, lesson_title=lesson_title, component=component)}
    tail = stem[-_FRAPPE_DEDUPE_SUFFIX_LENGTH:]
    if len(stem) > _FRAPPE_DEDUPE_SUFFIX_LENGTH and all(character in "0123456789abcdef" for character in tail):
        titles.add(_readable_title(stem[:-_FRAPPE_DEDUPE_SUFFIX_LENGTH], lesson_title=lesson_title, component=component))
    return frozenset(titles)


def _attachment_digest(attachment: LmsAttachmentLike) -> str:
    """The attachment's change key: the bridge's byte digest, else its listing.

    The bridge often has no byte digest (B1: ``digest`` is null), so the
    listing -- name, file name, type, size and ``modified`` -- is hashed
    instead; any edit of the file in Frappe changes ``modified``.  With a byte
    digest the file name is still part of the key: the resource's title (and
    the public ``resource_title`` of its points) is made from it
    (``_attachment_title``), so a renamed file with the same bytes is staged
    again and its title follows the LMS.
    """

    if attachment.digest is not None:
        keyed = json.dumps(
            [LMS_ATTACHMENT_INDEX_REVISION, attachment.digest, attachment.file_name],
            ensure_ascii=False, separators=(",", ":"),
        )
        return sha256(keyed.encode("utf-8")).hexdigest()
    listing = json.dumps(
        [LMS_ATTACHMENT_INDEX_REVISION, attachment.file, attachment.file_name, attachment.content_type,
         attachment.size, attachment.modified.isoformat()],
        ensure_ascii=False, separators=(",", ":"),
    )
    return sha256(listing.encode("utf-8")).hexdigest()


class LmsSyncService:
    """Runs one LMS sync against the library; the worker owns the lease around it."""

    def __init__(
        self,
        *,
        reader: LmsContentReader[LmsCatalogPageLike, LmsLessonContentLike],
        session_factory: sessionmaker[Session] | Callable[[], Session],
        originals: LibraryOriginalStore,
        index_profile: str = LMS_SYNC_INDEX_PROFILE,
        transient_errors: tuple[type[BaseException], ...] = (),
        max_attempts: int = 3,
    ) -> None:
        if index_profile != LMS_SYNC_INDEX_PROFILE:
            raise ValueError("LMS sync index profile is invalid")
        if not isinstance(transient_errors, tuple) or any(not isinstance(item, type) for item in transient_errors):
            raise ValueError("LMS sync transient error types are invalid")
        self._reader = reader
        self._session_factory = session_factory
        self._originals = originals
        self._profile = index_profile
        self._transient = transient_errors
        self._max_attempts = max_attempts
        self._actor = lms_sync_actor()

    # -- public entry points ------------------------------------------------

    def run_full_sync(
        self, *, heartbeat: Callable[[], None] | None = None, confirm_mass_withdrawal: bool = False,
    ) -> LmsSyncReport:
        """Re-read the whole catalogue and every lesson.

        ``confirm_mass_withdrawal`` is the operator's explicit confirmation
        that a withdrawal the circuit breaker refuses is intended (for a tool
        run by hand; the worker never passes it).
        """

        return self.run(None, heartbeat=heartbeat, confirm_mass_withdrawal=confirm_mass_withdrawal)

    def sync_lessons(self, names: Iterable[str], *, heartbeat: Callable[[], None] | None = None) -> LmsSyncReport:
        """Re-read the catalogue and only the named lessons."""

        return self.run(LmsSyncTargets(lessons=frozenset(names)), heartbeat=heartbeat)

    def run(
        self, targets: LmsSyncTargets | None, *, heartbeat: Callable[[], None] | None = None,
        confirm_mass_withdrawal: bool = False, options: LmsSyncOptions | None = None,
    ) -> LmsSyncReport:
        """Sync the catalogue and the lessons ``targets`` names.

        ``options`` are the job's operator switches (C2): its
        ``confirm_mass_withdrawal`` joins the keyword of the same name, and
        ``force_restage`` stages every resource again although its digest is
        unchanged.
        """

        scope = start_observability_span("lms_sync_run") if operational_stages_enabled() else nullcontext()
        with scope, _sync_stage("lms_sync"):
            return self._run(
                targets, heartbeat=heartbeat, confirm_mass_withdrawal=confirm_mass_withdrawal, options=options,
            )

    def _run(
        self, targets: LmsSyncTargets | None, *, heartbeat: Callable[[], None] | None,
        confirm_mass_withdrawal: bool, options: LmsSyncOptions | None,
    ) -> LmsSyncReport:
        """The same sync implementation for observed and disabled runs."""
        if options is not None:
            confirm_mass_withdrawal = confirm_mass_withdrawal or options.confirm_mass_withdrawal
        beat = heartbeat or (lambda: None)
        local_scope = os.environ.get("RAVEN_LOCAL_LMS_COURSES")
        if local_scope and os.environ.get("RAVEN_SERVICE_AUTH_ENVIRONMENT") != "isolated":
            raise RuntimeError("Local LMS scope requires isolated runtime")
        with _sync_stage("lms_catalogue_read"):
            pages = self._read_catalogue(beat)
        courses, chapters, lessons = _catalogue_maps(pages)
        if not courses and not confirm_mass_withdrawal and any(_is_live(state) for state in self._states().values()):
            # A complete but empty catalogue is far more likely a bridge fault
            # (a principal that lost its role) than an LMS with no course:
            # refuse before the import records every node as missing.
            raise LmsSyncRejected("the LMS catalogue is empty while LMS resources exist", code="lms_catalogue_suspicious")
        def import_and_queue(repository: LibraryRepository):
            summary = import_lms_catalog(repository=repository, actor=self._actor, pages=pages)
            repository.queue_lms_retitles(
                lesson_aliases={node.local_alias for node in summary.retitled if node.kind == "lesson"},
                course_refs={canonical_lms_course_ref(node.name) for node in summary.retitled if node.kind == "course"},
            )
            return summary

        with _sync_stage("lms_catalogue_import"):
            summary = _transaction(self._session_factory, import_and_queue)
        assert isinstance(summary, LmsImportSummary)
        counters = _Counters(force_restage=options is not None and options.force_restage)
        states = self._states()
        withdrawals = self._node_withdrawals(summary.withdraw, states)
        live = sum(1 for state in states.values() if _is_live(state))
        if not confirm_mass_withdrawal and (
            len(withdrawals) > LMS_SYNC_MASS_WITHDRAWAL_FLOOR
            and len(withdrawals) > live * LMS_SYNC_MAX_WITHDRAWAL_FRACTION
        ):
            raise LmsSyncRejected(
                "the LMS catalogue would withdraw too much of the library at once", code="lms_catalogue_suspicious",
            )
        for state in withdrawals:
            with _sync_stage("lms_withdrawal"):
                self._withdraw(state, counters)
        blocked = {(node.kind, node.name) for node in (*summary.moved, *summary.orphaned, *summary.withdraw)}

        def placed(name: str) -> bool:
            # Only a lesson the importer placed (not moved, orphaned or
            # withdrawn, below a listed chapter of a published course) has
            # content to sync.
            chapter = chapters.get(lessons[name].parent or "")
            course = None if chapter is None else courses.get(chapter.parent or "")
            return (
                ("lesson", name) not in blocked and chapter is not None and course is not None
                and ("chapter", chapter.name) not in blocked and ("course", course.name) not in blocked
                and course.published is not False
            )

        # Explicit local rehearsal scope, applied before fetching lesson bodies
        # or staging index jobs. Other deployments retain their existing policy.
        if local_scope:
            allowed_courses = frozenset(local_scope.split(","))
            eligible = sorted(name for name in lessons if placed(name)
                              and chapters[lessons[name].parent or ""].parent in allowed_courses)
        else:
            eligible = sorted(name for name in lessons if placed(name))
        in_scope = self._lessons_in_scope(targets, eligible, lessons, chapters, states)
        restaged: set[UUID] = set()
        for name in in_scope:
            beat()
            lesson = lessons[name]
            chapter = chapters[lesson.parent or ""]
            course_name = chapter.parent or ""
            with _sync_stage("lms_resource_sync"):
                self._sync_lesson(
                    name, title=lesson.title, chapter_name=chapter.name, course_name=course_name,
                    states=states, counters=counters, restaged=restaged, beat=beat,
                )
        with _sync_stage("lms_reindex"):
            self._reindex_retitled(
                summary.retitled, lesson_titles={lms_node_alias("lesson", name): lessons[name].title for name in eligible},
                states=self._states(), restaged=restaged, counters=counters, beat=beat,
            )
        return LmsSyncReport(
            full=targets is None,
            catalogue_courses=len(courses), catalogue_chapters=len(chapters), catalogue_lessons=len(lessons),
            lessons_read=counters.lessons_read, staged=counters.staged, unchanged=counters.unchanged,
            reindexed=counters.reindexed, withdrawn=counters.withdrawn,
            failed=sum(counters.failures.values()),
            failure_codes=tuple(sorted(counters.failures.items())),
            import_summary=summary,
        )

    # -- reading -------------------------------------------------------------

    def _read(self, operation: Callable[[], object], *, code: str):
        """Call the reader; map its own errors onto the sync's two classes."""

        try:
            return operation()
        except LibraryError:
            raise
        except self._transient as error:
            raise LmsSyncUnavailable("the LMS bridge is unavailable", code="lms_reader_unavailable") from error
        except Exception as error:
            raise LmsSyncRejected("the LMS bridge refused a read", code=code) from error

    def _read_catalogue(self, beat: Callable[[], None]) -> list[LmsCatalogPageLike]:
        def collect() -> list[LmsCatalogPageLike]:
            pages = []
            for page in self._reader.catalog_pages():
                pages.append(page)
                beat()
            return pages

        return self._read(collect, code="lms_catalogue_rejected")

    def _states(self) -> dict[str, LmsResourceState]:
        rows = _transaction(self._session_factory, lambda repository: repository.list_lms_resources(actor=self._actor))
        return {row.lms_source_key: row for row in rows}

    # -- scope -----------------------------------------------------------------

    @staticmethod
    def _lessons_in_scope(targets, eligible, lessons, chapters, states) -> list[str]:
        if targets is None:
            return eligible
        wanted = set(targets.lessons)
        for name in eligible:
            chapter = chapters[lessons[name].parent or ""]
            if chapter.name in targets.chapters or (chapter.parent or "") in targets.courses:
                wanted.add(name)
        if targets.files:
            by_alias = {lms_node_alias("lesson", name): name for name in eligible}
            for file_name in targets.files:
                state = states.get(f"File:{file_name}")
                lesson = by_alias.get(state.lesson_ref) if state is not None and state.lesson_ref else None
                if lesson is None:
                    # A file the library has never seen: the notice does not
                    # say which lesson it is attached to, so every lesson is
                    # read (still correct, only slower).
                    return eligible
                wanted.add(lesson)
        return [name for name in eligible if name in wanted]

    # -- one lesson --------------------------------------------------------------

    def _sync_lesson(
        self, name: str, *, title: str, chapter_name: str, course_name: str,
        states: dict[str, LmsResourceState], counters: _Counters, restaged: set[UUID], beat: Callable[[], None],
    ) -> None:
        try:
            content = self._read(lambda: self._reader.lesson_content(name), code="lms_lesson_rejected")
        except LmsSyncRejected:
            counters.fail("lms_lesson_rejected")
            return
        counters.lessons_read += 1
        if content.lesson != name or content.chapter != chapter_name or content.course != course_name:
            # The lesson moved between the catalogue read and this one; the
            # next sync sees one consistent picture.
            counters.fail("lms_lesson_mismatch")
            return
        lesson_ref = lms_node_alias("lesson", name)
        desired: list[_Desired] = []
        body_ok = True
        try:
            notes = build_lesson_notes_file(content.body_html, content.body_format)  # type: ignore[arg-type]
        except LessonBodyRejected:
            notes, body_ok = None, False
            counters.fail("lesson_body_rejected")
        if notes is not None:
            payload = notes.content
            desired.append(_Desired(
                key=f"Course Lesson:{name}:body", component="notes", title=title,
                digest=_lesson_notes_digest(notes.lesson_text.digest),
                modified=content.modified, source_name=LESSON_NOTES_FILENAME, media_type=LESSON_NOTES_CONTENT_TYPE,
                original_suffix=".txt", fetch=lambda payload=payload: payload,
            ))
        for attachment in content.attachments:
            mapping = _COMPONENT_BY_TYPE.get(attachment.content_type)
            key = f"File:{attachment.file}"
            if mapping is None or not is_lms_source_key(key):
                counters.fail("lms_invalid_source_key")
                continue
            component, suffix = mapping
            desired.append(_Desired(
                key=key, component=component, title=attachment.file_name, digest=_attachment_digest(attachment),
                modified=attachment.modified, source_name=attachment.file_name, media_type=attachment.content_type,
                original_suffix=suffix,
                fetch=lambda attachment=attachment: self._read(
                    lambda: self._reader.file_bytes(attachment.file, attachment.size, digest=attachment.digest),
                    code="lms_file_rejected",
                ),
                lesson_title=title,
            ))
        placement = (canonical_lms_course_ref(course_name), lms_node_alias("chapter", chapter_name), lesson_ref)
        for item in desired:
            beat()
            self._sync_resource(item, placement=placement, states=states, counters=counters, restaged=restaged)
        # Whatever this lesson no longer has goes.  A body the converter
        # refused keeps its notes resource: refusing a body is not emptying it.
        keep = {item.key for item in desired}
        for state in states.values():
            if state.lesson_ref != lesson_ref or state.lms_source_key in keep:
                continue
            if not body_ok and state.component == "notes":
                continue
            self._withdraw(state, counters)

    def _sync_resource(
        self, item: _Desired, *, placement: tuple[str, str, str],
        states: dict[str, LmsResourceState], counters: _Counters, restaged: set[UUID],
    ) -> None:
        state = states.get(item.key)
        if state is not None:
            if state.publication_state == "deletion_pending":
                counters.fail("lms_withdrawal_pending")
                return
            failed_retryably = (
                state.latest_job_state == "failed" and state.latest_job_failure_code in _RETRYABLE_INDEX_FAILURES
            ) or (state.latest_job_state == "cancelled" and state.latest_version_id != state.active_version_id)
            # A resource with no version at all was created by a run that
            # failed before its version was staged (the resource is written
            # in its own transaction): its recorded digest proves nothing.
            never_staged = state.latest_version_id is None
            if state.source_digest == item.digest and not never_staged and not counters.force_restage:
                if _extraction_retry_due(state):
                    # Refused by an older extraction policy, or an operator
                    # asked for a retry: staged again once.  Not bounded by
                    # the restage streak, because each policy version (and
                    # each operator request) retries at most once: a staged
                    # retry records the current policy on its own refusal,
                    # and a retry that ends before staging is spent below.
                    if not self._stage_resource(item, placement=placement, state=state, counters=counters, restaged=restaged):
                        self._spend_extraction_retry(state)
                    return
                if not failed_retryably:
                    if item.lesson_title is not None and state.title not in _attachment_title_candidates(
                        item.source_name, lesson_title=item.lesson_title, component=item.component,
                    ):
                        self._retitle_unchanged_attachment(item, state, counters=counters, restaged=restaged)
                        return
                    counters.unchanged += 1
                    return
                if state.latest_original_streak >= LMS_SYNC_MAX_RESTAGES:
                    counters.fail("lms_index_retry_exhausted")
                    return
        self._stage_resource(item, placement=placement, state=state, counters=counters, restaged=restaged)

    def _spend_extraction_retry(self, state: LmsResourceState) -> None:
        """A due extraction retry ended before a version was staged: do not fetch it again on every sync."""

        if state.latest_version_id is None:
            return
        version_id = state.latest_version_id
        _transaction(
            self._session_factory,
            lambda repository: repository.consume_lms_extraction_retry(actor=self._actor, version_id=version_id),
        )

    def _stage_resource(
        self, item: _Desired, *, placement: tuple[str, str, str], state: LmsResourceState | None,
        counters: _Counters, restaged: set[UUID],
    ) -> bool:
        """Fetch, validate and stage one resource's new version; ``False`` when nothing was staged."""

        try:
            content = item.fetch()
        except LmsSyncRejected:
            counters.fail("lms_file_rejected")
            return False
        try:
            _validate_original(content, item.media_type)
        except LibraryConflict:
            counters.fail("lms_file_invalid")
            return False
        course_ref, chapter_ref, lesson_ref = placement
        original_digest = sha256(content).hexdigest()
        title = item.title if item.lesson_title is None else _attachment_title(
            item.source_name, content, lesson_title=item.lesson_title, component=item.component,
        )
        draft = ResourceDraft(
            scope="public", course_ref=course_ref, chapter_ref=chapter_ref, title=title,
            original_digest=original_digest, retention="academic_ephemeral", component=item.component,  # type: ignore[arg-type]
            lesson_ref=lesson_ref, lms_source_key=item.key, source_digest=item.digest, source_modified=item.modified,
        )

        def resolve(repository: LibraryRepository):
            if state is None and not repository.release_withdrawn_lms_source_key(actor=self._actor, lms_source_key=item.key):
                return None
            return repository.create_resource(actor=self._actor, draft=draft).id

        try:
            resource_id = _transaction(self._session_factory, resolve)
        except LibraryConflict:
            counters.fail("lms_source_conflict")
            return False
        if resource_id is None:
            counters.fail("lms_withdrawal_pending")
            return False
        version_id = uuid4()
        filename = f"lms-original{item.original_suffix}"
        written, stored_digest = self._originals.write_academic_original(
            resource_id=resource_id, version_id=version_id, filename=filename, content=content,
        )
        if stored_digest != original_digest:
            self._originals.remove_uncommitted_original(relative_path=written, resource_id=resource_id, version_id=version_id)
            raise LibraryConflict("staged LMS original digest does not match its bytes")

        def stage(repository: LibraryRepository) -> None:
            if (
                state is not None and state.latest_version_id is not None
                and state.latest_version_id != state.active_version_id
                and state.latest_version_state in {"staged", "ready", "failed"}
            ):
                # An older staged version that never went live is replaced,
                # not raced: cancel its job and queue its cleanup first.
                repository.request_version_cleanup(
                    actor=self._actor, resource_id=resource_id, version_id=state.latest_version_id,
                )
            version = repository.stage_source_version(
                actor=self._actor, resource_id=resource_id, version_id=version_id, index_profile=self._profile,
                draft=SourceVersionDraft(
                    original_relative_path=written, original_digest=original_digest,
                    source_name=item.source_name, source_media_type=item.media_type,
                ),
            )
            repository.refresh_lms_resource(
                actor=self._actor, resource_id=resource_id, title=title,
                source_digest=item.digest, source_modified=item.modified,
            )
            repository.accept_index_job(
                actor=self._actor, resource_id=resource_id, version_id=version.id, max_attempts=self._max_attempts,
            )

        try:
            _transaction(self._session_factory, stage)
        except BaseException:
            self._originals.remove_uncommitted_original(relative_path=written, resource_id=resource_id, version_id=version_id)
            raise
        restaged.add(resource_id)
        counters.staged += 1
        return True

    def _retitle_unchanged_attachment(
        self, item: _Desired, state: LmsResourceState, *, counters: _Counters, restaged: set[UUID],
    ) -> None:
        """Bring an unchanged attachment's title up to the current rule, once.

        Its change key did not move, so nothing is staged again; but its
        stored title is not one the current rule can give (an attachment
        synced before F5 kept its raw file name, ``lecture108714.pdf``, and a
        ``"<lesson> — <component>"`` fallback keeps a lesson title that has
        since changed).  The bytes are read again (the dedupe suffix is
        checked against them), the title is refreshed, and the live version
        is reindexed so the points' ``resource_title`` follows, as
        ``_reindex_retitled`` does for a renamed lesson's notes.  A resource
        with no live version, or with a newer version still indexing (it reads
        the title when its job is claimed), only gets its title.  Afterwards the stored
        title is a candidate, so a later sync counts it unchanged again.
        """

        assert item.lesson_title is not None and state.source_digest is not None
        try:
            content = item.fetch()
        except LmsSyncRejected:
            counters.fail("lms_file_rejected")
            return
        title = _attachment_title(item.source_name, content, lesson_title=item.lesson_title, component=item.component)
        if title == state.title:
            counters.unchanged += 1
            return
        source_digest = state.source_digest
        # A newer version still indexing reads the title when it is claimed;
        # reindexing the active one beside it would only race it.
        live = (
            state.active_version_id is not None and state.publication_state == "published"
            and state.latest_version_id == state.active_version_id
        )

        def retitle(repository: LibraryRepository) -> None:
            repository.refresh_lms_resource(
                actor=self._actor, resource_id=state.resource_id, title=title,
                source_digest=source_digest, source_modified=None,
            )
            if not live:
                return
            version = repository.stage_reindex_version(
                actor=self._actor, resource_id=state.resource_id, source_version_id=state.active_version_id,
                index_profile=self._profile,
            )
            repository.accept_index_job(
                actor=self._actor, resource_id=state.resource_id, version_id=version.id,
                max_attempts=self._max_attempts,
            )

        try:
            _transaction(self._session_factory, retitle)
        except LibraryConflict:
            counters.fail("lms_source_conflict")
            return
        restaged.add(state.resource_id)
        if live:
            counters.reindexed += 1
        else:
            counters.unchanged += 1

    # -- withdrawal and titles ---------------------------------------------------

    def _withdraw(self, state: LmsResourceState, counters: _Counters) -> None:
        if state.publication_state in {"deletion_pending", "deleted"} or state.resource_id in counters.withdrawn_ids:
            return
        _transaction(
            self._session_factory,
            lambda repository: repository.request_resource_deletion(actor=self._actor, resource_id=state.resource_id),
        )
        counters.withdrawn_ids.add(state.resource_id)
        counters.withdrawn += 1

    @staticmethod
    def _node_withdrawals(nodes: Sequence[LmsNodeRef], states: dict[str, LmsResourceState]) -> list[LmsResourceState]:
        """The live resources placed under the withdrawn nodes, each once, in a stable order."""

        selected: dict[UUID, LmsResourceState] = {}
        for node in nodes:
            for state in states.values():
                if _is_live(state) and (
                    (node.kind == "course" and state.course_ref == canonical_lms_course_ref(node.name))
                    or (node.kind == "chapter" and state.chapter_ref == node.local_alias)
                    or (node.kind == "lesson" and state.lesson_ref == node.local_alias)
                ):
                    selected.setdefault(state.resource_id, state)
        return list(selected.values())

    def _reindex_retitled(
        self, retitled: Sequence[LmsNodeRef], *, lesson_titles: dict[str, str], states: dict[str, LmsResourceState],
        restaged: set[UUID], counters: _Counters, beat: Callable[[], None],
    ) -> None:
        """Reindex live versions whose payload carries a lesson or course title that changed.

        A ``notes`` resource is titled after its lesson, so its title follows
        first; an attachment keeps the title its file name gave it.  One that
        fell back to ``"<lesson> — <component>"`` follows the new lesson title
        when its lesson is synced (``_retitle_unchanged_attachment``, in the
        same run for a full sync or a notice naming the lesson), and is then
        in ``restaged``, so it is not reindexed twice here.
        """

        pending = _transaction(self._session_factory, lambda repository: repository.pending_lms_retitles())
        for state in states.values():
            token = pending.get(state.resource_id)
            if token is None or state.active_version_id is None or state.publication_state != "published":
                continue
            beat()

            def reindex(repository: LibraryRepository, state: LmsResourceState = state, token: str = token) -> bool:
                if not repository.consume_lms_retitle(resource_id=state.resource_id, token=token):
                    return False
                if state.resource_id not in restaged:
                    title = lesson_titles.get(state.lesson_ref or "")
                    if state.component == "notes" and title is not None and state.source_digest is not None:
                        repository.refresh_lms_resource(
                            actor=self._actor, resource_id=state.resource_id, title=title,
                            source_digest=state.source_digest, source_modified=None,
                        )
                    version = repository.stage_reindex_version(
                        actor=self._actor, resource_id=state.resource_id, source_version_id=state.active_version_id,
                        index_profile=self._profile,
                    )
                    repository.accept_index_job(
                        actor=self._actor, resource_id=state.resource_id, version_id=version.id,
                        max_attempts=self._max_attempts,
                    )
                repository.finish_lms_retitle(resource_id=state.resource_id, token=token)
                return state.resource_id not in restaged

            try:
                staged = _transaction(self._session_factory, reindex)
            except LibraryConflict:
                counters.fail("lms_source_conflict")
                continue
            if staged:
                counters.reindexed += 1


def _extraction_retry_due(state: LmsResourceState) -> bool:
    """The latest attempt was refused by extraction and should be tried again (M13 F3).

    True when the refusal was made under an older extraction policy than
    ``LMS_EXTRACTION_POLICY_VERSION`` (no recorded version means a refusal
    made before the version was recorded: policy 1, retried only when it is
    the first refusal of these bytes), or when an operator asked for a retry
    (``LibraryRepository.request_lms_extraction_retry``).  A refusal under
    the current policy with no request, or one whose retry under the current
    policy was already spent before staging
    (``LibraryRepository.consume_lms_extraction_retry``), waits for the LMS
    content to change, as before.
    """

    if state.latest_job_state != "failed" or state.latest_job_failure_code not in LMS_EXTRACTION_FAILURE_CODES:
        return False
    if state.latest_extraction_retry_requested:
        return True
    if state.latest_extraction_retry_spent:
        # Already tried under this policy and the LMS refused the file (or
        # its bytes were invalid): wait for a policy change or a request.
        return False
    if state.latest_extraction_policy_version is None:
        # No record: a refusal made before F3 is policy 1, retried once.  A
        # refusal that follows another one of the same bytes is a retry whose
        # record could not be kept: never restaged on every sync.
        return state.latest_extraction_refusal_streak <= 1
    return state.latest_extraction_policy_version < LMS_EXTRACTION_POLICY_VERSION


def _is_live(state: LmsResourceState) -> bool:
    return state.publication_state not in {"deletion_pending", "deleted"}


def _catalogue_maps(pages: Sequence[LmsCatalogPageLike]):
    courses: dict[str, object] = {}
    chapters: dict[str, object] = {}
    lessons: dict[str, object] = {}
    for page in pages:
        for item in page.items:
            {"course": courses, "chapter": chapters, "lesson": lessons}[item.kind][item.name] = item
    return courses, chapters, lessons
