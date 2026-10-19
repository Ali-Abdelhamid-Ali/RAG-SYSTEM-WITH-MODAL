"""Import the LMS catalogue (``lms_catalog`` pages) into the library tree (M13, T11).

The bridge's ``lms_catalog`` method (``scr/integrations/lms_contract.py``,
``LmsCatalogPage``/``LmsNode``) lists every LMS Course with its chapters and
lessons.  This module turns one **complete** listing into library nodes, in the
caller's transaction, with no client and no network of its own.

Identity (decision ق-W)
-----------------------
* Every ``LMS Course`` has exactly one canonical course node:
  ``source_system="lms"``, ``source_id`` = the LMS Course name,
  ``source_context="LMS Course"``, ``course_ref`` = ``lms_course_ref`` =
  ``canonical_lms_course_ref(name)``.  Its chapters and lessons sit below it
  once, never once per programme that lists the course.
* Chapters and lessons are ``source_id`` = their Frappe name with
  ``source_context`` = their doctype, so a chapter and a lesson that happen to
  share a name are still two identities.  Their ``course_ref`` and
  ``lms_course_ref`` are the course's LMS key, so a resource bound to that key
  is placed under them.
* ``local_alias`` is ``lms_node_alias(kind, name)``: deterministic, so the sync
  worker (T12) computes a resource's ``chapter_ref``/``lesson_ref`` without a
  lookup.
* The programme course nodes ``academic_snapshot`` created for the linked
  Education ``Course`` keep their ``course_ref``; they only gain the LMS key
  (``LibraryRepository.link_lms_course``), and only once, and only for the
  programmes the course names and only while the course is published.
* ``academic_snapshot.build_motc_academic_snapshot`` predates ق-W and hangs
  LMS chapters below every programme course; it must not run with chapters
  beside this importer (its docstring says so).

What a re-import changes
------------------------
Title, ``sort_order``, ``source_modified`` and ``source_digest`` follow the
LMS.  A title change is also reported in ``retitled``: indexed chunks carry
the lesson and course titles in their payload, so the sync (T12) decides
whether to reindex.  The identity never changes: a node whose LMS parent
changed is reported in ``moved`` and left where it is, and so is every listed
descendant of it.  A node the catalogue no longer lists, or lists below a
parent it does not list or below an unpublished course, is reported in
``missing`` and **never deleted** here: its resources must be withdrawn first
(T12, ``request_resource_deletion``), and ``rag_library_nodes.parent_id`` is
``ON DELETE RESTRICT``.  There is no node-state column to mark it; the summary
is the record.  An unpublished course is listed alone (contract), so its old
chapters and lessons come back as ``missing``; a course first seen unpublished
creates no node and links nothing.

``withdraw`` is the one list the sync withdraws resources from: every
``missing`` node, every ``moved`` node (it still sits under its old course, so
its resources would stay readable by that course's students although the LMS
moved them), and every stored unpublished course.  Withdrawing from a node
means withdrawing every resource placed under it.

Programme links (``link_lms_course``) are identity and are never undone
here.  The summary names the conflicting ones (a programme course bound to
another LMS course) and the stale ones: a programme course whose LMS key names
a course the catalogue no longer lists, lists unpublished, or lists with an
``education_course``/``programs`` that no longer reach that programme course.
A caller that grants on ``lms_course_ref`` must not trust a stale link; undoing
one is a separate, audited decision.

Why a local Protocol and not ``LmsCatalogPage``
-----------------------------------------------
``lms_contract.py`` is mapped to the ``raven`` slice.  ``library -> raven`` is
a sibling import that ``module_independence`` counts, so importing it here
would raise the ratchet.  ``LmsCatalogPageLike``/``LmsCatalogNodeLike`` name
only the attributes this importer reads; the contract models satisfy them
structurally (``test_lms_import.py`` pins that with the real models), and the
caller (the sync worker or the composition root) passes the validated pages.
The few rules this module depends on are re-checked, because a Protocol
promises no validation.
"""
from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Protocol

from scr.DB.models.rag_library import RagLibraryNode

from .contracts import (
    LMS_SOURCE_SYSTEM,
    AcademicNodeInput,
    LibraryActor,
    LibraryConflict,
    canonical_lms_course_ref,
)
from .core import LibraryRepository

