"""Fenced SQLAlchemy persistence for the access-checked RAG library."""
from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from uuid import UUID, uuid4

from sqlalchemy import String, Uuid, and_, case, column, delete, func, or_, select, table
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, aliased

from scr.DB.models.rag_library import (
    RagLibraryJob, RagLibraryNode, RagLibraryResource, RagLibraryResourceKeyAlias,
    RagLibrarySearchLease, RagLibraryVersion,
)
from scr.DB.models.base import utc_now
from scr.helper import MAX_EXTRACTION_MANIFEST_CHARACTERS
from .audit_log import queue_library_audit
from .contracts import (
    AcademicNodeInput, ClaimedCleanupContext, ClaimedIndexContext, ClaimedLibraryJob, LibraryAccessDenied, LibraryActor,
    LibraryConflict, LibraryCorrelation, LibraryNotFound, ResourceDraft, SearchLease, VersionDraft,
    SourceVersionDraft, LibraryPrivateResourceItem, LibraryPrivateResourcePage,
    LibraryVersionPreview, LibraryVersionPreviewChunk, LibraryVersionPreviewSourceSpan,
    validate_relative_original_path, ACADEMIC_NODE_KINDS, LMS_RESOURCE_COMPONENTS, VERSION_JOB_KINDS,
    is_lms_source_key, is_lms_course_ref, LMS_SOURCE_SYSTEM, ACADEMIC_SNAPSHOT_SOURCE_SYSTEM,
    LMS_SYNC_APPROVER, LMS_SYNC_JOB_KIND, LmsSyncOptions, LmsSyncTargets,
    LMS_EXTRACTION_FAILURE_CODES, LMS_EXTRACTION_POLICY_VERSION, LMS_EXTRACTION_REFUSAL_FORMAT, INDEX_PROFILE,
)
from .source_spans import read_manifest_chunk_page_metadata, validate_spans_against_documents
from .chunk_provenance import read_chunk_semantic_metadata


_reindex_sources = table(
    "rag_library_versions", column("id", Uuid()), column("reindex_source_id", Uuid()),
)

_retitle_outbox = table("rag_library_resources", column("id", Uuid()), column("retitle_token", String(32)))

_VALID_SCOPE = frozenset({"private", "public"})
_VALID_RETENTION = frozenset({"private", "academic_ephemeral"})
# ``lms_sync`` (``contracts.LIBRARY_JOB_KINDS``) is not a version job.
_VALID_JOB_KIND = VERSION_JOB_KINDS
_VALID_INDEX_PROFILE = frozenset({INDEX_PROFILE})
_CLEANUP_INFLIGHT_GRACE_SECONDS = 30
_RETRY_BASE_SECONDS = 5
_RETRY_MAX_SECONDS = 300
# A native local-query attempt has a 600-second end-to-end budget.  Its
# source lease includes the bounded cleanup margin, so core must accept the
# reviewed 720-second maximum rather than rejecting the backend policy.
_SEARCH_LEASE_MAX_SECONDS = 720
# B1: the bulk lease locks and reads its rows in ``IN`` lists of at most this
# many ids, so one statement stays bounded whatever the selection's size.
_LEASE_LOCK_BATCH = 500


#: B2: MariaDB error codes that mean "a concurrent transaction won; run the
#: whole short transaction again": a deadlock victim (1213; InnoDB has rolled
#: the transaction back, savepoints included) and the missing savepoint the
#: rollback of such a victim's ``begin_nested`` then reports (1305).
_TRANSACTION_RACE_CODES = frozenset({1213, 1305})
#: How many times a short transaction that lost such a race is run in all.
TRANSACTION_RACE_ATTEMPTS = 3


def is_transaction_race(error: BaseException) -> bool:
    """Whether ``error`` is a lost race that a fresh transaction may retry (B2)."""
    original = getattr(error, "orig", None)
    code = original.args[0] if original is not None and getattr(original, "args", None) else None
    return isinstance(error, OperationalError) and code in _TRANSACTION_RACE_CODES


def run_retried_transaction(session_factory, operation, *, attempts: int = TRANSACTION_RACE_ATTEMPTS):
    """Run ``operation(session)`` in a fresh short transaction, again after a lost race (B2).

    Only a deadlock victim is retried; every other error propagates at once.
    """
    if isinstance(attempts, bool) or not isinstance(attempts, int) or not 1 <= attempts <= 10:
        raise ValueError("transaction race attempts must be 1..10")
    for attempt in range(1, attempts + 1):
        try:
            with session_factory() as session:
                with session.begin():
                    return operation(session)
        except OperationalError as error:
            if attempt == attempts or not is_transaction_race(error):
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def private_epoch_filter(actor: LibraryActor):
    """SQL form of ``LibraryActor.owns_private_epoch`` over ``rag_library_resources`` (B10)."""
    if actor.identity_epoch is None:
        return RagLibraryResource.owner_identity_epoch.is_(None)
    return or_(RagLibraryResource.owner_identity_epoch.is_(None),
               RagLibraryResource.owner_identity_epoch == actor.identity_epoch)


def _batched(values: Sequence, size: int) -> Iterator[tuple]:
    for start in range(0, len(values), size):
        yield tuple(values[start:start + size])
# M13 T12: the LMS sync job runs one at a time.  Its rows share ``job_key``'s
# UNIQUE index through two fixed slots: at most one ``pending`` sync (notices
# merge into it) and at most one ``processing`` sync.  A finished row moves to
# a per-row key, so its history never blocks a slot.
_LMS_SYNC_PENDING_KEY = sha256(b"lms_sync:pending").hexdigest()
_LMS_SYNC_RUNNING_KEY = sha256(b"lms_sync:running").hexdigest()
_LMS_SYNC_MAX_ATTEMPTS = 5
#: Finished sync rows older than this are pruned by the periodic scheduler.
_LMS_SYNC_HISTORY_DAYS = 30
_LMS_SYNC_MAX_DELAY_SECONDS = 3_600


def _lms_sync_done_key(job_id: UUID) -> str:
    return sha256(f"lms_sync:done:{job_id}".encode("utf-8")).hexdigest()


def _merged_lms_sync_targets(first: str | None, second: str | None) -> str | None:
    """The union of two stored sync scopes; ``None`` (everything) absorbs any scope."""

    left, right = LmsSyncTargets.from_json(first), LmsSyncTargets.from_json(second)
    if left is None or right is None:
        return None
    merged = left.merged(right)
    return None if merged is None else merged.to_json()


def _merged_lms_sync_options(first: str | None, second: str | None) -> str | None:
    """The OR of two stored option sets (``None`` = all off)."""

    left, right = LmsSyncOptions.from_json(first), LmsSyncOptions.from_json(second)
    if left is None or right is None:
        merged = left or right
    else:
        merged = left.merged(right)
    return None if merged is None or not merged.any() else merged.to_json()