__all__ = [
    "LMS_NODE_DOCTYPES",
    "LmsCatalogNodeLike",
    "LmsCatalogPageLike",
    "LmsImportSummary",
    "LmsKindCounts",
    "LmsNodeRef",
    "import_lms_catalog",
    "lms_node_alias",
]

#: The doctype of each LMS node kind; also the node's ``source_context``.
LMS_NODE_DOCTYPES: dict[str, str] = {
    "course": "LMS Course",
    "chapter": "Course Chapter",
    "lesson": "Course Lesson",
}
_PARENT_KIND = {"chapter": "course", "lesson": "chapter"}


class LmsCatalogNodeLike(Protocol):
    """The fields of ``lms_contract.LmsNode`` this importer reads."""

    @property
    def doctype(self) -> str: ...
    @property
    def name(self) -> str: ...
    @property
    def kind(self) -> str: ...
    @property
    def parent(self) -> str | None: ...
    @property
    def title(self) -> str: ...
    @property
    def sort_order(self) -> int: ...
    @property
    def published(self) -> bool | None: ...
    @property
    def modified(self) -> datetime: ...
    @property
    def digest(self) -> str: ...
    @property
    def education_course(self) -> str | None: ...
    @property
    def programs(self) -> Sequence[str]: ...


class LmsCatalogPageLike(Protocol):
    """The fields of ``lms_contract.LmsCatalogPage`` this importer reads."""

    @property
    def items(self) -> Sequence[LmsCatalogNodeLike]: ...
    @property
    def next_cursor(self) -> str | None: ...


@dataclass(frozen=True, slots=True)
class LmsKindCounts:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    missing: int = 0


@dataclass(frozen=True, slots=True)
class LmsNodeRef:
    """One LMS node named in a summary list: its kind, Frappe name and library alias."""

    kind: str
    name: str
    local_alias: str


@dataclass(frozen=True, slots=True)
class LmsImportSummary:
    course: LmsKindCounts
    chapter: LmsKindCounts
    lesson: LmsKindCounts
    #: Stored LMS nodes the complete catalogue no longer lists, or lists only
    #: as orphans (not deleted).
    missing: tuple[LmsNodeRef, ...]
    #: Listed nodes whose LMS parent changed, and their listed descendants;
    #: left in their old placement.
    moved: tuple[LmsNodeRef, ...]
    #: Listed nodes whose parent the catalogue does not list (or lists as an
    #: unpublished course); not imported.  A stored one is also ``missing``.
    orphaned: tuple[LmsNodeRef, ...]
    unpublished_courses: tuple[LmsNodeRef, ...]
    #: Stored nodes whose title changed in this import (indexed chunks carry
    #: the old title until they are reindexed).
    retitled: tuple[LmsNodeRef, ...]
    #: The nodes whose resources the sync must withdraw: ``missing`` +
    #: ``moved`` + stored unpublished courses, each once.
    withdraw: tuple[LmsNodeRef, ...]
    #: Programme course nodes that gained an LMS key / already had it.
    education_linked: int
    education_link_unchanged: int
    #: ``local_alias`` of programme course nodes bound to a different LMS
    #: course (left unchanged).
    education_link_conflicts: tuple[str, ...]
    #: ``local_alias`` of programme course nodes whose LMS key the catalogue no
    #: longer backs (left unchanged; never grant through them).
    stale_education_links: tuple[str, ...]
    #: Published courses that name an ``education_course`` but no programme;
    #: nothing is linked for them.
    unscoped_education_courses: tuple[LmsNodeRef, ...]

    def counts(self, kind: str) -> LmsKindCounts:
        return {"course": self.course, "chapter": self.chapter, "lesson": self.lesson}[kind]


def lms_node_alias(kind: str, name: str) -> str:
    """The deterministic ``local_alias`` of an LMS node (``lms:<kind>:<sha256(name)>``)."""
    if kind not in LMS_NODE_DOCTYPES:
        raise LibraryConflict("LMS node kind is invalid")
    if not isinstance(name, str) or not name or name != name.strip():
        raise LibraryConflict("LMS node name is invalid")
    return f"lms:{kind}:{sha256(name.encode('utf-8')).hexdigest()}"


def _naive_utc(value: object) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise LibraryConflict("LMS node timestamp must carry an offset")
    return value.astimezone(UTC).replace(tzinfo=None)


def _collect(pages: Iterable[LmsCatalogPageLike]) -> dict[str, dict[str, LmsCatalogNodeLike]]:
    """Read every page; refuse a listing that is not provably complete.

    ``missing`` is computed against the whole catalogue, so a listing that
    stops before its last page (``next_cursor`` not null) would report live
    nodes as missing.  It is refused instead.
    """
    by_kind: dict[str, dict[str, LmsCatalogNodeLike]] = {kind: {} for kind in LMS_NODE_DOCTYPES}
    finished = False
    seen_page = False
    for page in pages:
        if finished:
            raise LibraryConflict("LMS catalogue continues after its last page")
        seen_page = True
        for item in page.items:
            if item.kind not in LMS_NODE_DOCTYPES or item.doctype != LMS_NODE_DOCTYPES[item.kind]:
                raise LibraryConflict("LMS node doctype does not match its kind")
            if (item.parent is None) != (item.kind == "course"):
                raise LibraryConflict("LMS node parent does not match its kind")
            bucket = by_kind[item.kind]
            if item.name in bucket:
                raise LibraryConflict("LMS catalogue repeats a node")
            bucket[item.name] = item
        finished = page.next_cursor is None
    if not seen_page or not finished:
        raise LibraryConflict("LMS catalogue is incomplete")
    return by_kind