def _lms_extraction_refusal(manifest_text: str | None) -> tuple[int | None, bool, int | None] | None:
    """``(policy version, retry requested, retry spent under)`` of an LMS refusal record, else ``None``.

    ``None`` for no record (a refusal made before M13 F3), a retained
    extraction manifest, or anything malformed.  The policy version is
    ``None`` when the record has none (an operator's retry request on a
    refusal made before F3).  The third value is the
    ``LMS_EXTRACTION_POLICY_VERSION`` under which a due retry was spent
    without staging a version (the LMS refused the file, or its bytes were
    invalid: ``consume_lms_extraction_retry``), else ``None``.  Never raises.
    """
    # A refusal record is a few hundred bytes; a retained manifest (every
    # chunk's text) is never parsed here.
    if not manifest_text or len(manifest_text) > 1_024 or LMS_EXTRACTION_REFUSAL_FORMAT not in manifest_text:
        return None
    try:
        record = json.loads(manifest_text)
    except ValueError:
        return None
    if not isinstance(record, dict) or record.get("format") != LMS_EXTRACTION_REFUSAL_FORMAT:
        return None
    version = record.get("extraction_policy_version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        version = None
    spent = record.get("retry_spent_policy_version")
    if isinstance(spent, bool) or not isinstance(spent, int) or spent < 1:
        spent = None
    return version, record.get("retry_requested") is True, spent


def _retained_extraction_manifest(manifest_text: str | None) -> str | None:
    """The column's value when it is a retained extraction manifest; ``None`` for an LMS refusal record.

    A refusal record (M13 F3) shares ``extraction_manifest`` but holds no
    text and no chunk: every reader of a retained manifest (preview,
    capture, the index claim) treats it as no manifest at all.
    """
    return None if _lms_extraction_refusal(manifest_text) is not None else manifest_text


def _lms_extraction_refusal_json(
    *, policy_version: int | None, failure_code: str, retry_requested: bool, retry_spent: int | None = None,
) -> str:
    record: dict[str, object] = {
        "format": LMS_EXTRACTION_REFUSAL_FORMAT,
        "extraction_policy": "lms_tolerant",
        "failure_code": failure_code,
    }
    if policy_version is not None:
        record["extraction_policy_version"] = policy_version
    if retry_requested:
        record["retry_requested"] = True
    if retry_spent is not None:
        record["retry_spent_policy_version"] = retry_spent
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _naive_utc(value: datetime | None) -> datetime | None:
    """Store an LMS timestamp as the naive UTC value every library column holds.

    An aware value is converted; a naive one already means UTC (Frappe's
    ``modified`` is converted by the reader before it reaches this core).
    """
    if value is None or value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _aware_utc(value: datetime | None) -> datetime | None:
    """A library column's naive UTC value as an aware UTC time (for a trace)."""
    if not isinstance(value, datetime):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


@dataclass(frozen=True, slots=True)
class LmsResourceState:
    """What the LMS sync needs to know about one LMS-mirrored resource.

    ``latest_*`` describe the highest version number and its newest
    index/reindex job, so the sync can tell "already staged" from "staged and
    failed for a reason worth retrying".
    """

    resource_id: UUID
    lms_source_key: str
    course_ref: str
    chapter_ref: str | None
    lesson_ref: str | None
    component: str | None
    title: str
    publication_state: str
    source_digest: str | None
    active_version_id: UUID | None
    latest_version_id: UUID | None
    latest_version_state: str | None
    latest_job_state: str | None
    latest_job_failure_code: str | None
    #: How many versions in a row, ending with the latest, hold the latest
    #: version's original bytes (``original_digest``): the sync's bound on
    #: re-staging an unchanged source after a retryable failure.
    latest_original_streak: int = 0
    #: For a latest attempt refused by extraction (``LMS_EXTRACTION_FAILURE_CODES``):
    #: the ``LMS_EXTRACTION_POLICY_VERSION`` it was refused under, from the
    #: core's refusal record; ``None`` when there is no record (a refusal made
    #: before M13 F3, i.e. policy 1) or the attempt was not an extraction refusal.
    latest_extraction_policy_version: int | None = None
    #: An operator asked for that refusal to be retried
    #: (``request_lms_extraction_retry``, ``tools/lms_sync run --retry-needs-review``).
    latest_extraction_retry_requested: bool = False
    #: A due retry of that refusal was already spent under the current
    #: ``LMS_EXTRACTION_POLICY_VERSION`` without staging a version (the LMS
    #: refused the file or its bytes were invalid): not retried again until
    #: the policy changes or an operator asks (M13 F3 review).
    latest_extraction_retry_spent: bool = False
    #: How many versions in a row, ending with the latest, hold the latest's
    #: original bytes and were each refused by extraction: a refusal with no
    #: record is retried as policy 1 only when this is 1, so a refusal whose
    #: record could not be kept is never restaged on every sync.
    latest_extraction_refusal_streak: int = 0


@dataclass(frozen=True, slots=True)
class SearchCaptureChunkProvenance:
    """Opaque retained-manifest binding for one leased search chunk."""

    chunk_index: int
    extraction_manifest_sha256: str
    chunk_policy_sha256: str
    text_sha256: str


@dataclass(frozen=True, slots=True)
class ExistingUploadAcceptance:
    """A scalar snapshot of a previously accepted upload, never a lazy ORM row."""

    job_id: UUID
    resource_id: UUID
    version_id: UUID
    status: str


class LibraryRepository:
    """Database core.  Callers own the surrounding short transaction."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def import_academic_node(self, *, actor: LibraryActor, node: AcademicNodeInput) -> RagLibraryNode:
        self._require_moderator(actor)
        self._require_text(node.source_system, "source_system", 32)
        self._require_text(node.source_id, "source_id", 255)
        if not isinstance(node.source_context, str) or len(node.source_context) > 255:
            raise LibraryConflict("source context is invalid")
        self._require_text(node.local_alias, "local_alias", 255)
        self._require_text(node.title, "title", 512)
        if node.kind not in ACADEMIC_NODE_KINDS:
            raise LibraryConflict("academic node kind is invalid")
        self._validate_lms_node_facts(node)
        parent_id = None
        parent = None
        if node.parent_alias is not None:
            parent = self._session.scalar(select(RagLibraryNode).where(RagLibraryNode.local_alias == node.parent_alias).with_for_update())
            if parent is None:
                raise LibraryNotFound("academic parent alias is unavailable")
            parent_id = parent.id
        if node.kind == "lesson":
            # A lesson is an LMS ``Course Lesson``: always directly below a
            # chapter of the same course, and of the same LMS Course.
            if parent is None or parent.kind != "chapter":
                raise LibraryConflict("a lesson must be placed under a chapter")
            if not node.course_ref or node.course_ref != parent.course_ref:
                raise LibraryConflict("a lesson must belong to its chapter's course")
            if parent.lms_course_ref is not None and node.lms_course_ref != parent.lms_course_ref:
                raise LibraryConflict("a lesson must belong to its chapter's LMS course")
        existing = self._session.scalar(
            select(RagLibraryNode).where(
                RagLibraryNode.source_system == node.source_system,
                RagLibraryNode.source_id == node.source_id,
                RagLibraryNode.source_context == node.source_context,
            ).with_for_update()
        )
        if existing is not None:
            # An LMS node's title follows the LMS (T11): a renamed lesson is
            # the same lesson, and no grant, placement or authorization
            # decision reads the title.  It is not inert, though: the claimed
            # index context copies ``_lesson_title``/``_course_title`` into
            # the Qdrant payload and the prompt, so chunks indexed before a
            # rename keep the old title until they are reindexed.  The
            # importer reports every renamed node (``LmsImportSummary.retitled``)
            # so the sync (T12) can decide that reindex.  Every other
            # importer's title stays identity.
            lms_owned = node.source_system == LMS_SOURCE_SYSTEM
            if (existing.local_alias, existing.kind, existing.parent_id, existing.course_ref, existing.course_source_id, existing.study_level, existing.semester_ref) != (
                node.local_alias, node.kind, parent_id, node.course_ref, node.course_source_id, node.study_level, node.semester_ref,
            ) or (not lms_owned and existing.title != node.title):
                raise LibraryConflict("academic source identity is immutable")
            # ``None`` in an LMS fact means "this importer does not speak for
            # the LMS" (``academic_snapshot`` builds nodes with none of them),
            # never "clear it": a re-run of that importer must neither fail on
            # nor erase what the LMS sync stored.
            # ``lms_course_ref`` is identity too: it may be bound once to a
            # node imported before it existed, and never changed afterwards.
            if node.lms_course_ref is not None and existing.lms_course_ref not in {None, node.lms_course_ref}:
                raise LibraryConflict("academic source identity is immutable")
            # Order and change-detection facts follow the LMS; refreshing them
            # changes nothing a student, a grant or a resource is bound to.
            changed = False
            for field, value in (
                ("title", node.title if lms_owned else None),
                ("lms_course_ref", node.lms_course_ref), ("sort_order", node.sort_order),
                ("source_modified", _naive_utc(node.source_modified)), ("source_digest", node.source_digest),
            ):
                if value is not None and getattr(existing, field) != value:
                    setattr(existing, field, value)
                    changed = True
            if changed:
                self._session.flush()
            return existing
        alias = self._session.scalar(select(RagLibraryNode.id).where(RagLibraryNode.local_alias == node.local_alias))
        if alias is not None:
            raise LibraryConflict("academic local alias is already bound")
        created = RagLibraryNode(
            source_system=node.source_system, source_id=node.source_id, source_context=node.source_context, local_alias=node.local_alias,
            kind=node.kind, title=node.title, parent_id=parent_id, course_ref=node.course_ref, course_source_id=node.course_source_id,
            study_level=node.study_level, semester_ref=node.semester_ref, sort_order=node.sort_order,
            source_modified=_naive_utc(node.source_modified), source_digest=node.source_digest, lms_course_ref=node.lms_course_ref,
        )
        # The lookups above lock only rows that already exist, so two
        # transactions importing the same new node both reach this insert; the
        # unique source identity and alias keys let one win.  The loser gets a
        # ``LibraryConflict`` (its transaction stays usable: the savepoint is
        # rolled back), never a raw ``IntegrityError``.
        try:
            with self._session.begin_nested():
                self._session.add(created)
                self._session.flush()
        except IntegrityError as error:
            raise LibraryConflict("academic node was imported concurrently") from error
        self._audit(actor, node_id=created.id, action="academic_node_imported")
        return created

    def list_lms_nodes(self, *, actor: LibraryActor) -> tuple[RagLibraryNode, ...]:
        """Every node the LMS catalogue importer owns, locked for this transaction.

        The importer compares them with a complete catalogue to classify each
        node as created, updated, unchanged, moved or missing.  ``FOR UPDATE``
        serialises two imports only over rows that already exist: on an empty
        tree (or for nodes new to both) they both classify a node as new and
        race on the insert, and ``import_academic_node`` turns the loser's
        duplicate key into a ``LibraryConflict``, so its whole import is
        rolled back and retried, never half-applied.  The ``lms_sync`` job is
        expected to run one at a time; this is the backstop, not the design.
        """
        self._require_moderator(actor)
        return tuple(self._session.scalars(
            select(RagLibraryNode).where(RagLibraryNode.source_system == LMS_SOURCE_SYSTEM)
            .order_by(RagLibraryNode.id).with_for_update()
        ))

    def link_lms_course(
        self, *, actor: LibraryActor, education_course_id: str, programs: tuple[str, ...], lms_course_ref: str,
    ) -> tuple[int, int, tuple[str, ...]]:
        """Bind ``lms_course_ref`` to the programme course nodes of one Education Course.

        Decision ق-W: an LMS Course has one canonical node of its own; the
        programme-scoped course nodes the academic snapshot importer
        (``source_system == ACADEMIC_SNAPSHOT_SOURCE_SYSTEM``) created for the
        linked Education ``Course`` keep their ``course_ref`` and only gain the
        LMS key, so a student's programme grant reaches the LMS content.  A node
        is matched by ``course_source_id`` (the Education Course name) **and**
        by its programme (``source_context`` in ``programs``).  An empty
        ``programs`` binds nothing: it is read as "no programme", never as
        "every programme", because a wider match would widen what students of
        unrelated programmes may read; the importer reports such a course.

        The key is identity: a node already bound to a different LMS Course is
        a conflict and left unchanged, never rebound.  There is no unlink here
        (that needs a decision with an audit trail); the importer reports
        stale links instead.  Returns ``(linked, unchanged, conflicts)`` where
        ``conflicts`` are the ``local_alias`` of the conflicting nodes.
        """
        self._require_moderator(actor)
        self._require_text(education_course_id, "education course", 255)
        if not is_lms_course_ref(lms_course_ref):
            raise LibraryConflict("LMS course reference is invalid")
        if not programs:
            return 0, 0, ()
        statement = select(RagLibraryNode).where(
            RagLibraryNode.kind == "course",
            RagLibraryNode.source_system == ACADEMIC_SNAPSHOT_SOURCE_SYSTEM,
            RagLibraryNode.course_source_id == education_course_id,
            RagLibraryNode.source_context.in_(programs),
        )
        linked = unchanged = 0
        conflicts: list[str] = []
        for node in self._session.scalars(statement.order_by(RagLibraryNode.id).with_for_update()):
            if node.lms_course_ref is None:
                node.lms_course_ref = lms_course_ref
                linked += 1
                self._audit(actor, node_id=node.id, action="lms_course_linked")
            elif node.lms_course_ref == lms_course_ref:
                unchanged += 1
            else:
                conflicts.append(node.local_alias)
        if linked:
            self._session.flush()
        return linked, unchanged, tuple(sorted(conflicts))

    def list_lms_linked_course_nodes(self, *, actor: LibraryActor) -> tuple[RagLibraryNode, ...]:
        """Every non-LMS course node that carries an LMS key, locked for this transaction.

        The LMS importer checks each binding against the complete catalogue and
        reports the ones the LMS no longer backs (``stale_education_links``).
        """
        self._require_moderator(actor)
        return tuple(self._session.scalars(
            select(RagLibraryNode).where(
                RagLibraryNode.kind == "course",
                RagLibraryNode.source_system != LMS_SOURCE_SYSTEM,
                RagLibraryNode.lms_course_ref.is_not(None),
            ).order_by(RagLibraryNode.id).with_for_update()
        ))

    def create_resource(self, *, actor: LibraryActor, draft: ResourceDraft) -> RagLibraryResource:
        self._validate_draft(actor, draft)
        if draft.lms_source_key is not None:
            # One LMS field is one resource for ever: a re-sync returns it so
            # the caller stages a new version of it.  Its placement is its
            # identity; a title or digest change is a new version's business.
            mirrored = self._session.scalar(select(RagLibraryResource).where(
                RagLibraryResource.lms_source_key == draft.lms_source_key,
            ).with_for_update())
            if mirrored is not None:
                # ``lms_source_key`` itself is not compared: MariaDB found this
                # row under ``utf8mb4_unicode_ci``, so ``File:ABC`` and
                # ``File:abc`` are one key, as they are one document in Frappe.
                if (mirrored.scope, mirrored.course_ref, mirrored.chapter_ref, mirrored.lesson_ref, mirrored.component) != (
                    draft.scope, draft.course_ref, draft.chapter_ref, draft.lesson_ref, draft.component,
                ):
                    raise LibraryConflict("LMS source key is already bound to a different placement")
                # A withdrawn LMS resource is a tombstone: ``lms_source_key``
                # stays UNIQUE on it, so a re-sync must not silently land on a
                # resource that refuses every write.  The sync (T12) decides
                # what a withdrawn field means; this core says so explicitly.
                if mirrored.publication_state in {"deletion_pending", "deleted"}:
                    raise LibraryConflict("LMS source was withdrawn")
                return mirrored
        if draft.idempotency_key is not None:
            existing = self._session.scalar(select(RagLibraryResource).where(
                RagLibraryResource.created_by_user_id == actor.owner_user_id,
                RagLibraryResource.scope == draft.scope,
                RagLibraryResource.idempotency_key == draft.idempotency_key,
            ).with_for_update())
            if existing is not None:
                if existing.request_digest != draft.request_digest:
                    raise LibraryConflict("idempotency key is already bound to a different request", code="idempotency_key_reused")
                return existing
        resource = RagLibraryResource(
            scope=draft.scope,
            owner_user_id=actor.owner_user_id if draft.scope == "private" else None,
            course_ref=draft.course_ref,
            chapter_ref=draft.chapter_ref,
            title=draft.title,
            idempotency_key=draft.idempotency_key,
            request_digest=draft.request_digest,
            publication_state="private" if draft.scope == "private" else "draft",
            component=draft.component,
            lesson_ref=draft.lesson_ref,
            lms_source_key=draft.lms_source_key,
            source_digest=draft.source_digest,
            source_modified=_naive_utc(draft.source_modified),
            private_content_key=draft.private_content_key if draft.scope == "private" else None,
            owner_identity_epoch=actor.identity_epoch if draft.scope == "private" else None,
            created_by_user_id=actor.owner_user_id,
        )
        # B2 (release 2026-11-08): two first uploads under one key both pass
        # the lookup above (it locks only an existing row) and race to this
        # insert.  The unique keys let one win; the loser re-reads the winner
        # under a lock and replays it when the request is the same, instead
        # of surfacing a raw ``IntegrityError`` (a 503 to the student).
        try:
            with self._session.begin_nested():
                self._session.add(resource)
                self._session.flush()
        except IntegrityError as error:
            winner = self._concurrent_resource_winner(actor=actor, draft=draft)
            if winner is None:
                raise LibraryConflict("library resource was created concurrently") from error
            return winner
        self._audit(actor, resource_id=resource.id, action="resource_created")
        return resource

    def _concurrent_resource_winner(self, *, actor: LibraryActor, draft: ResourceDraft) -> RagLibraryResource | None:
        """The row a concurrent ``create_resource`` committed for the same request, if any."""
        if draft.idempotency_key is not None:
            winner = self._session.scalar(select(RagLibraryResource).where(
                RagLibraryResource.created_by_user_id == actor.owner_user_id,
                RagLibraryResource.scope == draft.scope,
                RagLibraryResource.idempotency_key == draft.idempotency_key,
            ).with_for_update())
            if winner is not None:
                if winner.request_digest != draft.request_digest:
                    raise LibraryConflict("idempotency key is already bound to a different request", code="idempotency_key_reused")
                return winner
        if draft.private_content_key is not None and draft.scope == "private":
            winner = self._session.scalar(select(RagLibraryResource).where(
                RagLibraryResource.private_content_key == draft.private_content_key,
                RagLibraryResource.owner_user_id == actor.owner_user_id,
            ).with_for_update())
            if winner is not None:
                return winner  # B3: the same file under another key; the caller aliases it
        if draft.lms_source_key is not None:
            winner = self._session.scalar(select(RagLibraryResource).where(
                RagLibraryResource.lms_source_key == draft.lms_source_key,
            ).with_for_update())
            if winner is not None and (winner.scope, winner.course_ref, winner.chapter_ref, winner.lesson_ref,
                                       winner.component) == (draft.scope, draft.course_ref, draft.chapter_ref,
                                                             draft.lesson_ref, draft.component):
                return winner
        return None

    def find_private_duplicate(
        self, *, actor: LibraryActor, course_ref: str, content_key: str, idempotency_key: str | None = None,
    ) -> RagLibraryResource | None:
        """The actor's own live private resource with this content key, locked (B3).

        A duplicate whose newest index job failed is not one: its key is
        cleared so the new upload stages the file afresh (the failure may have
        been transient, and the student is sending it again on purpose).  A
        resource staged under ``idempotency_key`` itself is returned as it is:
        that is a replay, which ``create_resource`` answers.
        """
        self._validate_digest(content_key, "private content key")
        resource = self._session.scalar(select(RagLibraryResource).where(
            RagLibraryResource.private_content_key == content_key,
        ).with_for_update())
        if resource is None:
            return None
        if idempotency_key is not None and resource.idempotency_key == idempotency_key \
                and resource.owner_user_id == actor.owner_user_id:
            return resource
        if (resource.scope, resource.owner_user_id, resource.course_ref, resource.publication_state) != (
            "private", actor.owner_user_id, course_ref, "private",
        ) or not actor.owns_private_epoch(resource.owner_identity_epoch):
            # A key is per owner and course, so this is a withdrawn row that
            # kept its key; it never answers for a new upload.
            resource.private_content_key = None
            self._session.flush()
            return None
        self._require_resource_writer(actor, resource)
        job = self._newest_index_job(resource.id)
        if job is not None and job.state in {"failed", "cancelled"}:
            resource.private_content_key = None
            self._session.flush()
            return None
        return resource

    def alias_private_duplicate(
        self, *, actor: LibraryActor, resource_id: UUID, idempotency_key: str,
    ) -> ExistingUploadAcceptance:
        """Bind another key to an existing private resource; no bytes, no new job (B3)."""
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.scope != "private":
            raise LibraryConflict("only a private resource takes another staging key")
        if not isinstance(idempotency_key, str) or not idempotency_key.isascii() or not idempotency_key.strip() or len(idempotency_key) > 128:
            raise LibraryConflict("idempotency key is invalid")
        job = self._newest_index_job(resource.id)
        if job is None or job.version_id is None:
            # The first staging of this file is still between its phases.
            raise LibraryConflict("the same file is still being staged", code="duplicate_content")
        if idempotency_key != resource.idempotency_key and self._session.scalar(select(RagLibraryResourceKeyAlias.id).where(
            RagLibraryResourceKeyAlias.resource_id == resource.id,
            RagLibraryResourceKeyAlias.idempotency_key == idempotency_key,
        )) is None:
            self._session.add(RagLibraryResourceKeyAlias(resource_id=resource.id, idempotency_key=idempotency_key))
            self._session.flush()
            self._audit(actor, resource_id=resource.id, action="resource_key_aliased")
        return ExistingUploadAcceptance(job.id, resource.id, job.version_id, job.state)

    def rebind_private_content_key(self, *, actor: LibraryActor, resource_id: UUID, content_key: str) -> None:
        """A replaced private file's content key follows its new content (B11).

        When another live file of the student already holds that content, the
        replaced file keeps no key (the other one answers for the content).
        """
        self._validate_digest(content_key, "private content key")
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.scope != "private" or resource.private_content_key == content_key:
            return
        holder = self._session.scalar(select(RagLibraryResource.id).where(
            RagLibraryResource.private_content_key == content_key, RagLibraryResource.id != resource.id,
        ).with_for_update())
        resource.private_content_key = None if holder is not None else content_key
        self._session.flush()

    def _newest_index_job(self, resource_id: UUID) -> RagLibraryJob | None:
        return self._session.scalar(
            select(RagLibraryJob).where(RagLibraryJob.resource_id == resource_id,
                                        RagLibraryJob.kind.in_(("index", "reindex")))
            .order_by(RagLibraryJob.created_at.desc(), RagLibraryJob.id.desc()).limit(1)
        )

    def release_withdrawn_lms_source_key(self, *, actor: LibraryActor, lms_source_key: str) -> bool:
        """Free an LMS source key held by a fully deleted resource (M13 T12).

        A withdrawn LMS field leaves a tombstone that keeps ``lms_source_key``
        UNIQUE (``create_resource`` refuses it).  When the LMS lists the same
        field again -- a lesson body that was emptied and then rewritten, a
        course that was unpublished and published again -- the sync releases
        the key from the tombstone, whose content is already gone, and
        creates a fresh resource.  A resource still ``deletion_pending`` keeps
        its key until its cleanup finishes; ``False`` then, and the next sync
        tries again.
        """
        self._require_moderator(actor)
        if not is_lms_source_key(lms_source_key):
            raise LibraryConflict("LMS source key is invalid")
        resource = self._session.scalar(select(RagLibraryResource).where(
            RagLibraryResource.lms_source_key == lms_source_key,
        ).with_for_update())
        if resource is None:
            return True
        if resource.publication_state != "deleted":
            return False
        resource.lms_source_key = None
        self._session.flush()
        self._audit(actor, resource_id=resource.id, action="lms_source_key_released")
        return True

    def refresh_lms_resource(
        self, *, actor: LibraryActor, resource_id: UUID, title: str, source_digest: str, source_modified: datetime | None,
    ) -> RagLibraryResource:
        """Record the LMS facts a newly staged version of an LMS resource came from.

        The display title follows the LMS (a renamed attachment or lesson);
        the placement and the source key never change here.
        """
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.lms_source_key is None:
            raise LibraryConflict("resource is not an LMS resource")
        self._require_text(title, "title", 512)
        self._validate_digest(source_digest, "LMS source digest")
        if source_modified is not None and not isinstance(source_modified, datetime):
            raise LibraryConflict("LMS source timestamp is invalid")
        resource.title = title
        resource.source_digest = source_digest
        if source_modified is not None:  # ``None``: a title-only refresh keeps it
            resource.source_modified = _naive_utc(source_modified)
        self._session.flush()
        return resource

    def queue_lms_retitles(self, *, lesson_aliases: set[str], course_refs: set[str]) -> None:
        if not lesson_aliases and not course_refs:
            return
        ids = self._session.scalars(select(RagLibraryResource.id).where(
            RagLibraryResource.lms_source_key.is_not(None),
            RagLibraryResource.publication_state != "deleted",
            or_(RagLibraryResource.lesson_ref.in_(lesson_aliases), RagLibraryResource.course_ref.in_(course_refs)),
        )).all()
        for resource_id in ids:
            self._session.execute(_retitle_outbox.update().where(_retitle_outbox.c.id == resource_id).values(retitle_token=uuid4().hex))

    def pending_lms_retitles(self) -> dict[UUID, str]:
        rows = self._session.execute(select(_retitle_outbox.c.id, _retitle_outbox.c.retitle_token).where(
            _retitle_outbox.c.retitle_token.is_not(None),
        ))
        return {row.id: row.retitle_token for row in rows}

    def consume_lms_retitle(self, *, resource_id: UUID, token: str) -> bool:
        self._resource_locked(resource_id)
        current = self._session.scalar(select(_retitle_outbox.c.retitle_token).where(_retitle_outbox.c.id == resource_id))
        return current == token

    def finish_lms_retitle(self, *, resource_id: UUID, token: str) -> None:
        self._session.execute(_retitle_outbox.update().where(
            _retitle_outbox.c.id == resource_id, _retitle_outbox.c.retitle_token == token,
        ).values(retitle_token=None))

    def list_lms_resources(self, *, actor: LibraryActor) -> tuple[LmsResourceState, ...]:
        """Every LMS-mirrored resource that is not a tombstone, with its latest version and job."""
        self._require_moderator(actor)
        resources = list(self._session.scalars(
            select(RagLibraryResource).where(
                RagLibraryResource.lms_source_key.is_not(None),
                RagLibraryResource.publication_state != "deleted",
            ).order_by(RagLibraryResource.created_at, RagLibraryResource.id)
        ))
        if not resources:
            return ()
        states = []
        for resource in resources:
            version = self._session.execute(select(
                RagLibraryVersion.id, RagLibraryVersion.state, RagLibraryVersion.version_number,
                RagLibraryVersion.original_digest,
            ).where(RagLibraryVersion.resource_id == resource.id).order_by(
                RagLibraryVersion.version_number.desc(),
            ).limit(1)).one_or_none()
            job = None if version is None else self._session.execute(select(
                RagLibraryJob.state, RagLibraryJob.failure_code,
            ).where(RagLibraryJob.version_id == version.id, RagLibraryJob.kind.in_(("index", "reindex"))).order_by(
                RagLibraryJob.created_at.desc(), RagLibraryJob.id.desc(),
            ).limit(1)).one_or_none()
            refused = job is not None and job.state == "failed" and job.failure_code in LMS_EXTRACTION_FAILURE_CODES
            refusal = (
                _lms_extraction_refusal(self._session.scalar(select(RagLibraryVersion.extraction_manifest).where(
                    RagLibraryVersion.id == version.id,
                ))) if version is not None and refused else None
            )
            original_streak = refusal_streak = 0
            if version is not None and version.original_digest is not None:
                # Compute the boundary in SQL; only two scalar counts cross the
                # database boundary, however long the version history grows.
                candidate = aliased(RagLibraryVersion)
                last_job = aliased(RagLibraryJob)
                newest_job_id = select(last_job.id).where(
                    last_job.version_id == candidate.id, last_job.kind.in_(("index", "reindex")),
                ).order_by(last_job.created_at.desc(), last_job.id.desc()).limit(1).correlate(candidate).scalar_subquery()
                failed = select(RagLibraryJob.id).where(
                    RagLibraryJob.id == newest_job_id, RagLibraryJob.state == "failed",
                    RagLibraryJob.failure_code.in_(LMS_EXTRACTION_FAILURE_CODES),
                ).exists()
                different = or_(candidate.original_digest.is_(None), candidate.original_digest != version.original_digest)
                def streak(*, refused_only: bool) -> int:
                    stop = or_(different, ~failed) if refused_only else or_(different, failed)
                    boundary = select(func.max(candidate.version_number)).where(
                        candidate.resource_id == resource.id,
                        candidate.version_number < version.version_number if not refused_only else candidate.version_number <= version.version_number,
                        stop,
                    ).scalar_subquery()
                    return self._session.scalar(select(func.count()).select_from(RagLibraryVersion).where(
                        RagLibraryVersion.resource_id == resource.id,
                        RagLibraryVersion.version_number > func.coalesce(boundary, 0),
                        RagLibraryVersion.version_number <= version.version_number,
                    )) or 0
                original_streak = streak(refused_only=False)
                refusal_streak = streak(refused_only=True)
            states.append(LmsResourceState(
                resource_id=resource.id, lms_source_key=resource.lms_source_key or "",
                course_ref=resource.course_ref, chapter_ref=resource.chapter_ref, lesson_ref=resource.lesson_ref,
                component=resource.component, title=resource.title, publication_state=resource.publication_state,
                source_digest=resource.source_digest, active_version_id=resource.active_version_id,
                latest_version_id=None if version is None else version.id,
                latest_version_state=None if version is None else version.state,
                latest_job_state=None if job is None else job.state,
                latest_job_failure_code=None if job is None else job.failure_code,
                latest_original_streak=original_streak,
                latest_extraction_policy_version=None if refusal is None else refusal[0],
                latest_extraction_retry_requested=refusal is not None and refusal[1],
                latest_extraction_retry_spent=refusal is not None and refusal[2] is not None and refusal[2] >= LMS_EXTRACTION_POLICY_VERSION,
                latest_extraction_refusal_streak=refusal_streak,
            ))
        return tuple(states)

    def stage_source_version(self, *, actor: LibraryActor, resource_id: UUID, draft: SourceVersionDraft, version_id: UUID | None = None, idempotency_key: str | None = None, request_digest: str | None = None, index_profile: str = INDEX_PROFILE) -> RagLibraryVersion:
        """Persist an immutable source reference without extracting it in HTTP."""
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.lms_source_key is not None and actor.owner_user_id != LMS_SYNC_APPROVER:
            # M13 T12 (decision ق-D): an LMS-mirrored resource's content comes
            # from the LMS only.  Its versions are extracted tolerantly and
            # published by the verified index alone, so a hand-uploaded
            # replacement must never become one of them.
            raise LibraryConflict("LMS resource content is replaced by the LMS sync only")
        self._require_index_profile(index_profile)
        self._validate_idempotency(idempotency_key=idempotency_key, request_digest=request_digest)
        if idempotency_key is not None:
            existing = self._session.scalar(select(RagLibraryVersion).where(
                RagLibraryVersion.resource_id == resource.id,
                RagLibraryVersion.idempotency_key == idempotency_key,
            ).with_for_update())
            if existing is not None:
                if existing.request_digest != request_digest:
                    raise LibraryConflict("idempotency key is already bound to a different replacement", code="idempotency_key_reused")
                return existing
        self._require_text(draft.source_name, "source name", 255)
        self._require_text(draft.source_media_type, "source media type", 128)
        if draft.source_kind not in {"file", "url"}:
            raise LibraryConflict("source kind is invalid")
        if draft.source_kind == "url":
            self._require_text(draft.source_url or "", "source URL", 2_048)
            if draft.original_relative_path is not None or draft.original_digest is not None:
                raise LibraryConflict("URL source original is worker-staged")
        elif draft.source_url is not None:
            raise LibraryConflict("file source cannot carry a URL")
        else:
            if draft.original_relative_path is None or draft.original_digest is None:
                raise LibraryConflict("file source original is required")
            self._validate_digest(draft.original_digest, "original digest")
            validate_relative_original_path(draft.original_relative_path)
        previous = self._session.scalar(
            select(RagLibraryVersion.version_number).where(RagLibraryVersion.resource_id == resource.id)
            .order_by(RagLibraryVersion.version_number.desc()).limit(1).with_for_update()
        )
        version = RagLibraryVersion(
            id=version_id or uuid4(), resource_id=resource.id, version_number=(previous or 0) + 1,
            original_digest=draft.original_digest,
            original_relative_path=draft.original_relative_path,
            source_name=draft.source_name, source_media_type=draft.source_media_type,
            source_kind=draft.source_kind, source_url=draft.source_url,
            idempotency_key=idempotency_key, request_digest=request_digest,
            index_profile=index_profile,
            original_retention="private" if resource.scope == "private" else "academic_ephemeral",
            created_by_user_id=actor.owner_user_id,
        )
        # B2: no savepoint here.  ``_resource_locked`` above serializes every
        # staging of this resource, so a concurrent replay of the same key
        # waits, then takes the idempotent branch; it never meets the insert.
        self._session.add(version)
        self._session.flush()
        self._audit(actor, resource_id=resource.id, version_id=version.id, action="version_staged")
        return version

    def read_existing_upload_acceptance(
        self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID,
        idempotency_key: str, request_digest: str, index_profile: str,
    ) -> ExistingUploadAcceptance | None:
        """Read an accepted replay under the resource lock without locking work.

        Upload phase 1 already holds this resource lock. Reacquiring the same
        row here keeps this method's authorization/serialization contract local.
        A worker holding job/version can wait for the resource while this MVCC
        read returns their last committed, coherent snapshot. No job is queued
        or revived here. A bound version without an index job uses the existing
        enqueue path; a mismatched/orphaned job must not be accepted as a replay.
        """
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.lms_source_key is not None and actor.owner_user_id != LMS_SYNC_APPROVER:
            raise LibraryConflict("LMS resource content is replaced by the LMS sync only")
        self._require_index_profile(index_profile)
        self._validate_idempotency(idempotency_key=idempotency_key, request_digest=request_digest)
        expected_key = self._job_key(kind="index", version_id=version_id)
        # Both ways a row can claim this index acceptance are inspected. A
        # wrong target under expected_key or a wrong key under this version
        # is an inconsistent binding, not a missing-job fallback.
        rows = self._session.execute(select(
            RagLibraryVersion.id.label("version_id"), RagLibraryVersion.request_digest,
            RagLibraryVersion.state.label("version_state"),
            RagLibraryJob.id.label("job_id"), RagLibraryJob.resource_id.label("job_resource_id"),
            RagLibraryJob.version_id.label("job_version_id"), RagLibraryJob.kind.label("job_kind"),
            RagLibraryJob.job_key, RagLibraryJob.state.label("job_state"),
        ).select_from(RagLibraryVersion).outerjoin(RagLibraryJob, or_(
            RagLibraryJob.job_key == expected_key,
            and_(RagLibraryJob.version_id == RagLibraryVersion.id, RagLibraryJob.kind == "index"),
        )).where(
            RagLibraryVersion.id == version_id, RagLibraryVersion.resource_id == resource.id,
            RagLibraryVersion.idempotency_key == idempotency_key,
        )).all()
        if len(rows) != 1:
            raise LibraryConflict("existing upload binding is inconsistent")
        row = rows[0]
        if row.request_digest != request_digest:
            raise LibraryConflict("idempotency key is already bound to a different replacement", code="idempotency_key_reused")
        if row.version_state in {"deleted", "deletion_pending"}:
            raise LibraryConflict("deleted version cannot receive work")
        if row.job_id is None:
            return None
        if (row.job_resource_id, row.job_version_id, row.job_kind, row.job_key) != (
            resource.id, row.version_id, "index", expected_key,
        ):
            raise LibraryConflict("existing index job binding is inconsistent")
        return ExistingUploadAcceptance(row.job_id, resource.id, row.version_id, row.job_state)

    def accept_index_job(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID, max_attempts: int = 3, correlation: LibraryCorrelation | None = None) -> RagLibraryJob:
        """Queue extraction/indexing for a source-staged version; HTTP never extracts."""
        return self.enqueue_job(actor=actor, resource_id=resource_id, version_id=version_id, kind="index", max_attempts=max_attempts, correlation=correlation)

    def stage_reindex_version(
        self, *, actor: LibraryActor, resource_id: UUID, source_version_id: UUID, index_profile: str = INDEX_PROFILE
    ) -> RagLibraryVersion:
        """Clone only immutable retained extraction into a new version for rechunking.

        Re-embedding never mutates an active version in place, so a search
        lease can only see one vector manifest at a time.
        """
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        self._require_index_profile(index_profile)
        source = self._version_for_resource(source_version_id, resource.id, lock=True)
        if resource.active_version_id != source.id or source.state != "active":
            raise LibraryConflict("reindex source is no longer active")
        if source.extracted_text is None or source.text_digest is None:
            raise LibraryConflict("reindex source lacks a retained text snapshot")
        previous = self._session.scalar(select(RagLibraryVersion.version_number).where(RagLibraryVersion.resource_id == resource.id).order_by(RagLibraryVersion.version_number.desc()).limit(1).with_for_update())
        version = RagLibraryVersion(
            resource_id=resource.id, version_number=(previous or 0) + 1,
            extracted_text=source.extracted_text, text_digest=source.text_digest,
            original_digest=source.original_digest, original_relative_path=source.original_relative_path,
            source_name=source.source_name, source_media_type=source.source_media_type,
            source_kind=source.source_kind, source_url=source.source_url,
            # Re-embedding uses the same immutable page/chunk provenance.
            # A different extractor/chunker must stage a new source version;
            # it may not silently invent boundaries from flattened text.
            extraction_manifest=source.extraction_manifest,
            index_profile=index_profile,
            original_retention=source.original_retention, created_by_user_id=actor.owner_user_id,
        )
        self._session.add(version)
        self._session.flush()
        self._session.execute(_reindex_sources.update().where(_reindex_sources.c.id == version.id).values(reindex_source_id=source.id))
        self._audit(actor, resource_id=resource.id, version_id=version.id, action="version_reindex_staged")
        return version

    def stage_reextract_version(
        self, *, actor: LibraryActor, resource_id: UUID, source_version_id: UUID, version_id: UUID,
        original_relative_path: str, idempotency_key: str, request_digest: str,
    ) -> RagLibraryVersion:
        """Stage a private file's active version again from its original (B8).

        Unlike :meth:`stage_reindex_version` (which reuses the retained chunk
        manifest), the new version carries no extracted text and no manifest:
        the worker extracts and chunks the original again with the current
        extractor and chunker (``strict`` policy, as for any upload).  The
        original is the caller's verified copy at ``original_relative_path``.
        Idempotent under ``idempotency_key``.
        """
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.scope != "private" or resource.lms_source_key is not None:
            raise LibraryConflict("only an uploaded private file is re-extracted")
        source = self._version_for_resource(source_version_id, resource.id, lock=True)
        if source.source_kind != "file" or source.original_digest is None or source.source_name is None or source.source_media_type is None:
            raise LibraryConflict("re-extraction source lacks its original", code="source_metadata_invalid")
        return self.stage_source_version(
            actor=actor, resource_id=resource.id, version_id=version_id,
            idempotency_key=idempotency_key, request_digest=request_digest, index_profile=source.index_profile,
            draft=SourceVersionDraft(
                original_relative_path=original_relative_path, original_digest=source.original_digest,
                source_name=source.source_name, source_media_type=source.source_media_type,
            ),
        )

    def record_extracted_text(self, *, job_id: UUID, lease_fence: int, draft: VersionDraft) -> RagLibraryVersion:
        """Fenced worker write before vector indexing; verifies exact text provenance."""
        job = self._job_fenced(job_id, lease_fence)
        if job.kind not in {"index", "reindex"}:
            raise LibraryConflict("only an index job may record extraction")
        self._validate_digest(draft.text_digest, "text digest")
        if not draft.extracted_text.strip() or sha256(draft.extracted_text.encode("utf-8")).hexdigest() != draft.text_digest:
            raise LibraryConflict("extracted text is absent or does not match its digest")
        if draft.extraction_manifest is not None:
            self._require_text(draft.extraction_manifest, "extraction manifest", MAX_EXTRACTION_MANIFEST_CHARACTERS)
        version = self._version_for_resource(job.version_id, job.resource_id, lock=True)
        if version.state != "staged":
            raise LibraryConflict("version extraction is immutable")
        if version.extracted_text is not None:
            if version.text_digest != draft.text_digest:
                raise LibraryConflict("version extraction is immutable")
            if version.extraction_manifest is None:
                version.extraction_manifest = draft.extraction_manifest
                self._session.flush()
                return version
            if version.extraction_manifest == draft.extraction_manifest:
                return version
            raise LibraryConflict("version extraction manifest is immutable")
        version.extracted_text = draft.extracted_text
        version.text_digest = draft.text_digest
        version.extraction_manifest = draft.extraction_manifest
        self._session.flush()
        return version

    def activate_version(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID) -> RagLibraryVersion:
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        version = self._session.scalar(select(RagLibraryVersion).where(RagLibraryVersion.id == version_id).with_for_update())
        if version is None or version.resource_id != resource.id or version.state != "ready" or version.text_digest is None or version.index_verified_at is None or version.indexed_text_digest != version.text_digest:
            raise LibraryConflict("only a verified ready version of this resource can be activated")
        if resource.scope == "public":
            self._require_moderator(actor)
        source_id = self._session.scalar(select(_reindex_sources.c.reindex_source_id).where(_reindex_sources.c.id == version.id))
        if source_id is not None and resource.active_version_id != source_id:
            raise LibraryConflict("reindex source is no longer active")
        if resource.active_version_id is not None:
            prior = self._session.scalar(select(RagLibraryVersion).where(RagLibraryVersion.id == resource.active_version_id).with_for_update())
            if prior is None or prior.resource_id != resource.id or prior.state != "active":
                raise LibraryConflict("resource active-version pointer is invalid")
            prior.state = "superseded"
        else:
            prior = None
        version.state = "active"
        version.approved_by_user_id = actor.owner_user_id if resource.scope == "public" else None
        version.approved_at = utc_now() if resource.scope == "public" else None
        resource.active_version_id = version.id
        resource.publication_state = "published" if resource.scope == "public" else "private"
        self._session.flush()
        self._audit(actor, resource_id=resource.id, version_id=version.id, action="version_activated")
        if prior is not None:
            # M13 T10: a superseded version can never be activated again, so
            # its vectors and original are queued for the fenced cleanup in
            # this same transaction.  A live search lease on it defers the
            # job (``_queue_version_cleanup``) and blocks its completion.
            self._queue_version_cleanup(resource, prior, audit_user_id=actor.owner_user_id)
        return version

    def enqueue_job(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID, kind: str, max_attempts: int = 3, correlation: LibraryCorrelation | None = None) -> RagLibraryJob:
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if kind not in _VALID_JOB_KIND or not 1 <= max_attempts <= 10:
            raise LibraryConflict("library job policy is invalid")
        version = self._version_for_resource(version_id, resource.id, lock=True)
        if version.state in {"deleted", "deletion_pending"}:
            raise LibraryConflict("deleted version cannot receive work")
        return self._enqueue_locked_job(
            resource, version, kind=kind, audit_user_id=actor.owner_user_id,
            max_attempts=max_attempts, correlation=correlation,
        )

    @staticmethod
    def _job_key(*, kind: str, version_id: UUID) -> str:
        return sha256(f"{kind}:{version_id}".encode("utf-8")).hexdigest()

    def _existing_job(self, *, kind: str, version_id: UUID) -> RagLibraryJob | None:
        return self._session.scalar(select(RagLibraryJob).where(
            RagLibraryJob.job_key == self._job_key(kind=kind, version_id=version_id)
        ).with_for_update())

    def _enqueue_locked_job(
        self, resource: RagLibraryResource, version: RagLibraryVersion, *, kind: str, audit_user_id: str,
        max_attempts: int = 3, correlation: LibraryCorrelation | None = None,
    ) -> RagLibraryJob:
        """Insert one idempotent job for a version the caller locked and authorized."""
        existing = self._existing_job(kind=kind, version_id=version.id)
        if existing is not None:
            return existing
        request_id, trace_id, traceparent = self._validated_correlation(correlation)
        job = RagLibraryJob(job_key=self._job_key(kind=kind, version_id=version.id), resource_id=resource.id, version_id=version.id, kind=kind, max_attempts=max_attempts, request_id=request_id, trace_id=trace_id, traceparent=traceparent)
        self._session.add(job)
        self._session.flush()
        queue_library_audit(
            self._session, actor_user_id=audit_user_id, action=f"job_{kind}_queued",
            resource_id=resource.id, version_id=version.id,
        )
        return job

    def claim_next_job(
        self, *, lease_seconds: int, allowed_job_ids: frozenset[UUID] | None = None, include_lms_sync: bool = False,
        include_index: bool = True,
    ) -> ClaimedLibraryJob | None:
        """Claim the next due job under a fresh fence.

        ``include_lms_sync`` (M13 T12): only a worker that was given an LMS
        sync service claims ``lms_sync`` jobs, and only one of them runs at a
        time (the ``running`` slot of ``job_key``).  A worker without it never
        sees them, so it cannot fail one it cannot run.
        """
        if not 1 <= lease_seconds <= 3_600:
            raise LibraryConflict("library lease duration is invalid")
        if allowed_job_ids is not None:
            if not isinstance(allowed_job_ids, frozenset) or len(allowed_job_ids) > 100 or any(type(value) is not UUID for value in allowed_job_ids):
                raise LibraryConflict("library job allowlist is invalid")
            if not allowed_job_ids:
                return None
        if allowed_job_ids is not None:
            scope = (RagLibraryJob.id.in_(allowed_job_ids), RagLibraryJob.kind.in_(("index", "reindex")))
        elif not include_lms_sync:
            scope = (RagLibraryJob.kind != LMS_SYNC_JOB_KIND,)
        else:
            scope = ()
        if not include_index:
            scope = (*scope, RagLibraryJob.kind.not_in(("index", "reindex")))
        now = utc_now()
        expired_conditions = (RagLibraryJob.state == "processing", RagLibraryJob.lease_expires_at.is_not(None),
                              RagLibraryJob.lease_expires_at <= now, *scope)
        expired = self._claimable_job(expired_conditions, (RagLibraryJob.lease_expires_at, RagLibraryJob.id))
        if expired is not None:
            if expired.kind == LMS_SYNC_JOB_KIND:
                exhausted = expired.attempts >= expired.max_attempts
                self._requeue_lms_sync(
                    expired, failure_code="lease_budget_exhausted" if exhausted else expired.failure_code,
                    exhausted=exhausted, available_at=now,
                )
            else:
                expired.lease_expires_at = None
                if expired.attempts >= expired.max_attempts:
                    expired.state, expired.failure_code = "failed", "lease_budget_exhausted"
                else:
                    expired.state, expired.available_at = "pending", now
            self._session.flush()
        candidates = scope
        if include_lms_sync and allowed_job_ids is None and self._session.scalar(
            select(RagLibraryJob.id).where(
                RagLibraryJob.kind == LMS_SYNC_JOB_KIND, RagLibraryJob.state == "processing",
            ).limit(1)
        ) is not None:
            # One sync at a time: a pending sync waits for the running one.
            candidates = (*scope, RagLibraryJob.kind != LMS_SYNC_JOB_KIND)
        job = self._claimable_job(
            (RagLibraryJob.state == "pending", RagLibraryJob.available_at <= now, *candidates),
            (RagLibraryJob.available_at, RagLibraryJob.created_at, RagLibraryJob.id),
        )
        if job is None:
            return None
        if job.attempts >= job.max_attempts:
            job.state, job.failure_code = "failed", "attempt_budget_exhausted"
            if job.kind == LMS_SYNC_JOB_KIND:
                job.job_key = _lms_sync_done_key(job.id)
            return None
        if job.kind == LMS_SYNC_JOB_KIND:
            # The running slot is the backstop for the check above: a second
            # claimer that raced past it loses on the UNIQUE key and claims
            # nothing (its savepoint is rolled back, its transaction stays
            # usable).
            targets = LmsSyncTargets.from_json(job.lms_sync_targets)
            options = LmsSyncOptions.from_json(job.lms_sync_options)
            try:
                with self._session.begin_nested():
                    job.job_key = _LMS_SYNC_RUNNING_KEY
                    self._session.flush()
            except IntegrityError:
                return None
        else:
            targets, options = None, None
        job.state = "processing"
        job.attempts += 1
        job.lease_fence += 1
        job.lease_expires_at = now + timedelta(seconds=lease_seconds)
        self._session.flush()
        return ClaimedLibraryJob(
            job.id, job.resource_id, job.version_id, job.kind, job.lease_fence, job.attempts,
            job.request_id, job.trace_id, job.traceparent, targets, options,
            created_at=_aware_utc(job.created_at), available_at=_aware_utc(job.available_at),
            claimed_at=_aware_utc(now),
        )

    def _claimable_job(self, conditions: tuple, ordering: tuple) -> RagLibraryJob | None:
        # Discover without a lock, then lock in the same order as completion.
        # Recheck eligibility under the job lock: another worker may have won.
        targets = self._session.execute(select(
            RagLibraryJob.id, RagLibraryJob.resource_id, RagLibraryJob.version_id,
        ).where(*conditions).order_by(*ordering).limit(_LEASE_LOCK_BATCH)).all()
        for target in targets:
            if target.resource_id is not None and target.version_id is not None:
                resource = self._session.scalar(select(RagLibraryResource.id).where(
                    RagLibraryResource.id == target.resource_id,
                ).with_for_update(skip_locked=True))
                if resource is None:
                    continue
                version = self._session.scalar(select(RagLibraryVersion.id).where(
                    RagLibraryVersion.id == target.version_id, RagLibraryVersion.resource_id == target.resource_id,
                ).with_for_update(skip_locked=True))
                if version is None:
                    continue
            job = self._session.scalar(select(RagLibraryJob).where(
                RagLibraryJob.id == target.id, *conditions,
            ).with_for_update(skip_locked=True).execution_options(populate_existing=True))
            if job is not None:
                return job
        return None

    def due_gpu_job_exists(self, now: datetime) -> bool:
        """Is an ``index``/``reindex`` job due (pending, or its lease expired)?  One cheap row (C1)."""

        return self._session.scalar(
            select(RagLibraryJob.id).where(
                RagLibraryJob.kind.in_(("index", "reindex")),
                or_(
                    and_(RagLibraryJob.state == "pending", RagLibraryJob.available_at <= now),
                    and_(
                        RagLibraryJob.state == "processing", RagLibraryJob.lease_expires_at.is_not(None),
                        RagLibraryJob.lease_expires_at <= now,
                    ),
                ),
            ).limit(1)
        ) is not None

    def request_lms_sync(
        self, *, targets: LmsSyncTargets | None, delay_seconds: int, options: LmsSyncOptions | None = None,
    ) -> RagLibraryJob:
        """Queue one LMS sync, or merge into the one already waiting (M13 T12).

        ``targets`` ``None`` means the whole catalogue.  At most one sync is
        pending: a request that finds it merges its scope into it and keeps
        its ``available_at``, so every notice inside one debounce window
        becomes one job (``delay_seconds`` is that window for the first
        notice).  A sync already running is left alone; the pending one runs
        after it.  Server-side only: the notify route and the periodic
        scheduler call it, never a browser value.

        ``options`` (C2) are the operator's switches; a request that finds a
        pending sync ORs them into it.
        """
        if isinstance(delay_seconds, bool) or not isinstance(delay_seconds, int) or not 0 <= delay_seconds <= _LMS_SYNC_MAX_DELAY_SECONDS:
            raise LibraryConflict("LMS sync delay is invalid")
        if targets is not None and not isinstance(targets, LmsSyncTargets):
            raise LibraryConflict("LMS sync targets are invalid")
        if options is not None and not isinstance(options, LmsSyncOptions):
            raise LibraryConflict("LMS sync options are invalid")
        encoded = None if targets is None else targets.to_json()
        encoded_options = None if options is None or not options.any() else options.to_json()
        pending = self._pending_lms_sync()
        if pending is None:
            job = RagLibraryJob(
                job_key=_LMS_SYNC_PENDING_KEY, resource_id=None, version_id=None, kind=LMS_SYNC_JOB_KIND,
                max_attempts=_LMS_SYNC_MAX_ATTEMPTS, available_at=utc_now() + timedelta(seconds=delay_seconds),
                lms_sync_targets=encoded, lms_sync_options=encoded_options,
            )
            try:
                with self._session.begin_nested():
                    self._session.add(job)
                    self._session.flush()
            except IntegrityError:
                pending = self._pending_lms_sync()
                if pending is None:
                    raise LibraryConflict("LMS sync was queued concurrently") from None
            else:
                queue_library_audit(self._session, actor_user_id=LMS_SYNC_APPROVER, action="job_lms_sync_queued")
                return job
        pending.lms_sync_targets = _merged_lms_sync_targets(pending.lms_sync_targets, encoded)
        pending.lms_sync_options = _merged_lms_sync_options(pending.lms_sync_options, encoded_options)
        self._session.flush()
        return pending

    def ensure_periodic_lms_sync(self, *, interval_seconds: int) -> bool:
        """Queue a full LMS reconciliation when the last one is older than the interval.

        Reordering lessons or deleting a chapter in the LMS writes no document
        event (R1), so a periodic full sync is what eventually catches it.
        An existing full pending/running sync suppresses a duplicate. When
        due, targeted pending work is widened through request_lms_sync; a
        running targeted job is left untouched and one full waits behind it.
        Also prunes finished sync rows older than ``_LMS_SYNC_HISTORY_DAYS``.
        Returns whether a full sync was queued or pending scope widened.
        """
        if isinstance(interval_seconds, bool) or not isinstance(interval_seconds, int) or not 60 <= interval_seconds <= 7 * 86_400:
            raise LibraryConflict("LMS sync interval is invalid")
        now = utc_now()
        full_busy = self._session.scalar(select(RagLibraryJob.id).where(
            RagLibraryJob.kind == LMS_SYNC_JOB_KIND, RagLibraryJob.state.in_(("pending", "processing")),
            RagLibraryJob.lms_sync_targets.is_(None),
        ).limit(1))
        if full_busy is not None:
            return False
        last_full = self._session.scalar(select(func.max(RagLibraryJob.created_at)).where(
            RagLibraryJob.kind == LMS_SYNC_JOB_KIND, RagLibraryJob.lms_sync_targets.is_(None),
        ))
        if last_full is not None and last_full > now - timedelta(seconds=interval_seconds):
            return False
        self._session.execute(delete(RagLibraryJob).where(
            RagLibraryJob.kind == LMS_SYNC_JOB_KIND,
            RagLibraryJob.state.in_(("completed", "failed", "cancelled")),
            RagLibraryJob.created_at < now - timedelta(days=_LMS_SYNC_HISTORY_DAYS),
        ))
        self.request_lms_sync(targets=None, delay_seconds=0)
        return True

    def _pending_lms_sync(self) -> RagLibraryJob | None:
        return self._session.scalar(select(RagLibraryJob).where(
            RagLibraryJob.job_key == _LMS_SYNC_PENDING_KEY,
        ).with_for_update())

    def _requeue_lms_sync(self, job: RagLibraryJob, *, failure_code: str | None, exhausted: bool, available_at: datetime) -> None:
        """Move a sync out of the running slot: back to pending, merged, or finished.

        A retry must not take a second pending slot: when another sync is
        already waiting, this one's scope is merged into it and this row ends
        ``cancelled`` (``lms_sync_merged``).
        """
        job.lease_expires_at = None
        job.failure_code = failure_code
        if exhausted:
            job.state = "failed"
            job.job_key = _lms_sync_done_key(job.id)
            return
        pending = self._pending_lms_sync()
        if pending is not None and pending.id != job.id:
            pending.lms_sync_targets = _merged_lms_sync_targets(pending.lms_sync_targets, job.lms_sync_targets)
            pending.lms_sync_options = _merged_lms_sync_options(pending.lms_sync_options, job.lms_sync_options)
            pending.available_at = min(pending.available_at, available_at)
            job.state, job.failure_code = "cancelled", "lms_sync_merged"
            job.job_key = _lms_sync_done_key(job.id)
            return
        job.state, job.available_at = "pending", available_at
        job.job_key = _LMS_SYNC_PENDING_KEY

    def complete_job(
        self, *, job_id: UUID, lease_fence: int, indexed_text_digest: str | None = None, index_profile: str | None = None
    ) -> RagLibraryJob:
        job = self._job_fenced(job_id, lease_fence)
        stale_version: RagLibraryVersion | None = None
        if job.kind == LMS_SYNC_JOB_KIND:
            job.state, job.completed_at, job.lease_expires_at, job.failure_code = "completed", utc_now(), None, None
            job.job_key = _lms_sync_done_key(job.id)
            self._session.flush()
            return job
        if job.kind in {"index", "reindex"}:
            if indexed_text_digest is None:
                raise LibraryConflict("index completion requires a verified text digest")
            version = self._version_for_resource(job.version_id, job.resource_id, lock=True)
            self._require_claimed_index_profile(version, index_profile)
            self.mark_index_verified(version_id=job.version_id, indexed_text_digest=indexed_text_digest)
            if version.state == "staged":
                version.state = "ready"
            resource = self._resource_locked(job.resource_id)
            # A private upload switches as soon as its index is verified.  So
            # does an LMS-mirrored public resource (decision ق-D, M13 T12):
            # the LMS is the source of truth, and the verified index is the
            # gate.  Any other public version waits for a moderator.
            lms_owned = (
                resource.scope == "public" and resource.lms_source_key is not None
                and resource.publication_state not in {"deletion_pending", "deleted"}
                and version.created_by_user_id == LMS_SYNC_APPROVER
                and not self._lms_unpublished_by_moderator(resource)
            )
            if resource.scope == "private" or lms_owned:
                superseded = None
                source_id = self._session.scalar(select(_reindex_sources.c.reindex_source_id).where(_reindex_sources.c.id == version.id))
                newer_active = source_id is not None and resource.active_version_id != source_id
                if resource.active_version_id is not None and resource.active_version_id != version.id:
                    prior = self._version_for_resource(resource.active_version_id, resource.id, lock=True)
                    if prior.state == "active" and prior.version_number > version.version_number:
                        # M13 T10 review: a slower job for an older version
                        # (a reindex staged before the student's newer
                        # upload) must never replace that upload, and must
                        # never queue the newer version's destructive
                        # cleanup.  The stale version is cleaned up instead.
                        newer_active = True
                    elif prior.state == "active" and not newer_active:
                        prior.state = "superseded"
                        superseded = prior
                if newer_active:
                    stale_version = version
                else:
                    version.state = "active"
                    resource.active_version_id = version.id
                    if lms_owned:
                        version.approved_by_user_id, version.approved_at = LMS_SYNC_APPROVER, utc_now()
                        resource.publication_state = "published"
                        queue_library_audit(
                            self._session, actor_user_id=LMS_SYNC_APPROVER, action="version_activated",
                            resource_id=resource.id, version_id=version.id,
                        )
                    else:
                        resource.publication_state = "private"
                if superseded is not None:
                    # M13 T10: the same rule as ``activate_version``.  The
                    # fenced worker has no actor, so the audit event names
                    # the resource owner whose upload caused the switch (or
                    # the LMS sync, for an LMS resource).
                    self._session.flush()
                    self._queue_version_cleanup(
                        resource, superseded,
                        audit_user_id=LMS_SYNC_APPROVER if lms_owned else resource.owner_user_id,
                    )
        elif job.kind == "cleanup":
            now = utc_now()
            version = self._version_for_resource(job.version_id, job.resource_id, lock=True)
            if version.state != "deletion_pending":
                raise LibraryConflict("cleanup target is not deletion pending")
            self._session.execute(delete(RagLibrarySearchLease).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at <= now))
            if self._session.scalar(select(RagLibrarySearchLease.id).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at > now).with_for_update()) is not None:
                raise LibraryConflict("active search lease prevents cleanup completion")
            # The worker has already removed the DB-authorized original and
            # vectors.  Keep only non-content tombstone provenance; a deleted
            # private source must not remain readable from SQL.
            version.extracted_text = None
            version.extraction_manifest = None
            version.original_relative_path = None
            version.source_url = None
            version.state = "deleted"
        # A retryable external outage is historical attempt state, not a
        # terminal failure once this fenced completion succeeds. The audit
        # trail still records the retry/attempt count; the live job status
        # must not advertise a stale failure to the UI or reconciler.
        job.state, job.completed_at, job.lease_expires_at, job.failure_code = "completed", utc_now(), None, None
        self._session.flush()
        if stale_version is not None:
            # Queued only after this job is completed, so the cleanup fence
            # does not cancel the very job that is finishing here.
            stale_resource = self._resource_locked(job.resource_id)
            self._queue_version_cleanup(
                stale_resource, stale_version, audit_user_id=stale_resource.owner_user_id or LMS_SYNC_APPROVER,
            )
        return job

    def verify_claimed_index(
        self, *, job_id: UUID, lease_fence: int, indexed_text_digest: str, index_profile: str | None = None
    ) -> RagLibraryVersion:
        """Persist Qdrant's exact text proof while the worker still holds its fence."""
        job = self._job_fenced(job_id, lease_fence)
        if job.kind not in {"index", "reindex"}:
            raise LibraryConflict("only an index job may verify indexed text")
        version = self._version_for_resource(job.version_id, job.resource_id, lock=True)
        self._require_claimed_index_profile(version, index_profile)
        return self.mark_index_verified(version_id=job.version_id, indexed_text_digest=indexed_text_digest)

    def fail_job(
        self, *, job_id: UUID, lease_fence: int, failure_code: str, retryable: bool, refund_attempt: bool = False,
    ) -> RagLibraryJob:
        """End one attempt.  ``refund_attempt`` (2026-11-04): the model was only
        cold, so the attempt is given back and the job waits at the queue's head."""

        job = self._job_fenced(job_id, lease_fence)
        self._require_text(failure_code, "failure code", 64)
        if refund_attempt and retryable and job.kind != LMS_SYNC_JOB_KIND:
            job.attempts = max(0, job.attempts - 1)
            job.state, job.available_at, job.lease_expires_at = "pending", utc_now(), None
            job.failure_code = failure_code
            self._session.flush()
            return job
        if job.kind == LMS_SYNC_JOB_KIND:
            retry = retryable and job.attempts < job.max_attempts
            delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * (2 ** max(0, job.attempts - 1)))
            self._requeue_lms_sync(
                job, failure_code=failure_code, exhausted=not retry, available_at=utc_now() + timedelta(seconds=delay),
            )
            self._session.flush()
            return job
        if retryable and job.attempts < job.max_attempts:
            delay = min(_RETRY_MAX_SECONDS, _RETRY_BASE_SECONDS * (2 ** max(0, job.attempts - 1)))
            job.state, job.available_at, job.lease_expires_at = "pending", utc_now() + timedelta(seconds=delay), None
        else:
            job.state, job.lease_expires_at = "failed", None
            if job.kind in {"index", "reindex"} and failure_code in LMS_EXTRACTION_FAILURE_CODES:
                self._record_lms_extraction_refusal(job, failure_code=failure_code)
        job.failure_code = failure_code
        self._session.flush()
        return job

    def _record_lms_extraction_refusal(self, job: RagLibraryJob, *, failure_code: str) -> None:
        """Keep which extraction policy refused an LMS version (M13 F3).

        Only for a version the LMS sync staged and that has no extraction
        yet: an upload is never extracted tolerantly, and a version with a
        retained snapshot is not a refusal.  The record holds no text; a
        refused version is terminal (its index job is never re-run, and
        ``stage_reindex_version`` needs a text snapshot it does not have), so
        nothing reads it as a retained manifest.  The next sync compares its
        policy version with ``LMS_EXTRACTION_POLICY_VERSION``.
        """
        if job.version_id is None or job.resource_id is None:
            return
        version = self._session.get(RagLibraryVersion, job.version_id)
        resource = self._session.get(RagLibraryResource, job.resource_id)
        if (
            version is None or resource is None or resource.lms_source_key is None
            or version.created_by_user_id != LMS_SYNC_APPROVER
            or version.extracted_text is not None or version.extraction_manifest is not None
        ):
            return
        version.extraction_manifest = _lms_extraction_refusal_json(
            policy_version=LMS_EXTRACTION_POLICY_VERSION, failure_code=failure_code, retry_requested=False,
        )

    def request_lms_extraction_retry(self, *, actor: LibraryActor) -> int:
        """Ask the next LMS sync to stage again every LMS resource refused by extraction.

        For the operator's ``tools/lms_sync run --retry-needs-review``: every
        LMS resource whose latest attempt was refused by extraction
        (``needs_review`` and the other extraction refusals) gets
        ``retry_requested`` on its refusal record, so the next sync restages
        it once even when its content and the extraction policy are
        unchanged.  Returns how many were marked.  Moderator only.
        """
        self._require_moderator(actor)
        marked = 0
        for state in self.list_lms_resources(actor=actor):
            if (
                state.publication_state in {"deletion_pending", "deleted"} or state.latest_version_id is None
                or state.latest_job_state != "failed"
                or state.latest_job_failure_code not in LMS_EXTRACTION_FAILURE_CODES
            ):
                continue
            version = self._session.get(RagLibraryVersion, state.latest_version_id, with_for_update=True)
            if version is None or version.extracted_text is not None:
                continue
            existing = _lms_extraction_refusal(version.extraction_manifest)
            if version.extraction_manifest is not None and existing is None:
                continue  # never overwrite anything that is not a refusal record
            version.extraction_manifest = _lms_extraction_refusal_json(
                policy_version=None if existing is None else existing[0],
                failure_code=state.latest_job_failure_code or "extraction_rejected", retry_requested=True,
                retry_spent=None if existing is None else existing[2],
            )
            marked += 1
        self._session.flush()
        return marked

    def consume_lms_extraction_retry(self, *, actor: LibraryActor, version_id: UUID) -> bool:
        """Record that a due extraction retry was spent without staging a version (M13 F3 review).

        For the LMS sync, when the retry of an extraction refusal ends before
        a version is staged (the LMS refused the file, its bytes were
        invalid, the source key conflicted): the operator's request is
        cleared and the current ``LMS_EXTRACTION_POLICY_VERSION`` is recorded
        as spent, so the next periodic sync does not fetch the same file
        again.  A later policy change or a new operator request retries it.
        Returns whether a record was written.  Moderator only.
        """
        self._require_moderator(actor)
        version = self._session.get(RagLibraryVersion, version_id, with_for_update=True)
        if version is None or version.extracted_text is not None:
            return False
        job = self._session.scalars(select(RagLibraryJob).where(
            RagLibraryJob.version_id == version.id, RagLibraryJob.kind.in_(("index", "reindex")),
        ).order_by(RagLibraryJob.created_at.desc(), RagLibraryJob.id.desc()).limit(1)).first()
        if job is None or job.state != "failed" or job.failure_code not in LMS_EXTRACTION_FAILURE_CODES:
            return False
        existing = _lms_extraction_refusal(version.extraction_manifest)
        if version.extraction_manifest is not None and existing is None:
            return False  # never overwrite anything that is not a refusal record
        version.extraction_manifest = _lms_extraction_refusal_json(
            policy_version=None if existing is None else existing[0], failure_code=job.failure_code,
            retry_requested=False, retry_spent=LMS_EXTRACTION_POLICY_VERSION,
        )
        self._session.flush()
        return True

    def acquire_search_lease(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID, holder: str, seconds: int) -> SearchLease:
        if not 1 <= seconds <= _SEARCH_LEASE_MAX_SECONDS:
            raise LibraryConflict("search lease duration is invalid")
        self._require_text(holder, "search lease holder", 128)
        resource = self._resource_locked(resource_id)
        self._require_resource_reader(actor, resource)
        version = self._version_for_resource(version_id, resource.id, lock=True)
        if resource.active_version_id != version.id or version.state != "active":
            raise LibraryConflict("search requires the active version")
        now = utc_now()
        self._session.execute(delete(RagLibrarySearchLease).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at <= now))
        lease = self._session.scalar(select(RagLibrarySearchLease).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.holder == holder).with_for_update())
        if lease is None:
            lease = RagLibrarySearchLease(resource_id=resource.id, version_id=version.id, holder=holder, expires_at=now + timedelta(seconds=seconds))
            self._session.add(lease)
        else:
            lease.expires_at = now + timedelta(seconds=seconds)
        self._session.flush()
        return SearchLease(lease.id, resource.id, version.id, holder)

    def acquire_search_leases(
        self, *, actor: LibraryActor, pairs: Sequence[tuple[UUID, UUID]], holder: str, seconds: int,
    ) -> dict[UUID, SearchLease]:
        """Lease many active versions in one transaction (B1, release 2026-11-08).

        ``pairs`` are ``(resource_id, version_id)``.  The resources and then
        the versions are locked in shared mode, each in id order: concurrent
        searches never wait on each other, while a cleanup or an activation
        (which locks a resource and then its version exclusively) waits until
        the leases are committed, and then sees them.  Every pair is checked
        again under the locks exactly as :meth:`acquire_search_lease` checks
        one.  Returns one lease per resource id; nothing is leased when any
        pair fails.
        """
        if not 1 <= seconds <= _SEARCH_LEASE_MAX_SECONDS:
            raise LibraryConflict("search lease duration is invalid", code="search_lease_invalid")
        self._require_text(holder, "search lease holder", 128)
        wanted = dict(pairs)
        if len(wanted) != len(pairs) or not wanted:
            raise LibraryConflict("search lease selection is invalid", code="search_lease_invalid")
        resources: dict[UUID, RagLibraryResource] = {}
        versions: dict[UUID, RagLibraryVersion] = {}
        resource_ids = sorted(wanted, key=str)
        version_ids = sorted(wanted.values(), key=str)
        for batch in _batched(resource_ids, _LEASE_LOCK_BATCH):
            resources.update((row.id, row) for row in self._session.scalars(
                select(RagLibraryResource).where(RagLibraryResource.id.in_(batch))
                .order_by(RagLibraryResource.id).with_for_update(read=True)))
        for batch in _batched(version_ids, _LEASE_LOCK_BATCH):
            versions.update((row.id, row) for row in self._session.scalars(
                select(RagLibraryVersion).where(RagLibraryVersion.id.in_(batch))
                .order_by(RagLibraryVersion.id).with_for_update(read=True)))
        for resource_id, version_id in wanted.items():
            resource = resources.get(resource_id)
            if resource is None:
                raise LibraryNotFound("library resource not found")
            self._require_resource_reader(actor, resource)
            version = versions.get(version_id)
            if version is None or version.resource_id != resource.id:
                raise LibraryNotFound("library version is not part of this resource")
            if resource.active_version_id != version.id or version.state != "active":
                raise LibraryConflict("search requires the active version", code="search_inactive_version")
        now = utc_now()
        expires_at = now + timedelta(seconds=seconds)
        for batch in _batched(version_ids, _LEASE_LOCK_BATCH):
            # 2026-11-11 (one-container test, 80 users on one course): the
            # range delete ran on every acquisition and locked rows other
            # requests were deleting by holder -- InnoDB deadlocks, 1-1.4% of
            # retrievals failed.  An expired lease exists only after a crashed
            # request, so a lock-free read decides first; the delete (and its
            # locks) runs only when there is something to delete.
            expired = self._session.scalar(
                select(RagLibrarySearchLease.id).where(
                    RagLibrarySearchLease.version_id.in_(batch), RagLibrarySearchLease.expires_at <= now,
                ).limit(1))
            if expired is not None:
                self._session.execute(delete(RagLibrarySearchLease).where(
                    RagLibrarySearchLease.version_id.in_(batch), RagLibrarySearchLease.expires_at <= now))
        # A holder names one request, so its own earlier leases are read
        # without a lock (no gap lock that a concurrent insert could meet).
        existing: dict[UUID, RagLibrarySearchLease] = {}
        for batch in _batched(version_ids, _LEASE_LOCK_BATCH):
            existing.update((row.version_id, row) for row in self._session.scalars(
                select(RagLibrarySearchLease).where(
                    RagLibrarySearchLease.holder == holder, RagLibrarySearchLease.version_id.in_(batch))))
        leases: dict[UUID, RagLibrarySearchLease] = {}
        for resource_id, version_id in wanted.items():
            lease = existing.get(version_id)
            if lease is None:
                lease = RagLibrarySearchLease(id=uuid4(), resource_id=resource_id, version_id=version_id,
                                              holder=holder, expires_at=expires_at)
                self._session.add(lease)
            else:
                lease.expires_at = expires_at
            leases[resource_id] = lease
        self._session.flush()
        return {resource_id: SearchLease(lease.id, resource_id, lease.version_id, holder)
                for resource_id, lease in leases.items()}

    def release_search_lease(self, *, lease_id: UUID, holder: str) -> None:
        lease = self._session.scalar(select(RagLibrarySearchLease).where(RagLibrarySearchLease.id == lease_id).with_for_update())
        if lease is None:
            return
        if lease.holder != holder:
            raise LibraryAccessDenied("search lease holder does not match")
        self._session.delete(lease)

    def release_search_leases(self, *, holder: str) -> int:
        """Delete every lease of one holder in one statement (B1); returns the count.

        Uses ``ix_rag_library_search_leases_holder``.  A holder names one
        search request, so this releases exactly what that request leased.
        """
        self._require_text(holder, "search lease holder", 128)
        result = self._session.execute(delete(RagLibrarySearchLease).where(RagLibrarySearchLease.holder == holder))
        return int(result.rowcount or 0)

    def get_search_capture_chunk_provenance(
        self,
        *,
        lease_id: UUID,
        holder: str,
        resource_id: UUID,
        version_id: UUID,
        chunk_indices: tuple[int, ...],
    ) -> tuple[SearchCaptureChunkProvenance, ...] | None:
        """Bind an opt-in capture to the immutable snapshot held by a lease.

        A version may be superseded, unpublished, or awaiting cleanup after a
        search has acquired its lease.  That does not invalidate the in-flight
        snapshot: cleanup itself waits for this lease.  We therefore never
        consult the resource's active-version pointer here.
        """
        self._require_text(holder, "search lease holder", 128)
        if (
            not 1 <= len(chunk_indices) <= 50
            or any(isinstance(index, bool) or not isinstance(index, int) or index < 0 for index in chunk_indices)
            or len(set(chunk_indices)) != len(chunk_indices)
        ):
            raise LibraryConflict("capture chunk indices are invalid")

        # Keep the lock order compatible with cleanup (version then lease).
        # Do not require version.state/active pointer: a live lease deliberately
        # protects a superseded or deletion-pending snapshot.
        version = self._version_for_resource(version_id, resource_id, lock=True)
        lease = self._session.scalar(
            select(RagLibrarySearchLease)
            .where(RagLibrarySearchLease.id == lease_id)
            .with_for_update()
        )
        if (
            lease is None
            or lease.holder != holder
            or lease.resource_id != resource_id
            or lease.version_id != version.id
            or lease.expires_at <= utc_now()
        ):
            raise LibraryConflict("search capture lease is not live")
        if _retained_extraction_manifest(version.extraction_manifest) is None:
            return None
        try:
            manifest = json.loads(version.extraction_manifest)
            records = manifest["chunks"]
        except (TypeError, ValueError, KeyError) as error:
            raise LibraryConflict("library capture manifest is invalid") from error
        if (
            not isinstance(manifest, dict)
            or manifest.get("format") not in {"library-extraction-v2", "library-extraction-v3"}
            or not isinstance(records, list)
        ):
            raise LibraryConflict("library capture manifest is invalid")
        documents = manifest.get("documents")
        if documents is not None and not isinstance(documents, list):
            raise LibraryConflict("library capture manifest is invalid")
        if manifest["format"] == "library-extraction-v3" and documents is None:
            raise LibraryConflict("library capture manifest is invalid")
        by_index: dict[int, SearchCaptureChunkProvenance] = {}
        try:
            manifest_sha256 = sha256(version.extraction_manifest.encode("utf-8")).hexdigest()
        except UnicodeError as error:
            raise LibraryConflict("library capture manifest is invalid") from error
        for expected_index, record in enumerate(records):
            if (
                not isinstance(record, dict)
                or type(record.get("index")) is not int
                or record["index"] != expected_index
            ):
                raise LibraryConflict("library capture manifest is invalid")
            if expected_index not in chunk_indices:
                continue
            text = record.get("text")
            if not isinstance(text, str) or not text.strip():
                raise LibraryConflict("library capture manifest is invalid")
            try:
                metadata = read_manifest_chunk_page_metadata(record)
                if documents is not None:
                    validate_spans_against_documents(
                        spans=metadata.source_spans, documents=documents,
                        extracted_length=len(version.extracted_text or ""),
                    )
                # Existing semantic validation checks the policy structure and
                # its SHA-256 fingerprint. Legacy manifests with no policy are
                # valid for retrieval but cannot make an honest capture.
                semantic = read_chunk_semantic_metadata(record)
            except LibraryConflict:
                raise
            except (TypeError, ValueError, OverflowError, UnicodeError) as error:
                raise LibraryConflict("library capture manifest is invalid") from error
            if semantic.chunking is None or semantic.chunking_fingerprint is None:
                return None
            try:
                text_sha256 = sha256(text.encode("utf-8")).hexdigest()
            except UnicodeError as error:
                raise LibraryConflict("library capture manifest is invalid") from error
            by_index[expected_index] = SearchCaptureChunkProvenance(
                chunk_index=expected_index,
                extraction_manifest_sha256=manifest_sha256,
                chunk_policy_sha256=semantic.chunking_fingerprint,
                text_sha256=text_sha256,
            )
        if set(by_index) != set(chunk_indices):
            raise LibraryConflict("library capture manifest does not contain requested chunks")
        return tuple(by_index[index] for index in chunk_indices)

    def request_version_cleanup(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID) -> RagLibraryJob:
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        version = self._version_for_resource(version_id, resource.id, lock=True)
        return self._queue_version_cleanup(resource, version, audit_user_id=actor.owner_user_id)

    def _queue_version_cleanup(self, resource: RagLibraryResource, version: RagLibraryVersion, *, audit_user_id: str) -> RagLibraryJob:
        """Fence one non-active version and queue its deferred cleanup job.

        The caller holds the resource and version locks and has authorized
        the write: an actor's ``request_version_cleanup``, an activation, or
        the fenced worker completion that switched a private resource.
        """
        if resource.active_version_id == version.id:
            raise LibraryConflict("active version pointer must change before deletion")
        if version.state not in {"superseded", "staged", "ready", "failed"}:
            raise LibraryConflict("version is not eligible for cleanup")
        # Cancel a queued job immediately, but a process already inside a
        # remote embedding/upsert call cannot observe its fence until it
        # returns.  Preserve its last lease deadline before fencing it and do
        # not permit cleanup before that deadline plus a small bounded grace.
        in_flight = list(self._session.scalars(select(RagLibraryJob).where(
            RagLibraryJob.version_id == version.id,
            RagLibraryJob.kind.in_(("index", "reindex")),
            RagLibraryJob.state.in_(("pending", "processing")),
        ).with_for_update()))
        inflight_until = max(
            (index_job.lease_expires_at for index_job in in_flight if index_job.state == "processing" and index_job.lease_expires_at is not None),
            default=None,
        )
        for index_job in in_flight:
            index_job.state, index_job.lease_expires_at, index_job.failure_code = "cancelled", None, "superseded_cleanup"
            index_job.lease_fence += 1
        now = utc_now()
        self._session.execute(delete(RagLibrarySearchLease).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at <= now))
        live_until = self._session.scalar(select(RagLibrarySearchLease.expires_at).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at > now).order_by(RagLibrarySearchLease.expires_at.desc()).with_for_update())
        job = self._enqueue_locked_job(resource, version, kind="cleanup", audit_user_id=audit_user_id)
        deferred_until = live_until
        if inflight_until is not None:
            safe_after_inflight = inflight_until + timedelta(seconds=_CLEANUP_INFLIGHT_GRACE_SECONDS)
            deferred_until = max(deferred_until, safe_after_inflight) if deferred_until is not None else safe_after_inflight
        if deferred_until is not None:
            job.available_at = deferred_until
        version.state = "deletion_pending"
        self._session.flush()
        return job

    def _revive_cleanup_job(self, job: RagLibraryJob, version: RagLibraryVersion) -> RagLibraryJob:
        """Requeue a terminally failed or cancelled cleanup of a locked version.

        An automatic cleanup (M13 T10) can exhaust its attempts during a
        Qdrant outage or fail on a worker without the hybrid store.  A later
        resource deletion must then run it again rather than report a dead
        job: otherwise the version stays ``deletion_pending``, its text,
        vectors and original survive, and the resource never finalizes.  A
        fresh attempt budget and a new fence; a live search lease still
        defers it.
        """
        if job.kind != "cleanup" or job.version_id != version.id:
            raise LibraryConflict("cleanup job does not match its version")
        if job.state not in {"failed", "cancelled"}:
            return job
        now = utc_now()
        self._session.execute(delete(RagLibrarySearchLease).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at <= now))
        live_until = self._session.scalar(select(RagLibrarySearchLease.expires_at).where(RagLibrarySearchLease.version_id == version.id, RagLibrarySearchLease.expires_at > now).order_by(RagLibrarySearchLease.expires_at.desc()).with_for_update())
        job.state, job.attempts, job.failure_code = "pending", 0, None
        job.lease_expires_at, job.completed_at = None, None
        job.available_at = max(now, live_until) if live_until is not None else now
        job.lease_fence += 1
        self._session.flush()
        return job

    def mark_index_verified(self, *, version_id: UUID, indexed_text_digest: str) -> RagLibraryVersion:
        self._validate_digest(indexed_text_digest, "indexed text digest")
        version = self._session.scalar(select(RagLibraryVersion).where(RagLibraryVersion.id == version_id).with_for_update())
        if version is None or version.text_digest is None or version.text_digest != indexed_text_digest:
            raise LibraryConflict("indexed text does not prove this version")
        version.indexed_text_digest, version.index_verified_at = indexed_text_digest, utc_now()
        return version

    def mark_claimed_academic_original_deleted(self, *, job_id: UUID, lease_fence: int) -> RagLibraryVersion:
        """Fenced worker marker after it has removed a verified academic file."""
        job = self._job_fenced(job_id, lease_fence)
        if job.kind not in {"index", "reindex"}:
            raise LibraryConflict("only an index job may remove an academic original")
        resource = self._resource_locked(job.resource_id)
        version = self._version_for_resource(job.version_id, resource.id, lock=True)
        if resource.scope != "public" or version.original_retention != "academic_ephemeral" or version.text_digest is None or version.indexed_text_digest != version.text_digest:
            raise LibraryConflict("academic original is not verified for removal")
        version.original_deleted_at = utc_now()
        self._session.flush()
        return version

    def _resource_locked(self, resource_id: UUID) -> RagLibraryResource:
        resource = self._session.scalar(select(RagLibraryResource).where(RagLibraryResource.id == resource_id).with_for_update())
        if resource is None:
            raise LibraryNotFound("library resource not found")
        return resource

    def _version_for_resource(self, version_id: UUID, resource_id: UUID, *, lock: bool) -> RagLibraryVersion:
        statement = select(RagLibraryVersion).where(RagLibraryVersion.id == version_id)
        if lock:
            statement = statement.with_for_update()
        version = self._session.scalar(statement)
        if version is None or version.resource_id != resource_id:
            raise LibraryNotFound("library version is not part of this resource")
        return version

    def _job_fenced(self, job_id: UUID, lease_fence: int) -> RagLibraryJob:
        # The target columns are immutable. Read them first without a lock,
        # then take the same resource -> version -> job order as cleanup.
        target = self._session.execute(select(RagLibraryJob.resource_id, RagLibraryJob.version_id).where(
            RagLibraryJob.id == job_id,
        )).one_or_none()
        if target is not None and target.resource_id is not None and target.version_id is not None:
            self._resource_locked(target.resource_id)
            self._version_for_resource(target.version_id, target.resource_id, lock=True)
        job = self._session.scalar(select(RagLibraryJob).where(RagLibraryJob.id == job_id).with_for_update())
        if job is None or job.state != "processing" or job.lease_fence != lease_fence or job.lease_expires_at is None or job.lease_expires_at < utc_now():
            raise LibraryConflict("library job lease is stale", code="job_lease_stale")
        return job

    @staticmethod
    def _require_text(value: str, name: str, limit: int) -> None:
        if not isinstance(value, str) or not value.strip() or len(value) > limit:
            raise LibraryConflict(f"{name} is invalid")

    @staticmethod
    def _validate_digest(value: str, name: str) -> None:
        if not isinstance(value, str) or len(value) != 64 or any(char not in "0123456789abcdef" for char in value):
            raise LibraryConflict(f"{name} is invalid")

    @staticmethod
    def _require_index_profile(value: str) -> None:
        if value not in _VALID_INDEX_PROFILE:
            raise LibraryConflict("library index profile is invalid")

    def _require_claimed_index_profile(self, version: RagLibraryVersion, provided: str | None) -> None:
        """Ensure a worker verified the same server-owned profile it claimed.

        ``hybrid-v1`` is the only writable profile (D1): a historical
        ``dense-v1`` version can never complete or verify an index.  The worker
        passes its claimed context profile after Qdrant readback.
        """

        self._require_index_profile(version.index_profile)
        actual = INDEX_PROFILE if provided is None else provided
        self._require_index_profile(actual)
        if actual != version.index_profile:
            raise LibraryConflict("claimed index profile does not match version profile")

    @staticmethod
    def _require_moderator(actor: LibraryActor) -> None:
        if not actor.is_moderator():
            raise LibraryAccessDenied("moderator approval is required")

    def _validate_draft(self, actor: LibraryActor, draft: ResourceDraft) -> None:
        if draft.scope not in _VALID_SCOPE or draft.retention not in _VALID_RETENTION:
            raise LibraryConflict("library scope or retention is invalid")
        if (draft.scope == "private") != (draft.retention == "private"):
            raise LibraryConflict("original retention conflicts with resource scope")
        self._require_text(draft.course_ref, "course reference", 255)
        self._require_text(draft.title, "title", 512)
        self._validate_digest(draft.original_digest, "original digest")
        self._validate_idempotency(idempotency_key=draft.idempotency_key, request_digest=draft.request_digest)
        if draft.scope == "private" and not actor.permits_course(draft.course_ref):
            raise LibraryAccessDenied("course access is not verified")
        if draft.scope == "public":
            self._require_moderator(actor)
        # A lesson placement is university material: public only, and always an
        # imported lesson of the resource's own chapter and course.  It is set
        # by the LMS sync (with the mirrored fields below) and by a moderator's
        # own upload into an LMS lesson (2026-11-01), which has no LMS source.
        if draft.lesson_ref is not None:
            if draft.scope != "public":
                raise LibraryConflict("LMS content must be a public resource")
            self._require_text(draft.lesson_ref, "lesson reference", 255)
            self._require_lesson_placement(draft)
        mirrored_fields = (draft.component, draft.lms_source_key, draft.source_digest, draft.source_modified)
        if any(value is not None for value in mirrored_fields):
            # A mirrored LMS field always names its component and source key.
            if draft.scope != "public":
                raise LibraryConflict("LMS content must be a public resource")
            if draft.component not in LMS_RESOURCE_COMPONENTS:
                raise LibraryConflict("LMS resource component is invalid")
            if not is_lms_source_key(draft.lms_source_key):
                raise LibraryConflict("LMS source key is invalid")
            if draft.source_digest is not None:
                self._validate_digest(draft.source_digest, "LMS source digest")
            if draft.source_modified is not None and not isinstance(draft.source_modified, datetime):
                raise LibraryConflict("LMS source timestamp is invalid")

    def _require_lesson_placement(self, draft: ResourceDraft) -> None:
        """A resource's lesson is an imported lesson of its own chapter and course.

        Resolved in SQL so every alias comparison uses the column collation,
        exactly as the lookup of ``chapter_ref`` elsewhere in this core does.
        """
        if draft.chapter_ref is None:
            raise LibraryConflict("a lesson resource must name its chapter")
        chapter = aliased(RagLibraryNode)
        lesson = self._session.execute(select(RagLibraryNode.course_ref, RagLibraryNode.lms_course_ref).join(
            chapter, chapter.id == RagLibraryNode.parent_id,
        ).where(
            RagLibraryNode.local_alias == draft.lesson_ref,
            RagLibraryNode.kind == "lesson",
            chapter.local_alias == draft.chapter_ref,
            chapter.kind == "chapter",
        )).first()
        if lesson is None:
            raise LibraryConflict("lesson reference is not a lesson of the resource's chapter")
        if draft.course_ref not in {lesson.course_ref, lesson.lms_course_ref}:
            raise LibraryConflict("lesson reference is not a lesson of the resource's course")

    @classmethod
    def _validate_lms_node_facts(cls, node: AcademicNodeInput) -> None:
        if node.sort_order is not None and (
            not isinstance(node.sort_order, int) or isinstance(node.sort_order, bool) or not 0 <= node.sort_order <= 1_000_000
        ):
            raise LibraryConflict("academic node order is invalid")
        if node.source_modified is not None and not isinstance(node.source_modified, datetime):
            raise LibraryConflict("academic node source timestamp is invalid")
        if node.source_digest is not None:
            cls._validate_digest(node.source_digest, "academic node source digest")
        if node.lms_course_ref is not None:
            if not is_lms_course_ref(node.lms_course_ref):
                raise LibraryConflict("LMS course reference is invalid")
            if node.kind not in {"course", "chapter", "lesson"}:
                raise LibraryConflict("only a course, chapter or lesson carries an LMS course")

    @classmethod
    def _validate_idempotency(cls, *, idempotency_key: str | None, request_digest: str | None) -> None:
        if (idempotency_key is None) != (request_digest is None):
            raise LibraryConflict("idempotency key and request digest must be supplied together")
        if idempotency_key is not None:
            if not idempotency_key.isascii() or not idempotency_key.strip() or len(idempotency_key) > 128:
                raise LibraryConflict("idempotency key is invalid")
            cls._validate_digest(request_digest or "", "request digest")

    def _require_resource_reader(self, actor: LibraryActor, resource: RagLibraryResource) -> None:
        if not actor.permits_course(resource.course_ref) and not actor.is_moderator():
            raise LibraryAccessDenied("course access is not verified")
        if resource.scope == "private" and (
            resource.owner_user_id != actor.owner_user_id or not actor.owns_private_epoch(resource.owner_identity_epoch)
        ):
            raise LibraryAccessDenied("private resource ownership does not match")
        if resource.scope == "public" and resource.publication_state != "published" and not actor.is_moderator():
            raise LibraryAccessDenied("public resource is not published")

    def require_resource_reader(self, actor: LibraryActor, resource: RagLibraryResource) -> None:
        """The read rule of one already-loaded resource (B1's bulk search uses it)."""
        self._require_resource_reader(actor, resource)

    def _can_read_resource(self, actor: LibraryActor, resource: RagLibraryResource) -> bool:
        try:
            self._require_resource_reader(actor, resource)
        except LibraryAccessDenied:
            return False
        return True

    def _require_resource_writer(self, actor: LibraryActor, resource: RagLibraryResource) -> None:
        # Ownership first (plan 1.2, 2026-11-10): a writer who does not own the
        # resource learns nothing of its deletion state, so another student
        # cannot tell a deleted file from one that never existed.
        if resource.scope == "private":
            if (resource.owner_user_id != actor.owner_user_id or not actor.permits_course(resource.course_ref)
                    or not actor.owns_private_epoch(resource.owner_identity_epoch)):
                raise LibraryAccessDenied("private resource ownership does not match")
        else:
            self._require_moderator(actor)
        # A withdrawn resource cannot accept a replacement or revive a queued
        # version while cleanup holds its deletion fence; its tombstone says
        # so with its own code, so a repeated delete can tell the two apart.
        if resource.publication_state == "deletion_pending":
            raise LibraryConflict("resource is being deleted", code="resource_being_deleted")
        if resource.publication_state == "deleted":
            raise LibraryConflict("resource is deleted", code="resource_deleted")

    def list_nodes(self, *, actor: LibraryActor, course_ref: str, parent_alias: str | None = None) -> list[RagLibraryNode]:
        if not actor.permits_course(course_ref) and not actor.is_moderator():
            raise LibraryAccessDenied("course access is not verified")
        statement = select(RagLibraryNode).where(RagLibraryNode.course_ref == course_ref).order_by(RagLibraryNode.kind, RagLibraryNode.title, RagLibraryNode.id)
        if parent_alias is not None:
            parent = self._session.scalar(select(RagLibraryNode).where(RagLibraryNode.local_alias == parent_alias))
            if parent is None or parent.course_ref != course_ref:
                raise LibraryNotFound("academic parent alias is unavailable")
            statement = statement.where(RagLibraryNode.parent_id == parent.id)
        return list(self._session.scalars(statement))

    def get_resource_metadata(self, *, actor: LibraryActor, resource_id: UUID) -> RagLibraryResource:
        resource = self._resource_locked(resource_id)
        if resource.publication_state == "deleted":
            raise LibraryNotFound("library resource is deleted")
        self._require_resource_reader(actor, resource)
        return resource

    def get_active_version(self, *, actor: LibraryActor, resource_id: UUID) -> RagLibraryVersion:
        resource = self.get_resource_metadata(actor=actor, resource_id=resource_id)
        if resource.active_version_id is None:
            raise LibraryNotFound("resource has no active version")
        return self._version_for_resource(resource.active_version_id, resource.id, lock=False)

    def list_resource_versions(self, *, actor: LibraryActor, resource_id: UUID) -> list[RagLibraryVersion]:
        resource = self.get_resource_metadata(actor=actor, resource_id=resource_id)
        return list(self._session.scalars(select(RagLibraryVersion).where(RagLibraryVersion.resource_id == resource.id).order_by(RagLibraryVersion.version_number.desc())))

    def get_job(self, *, actor: LibraryActor, job_id: UUID) -> RagLibraryJob:
        job = self._session.scalar(select(RagLibraryJob).where(RagLibraryJob.id == job_id))
        if job is None:
            raise LibraryNotFound("library job not found")
        resource = self._resource_locked(job.resource_id)
        self._require_resource_reader(actor, resource)
        return job

    def get_claimed_index_context(self, *, job_id: UUID, lease_fence: int) -> ClaimedIndexContext:
        """Worker-only fence check; callers never query models around this port."""
        job = self._job_fenced(job_id, lease_fence)
        if job.kind not in {"index", "reindex"}:
            raise LibraryConflict("job is not an index job")
        resource = self._resource_locked(job.resource_id)
        version = self._version_for_resource(job.version_id, resource.id, lock=True)
        if version.state not in {"staged", "ready", "active", "superseded"}:
            raise LibraryConflict("index job source is incomplete")
        if version.extracted_text is None:
            if version.source_kind == "file":
                source_complete = all((version.original_relative_path, version.original_digest, version.source_name, version.source_media_type))
            else:
                # URL ingestion has no original snapshot until the worker has
                # fetched it.  The URL itself is the only permitted source at
                # this stage; a later fenced write makes the snapshot durable.
                source_complete = all((version.source_url, version.source_name, version.source_media_type))
            if not source_complete:
                raise LibraryConflict("index job source is incomplete")
        return ClaimedIndexContext(
            job_id=job.id, lease_fence=lease_fence, resource_id=resource.id, version_id=version.id,
            scope=resource.scope, owner_user_id=resource.owner_user_id, course_ref=resource.course_ref,
            chapter_ref=resource.chapter_ref, version_number=version.version_number,
            original_relative_path=version.original_relative_path, original_digest=version.original_digest,
            source_name=version.source_name, source_media_type=version.source_media_type,
            source_kind=version.source_kind, source_url=version.source_url,
            extracted_text=version.extracted_text, text_digest=version.text_digest,
            extraction_manifest=_retained_extraction_manifest(version.extraction_manifest),
            index_profile=version.index_profile,
            # The resource title is university display text; a private
            # upload's title (usually its file name) stays out of Qdrant.
            lesson_ref=resource.lesson_ref, component=resource.component,
            resource_title=resource.title if resource.scope == "public" else None,
            lesson_title=self._lesson_title(resource.lesson_ref), course_title=self._course_title(resource.course_ref),
            # Decision ق-K: only LMS-mirrored content is extracted tolerantly.
            extraction_policy=(
                "lms_tolerant"
                if resource.lms_source_key is not None and version.created_by_user_id == LMS_SYNC_APPROVER
                else "strict"
            ),
            trace_title=resource.title,
            chapter_title=self._chapter_title(resource.chapter_ref, resource.course_ref),
        )

    def _chapter_title(self, chapter_ref: str | None, course_ref: str) -> str | None:
        """Display title of the chapter a resource is placed under, if any (B6)."""
        if chapter_ref is None:
            return None
        node = self._session.scalar(select(RagLibraryNode).where(
            RagLibraryNode.local_alias == chapter_ref, RagLibraryNode.kind == "chapter",
            RagLibraryNode.course_ref == course_ref,
        ))
        return None if node is None else (node.display_title or node.title)

    def _lms_unpublished_by_moderator(self, resource: RagLibraryResource) -> bool:
        """A draft LMS resource that was published before was unpublished by a moderator.

        That decision outlives LMS edits: a new LMS version of it waits for a
        moderator (it stays ``ready``) instead of re-publishing by itself.
        """
        if resource.publication_state != "draft" or resource.active_version_id is not None:
            return False
        return self._session.scalar(select(RagLibraryVersion.id).where(
            RagLibraryVersion.resource_id == resource.id, RagLibraryVersion.approved_at.is_not(None),
        ).limit(1)) is not None

    def _lesson_title(self, lesson_ref: str | None) -> str | None:
        """Display title of the lesson a resource is placed under, if any."""
        if lesson_ref is None:
            return None
        node = self._session.scalar(select(RagLibraryNode).where(
            RagLibraryNode.local_alias == lesson_ref, RagLibraryNode.kind == "lesson",
        ))
        return None if node is None else (node.display_title or node.title)

    def _course_title(self, course_ref: str) -> str | None:
        """Display title of a resource's course, by programme or LMS key.

        A programme-scoped ``course_ref`` names one course node.  An LMS key
        (``lms-course/...``) is the ``course_ref`` of exactly one canonical LMS
        course node (decision ق-W) and is also carried, as ``lms_course_ref``,
        by every programme course node linked to it, each with its own
        programme title.  The node whose own ``course_ref`` is the key always
        wins, so the title is the LMS title and the same for every job; the
        ``id`` tie-break only orders programme nodes when no canonical node
        exists.  Display only: never an authorization input.
        """
        node = self._session.scalar(select(RagLibraryNode).where(
            RagLibraryNode.kind == "course",
            or_(RagLibraryNode.course_ref == course_ref, RagLibraryNode.lms_course_ref == course_ref),
        ).order_by(case((RagLibraryNode.course_ref == course_ref, 0), else_=1), RagLibraryNode.id).limit(1))
        return None if node is None else (node.display_title or node.title)

    def get_claimed_cleanup_context(self, *, job_id: UUID, lease_fence: int) -> ClaimedCleanupContext:
        job = self._job_fenced(job_id, lease_fence)
        if job.kind != "cleanup":
            raise LibraryConflict("job is not a cleanup job")
        resource = self._resource_locked(job.resource_id)
        version = self._version_for_resource(job.version_id, resource.id, lock=True)
        if version.state != "deletion_pending":
            raise LibraryConflict("cleanup target is not deletion pending")
        # Reindex versions can share an immutable original.  If an active or
        # staged reference remains, cleanup must never unlink it.  If every
        # surviving reference is deletion-pending, exactly one deterministic
        # version owns physical removal; parallel cleanup workers otherwise
        # could each defer to the other and orphan the file.
        cleanup_path = None
        if version.original_relative_path is not None:
            references = list(self._session.execute(
                select(RagLibraryVersion.id, RagLibraryVersion.state).where(
                    RagLibraryVersion.original_relative_path == version.original_relative_path,
                    RagLibraryVersion.state != "deleted",
                ).order_by(RagLibraryVersion.id)
            ))
            if references and all(state == "deletion_pending" for _, state in references):
                if references[0][0] == version.id:
                    cleanup_path = version.original_relative_path
        return ClaimedCleanupContext(
            job.id, lease_fence, resource.id, version.id, resource.scope,
            resource.course_ref, version.version_number, version.indexed_text_digest,
            cleanup_path,
            version.original_retention,
            version.index_profile,
            version.original_digest,
        )

    def request_resource_deletion(self, *, actor: LibraryActor, resource_id: UUID) -> list[RagLibraryJob]:
        """Withdraw a resource and durably queue deletion after every live lease expires."""
        resource = self._resource_locked(resource_id)
        self._require_resource_writer(actor, resource)
        if resource.active_version_id is not None:
            if resource.scope == "public":
                self.unpublish_resource(actor=actor, resource_id=resource.id)
            else:
                active = self._version_for_resource(resource.active_version_id, resource.id, lock=True)
                active.state, resource.active_version_id = "superseded", None
        versions = list(self._session.scalars(select(RagLibraryVersion).where(RagLibraryVersion.resource_id == resource.id, RagLibraryVersion.state != "deleted").with_for_update()))
        # Queue every cleanup while the resource is still writable.  The
        # resource deletion fence is installed only after those calls have
        # obtained their own version locks.
        jobs = []
        for version in versions:
            if version.state == "deletion_pending":
                # An activation already queued this superseded version's
                # cleanup (M13 T10).  Report that job instead of refusing.
                existing = self._existing_job(kind="cleanup", version_id=version.id)
                if existing is None:
                    raise LibraryConflict("deletion-pending version has no cleanup job")
                jobs.append(self._revive_cleanup_job(existing, version))
                continue
            jobs.append(self.request_version_cleanup(actor=actor, resource_id=resource.id, version_id=version.id))
        resource.publication_state = "deletion_pending"
        # B3: a re-upload of the same file after a delete is a new upload.
        resource.private_content_key = None
        self._audit(actor, resource_id=resource.id, action="resource_deletion_requested")
        self._session.flush()
        return jobs

    def finalize_resource_deletion(self, *, resource_id: UUID) -> None:
        """Worker-only tombstone after all fenced cleanup jobs finished.

        The resource row remains so its audit FK continues to identify the
        action, but no source content, active pointer, or readable listing
        survives deletion.
        """
        resource = self._resource_locked(resource_id)
        if resource.publication_state != "deletion_pending" or resource.active_version_id is not None:
            raise LibraryConflict("resource deletion was not requested")
        remaining = self._session.scalar(select(RagLibraryVersion.id).where(RagLibraryVersion.resource_id == resource.id, RagLibraryVersion.state != "deleted").limit(1))
        if remaining is not None:
            raise LibraryConflict("resource has versions awaiting cleanup")
        if self._session.scalar(select(RagLibrarySearchLease.id).where(RagLibrarySearchLease.resource_id == resource.id).limit(1)) is not None:
            raise LibraryConflict("resource has remaining search leases")
        resource.publication_state = "deleted"
        self._session.flush()

    def reconcile_pending_resource_deletions(self, *, limit: int = 8) -> int:
        """Finish only already-complete deletion tombstones after a DB outage.

        External cleanup is deliberately outside SQL transactions.  If vectors
        and a DB-authorized original were removed, then ``complete_job``
        committed but the following resource finalizer lost its transaction,
        this bounded worker-only pass repairs the durable tombstone.  It never
        claims a job, calls an external system, or advances a non-deleted
        version, so a stale worker fence cannot become a cleanup authority.
        """
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 64:
            raise LibraryConflict("resource deletion reconciliation limit is invalid")
        resources = list(self._session.scalars(
            select(RagLibraryResource).where(
                RagLibraryResource.publication_state == "deletion_pending",
            ).order_by(RagLibraryResource.created_at, RagLibraryResource.id).with_for_update(skip_locked=True).limit(limit)
        ))
        finalized = 0
        for resource in resources:
            if resource.active_version_id is not None:
                continue
            versions = list(self._session.scalars(
                select(RagLibraryVersion).where(
                    RagLibraryVersion.resource_id == resource.id,
                ).with_for_update()
            ))
            if any(version.state != "deleted" for version in versions):
                continue
            now = utc_now()
            self._session.execute(delete(RagLibrarySearchLease).where(
                RagLibrarySearchLease.resource_id == resource.id,
                RagLibrarySearchLease.expires_at <= now,
            ))
            if self._session.scalar(select(RagLibrarySearchLease.id).where(
                RagLibrarySearchLease.resource_id == resource.id,
                RagLibrarySearchLease.expires_at > now,
            ).with_for_update().limit(1)) is not None:
                continue
            resource.publication_state = "deleted"
            finalized += 1
        self._session.flush()
        return finalized

    def list_resources(self, *, actor: LibraryActor, course_ref: str, scope: str | None = None) -> list[RagLibraryResource]:
        if not actor.permits_course(course_ref) and not actor.is_moderator():
            raise LibraryAccessDenied("course access is not verified")
        statement = select(RagLibraryResource).where(
            RagLibraryResource.course_ref == course_ref,
            RagLibraryResource.publication_state != "deleted",
        ).order_by(RagLibraryResource.created_at.desc(), RagLibraryResource.id)
        if scope is not None:
            if scope not in _VALID_SCOPE:
                raise LibraryConflict("library scope is invalid")
            statement = statement.where(RagLibraryResource.scope == scope)
        return [resource for resource in self._session.scalars(statement) if self._can_read_resource(actor, resource)]

    def list_private_resources_page(
        self,
        *,
        actor: LibraryActor,
        course_ref: str,
        cursor: tuple[datetime, UUID] | None = None,
        limit: int = 50,
    ) -> LibraryPrivateResourcePage:
        """Owner-scoped, keyset-paginated metadata for the private file list."""
        if not 1 <= limit <= 100:
            raise LibraryConflict("private library page limit is invalid")
        self._require_text(course_ref, "course reference", 255)
        if not actor.permits_course(course_ref):
            raise LibraryAccessDenied("course access is not verified")
        active_version = aliased(RagLibraryVersion)
        latest_version = aliased(RagLibraryVersion)
        latest_numbers = (
            select(
                RagLibraryVersion.resource_id.label("resource_id"),
                func.max(RagLibraryVersion.version_number).label("version_number"),
            )
            .group_by(RagLibraryVersion.resource_id)
            .subquery()
        )
        latest_job_state = (
            select(RagLibraryJob.state)
            .where(
                RagLibraryJob.version_id == latest_version.id,
                RagLibraryJob.kind.in_(("index", "reindex")),
            )
            .order_by(RagLibraryJob.created_at.desc(), RagLibraryJob.id.desc())
            .limit(1)
            .correlate(latest_version)
            .scalar_subquery()
        )
        statement = (
            select(RagLibraryResource, active_version, latest_version, latest_job_state)
            .outerjoin(active_version, active_version.id == RagLibraryResource.active_version_id)
            .outerjoin(latest_numbers, latest_numbers.c.resource_id == RagLibraryResource.id)
            .outerjoin(
                latest_version,
                and_(
                    latest_version.resource_id == latest_numbers.c.resource_id,
                    latest_version.version_number == latest_numbers.c.version_number,
                ),
            )
            .where(
                RagLibraryResource.scope == "private",
                RagLibraryResource.owner_user_id == actor.owner_user_id,
                private_epoch_filter(actor),
                RagLibraryResource.course_ref == course_ref,
                RagLibraryResource.publication_state != "deleted",
            )
            .order_by(RagLibraryResource.created_at.desc(), RagLibraryResource.id.desc())
            .limit(limit + 1)
        )
        if cursor is not None:
            created_at, resource_id = cursor
            if not isinstance(resource_id, UUID) or not isinstance(created_at, datetime):
                raise LibraryConflict("private library cursor is invalid")
            statement = statement.where(or_(
                RagLibraryResource.created_at < created_at,
                and_(RagLibraryResource.created_at == created_at, RagLibraryResource.id < resource_id),
            ))
        rows = list(self._session.execute(statement))
        has_more = len(rows) > limit
        rows = rows[:limit]
        items = tuple(
            LibraryPrivateResourceItem(
                resource_id=resource.id,
                active_version_id=resource.active_version_id,
                course_ref=resource.course_ref,
                chapter_ref=resource.chapter_ref,
                title=resource.title,
                state=self._private_resource_state(resource=resource, active=active, latest=latest, latest_job_state=job_state),
                source_name=(active or latest).source_name if (active or latest) is not None else None,
                source_media_type=(active or latest).source_media_type if (active or latest) is not None else None,
                created_at=resource.created_at,
            )
            for resource, active, latest, job_state in rows
        )
        next_cursor = (rows[-1][0].created_at, rows[-1][0].id) if has_more and rows else None
        return LibraryPrivateResourcePage(items, next_cursor)

    @staticmethod
    def _private_resource_state(
        *, resource: RagLibraryResource, active: RagLibraryVersion | None, latest: RagLibraryVersion | None,
        latest_job_state: str | None = None,
    ) -> str:
        """Expose a truthful file lifecycle state, never a scope label."""

        if resource.publication_state in {"deletion_pending", "deleted"}:
            return resource.publication_state
        if (
            resource.active_version_id is not None
            and active is not None
            and active.id == resource.active_version_id
            and active.index_verified_at is not None
            and active.state in {"ready", "active"}
        ):
            return "active"
        if latest is None:
            return "pending"
        # Index failures leave the immutable source version staged. Consult
        # its durable job instead of reporting indefinite preparation; an
        # already verified active version still takes precedence above.
        if latest.state == "failed" or latest_job_state == "failed":
            return "failed"
        if latest.state in {"staged", "processing", "ready", "active", "superseded"}:
            return "processing"
        return "pending"

    def unpublish_resource(self, *, actor: LibraryActor, resource_id: UUID) -> RagLibraryResource:
        resource = self._resource_locked(resource_id)
        if resource.publication_state in {"deletion_pending", "deleted"}:
            raise LibraryConflict("resource is being deleted", code="resource_being_deleted")
        if resource.scope != "public":
            raise LibraryConflict("only public resources can be unpublished")
        self._require_moderator(actor)
        if resource.active_version_id is not None:
            version = self._version_for_resource(resource.active_version_id, resource.id, lock=True)
            if version.state == "active":
                version.state = "superseded"
            resource.active_version_id = None
        resource.publication_state = "draft"
        self._audit(actor, resource_id=resource.id, action="resource_unpublished")
        self._session.flush()
        return resource

    def renew_job_lease(self, *, job_id: UUID, lease_fence: int, lease_seconds: int) -> ClaimedLibraryJob:
        if not 1 <= lease_seconds <= 3_600:
            raise LibraryConflict("library lease duration is invalid")
        job = self._job_fenced(job_id, lease_fence)
        job.lease_expires_at = utc_now() + timedelta(seconds=lease_seconds)
        self._session.flush()
        return ClaimedLibraryJob(
            job.id, job.resource_id, job.version_id, job.kind, job.lease_fence, job.attempts,
            job.request_id, job.trace_id, job.traceparent, LmsSyncTargets.from_json(job.lms_sync_targets),
            LmsSyncOptions.from_json(job.lms_sync_options),
        )

    def get_version_preview(self, *, actor: LibraryActor, resource_id: UUID, version_id: UUID, limit: int = 4_000) -> LibraryVersionPreview:
        if not 1 <= limit <= 16_000:
            raise LibraryConflict("preview limit is invalid")
        resource = self.get_resource_metadata(actor=actor, resource_id=resource_id)
        version = self._version_for_resource(version_id, resource.id, lock=False)
        if resource.active_version_id != version.id and not actor.is_moderator() and resource.owner_user_id != actor.owner_user_id:
            raise LibraryAccessDenied("version preview is not available")
        chunks, truncated, chunking, chunking_fingerprint = self._preview_chunks(
            extraction_manifest=version.extraction_manifest,
            extracted_text=version.extracted_text,
            limit=limit,
        )
        return LibraryVersionPreview(
            resource.id, version.id, version.version_number, version.state, version.text_digest,
            version.indexed_text_digest == version.text_digest and version.text_digest is not None,
            (version.extracted_text or "")[:limit], chunks, truncated, chunking, chunking_fingerprint,
        )

    @staticmethod
    def _preview_chunks(
        *, extraction_manifest: str | None, extracted_text: str | None, limit: int
    ) -> tuple[tuple[LibraryVersionPreviewChunk, ...], bool, dict[str, object] | None, str | None]:
        """Expose a bounded, schema-checked view of retained chunk provenance.

        An LMS refusal record (M13 F3) is no retained manifest: the preview
        of a refused version has no chunk, as it had before the record.
        """

        if _retained_extraction_manifest(extraction_manifest) is None:
            return (), False, None, None
        try:
            manifest = json.loads(extraction_manifest)
            records = manifest["chunks"]
        except (TypeError, ValueError, KeyError) as error:
            raise LibraryConflict("library preview chunk manifest is invalid") from error
        if not isinstance(manifest, dict) or manifest.get("format") not in {"library-extraction-v2", "library-extraction-v3"}:
            raise LibraryConflict("library preview chunk manifest is invalid")
        if not isinstance(records, list):
            raise LibraryConflict("library preview chunk manifest is invalid")
        documents = manifest.get("documents")
        if documents is not None and not isinstance(documents, list):
            raise LibraryConflict("library preview chunk manifest is invalid")
        if manifest["format"] == "library-extraction-v3" and documents is None:
            raise LibraryConflict("library preview chunk manifest is invalid")

        result: list[LibraryVersionPreviewChunk] = []
        used_text = 0
        truncated = False
        common_chunking: dict[str, object] | None = None
        common_fingerprint: str | None = None
        missing_chunking_provenance = False
        for expected_index, record in enumerate(records):
            if not isinstance(record, dict) or record.get("index") != expected_index:
                raise LibraryConflict("library preview chunk manifest is invalid")
            text = record.get("text")
            if not isinstance(text, str) or not text.strip():
                raise LibraryConflict("library preview chunk manifest is invalid")
            metadata = read_manifest_chunk_page_metadata(record)
            semantic = read_chunk_semantic_metadata(record)
            if documents is not None:
                validate_spans_against_documents(
                    spans=metadata.source_spans, documents=documents, extracted_length=len(extracted_text or ""),
                )
            if semantic.chunking is not None:
                if common_chunking is None:
                    common_chunking, common_fingerprint = semantic.chunking, semantic.chunking_fingerprint
                elif common_chunking != semantic.chunking or common_fingerprint != semantic.chunking_fingerprint:
                    raise LibraryConflict("library preview chunk manifest is invalid")
            else:
                missing_chunking_provenance = True
            if len(result) >= 50:
                truncated = True
                continue
            available = limit - used_text
            if available <= 0:
                truncated = True
                continue
            preview_text = text[:available]
            if len(preview_text) < len(text):
                truncated = True
            result.append(LibraryVersionPreviewChunk(
                index=expected_index, text=preview_text, page=metadata.page, pages=metadata.pages,
                source_spans=tuple(
                    LibraryVersionPreviewSourceSpan(page=span.page, start=span.start, end=span.end)
                    for span in metadata.source_spans
                ),
                token_count=semantic.token_count,
                boundary_reason=semantic.boundary_reason,
            ))
            used_text += len(preview_text)
        if common_chunking is not None and missing_chunking_provenance:
            raise LibraryConflict("library preview chunk manifest is invalid")
        return tuple(result), truncated, common_chunking, common_fingerprint

    def _audit(self, actor: LibraryActor, *, action: str, resource_id: UUID | None = None, version_id: UUID | None = None, node_id: UUID | None = None) -> None:
        # ``rag_library_audit`` was dropped (M8.2, 2026-10-12): the event is
        # a structured log line emitted after this transaction commits.
        queue_library_audit(
            self._session, actor_user_id=actor.owner_user_id, action=action,
            resource_id=resource_id, version_id=version_id, node_id=node_id,
        )

    @staticmethod
    def _validated_correlation(correlation: LibraryCorrelation | None) -> tuple[str | None, str | None, str | None]:
        if correlation is None:
            return None, None, None
        from scr.observability import validate_traceparent
        traceparent = validate_traceparent(correlation.traceparent) if correlation.traceparent is not None else None
        if correlation.traceparent is not None and traceparent is None:
            raise LibraryConflict("traceparent is invalid")
        trace_id = correlation.trace_id
        if traceparent is not None:
            decoded = traceparent.split("-")[1]
            if trace_id is not None and trace_id != decoded:
                raise LibraryConflict("trace ID conflicts with traceparent")
            trace_id = decoded
        if trace_id is not None and (len(trace_id) != 32 or any(char not in "0123456789abcdef" for char in trace_id)):
            raise LibraryConflict("trace ID is invalid")
        if correlation.request_id is not None and (len(correlation.request_id) > 128 or not correlation.request_id.isascii()):
            raise LibraryConflict("request ID is invalid")
        return correlation.request_id, trace_id, traceparent