def import_lms_catalog(
    *, repository: LibraryRepository, actor: LibraryActor, pages: Iterable[LmsCatalogPageLike],
) -> LmsImportSummary:
    """Upsert one complete LMS catalogue into the library tree and summarise it.

    The caller owns the transaction (like ``import_academic_snapshot``) and
    supplies a verified moderator actor (the sync principal's actor in T12).
    Idempotent: the same catalogue imported twice changes nothing the second
    time and reports every node ``unchanged``.
    """
    catalogue = _collect(pages)
    stored_rows = repository.list_lms_nodes(actor=actor)
    stored: dict[tuple[str, str], RagLibraryNode] = {
        (row.kind, row.source_id): row for row in stored_rows if row.kind in LMS_NODE_DOCTYPES
    }
    node_ids: dict[str, object] = {row.local_alias: row.id for row in stored_rows}
    counts: dict[str, dict[str, int]] = {kind: {"created": 0, "updated": 0, "unchanged": 0, "missing": 0} for kind in LMS_NODE_DOCTYPES}
    # Listed nodes that keep their place (imported or moved); every other
    # stored node is missing.
    seen: set[tuple[str, str]] = set()
    moved: list[LmsNodeRef] = []
    orphaned: list[LmsNodeRef] = []
    unpublished: list[LmsNodeRef] = []
    retitled: list[LmsNodeRef] = []
    unscoped: list[LmsNodeRef] = []
    withdrawn_courses: list[LmsNodeRef] = []
    # Course name of each importable (not orphaned, not moved) node.
    placed_course: dict[tuple[str, str], str] = {}
    blocked: set[tuple[str, str]] = set()
    linked = link_unchanged = 0
    link_conflicts: set[str] = set()

    def ref(kind: str, name: str) -> LmsNodeRef:
        return LmsNodeRef(kind, name, lms_node_alias(kind, name))

    def upsert(item: LmsCatalogNodeLike, course_name: str, parent_alias: str | None) -> None:
        kind = item.kind
        alias = lms_node_alias(kind, item.name)
        course_ref = canonical_lms_course_ref(course_name)
        node = AcademicNodeInput(
            source_system=LMS_SOURCE_SYSTEM, source_id=item.name, local_alias=alias, kind=kind,  # type: ignore[arg-type]
            title=item.title, source_context=LMS_NODE_DOCTYPES[kind], parent_alias=parent_alias,
            course_ref=course_ref, lms_course_ref=course_ref, sort_order=item.sort_order,
            source_modified=item.modified, source_digest=item.digest,
        )
        modified = _naive_utc(item.modified)
        existing = stored.get((kind, item.name))
        expected_parent = None if parent_alias is None else node_ids.get(parent_alias)
        if existing is not None and existing.parent_id != expected_parent:
            seen.add((kind, item.name))
            moved.append(ref(kind, item.name))
            blocked.add((kind, item.name))
            return
        if existing is None:
            outcome = "created"
        elif (existing.title, existing.sort_order, existing.source_modified, existing.source_digest, existing.lms_course_ref) == (
            item.title, item.sort_order, modified, item.digest, course_ref,
        ):
            outcome = "unchanged"
        else:
            outcome = "updated"
        if existing is not None and existing.title != item.title:
            retitled.append(ref(kind, item.name))
        imported = repository.import_academic_node(actor=actor, node=node)
        seen.add((kind, item.name))
        node_ids[alias] = imported.id
        placed_course[(kind, item.name)] = course_name
        counts[kind][outcome] += 1

    for name in sorted(catalogue["course"]):
        item = catalogue["course"][name]
        if item.published is False:
            # Listed only so its content is withdrawn (contract): never
            # create a node for it, never link it to a programme.  A stored
            # one keeps following the LMS facts and is withdrawn.
            unpublished.append(ref("course", name))
            if ("course", name) in stored:
                upsert(item, name, None)
                withdrawn_courses.append(ref("course", name))
            continue
        upsert(item, name, None)
        if item.education_course is not None:
            if not item.programs:
                unscoped.append(ref("course", name))
                continue
            result = repository.link_lms_course(
                actor=actor, education_course_id=item.education_course,
                programs=tuple(item.programs), lms_course_ref=canonical_lms_course_ref(name),
            )
            linked += result[0]
            link_unchanged += result[1]
            link_conflicts.update(result[2])

    for kind in ("chapter", "lesson"):
        parent_kind = _PARENT_KIND[kind]
        for name in sorted(catalogue[kind]):
            item = catalogue[kind][name]
            parent_key = (parent_kind, item.parent or "")
            parent_item = catalogue[parent_kind].get(item.parent or "")
            if parent_key in blocked and parent_key in seen:
                # Below a moved node: its course may have changed with it.
                seen.add((kind, name))
                moved.append(ref(kind, name))
                blocked.add((kind, name))
                continue
            if (
                parent_item is None
                or parent_key not in placed_course
                or (parent_kind == "course" and parent_item.published is False)
            ):
                # Not in ``seen``: a stored orphan is missing, so the sync
                # withdraws what it had indexed below it.
                orphaned.append(ref(kind, name))
                blocked.add((kind, name))
                continue
            upsert(item, placed_course[parent_key], lms_node_alias(parent_kind, item.parent or ""))

    missing = [
        LmsNodeRef(row.kind, row.source_id, row.local_alias)
        for row in stored_rows
        if row.kind in LMS_NODE_DOCTYPES and (row.kind, row.source_id) not in seen
    ]
    order = tuple(LMS_NODE_DOCTYPES)
    missing.sort(key=lambda node: (order.index(node.kind), node.name))
    for node in missing:
        counts[node.kind]["missing"] += 1
    withdraw: dict[tuple[str, str], LmsNodeRef] = {}
    for node in (*withdrawn_courses, *missing, *moved):
        withdraw.setdefault((node.kind, node.name), node)

    # A programme link is backed only while the catalogue lists its LMS course
    # published, with an ``education_course`` and a programme that reach it.
    published_by_ref = {
        canonical_lms_course_ref(name): item for name, item in catalogue["course"].items() if item.published is not False
    }
    stale: list[str] = []
    for programme in repository.list_lms_linked_course_nodes(actor=actor):
        course = published_by_ref.get(programme.lms_course_ref or "")
        if (
            course is None
            or course.education_course is None
            or course.education_course != programme.course_source_id
            or programme.source_context not in tuple(course.programs)
        ):
            stale.append(programme.local_alias)

    return LmsImportSummary(
        course=LmsKindCounts(**counts["course"]),
        chapter=LmsKindCounts(**counts["chapter"]),
        lesson=LmsKindCounts(**counts["lesson"]),
        missing=tuple(missing),
        moved=tuple(moved),
        orphaned=tuple(orphaned),
        unpublished_courses=tuple(unpublished),
        retitled=tuple(retitled),
        withdraw=tuple(sorted(withdraw.values(), key=lambda node: (order.index(node.kind), node.name))),
        education_linked=linked,
        education_link_unchanged=link_unchanged,
        education_link_conflicts=tuple(sorted(link_conflicts)),
        stale_education_links=tuple(sorted(stale)),
        unscoped_education_courses=tuple(unscoped),
    )
