"""The LMS sync (M13 T12): ``scr/stores/library/lms_sync.py`` through the real worker.

Everything that writes runs on the guarded disposable MariaDB at the migrated
head (the tests request ``migrated_native_schema`` and are marked
``non_rag_mariadb`` automatically), with the real ``LibraryWorker``, the real
``LibraryIndexPipeline`` and loaders, a real ``LibraryOriginalStore`` on
``tmp_path`` and the real hybrid Qdrant store over a local
in-memory ``QdrantClient``.  Only the LMS reader (built from the real contract
models) and the embedders (a deterministic text hash) are fakes: no network,
no paid call.  The pure tests at the top need no database.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from hashlib import md5
import json
from types import SimpleNamespace
from uuid import uuid4
import warnings

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import FieldCondition, Filter, MatchValue
from sqlalchemy import func, select, text
from sqlalchemy.orm import sessionmaker

import scr.stores.documents.extraction as extraction
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.integrations.lms_contract import LmsAttachment, LmsCatalogPage, LmsLessonContent, LmsNode, LmsSyncNotice
from scr.stores.documents.extraction import DocumentExtractionUnavailable
from scr.stores.library.contracts import (
    LMS_SYNC_APPROVER,
    LibraryActor,
    LibraryConflict,
    LmsSyncTargets,
    ResourceDraft,
    SourceVersionDraft,
    canonical_lms_course_ref,
)
from scr.stores.library.core import LibraryRepository
from scr.stores.library.hybrid_qdrant import HYBRID_UNIVERSITY_COLLECTION, LibraryHybridQdrantStore
from scr.stores.library.lms_import import lms_node_alias
from scr.stores.library.lms_sync import (
    LMS_SYNC_FAILURE_CODES,
    LmsAttachmentLike,
    LmsLessonContentLike,
    LMS_SYNC_MASS_WITHDRAWAL_FLOOR,
    LMS_SYNC_MAX_RESTAGES,
    LmsSyncJobRequester,
    LmsSyncRejected,
    LmsSyncService,
    LmsSyncSettings,
    _attachment_title,
    _attachment_title_candidates,
    lms_sync_actor,
    notice_targets,
)
from scr.stores.library.pipeline import LibraryIndexPipeline
from scr.stores.library.qdrant import VECTOR_SIZE
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker

MODIFIED = datetime(2026, 10, 1, 9, 0, tzinfo=UTC)
COURSE = "ophtho"
COURSE_REF = canonical_lms_course_ref(COURSE)
GOOD = (
    "The optic nerve carries visual information from the retina to the brain and "
    "its fibres cross partially at the optic chiasm."
)
GOOD_2 = (
    "Glaucoma is a progressive optic neuropathy in which raised intraocular pressure "
    "damages the retinal ganglion cells over time."
)
GARBAGE = " ".join(["x9#$%&*+=-"] * 20)
PDF = "application/pdf"


# --------------------------------------------------------------------------
# Files
# --------------------------------------------------------------------------


def pdf_bytes(pages: list[str | None]) -> bytes:
    """A minimal valid PDF: one Helvetica text line per page, or an empty page for ``None``."""

    page_count = len(pages)
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        ("<< /Type /Pages /Kids [" + " ".join(f"{4 + 2 * index} 0 R" for index in range(page_count))
         + f"] /Count {page_count} >>").encode(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    for index, value in enumerate(pages):
        stream = b"" if value is None else b"BT /F1 9 Tf 20 720 Td (" + value.encode("cp1252") + b") Tj ET"
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 3 0 R >> >> /MediaBox [0 0 612 792] "
            f"/Contents {5 + 2 * index} 0 R >>".encode()
        )
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode() + b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


# --------------------------------------------------------------------------
# A fake LMS built from the real contract models
# --------------------------------------------------------------------------


@dataclass
class _Lesson:
    chapter: str
    title: str
    body: str
    files: list[str] = field(default_factory=list)
    order: int = 0


@dataclass
class _File:
    file_name: str
    content_type: str
    content: bytes
    modified: datetime = MODIFIED


class FakeLms:
    """The bridge as the sync sees it: catalogue pages, lesson content, file bytes."""

    def __init__(self) -> None:
        self.course_title = "Ophthalmology"
        self.published = True
        self.chapters = {"ch1": "Visual pathway", "ch2": "Glaucoma"}
        self.lessons = {
            "l1": _Lesson("ch1", "The optic nerve", f"<p>{GOOD}</p>", ["F-1"], order=1),
            "l2": _Lesson("ch2", "Intraocular pressure", f"<p>{GOOD_2}</p>", [], order=1),
        }
        self.files = {"F-1": _File("Optic nerve.pdf", PDF, pdf_bytes([GOOD, GOOD_2]))}
        self.reads: list[tuple[str, str]] = []
        self.unavailable = False
        #: The bridge answers a complete catalogue with no item at all.
        self.empty = False
        #: The bridge reports a byte digest for every attachment (B1 may).
        self.byte_digests = False

    def _node(self, kind: str, name: str, parent: str | None, title: str, order: int) -> LmsNode:
        published = self.published if kind == "course" else None
        digest = sha256(f"{kind}|{name}|{parent}|{title}|{order}|{published}".encode()).hexdigest()
        return LmsNode(
            doctype={"course": "LMS Course", "chapter": "Course Chapter", "lesson": "Course Lesson"}[kind],
            name=name, kind=kind, parent=parent, title=title, title_ar=None, sort_order=order,
            published=published, modified=MODIFIED, digest=digest, education_course=None, programs=(),
        )

    def catalog_pages(self):
        if self.unavailable:
            raise TimeoutError("bridge is down")
        self.reads.append(("catalogue", COURSE))
        if self.empty:
            yield LmsCatalogPage(contract_version="lms-read-v1", items=(), next_cursor=None)
            return
        items = [self._node("course", COURSE, None, self.course_title, 0)]
        if self.published:
            items += [self._node("chapter", name, COURSE, title, index) for index, (name, title) in enumerate(self.chapters.items())]
            items += [self._node("lesson", name, lesson.chapter, lesson.title, lesson.order) for name, lesson in self.lessons.items()]
        yield LmsCatalogPage(contract_version="lms-read-v1", items=tuple(items[:3]), next_cursor="c1" if len(items) > 3 else None)
        if len(items) > 3:
            yield LmsCatalogPage(contract_version="lms-read-v1", items=tuple(items[3:]), next_cursor=None)

    def lesson_content(self, lesson: str) -> LmsLessonContent:
        self.reads.append(("lesson", lesson))
        item = self.lessons[lesson]
        return LmsLessonContent(
            contract_version="lms-read-v1", lesson=lesson, course=COURSE, chapter=item.chapter, modified=MODIFIED,
            body_html=item.body, body_format="html", body_digest=sha256(item.body.encode()).hexdigest(),
            attachments=tuple(
                LmsAttachment(
                    file=name, file_name=self.files[name].file_name, content_type=self.files[name].content_type,
                    size=len(self.files[name].content), modified=self.files[name].modified,
                    digest=sha256(self.files[name].content).hexdigest() if self.byte_digests else None,
                )
                for name in item.files
            ),
        )

    def file_bytes(self, file: str, size: int, *, digest: str | None = None) -> bytes:
        self.reads.append(("file", file))
        content = self.files[file].content
        assert len(content) == size
        return content


# --------------------------------------------------------------------------
# Pure
# --------------------------------------------------------------------------


def test_the_contract_models_satisfy_the_local_protocols() -> None:
    lms = FakeLms()
    content = lms.lesson_content("l1")
    assert {name for name in LmsLessonContentLike.__protocol_attrs__} <= set(LmsLessonContent.model_fields)
    assert {name for name in LmsAttachmentLike.__protocol_attrs__} <= set(LmsAttachment.model_fields)
    assert content.attachments[0].file == "F-1"


@pytest.mark.parametrize("doctype, field_name", [
    ("LMS Course", "courses"), ("Course Chapter", "chapters"), ("Course Lesson", "lessons"), ("File", "files"),
])
def test_a_notice_targets_its_own_kind_of_document(doctype: str, field_name: str) -> None:
    notice = LmsSyncNotice(doctype=doctype, name="X-1", event="update", modified=MODIFIED)
    targets = notice_targets(notice)
    assert targets is not None and getattr(targets, field_name) == frozenset({"X-1"})
    assert targets.size() == 1


def test_an_unknown_notice_asks_for_everything() -> None:
    assert notice_targets(SimpleNamespace(doctype="Web Page", name="x")) is None
    assert notice_targets(SimpleNamespace(doctype="File", name=" padded")) is None


def test_targets_merge_and_round_trip_and_widen_past_the_cap() -> None:
    first = LmsSyncTargets(lessons=frozenset({"l1"}))
    second = LmsSyncTargets(files=frozenset({"F-1"}), lessons=frozenset({"l2"}))
    merged = first.merged(second)
    assert merged == LmsSyncTargets(lessons=frozenset({"l1", "l2"}), files=frozenset({"F-1"}))
    assert LmsSyncTargets.from_json(merged.to_json()) == merged
    assert LmsSyncTargets.from_json(None) is None
    big = LmsSyncTargets(lessons=frozenset(f"l{index}" for index in range(500)))
    assert big.merged(LmsSyncTargets(files=frozenset({"F-1"}))) is None
    for raw in ('{"lessons":["a"]}', "[]", '{"chapters":[],"courses":[],"files":[],"lessons":["a","a"]}', "nope"):
        with pytest.raises(LibraryConflict):
            LmsSyncTargets.from_json(raw)


@pytest.mark.parametrize("environ, expected", [
    ({}, LmsSyncSettings(enabled=False, interval_seconds=86400)),
    ({"RAVEN_LMS_SYNC_ENABLED": "true"}, LmsSyncSettings(enabled=True, interval_seconds=86400)),
    ({"RAVEN_LMS_SYNC_ENABLED": "false", "RAVEN_LMS_SYNC_INTERVAL_SECONDS": "900"}, LmsSyncSettings(False, 900)),
])
def test_settings_parse_strictly(environ, expected) -> None:
    assert LmsSyncSettings.from_environment(environ) == expected


@pytest.mark.parametrize("environ, name", [
    ({"RAVEN_LMS_SYNC_ENABLED": "yes"}, "RAVEN_LMS_SYNC_ENABLED"),
    ({"RAVEN_LMS_SYNC_INTERVAL_SECONDS": "61"}, "RAVEN_LMS_SYNC_INTERVAL_SECONDS"),
    ({"RAVEN_LMS_SYNC_INTERVAL_SECONDS": "1e3"}, "RAVEN_LMS_SYNC_INTERVAL_SECONDS"),
    ({"RAVEN_LMS_SYNC_INTERVAL_SECONDS": "-5"}, "RAVEN_LMS_SYNC_INTERVAL_SECONDS"),
])
def test_settings_refuse_a_bad_value_naming_only_the_variable(environ, name) -> None:
    with pytest.raises(RuntimeError, match=name) as raised:
        LmsSyncSettings.from_environment(environ)
    assert all(value not in str(raised.value) for value in environ.values())


def _frappe_suffix(content: bytes) -> str:
    """What Frappe appends to a deduped stored name: the content MD5's last six hex digits."""

    return md5(content).hexdigest()[-6:]


@pytest.mark.parametrize("file_name, expected", [
    # Frappe's dedupe suffix (T17 §9-هـ) and the extension both go.
    ("rag-lms-fixture-glaucoma-lecture{suffix}.pdf", "rag-lms-fixture-glaucoma-lecture"),
    ("Optic nerve.pdf", "Optic nerve"),
    ("Lecture_3__Glaucoma.pptx", "Lecture 3 Glaucoma"),
    ("محاضرة الجلوكوما.pdf", "محاضرة الجلوكوما"),
    # Digits that are not this content's suffix are part of the name.
    ("Lecture 2026.pdf", "Lecture 2026"),
    ("Lecture 108714.pdf", "Lecture 108714"),
    ("notes.v2.docx", "notes.v2"),
    # Nothing readable left: the lesson names it.
    ("2026.pdf", "The optic nerve — slides"),
    ("1_2-3.pdf", "The optic nerve — slides"),
    ("x{suffix}.pdf", "x"),
])
def test_an_attachment_title_is_its_readable_file_name(file_name: str, expected: str) -> None:
    content = pdf_bytes([GOOD])
    named = file_name.format(suffix=_frappe_suffix(content))
    assert _attachment_title(named, content, lesson_title="The  optic nerve", component="slides") == expected
    # The bytes-free candidates always hold the title the bytes give.
    assert expected in _attachment_title_candidates(named, lesson_title="The  optic nerve", component="slides")


def test_the_title_candidates_never_hold_a_raw_file_name() -> None:
    """A title stored before F5 (the raw name) is never mistaken for a current one."""

    for name in ("Optic nerve.pdf", "lecture108714.pdf", "2026.pdf", "Lecture_3.pptx"):
        candidates = _attachment_title_candidates(name, lesson_title="L", component="slides")
        assert name not in candidates and 1 <= len(candidates) <= 2
    assert _attachment_title_candidates("lecture108714.pdf", lesson_title="L", component="slides") == {
        "lecture108714", "lecture",
    }
    # Upper-case hex is not an MD5 tail: Frappe writes ``hexdigest()``.
    assert _attachment_title_candidates("lectureABCDEF.pdf", lesson_title="L", component="slides") == {"lectureABCDEF"}


def test_the_suffix_is_removed_only_for_the_bytes_it_was_made_from() -> None:
    content, other = pdf_bytes([GOOD]), pdf_bytes([GOOD_2])
    assert _frappe_suffix(content) != _frappe_suffix(other)
    named = f"lecture{_frappe_suffix(content)}.pdf"
    assert _attachment_title(named, content, lesson_title="L", component="slides") == "lecture"
    assert _attachment_title(named, other, lesson_title="L", component="slides") == named[:-4]


def test_a_fallback_title_names_the_component_and_fits_the_column() -> None:
    content = b"plain"
    assert _attachment_title("42.docx", content, lesson_title="Week 1", component="document") == "Week 1 — document"
    assert len(_attachment_title("42.docx", content, lesson_title="L" * 600, component="document")) == 512


def test_the_sync_actor_is_a_moderator_with_no_course_grant() -> None:
    actor = lms_sync_actor()
    assert actor.owner_user_id == LMS_SYNC_APPROVER and actor.is_moderator()
    assert actor.allowed_course_refs == frozenset()


# --------------------------------------------------------------------------
# MariaDB + in-memory Qdrant + the real worker
# --------------------------------------------------------------------------


class _MemoryHybridStore(LibraryHybridQdrantStore):
    def _validate_indexes(self, *_args) -> None:
        return None


def _hash_vector(value: str) -> tuple[float, ...]:
    raw = [(byte / 255.0) - 0.5 for byte in sha256(value.encode("utf-8")).digest() * 32][:VECTOR_SIZE]
    norm = sum(item * item for item in raw) ** 0.5
    return tuple(item / norm for item in raw)


class _HybridEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    def embed_texts(self, texts, *, timeout_seconds=None):
        self.texts.extend(texts)
        return [SimpleNamespace(dense=_hash_vector(value), sparse_indices=(7,), sparse_values=(0.5,)) for value in texts]


@pytest.fixture
def env(migrated_native_schema, tmp_path, monkeypatch):
    from qdrant_client.common import client_warnings

    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", set())

    def unavailable():
        raise DocumentExtractionUnavailable("OCR is not installed in this test")

    # Strict uploads OCR a page with no text layer; make that deterministic.
    monkeypatch.setattr(extraction, "require_ocr_capabilities", unavailable)
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        client = QdrantClient(":memory:")
        hybrid = _MemoryHybridStore(client=client)
        hybrid.provision()
    originals = LibraryOriginalStore(tmp_path / "originals")
    lms = FakeLms()
    service = LmsSyncService(
        reader=lms, session_factory=factory, originals=originals, transient_errors=(TimeoutError,),
    )
    embedder = _HybridEmbedder()
    pipeline = LibraryIndexPipeline(
        originals=originals, hybrid_qdrant=hybrid, hybrid_embedder=embedder,
    )
    worker = LibraryWorker(
        session_factory=factory, pipeline=pipeline, originals=originals, hybrid_qdrant=hybrid,
        lease_seconds=120, lms_sync=service, lms_sync_interval_seconds=3600,
    )
    plain_worker = LibraryWorker(
        session_factory=factory, pipeline=pipeline, originals=originals, hybrid_qdrant=hybrid,
        lease_seconds=120,
    )
    try:
        yield SimpleNamespace(
            factory=factory, client=client, lms=lms, service=service, worker=worker, plain_worker=plain_worker,
            originals=originals, embedder=embedder, root=tmp_path,
        )
    finally:
        client.close()


def _queue(env, targets: LmsSyncTargets | None = None) -> None:
    with env.factory.begin() as session:
        LibraryRepository(session).request_lms_sync(targets=targets, delay_seconds=0)


def _drain(env, *, worker=None, limit: int = 60) -> list:
    results = []
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        for _ in range(limit):
            result = (worker or env.worker).run_once()
            results.append(result)
            if result.outcome == "idle":
                return results
    raise AssertionError("the worker did not become idle")


def _resources(env) -> dict[str, RagLibraryResource]:
    with env.factory.begin() as session:
        rows = session.scalars(select(RagLibraryResource).where(RagLibraryResource.lms_source_key.is_not(None))).all()
        return {row.lms_source_key: row for row in rows}


def _versions(env, resource_id) -> list[RagLibraryVersion]:
    with env.factory.begin() as session:
        return list(session.scalars(select(RagLibraryVersion).where(
            RagLibraryVersion.resource_id == resource_id,
        ).order_by(RagLibraryVersion.version_number)))


def _count(env, model, *conditions) -> int:
    with env.factory.begin() as session:
        return session.scalar(select(func.count()).select_from(model).where(*conditions))


def _points(env, version_id) -> list[dict]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        records, _ = env.client.scroll(
            collection_name=HYBRID_UNIVERSITY_COLLECTION,
            scroll_filter=Filter(must=[FieldCondition(key="version_id", match=MatchValue(value=str(version_id)))]),
            limit=100, with_payload=True,
        )
    return [record.payload for record in records]


def _sync_jobs(env) -> list[RagLibraryJob]:
    with env.factory.begin() as session:
        return list(session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "lms_sync").order_by(RagLibraryJob.created_at)))


def test_a_first_sync_creates_indexes_and_publishes_every_lesson_resource(env) -> None:
    _queue(env)
    results = _drain(env)

    assert all(result.outcome in {"completed", "idle"} for result in results)
    resources = _resources(env)
    assert set(resources) == {"Course Lesson:l1:body", "Course Lesson:l2:body", "File:F-1"}
    notes, slides = resources["Course Lesson:l1:body"], resources["File:F-1"]
    assert (notes.component, slides.component) == ("notes", "document")  # B7: a PDF is a document
    # The book is named after the file, without its extension.
    assert notes.title == "The optic nerve" and slides.title == "Optic nerve"
    for resource in resources.values():
        assert resource.scope == "public" and resource.publication_state == "published"
        assert resource.course_ref == COURSE_REF
        assert resource.created_by_user_id == LMS_SYNC_APPROVER
        (version,) = _versions(env, resource.id)
        assert version.state == "active" and resource.active_version_id == version.id
        assert version.approved_by_user_id == LMS_SYNC_APPROVER and version.approved_at is not None
        assert version.index_profile == "hybrid-v1"
        assert version.original_deleted_at is not None  # the academic original is removed once verified
        payloads = _points(env, version.id)
        assert payloads and all(payload["course_ref"] == COURSE_REF for payload in payloads)
        assert all(payload["course_title"] == "Ophthalmology" for payload in payloads)
    assert slides.lesson_ref == lms_node_alias("lesson", "l1")
    assert slides.chapter_ref == lms_node_alias("chapter", "ch1")
    assert {payload["lesson_title"] for payload in _points(env, slides.active_version_id)} == {"The optic nerve"}
    (job,) = _sync_jobs(env)
    assert job.state == "completed" and job.resource_id is None and job.version_id is None


def test_a_second_sync_without_changes_does_no_work(env) -> None:
    _queue(env)
    _drain(env)
    versions_before = _count(env, RagLibraryVersion)
    jobs_before = _count(env, RagLibraryJob, RagLibraryJob.kind != "lms_sync")
    env.lms.reads.clear()

    report = env.service.run_full_sync()
    _queue(env)
    _drain(env)

    assert (report.staged, report.unchanged, report.withdrawn, report.reindexed, report.failed) == (0, 3, 0, 0, 0)
    assert report.lessons_read == 2
    assert _count(env, RagLibraryVersion) == versions_before
    assert _count(env, RagLibraryJob, RagLibraryJob.kind != "lms_sync") == jobs_before
    assert not [read for read in env.lms.reads if read[0] == "file"]


def test_an_edited_body_stages_a_new_version_and_the_old_one_is_cleaned_up(env) -> None:
    _queue(env)
    _drain(env)
    notes = _resources(env)["Course Lesson:l1:body"]
    old_version = notes.active_version_id
    assert _points(env, old_version)
    env.lms.lessons["l1"].body = "<p>The optic nerve is the second cranial nerve and leaves the orbit through the optic canal.</p>"
    env.lms.reads.clear()

    LmsSyncJobRequester(env.factory, debounce_seconds=0).request(
        LmsSyncNotice(doctype="Course Lesson", name="l1", event="update", modified=MODIFIED),
    )
    _drain(env)

    assert ("lesson", "l1") in env.lms.reads and ("lesson", "l2") not in env.lms.reads
    notes = _resources(env)["Course Lesson:l1:body"]
    versions = _versions(env, notes.id)
    assert [version.version_number for version in versions] == [1, 2]
    assert versions[1].state == "active" and notes.active_version_id == versions[1].id
    assert versions[0].state == "deleted" and versions[0].extracted_text is None
    assert _points(env, old_version) == []
    assert any("second cranial nerve" in payload["text"] for payload in _points(env, versions[1].id))


def test_a_removed_attachment_withdraws_its_resource(env) -> None:
    _queue(env)
    _drain(env)
    version = _resources(env)["File:F-1"].active_version_id
    env.lms.lessons["l1"].files = []

    _queue(env)
    _drain(env)

    slides = _resources(env)["File:F-1"]
    assert slides.publication_state == "deleted" and slides.active_version_id is None
    assert _points(env, version) == []
    assert _resources(env)["Course Lesson:l1:body"].publication_state == "published"


def test_an_unpublished_course_withdraws_everything_under_it(env) -> None:
    _queue(env)
    _drain(env)
    env.lms.published = False

    _queue(env)
    _drain(env)

    assert {resource.publication_state for resource in _resources(env).values()} == {"deleted"}


def test_a_pdf_with_a_bad_page_indexes_the_readable_pages_only(env) -> None:
    env.lms.files["F-1"] = _File("Mixed.pdf", PDF, pdf_bytes([GOOD, None, GARBAGE, GOOD_2]))
    _queue(env)
    _drain(env)

    slides = _resources(env)["File:F-1"]
    assert slides.publication_state == "published"
    (version,) = _versions(env, slides.id)
    manifest = json.loads(version.extraction_manifest)
    assert manifest["extraction_policy"] == "lms_tolerant" and manifest["source_page_count"] == 4
    assert manifest["skipped_pages"] == [{"page": 1, "reason": "no_text"}, {"page": 2, "reason": "low_letter_ratio"}]
    pages = {page for payload in _points(env, version.id) for page in payload["pages"]}
    assert pages == {0, 3}
    assert all("x9#" not in payload["text"] for payload in _points(env, version.id))


def test_a_pdf_with_no_readable_text_needs_review_and_is_not_retried_until_it_changes(env) -> None:
    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)

    scan = _resources(env)["File:F-2"]
    assert scan.publication_state == "draft" and scan.active_version_id is None
    (version,) = _versions(env, scan.id)
    with env.factory.begin() as session:
        job = session.scalars(select(RagLibraryJob).where(RagLibraryJob.version_id == version.id)).one()
    assert (job.state, job.failure_code) == ("failed", "extraction_needs_review")
    assert _points(env, version.id) == []

    _queue(env)
    _drain(env)
    assert len(_versions(env, scan.id)) == 1

    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([GOOD, GOOD_2]), modified=MODIFIED + timedelta(days=1))
    _queue(env)
    _drain(env)
    scan = _resources(env)["File:F-2"]
    versions = _versions(env, scan.id)
    assert scan.publication_state == "published" and versions[-1].state == "active"
    assert versions[0].state == "deleted"


def test_notices_inside_the_debounce_window_become_one_job(env) -> None:
    requester = LmsSyncJobRequester(env.factory)
    before = utc_now()
    for doctype, name in (("Course Lesson", "l1"), ("File", "F-1"), ("Course Lesson", "l2"), ("LMS Course", COURSE)):
        requester.request(LmsSyncNotice(doctype=doctype, name=name, event="update", modified=MODIFIED))

    (job,) = _sync_jobs(env)
    assert job.state == "pending" and job.resource_id is None
    assert job.available_at >= before + timedelta(seconds=59)
    assert LmsSyncTargets.from_json(job.lms_sync_targets) == LmsSyncTargets(
        courses=frozenset({COURSE}), lessons=frozenset({"l1", "l2"}), files=frozenset({"F-1"}),
    )
    # Not due yet: an idle worker does not run it early.
    assert env.worker.run_once().outcome == "idle"
    requester.request(None)
    (job,) = _sync_jobs(env)
    assert job.lms_sync_targets is None  # a notice that names nothing widens the job to everything


def test_only_one_sync_runs_at_a_time_and_a_retry_merges_into_the_waiting_one(env) -> None:
    _queue(env, LmsSyncTargets(lessons=frozenset({"l1"})))
    with env.factory.begin() as session:
        first = LibraryRepository(session).claim_next_job(lease_seconds=60, include_lms_sync=True)
    assert first is not None and first.kind == "lms_sync" and first.lms_sync_targets.lessons == frozenset({"l1"})
    _queue(env, LmsSyncTargets(lessons=frozenset({"l2"})))
    with env.factory.begin() as session:
        assert LibraryRepository(session).claim_next_job(lease_seconds=60, include_lms_sync=True) is None
        # A worker without the LMS sync never sees the job at all.
        assert LibraryRepository(session).claim_next_job(lease_seconds=60) is None
    with env.factory.begin() as session:
        LibraryRepository(session).fail_job(job_id=first.id, lease_fence=first.lease_fence, failure_code="lms_reader_unavailable", retryable=True)
    jobs = {job.id: job for job in _sync_jobs(env)}
    assert (jobs[first.id].state, jobs[first.id].failure_code) == ("cancelled", "lms_sync_merged")
    (waiting,) = [job for job in jobs.values() if job.state == "pending"]
    assert LmsSyncTargets.from_json(waiting.lms_sync_targets).lessons == frozenset({"l1", "l2"})
    with env.factory.begin() as session:
        second = LibraryRepository(session).claim_next_job(lease_seconds=60, include_lms_sync=True)
    assert second is not None and second.id == waiting.id


def test_a_transient_bridge_outage_retries_the_sync(env) -> None:
    env.lms.unavailable = True
    _queue(env)
    result = env.worker.run_once()

    assert (result.outcome, result.kind) == ("failed", "lms_sync")
    (job,) = _sync_jobs(env)
    assert (job.state, job.failure_code) == ("pending", "lms_reader_unavailable")
    assert job.available_at > utc_now()


def test_an_idle_worker_queues_the_periodic_full_reconciliation_once(env) -> None:
    # Pre-claim reconciliation may claim and complete its own newly queued sync
    # in this first poll; it no longer requires an extra idle iteration.
    assert env.worker.run_once().outcome == "completed"
    (job,) = _sync_jobs(env)
    assert job.state == "completed" and job.lms_sync_targets is None
    _drain(env)
    assert len(_sync_jobs(env)) == 1  # the last full sync is recent: nothing more is queued
    assert env.plain_worker.run_once().outcome == "idle" and len(_sync_jobs(env)) == 1


def test_a_renamed_lesson_reindexes_its_live_resources_with_the_new_title(env) -> None:
    _queue(env)
    _drain(env)
    env.lms.lessons["l1"].title = "Cranial nerve II"

    _queue(env, LmsSyncTargets(lessons=frozenset({"l2"})))
    _drain(env)

    resources = _resources(env)
    assert resources["Course Lesson:l1:body"].title == "Cranial nerve II"
    for key in ("Course Lesson:l1:body", "File:F-1"):
        versions = _versions(env, resources[key].id)
        assert [version.state for version in versions] == ["deleted", "active"]
        assert {payload["lesson_title"] for payload in _points(env, versions[-1].id)} == {"Cranial nerve II"}
    assert len(_versions(env, resources["Course Lesson:l2:body"].id)) == 1


def test_a_manual_upload_stays_strict(env) -> None:
    """An uploaded file is never extracted tolerantly: same PDF, opposite outcomes."""

    student = LibraryActor("student", frozenset(), frozenset({COURSE_REF}))
    content = pdf_bytes([GOOD, None])
    with env.factory.begin() as session:
        resource = LibraryRepository(session).create_resource(
            actor=student, draft=ResourceDraft("private", COURSE_REF, None, "My notes", sha256(content).hexdigest(), "private"),
        )
        resource_id = resource.id
    version_id = uuid4()
    relative, digest = env.originals.write_private_original(
        resource_id=resource_id, version_id=version_id, filename="mine.pdf", content=content,
    )
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        version = repository.stage_source_version(
            actor=student, resource_id=resource_id, version_id=version_id,
            draft=SourceVersionDraft(relative, digest, "mine.pdf", PDF),
        )
        job = repository.accept_index_job(actor=student, resource_id=resource_id, version_id=version.id)
        job_id = job.id
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        claim = repository.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({job_id}))
        assert repository.get_claimed_index_context(job_id=claim.id, lease_fence=claim.lease_fence).extraction_policy == "strict"
        repository.fail_job(job_id=claim.id, lease_fence=claim.lease_fence, failure_code="library_contract", retryable=True)
    with env.factory.begin() as session:
        session.execute(text("UPDATE rag_library_jobs SET available_at = :now WHERE id = :id"), {"now": utc_now(), "id": job_id})

    result = env.plain_worker.run_once()

    # The blank page still requires OCR (unavailable here), so the upload is
    # not indexed; the LMS path would have skipped that page.
    assert result.kind == "index" and result.outcome == "failed"
    with env.factory.begin() as session:
        assert session.get(RagLibraryJob, job_id).failure_code == "extraction_unavailable"
    env.lms.files["F-1"] = _File("Same.pdf", PDF, content)
    _queue(env)
    _drain(env)
    assert _resources(env)["File:F-1"].publication_state == "published"


def test_every_report_failure_code_is_closed(env) -> None:
    env.lms.files["F-3"] = _File("Broken.pdf", PDF, b"not a pdf at all")
    env.lms.lessons["l2"].files = ["F-3"]
    report = env.service.run_full_sync()
    assert dict(report.failure_codes) == {"lms_file_invalid": 1}
    assert set(dict(report.failure_codes)) <= LMS_SYNC_FAILURE_CODES


# --------------------------------------------------------------------------
# Review fixes (M13 T12)
# --------------------------------------------------------------------------

MODERATOR = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset())


def test_a_resource_left_without_a_version_by_a_failed_run_is_staged_by_the_next_one(env, monkeypatch) -> None:
    """The resource is committed before its original and version: a crash in between must not hide it."""

    original_write = env.originals.write_academic_original
    calls = {"count": 0}

    def failing_write(**kwargs):
        calls["count"] += 1
        if kwargs["filename"].endswith(".pdf"):
            raise OSError("disk full")
        return original_write(**kwargs)

    monkeypatch.setattr(env.originals, "write_academic_original", failing_write)
    with pytest.raises(OSError):
        env.service.run_full_sync()
    slides = _resources(env)["File:F-1"]
    assert _versions(env, slides.id) == [] and slides.source_digest is not None
    monkeypatch.setattr(env.originals, "write_academic_original", original_write)

    report = env.service.run_full_sync()
    _drain(env, worker=env.plain_worker)

    assert report.staged >= 1
    slides = _resources(env)["File:F-1"]
    (version,) = _versions(env, slides.id)
    assert slides.publication_state == "published" and slides.active_version_id == version.id


def test_a_version_that_keeps_failing_retryably_is_restaged_a_bounded_number_of_times(env) -> None:
    def fail_latest_slides_job() -> None:
        slides = _resources(env)["File:F-1"]
        latest = _versions(env, slides.id)[-1]
        with env.factory.begin() as session:
            session.execute(
                text(
                    "UPDATE rag_library_jobs SET state = 'failed', failure_code = 'lease_budget_exhausted', "
                    "lease_expires_at = NULL WHERE version_id = :version AND kind = 'index'"
                ),
                {"version": latest.id},
            )

    env.service.run_full_sync()
    for _ in range(LMS_SYNC_MAX_RESTAGES - 1):
        fail_latest_slides_job()
        report = env.service.run_full_sync()
        assert report.staged == 1
    fail_latest_slides_job()
    for _ in range(2):
        report = env.service.run_full_sync()
        assert report.staged == 0 and dict(report.failure_codes) == {"lms_index_retry_exhausted": 1}

    slides = _resources(env)["File:F-1"]
    assert len(_versions(env, slides.id)) == LMS_SYNC_MAX_RESTAGES
    # A content change is a new source: it is staged again.
    env.lms.files["F-1"] = _File("Optic nerve.pdf", PDF, pdf_bytes([GOOD_2, GOOD]), modified=MODIFIED + timedelta(days=1))
    assert env.service.run_full_sync().staged == 1


def test_a_renamed_attachment_with_a_byte_digest_is_restaged_with_its_new_title(env) -> None:
    env.lms.byte_digests = True
    _queue(env)
    _drain(env)
    assert env.service.run_full_sync().staged == 0  # the same bytes and name: nothing to do

    env.lms.files["F-1"].file_name = "Cranial nerve II.pdf"
    _queue(env)
    _drain(env)

    slides = _resources(env)["File:F-1"]
    assert slides.title == "Cranial nerve II" and slides.publication_state == "published"
    versions = _versions(env, slides.id)
    assert [version.state for version in versions] == ["deleted", "active"]
    assert {payload["resource_title"] for payload in _points(env, versions[-1].id)} == {"Cranial nerve II"}


def test_a_frappe_deduped_attachment_is_titled_without_the_suffix(env) -> None:
    """T17 §9-هـ: the book read ``rag-lms-fixture-glaucoma-lecture108714.pdf``."""

    content = env.lms.files["F-1"].content
    env.lms.files["F-1"].file_name = f"Glaucoma lecture{_frappe_suffix(content)}.pdf"
    env.lms.files["F-2"] = _File("2026.pdf", PDF, pdf_bytes([GOOD_2]))
    env.lms.lessons["l1"].files.append("F-2")
    _queue(env)
    _drain(env)

    resources = _resources(env)
    deduped, numbered = resources["File:F-1"], resources["File:F-2"]
    assert deduped.title == "Glaucoma lecture" and numbered.title == "The optic nerve — document"
    assert {payload["resource_title"] for payload in _points(env, deduped.active_version_id)} == {"Glaucoma lecture"}
    assert {payload["resource_title"] for payload in _points(env, numbered.active_version_id)} == {
        "The optic nerve — document"
    }
    # The loader still sees the file's own name; only the display title changed.
    with env.factory.begin() as session:
        version = session.get(RagLibraryVersion, deduped.active_version_id)
        assert version.source_name == f"Glaucoma lecture{_frappe_suffix(content)}.pdf"


def _set_title(env, key: str, title: str) -> None:
    with env.factory.begin() as session:
        session.execute(
            text("UPDATE rag_library_resources SET title = :title WHERE lms_source_key = :key"),
            {"title": title, "key": key},
        )


def test_an_attachment_synced_before_f5_gets_its_readable_title_once(env) -> None:
    """Review of F5: the change key ignores the title rule, so an unchanged file kept its raw name."""

    content = env.lms.files["F-1"].content
    raw = f"Glaucoma lecture{_frappe_suffix(content)}.pdf"
    env.lms.files["F-1"].file_name = raw
    _queue(env)
    _drain(env)
    # What a sync before F5 stored (T17 §9-هـ): the raw file name.
    _set_title(env, "File:F-1", raw)
    env.lms.reads.clear()

    report = env.service.run_full_sync()
    _drain(env)

    assert (report.staged, report.unchanged, report.reindexed, report.failed) == (0, 2, 1, 0)
    assert ("file", "F-1") in env.lms.reads
    slides = _resources(env)["File:F-1"]
    assert slides.title == "Glaucoma lecture" and slides.publication_state == "published"
    versions = _versions(env, slides.id)
    assert [version.state for version in versions] == ["deleted", "active"]
    assert {payload["resource_title"] for payload in _points(env, versions[-1].id)} == {"Glaucoma lecture"}
    with env.factory.begin() as session:
        # A reindex, not a new source: the original's name and digest are the old ones.
        assert session.get(RagLibraryVersion, versions[-1].id).source_name == raw
        assert session.get(RagLibraryVersion, versions[-1].id).original_digest == versions[0].original_digest

    env.lms.reads.clear()
    again = env.service.run_full_sync()
    assert (again.staged, again.unchanged, again.reindexed, again.failed) == (0, 3, 0, 0)
    assert not [read for read in env.lms.reads if read[0] == "file"]


def test_a_title_the_rule_can_give_is_left_alone_without_reading_the_bytes(env) -> None:
    """A stem ending in six hex digits has two candidates; either one stored is current."""

    env.lms.files["F-1"].file_name = "Lecture 0a1b2c.pdf"
    _queue(env)
    _drain(env)
    assert _resources(env)["File:F-1"].title == "Lecture 0a1b2c"
    _set_title(env, "File:F-1", "Lecture")
    env.lms.reads.clear()

    report = env.service.run_full_sync()

    assert (report.staged, report.unchanged, report.reindexed) == (0, 3, 0)
    assert not [read for read in env.lms.reads if read[0] == "file"]
    assert _resources(env)["File:F-1"].title == "Lecture"


def test_a_lesson_named_attachment_follows_a_renamed_lesson_when_the_lesson_is_synced(env) -> None:
    """A ``"<lesson> — <component>"`` title follows the lesson, reindexed once per run."""

    env.lms.files["F-2"] = _File("2026.pdf", PDF, pdf_bytes([GOOD_2]))
    env.lms.lessons["l1"].files.append("F-2")
    _queue(env)
    _drain(env)
    assert _resources(env)["File:F-2"].title == "The optic nerve — document"
    env.lms.lessons["l1"].title = "Cranial nerve II"

    # A notice for another lesson: l1 is not read, so the retitle pass only
    # reindexes it for the new lesson title and the fallback stays (documented).
    _queue(env, LmsSyncTargets(lessons=frozenset({"l2"})))
    _drain(env)
    numbered = _resources(env)["File:F-2"]
    assert numbered.title == "The optic nerve — document"
    assert [version.state for version in _versions(env, numbered.id)] == ["deleted", "active"]

    # The next sync that reads l1 brings the title along, and reindexes once.
    report = env.service.run_full_sync()
    _drain(env)
    assert report.reindexed == 1 and report.staged == 0 and report.failed == 0
    numbered = _resources(env)["File:F-2"]
    assert numbered.title == "Cranial nerve II — document"
    versions = _versions(env, numbered.id)
    assert [version.state for version in versions] == ["deleted", "deleted", "active"]
    payloads = _points(env, versions[-1].id)
    assert {payload["resource_title"] for payload in payloads} == {"Cranial nerve II — document"}
    assert {payload["lesson_title"] for payload in payloads} == {"Cranial nerve II"}
    # The file named after itself keeps its own title.
    assert _resources(env)["File:F-1"].title == "Optic nerve"


def test_a_renamed_lesson_and_its_lesson_named_attachment_are_reindexed_once_in_one_run(env) -> None:
    env.lms.files["F-2"] = _File("2026.pdf", PDF, pdf_bytes([GOOD_2]))
    env.lms.lessons["l1"].files.append("F-2")
    _queue(env)
    _drain(env)
    env.lms.lessons["l1"].title = "Cranial nerve II"

    _queue(env)
    _drain(env)

    resources = _resources(env)
    assert resources["File:F-2"].title == "Cranial nerve II — document"
    assert resources["Course Lesson:l1:body"].title == "Cranial nerve II"
    for key in ("File:F-1", "File:F-2", "Course Lesson:l1:body"):
        versions = _versions(env, resources[key].id)
        assert [version.state for version in versions] == ["deleted", "active"], key


def test_a_moderator_cannot_upload_a_replacement_for_an_lms_resource(env) -> None:
    _queue(env)
    _drain(env)
    slides = _resources(env)["File:F-1"]
    content = pdf_bytes([GOOD])
    relative, digest = env.originals.write_academic_original(
        resource_id=slides.id, version_id=uuid4(), filename="manual.pdf", content=content,
    )
    with env.factory.begin() as session:
        with pytest.raises(LibraryConflict, match="LMS sync only"):
            LibraryRepository(session).stage_source_version(
                actor=MODERATOR, resource_id=slides.id, index_profile="hybrid-v1",
                draft=SourceVersionDraft(relative, digest, "manual.pdf", PDF),
            )
    assert len(_versions(env, slides.id)) == 1


def test_a_version_the_sync_did_not_create_is_extracted_strictly_and_not_published_by_itself(env) -> None:
    env.service.run_full_sync()
    slides = _resources(env)["File:F-1"]
    (version,) = _versions(env, slides.id)
    # A row written before the stage guard (or by any other path) is not the
    # LMS sync's: neither tolerant extraction nor ق-D publication applies.
    with env.factory.begin() as session:
        session.execute(
            text("UPDATE rag_library_versions SET created_by_user_id = :who WHERE id = :id"),
            {"who": MODERATOR.owner_user_id, "id": version.id},
        )
        repository = LibraryRepository(session)
        job = session.scalars(select(RagLibraryJob).where(RagLibraryJob.version_id == version.id)).one()
        claim = repository.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({job.id}))
        assert repository.get_claimed_index_context(job_id=claim.id, lease_fence=claim.lease_fence).extraction_policy == "strict"
        repository.fail_job(job_id=claim.id, lease_fence=claim.lease_fence, failure_code="library_contract", retryable=True)
        session.execute(text("UPDATE rag_library_jobs SET available_at = :now WHERE id = :id"), {"now": utc_now(), "id": job.id})
    _drain(env, worker=env.plain_worker)

    slides = _resources(env)["File:F-1"]
    (version,) = _versions(env, slides.id)
    assert version.state == "ready" and version.approved_by_user_id is None
    assert slides.publication_state == "draft" and slides.active_version_id is None
    assert _resources(env)["Course Lesson:l1:body"].publication_state == "published"


def test_a_resource_a_moderator_unpublished_is_not_republished_by_an_lms_edit(env) -> None:
    _queue(env)
    _drain(env)
    notes = _resources(env)["Course Lesson:l1:body"]
    with env.factory.begin() as session:
        LibraryRepository(session).unpublish_resource(actor=MODERATOR, resource_id=notes.id)
    env.lms.lessons["l1"].body = "<p>The optic nerve is the second cranial nerve and leaves the orbit through the optic canal.</p>"

    _queue(env, LmsSyncTargets(lessons=frozenset({"l1"})))
    _drain(env)

    notes = _resources(env)["Course Lesson:l1:body"]
    versions = _versions(env, notes.id)
    assert notes.publication_state == "draft" and notes.active_version_id is None
    assert versions[-1].state == "ready" and versions[-1].approved_by_user_id is None
    # Untouched resources are still published by the sync as before.
    assert _resources(env)["File:F-1"].publication_state == "published"


def test_an_empty_catalogue_withdraws_nothing_and_fails_the_sync_job(env) -> None:
    _queue(env)
    _drain(env)
    env.lms.empty = True

    with pytest.raises(LmsSyncRejected) as raised:
        env.service.run_full_sync()
    assert raised.value.code == "lms_catalogue_suspicious"
    _queue(env)
    result = env.worker.run_once()

    assert (result.outcome, result.kind) == ("failed", "lms_sync")
    assert _sync_jobs(env)[-1].failure_code == "lms_catalogue_suspicious"
    assert {resource.publication_state for resource in _resources(env).values()} == {"published"}

    report = env.service.run_full_sync(confirm_mass_withdrawal=True)
    assert report.withdrawn == 3


def test_a_catalogue_that_would_withdraw_most_of_the_library_is_refused_unless_confirmed(env) -> None:
    count = LMS_SYNC_MASS_WITHDRAWAL_FLOOR + 2
    env.lms.chapters["ch3"] = "Extra"
    for index in range(count):
        env.lms.lessons[f"x{index}"] = _Lesson("ch3", f"Extra lesson {index}", f"<p>{GOOD} {index}</p>", order=index)
    env.service.run_full_sync()
    assert len(_resources(env)) == count + 3
    del env.lms.chapters["ch3"]
    for index in range(count):
        del env.lms.lessons[f"x{index}"]

    with pytest.raises(LmsSyncRejected) as raised:
        env.service.run_full_sync()
    assert raised.value.code == "lms_catalogue_suspicious"
    assert {resource.publication_state for resource in _resources(env).values()} == {"draft"}

    report = env.service.run_full_sync(confirm_mass_withdrawal=True)
    assert report.withdrawn == count


# --------------------------------------------------------------------------
# M13 F3: an extraction refusal is retried after an extraction policy change
# --------------------------------------------------------------------------

import inspect  # noqa: E402

import scr.stores.library.core as library_core  # noqa: E402
import scr.stores.library.lms_sync as lms_sync_module  # noqa: E402
import scr.stores.library.pipeline as library_pipeline  # noqa: E402
from scr.stores.documents.extraction import DocumentExtractionRejected  # noqa: E402
from scr.stores.library.contracts import (  # noqa: E402
    LMS_EXTRACTION_FAILURE_CODES,
    LMS_EXTRACTION_POLICY_VERSION,
    LMS_EXTRACTION_REFUSAL_FORMAT,
    LibraryAccessDenied,
)

# Two short pages, every one readable, under 100 letters in all: below the
# file floor, which policy 2 (T17, ``bc01409``) applies only when a page was
# left out.  The T17 bench files were exactly this shape.
SHORT_CLEAN = pdf_bytes(["Optic nerve fibres cross at the chiasm.", "Raised pressure damages the nerve."])


def test_the_extraction_failure_codes_are_the_extraction_refusal_codes() -> None:
    assert LMS_EXTRACTION_FAILURE_CODES == DocumentExtractionRejected._SAFE_CODES


def test_the_extraction_policy_version_is_bumped_with_its_thresholds() -> None:
    """Changing a tolerant threshold without bumping ``LMS_EXTRACTION_POLICY_VERSION`` fails here.

    The version is what makes the next sync retry what an older policy
    refused; a threshold change it does not record would never reach the
    resources already refused.  Update the expected pair together.
    """

    thresholds = (
        extraction.MIN_READABLE_PAGE_LETTERS, extraction.MIN_PAGE_LETTER_RATIO, extraction.MIN_PAGE_WORD_RATIO,
        extraction.MAX_PRESENTATION_FORM_RATIO, extraction.MIN_MOJIBAKE_PAIRS, extraction.MIN_FILE_READABLE_LETTERS,
        extraction.MIN_FILE_READABLE_PAGE_FRACTION, tuple(sorted(extraction.LMS_PAGE_SKIP_REASONS)),
    )
    # 3 (2026-11-16): legacy .ppt, speaker notes and slide-picture OCR; the thresholds are unchanged.
    assert (LMS_EXTRACTION_POLICY_VERSION, thresholds) == (3, (
        15, 0.35, 0.3, 0.1, 3, 100, 0.1,
        ("low_letter_ratio", "low_word_ratio", "mojibake", "no_text", "presentation_forms", "quality_uncertain",
         "replacement_character", "too_short", "unreadable_page"),
    ))
    # Policy 2 itself: a short file with no page left out is read in full.
    assert "skipped and letters < MIN_FILE_READABLE_LETTERS" in inspect.getsource(extraction._tolerant_result)


def _refusal(env, version_id) -> dict | None:
    with env.factory.begin() as session:
        manifest = session.get(RagLibraryVersion, version_id).extraction_manifest
    return None if manifest is None else json.loads(manifest)


def _use_policy(monkeypatch, version: int) -> None:
    for module in (library_core, lms_sync_module, library_pipeline):
        monkeypatch.setattr(module, "LMS_EXTRACTION_POLICY_VERSION", version)


def test_a_file_refused_by_an_older_policy_is_retried_by_the_next_sync_and_indexed(env, monkeypatch) -> None:
    """The T17 case: three short, fully readable files stayed ``needs_review`` after the floor was fixed."""

    # Policy 1 as it behaved on the bench: the file floor applied to every file.
    original_result = extraction._tolerant_result

    def policy_1(documents, skipped, page_count):
        letters = sum(1 for document in documents for character in document.page_content if character.isalpha())
        if documents and letters < extraction.MIN_FILE_READABLE_LETTERS:
            raise DocumentExtractionRejected("LMS file has too little readable text", code="extraction_needs_review")
        return original_result(documents, skipped, page_count)

    _use_policy(monkeypatch, 1)
    monkeypatch.setattr(extraction, "_tolerant_result", policy_1)
    env.lms.files["F-2"] = _File("Short deck.pdf", PDF, SHORT_CLEAN)
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)
    deck = _resources(env)["File:F-2"]
    (refused,) = _versions(env, deck.id)
    assert deck.publication_state == "draft"
    assert _refusal(env, refused.id) == {
        "format": LMS_EXTRACTION_REFUSAL_FORMAT, "extraction_policy": "lms_tolerant",
        "extraction_policy_version": 1, "failure_code": "extraction_needs_review",
    }
    # Under the same policy the refusal waits for the LMS content to change.
    report = env.service.run_full_sync()
    assert report.staged == 0 and len(_versions(env, deck.id)) == 1

    # The fix ships (policy 2): the next sync stages it again, unchanged in the LMS.
    _use_policy(monkeypatch, 2)
    monkeypatch.setattr(extraction, "_tolerant_result", original_result)
    _queue(env)
    _drain(env)
    deck = _resources(env)["File:F-2"]
    versions = _versions(env, deck.id)
    assert len(versions) == 2 and versions[0].state == "deleted"
    assert deck.publication_state == "published" and deck.active_version_id == versions[1].id
    manifest = json.loads(versions[1].extraction_manifest)
    assert manifest["extraction_policy_version"] == 2 and manifest["skipped_pages"] == []
    assert env.service.run_full_sync().staged == 0


def test_a_refusal_under_the_current_policy_is_not_retried(env) -> None:
    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)
    scan = _resources(env)["File:F-2"]
    (version,) = _versions(env, scan.id)
    record = _refusal(env, version.id)
    assert record["format"] == LMS_EXTRACTION_REFUSAL_FORMAT
    assert record["extraction_policy_version"] == LMS_EXTRACTION_POLICY_VERSION
    for _ in range(2):
        report = env.service.run_full_sync()
        assert report.staged == 0 and report.unchanged >= 1
    assert len(_versions(env, scan.id)) == 1


def test_a_refusal_recorded_before_the_policy_version_is_retried_once(env) -> None:
    """A ``needs_review`` from before F3 has no record: it counts as policy 1, retried once."""

    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)
    scan = _resources(env)["File:F-2"]
    (version,) = _versions(env, scan.id)
    with env.factory.begin() as session:
        session.execute(text("UPDATE rag_library_versions SET extraction_manifest = NULL WHERE id = :id"), {"id": version.id})

    assert env.service.run_full_sync().staged == 1
    _drain(env)
    versions = _versions(env, scan.id)
    assert len(versions) == 2
    assert _refusal(env, versions[1].id)["extraction_policy_version"] == LMS_EXTRACTION_POLICY_VERSION
    # Refused again under the current policy: no loop.
    assert env.service.run_full_sync().staged == 0
    assert len(_versions(env, scan.id)) == 2


def test_an_operator_retry_restages_a_refusal_once_under_the_same_policy(env) -> None:
    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)
    scan = _resources(env)["File:F-2"]
    with env.factory.begin() as session:
        assert LibraryRepository(session).request_lms_extraction_retry(actor=lms_sync_actor()) == 1
    (version,) = _versions(env, scan.id)
    assert _refusal(env, version.id)["retry_requested"] is True

    assert env.service.run_full_sync().staged == 1
    _drain(env)
    versions = _versions(env, scan.id)
    assert len(versions) == 2 and "retry_requested" not in _refusal(env, versions[1].id)
    assert env.service.run_full_sync().staged == 0


def test_only_the_sync_s_own_versions_get_a_refusal_record_and_a_retry_request(env) -> None:
    # A healthy LMS resource has nothing to retry; only a moderator may ask.
    _queue(env)
    _drain(env)
    with env.factory.begin() as session:
        repository = LibraryRepository(session)
        assert repository.request_lms_extraction_retry(actor=lms_sync_actor()) == 0
        with pytest.raises(LibraryAccessDenied):
            repository.request_lms_extraction_retry(actor=LibraryActor("student", frozenset(), frozenset({COURSE_REF})))
    # A version the sync did not create is strict: its refusal is not recorded.
    env.lms.files["F-1"] = _File("Optic nerve.pdf", PDF, pdf_bytes([GOOD_2, GOOD]), modified=MODIFIED + timedelta(days=2))
    assert env.service.run_full_sync().staged == 1
    slides = _resources(env)["File:F-1"]
    latest = _versions(env, slides.id)[-1]
    with env.factory.begin() as session:
        session.execute(
            text("UPDATE rag_library_versions SET created_by_user_id = :who WHERE id = :id"),
            {"who": MODERATOR.owner_user_id, "id": latest.id},
        )
        repository = LibraryRepository(session)
        job = session.scalars(select(RagLibraryJob).where(RagLibraryJob.version_id == latest.id)).one()
        claim = repository.claim_next_job(lease_seconds=60, allowed_job_ids=frozenset({job.id}))
        repository.fail_job(
            job_id=claim.id, lease_fence=claim.lease_fence, failure_code="extraction_needs_review", retryable=False,
        )
    assert _refusal(env, latest.id) is None


# --------------------------------------------------------------------------
# M13 F3 review: the refusal record is not a manifest, and every retry is bounded
# --------------------------------------------------------------------------


def _refused_scan(env):
    env.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    env.lms.lessons["l2"].files = ["F-2"]
    _queue(env)
    _drain(env)
    scan = _resources(env)["File:F-2"]
    (version,) = _versions(env, scan.id)
    assert _refusal(env, version.id)["format"] == LMS_EXTRACTION_REFUSAL_FORMAT
    return scan, version


def _request_retry(env) -> int:
    with env.factory.begin() as session:
        return LibraryRepository(session).request_lms_extraction_retry(actor=lms_sync_actor())


def _file_reads(env, name: str) -> int:
    return sum(1 for read in env.lms.reads if read == ("file", name))


def test_the_preview_of_a_refused_lms_version_has_no_chunk_and_is_not_a_conflict(env) -> None:
    """A refusal record shares ``extraction_manifest`` but is no manifest: the preview stays 200, empty."""

    scan, version = _refused_scan(env)

    def preview():
        with env.factory.begin() as session:
            return LibraryRepository(session).get_version_preview(
                actor=lms_sync_actor(), resource_id=scan.id, version_id=version.id,
            )

    before = preview()
    assert (before.chunks, before.truncated, before.chunking, before.chunking_fingerprint) == ((), False, None, None)
    assert before.preview_text == "" and before.text_digest is None
    assert _request_retry(env) == 1
    after = preview()
    assert (after.chunks, after.chunking) == ((), None)
    # The reader still refuses a manifest that is neither a retained one nor a refusal record.
    with pytest.raises(LibraryConflict, match="preview chunk manifest is invalid"):
        LibraryRepository._preview_chunks(
            extraction_manifest=json.dumps({"format": "library-extraction-refusal-v0"}), extracted_text=None, limit=10,
        )
    assert library_core._retained_extraction_manifest(_refusal_text(env, version.id)) is None


def _refusal_text(env, version_id) -> str | None:
    with env.factory.begin() as session:
        return session.get(RagLibraryVersion, version_id).extraction_manifest


def test_an_extraction_history_does_not_use_up_the_transient_restage_bound(env) -> None:
    """Refused, retried and refused again, then a transient failure: the next sync still restages."""

    scan, _ = _refused_scan(env)
    assert _request_retry(env) == 1
    assert env.service.run_full_sync().staged == 1
    _drain(env)
    assert _request_retry(env) == 1
    assert env.service.run_full_sync().staged == 1
    third = _versions(env, scan.id)[-1]
    with env.factory.begin() as session:
        session.execute(
            text(
                "UPDATE rag_library_jobs SET state = 'failed', failure_code = 'embedding_unavailable', "
                "lease_expires_at = NULL WHERE version_id = :version AND kind = 'index'"
            ),
            {"version": third.id},
        )
    assert len(_versions(env, scan.id)) == LMS_SYNC_MAX_RESTAGES  # three versions of the same bytes
    with env.factory.begin() as session:
        state = next(
            row for row in LibraryRepository(session).list_lms_resources(actor=lms_sync_actor())
            if row.resource_id == scan.id
        )
    assert state.latest_original_streak == 1 and state.latest_extraction_refusal_streak == 0
    report = env.service.run_full_sync()
    assert report.staged == 1 and "lms_index_retry_exhausted" not in dict(report.failure_codes)


def test_a_due_retry_whose_fetch_fails_is_spent_and_not_fetched_again(env) -> None:
    scan, version = _refused_scan(env)
    assert _request_retry(env) == 1
    original_read = env.lms.file_bytes

    def refuse(file, size, *, digest=None):
        if file == "F-2":
            env.lms.reads.append(("file", file))
            raise RuntimeError("the bridge refused the file")
        return original_read(file, size, digest=digest)

    env.lms.file_bytes = refuse
    reads = _file_reads(env, "F-2")
    report = env.service.run_full_sync()
    assert report.staged == 0 and dict(report.failure_codes).get("lms_file_rejected") == 1
    assert _file_reads(env, "F-2") == reads + 1
    record = _refusal(env, version.id)
    assert "retry_requested" not in record
    assert record["retry_spent_policy_version"] == LMS_EXTRACTION_POLICY_VERSION
    for _ in range(2):
        report = env.service.run_full_sync()
        assert report.staged == 0 and "lms_file_rejected" not in dict(report.failure_codes)
    assert _file_reads(env, "F-2") == reads + 1 and len(_versions(env, scan.id)) == 1

    # An operator asks again once the LMS serves the file: it is fetched and staged.
    env.lms.file_bytes = original_read
    assert _request_retry(env) == 1
    assert _refusal(env, version.id)["retry_spent_policy_version"] == LMS_EXTRACTION_POLICY_VERSION
    assert env.service.run_full_sync().staged == 1


def test_a_policy_retry_whose_fetch_fails_is_spent_until_the_policy_changes(env, monkeypatch) -> None:
    scan, version = _refused_scan(env)
    with env.factory.begin() as session:
        session.execute(text("UPDATE rag_library_versions SET extraction_manifest = NULL WHERE id = :id"), {"id": version.id})
    original_read = env.lms.file_bytes

    def refuse(file, size, *, digest=None):
        if file == "F-2":
            env.lms.reads.append(("file", file))
            raise RuntimeError("the bridge refused the file")
        return original_read(file, size, digest=digest)

    env.lms.file_bytes = refuse
    reads = _file_reads(env, "F-2")
    env.service.run_full_sync()
    env.service.run_full_sync()
    assert _file_reads(env, "F-2") == reads + 1
    assert _refusal(env, version.id) == {
        "format": LMS_EXTRACTION_REFUSAL_FORMAT, "extraction_policy": "lms_tolerant",
        "failure_code": "extraction_needs_review", "retry_spent_policy_version": LMS_EXTRACTION_POLICY_VERSION,
    }
    # A newer policy makes it due again.
    _use_policy(monkeypatch, LMS_EXTRACTION_POLICY_VERSION + 1)
    env.service.run_full_sync()
    assert _file_reads(env, "F-2") == reads + 2


def test_a_refusal_whose_record_was_not_kept_is_not_restaged_on_every_sync(env) -> None:
    """No record twice in a row on the same bytes: the second is a retry, not a pre-F3 refusal."""

    scan, version = _refused_scan(env)
    with env.factory.begin() as session:
        session.execute(text("UPDATE rag_library_versions SET extraction_manifest = NULL WHERE id = :id"), {"id": version.id})
    assert env.service.run_full_sync().staged == 1
    _drain(env)
    second = _versions(env, scan.id)[-1]
    with env.factory.begin() as session:
        session.execute(text("UPDATE rag_library_versions SET extraction_manifest = NULL WHERE id = :id"), {"id": second.id})
    for _ in range(2):
        report = env.service.run_full_sync()
        assert report.staged == 0
    assert len(_versions(env, scan.id)) == 2


def test_the_retry_rule_on_its_own() -> None:
    def state(**overrides):
        values = dict(
            latest_job_state="failed", latest_job_failure_code="extraction_needs_review",
            latest_extraction_retry_requested=False, latest_extraction_retry_spent=False,
            latest_extraction_policy_version=None, latest_extraction_refusal_streak=1,
        )
        values.update(overrides)
        return SimpleNamespace(**values)

    due = lms_sync_module._extraction_retry_due
    assert due(state()) is True
    assert due(state(latest_extraction_refusal_streak=2)) is False
    assert due(state(latest_extraction_policy_version=LMS_EXTRACTION_POLICY_VERSION - 1)) is True
    assert due(state(latest_extraction_policy_version=LMS_EXTRACTION_POLICY_VERSION)) is False
    assert due(state(latest_extraction_retry_spent=True)) is False
    assert due(state(latest_extraction_retry_spent=True, latest_extraction_retry_requested=True)) is True
    assert due(state(latest_job_failure_code="embedding_unavailable")) is False


@pytest.fixture
def periodic_repository_factory(migrated_native_schema):
    """Actual owned MariaDB repository; no reader, index pipeline or model ports."""
    return sessionmaker(bind=migrated_native_schema, expire_on_commit=False)


def _periodic_job_rows(factory):
    with factory.begin() as session:
        return {row['id']: dict(row) for row in session.execute(
            select(RagLibraryJob.__table__).where(RagLibraryJob.kind == 'lms_sync')
        ).mappings()}


def test_due_periodic_full_widens_targeted_pending_without_resetting_debounce(periodic_repository_factory):
    factory = periodic_repository_factory
    with factory.begin() as session:
        pending = LibraryRepository(session).request_lms_sync(
            targets=LmsSyncTargets(lessons=frozenset({'known-lesson'})), delay_seconds=30,
        )
        pending_id = pending.id
    before = _periodic_job_rows(factory)[pending_id]
    with factory.begin() as session:
        assert LibraryRepository(session).ensure_periodic_lms_sync(interval_seconds=3600) is True
    after = _periodic_job_rows(factory)
    assert set(after) == {pending_id}
    assert after[pending_id]['lms_sync_targets'] is None
    assert {k: v for k, v in after[pending_id].items() if k != 'lms_sync_targets'} == {
        k: v for k, v in before.items() if k != 'lms_sync_targets'
    }


def test_due_periodic_full_waits_behind_running_targeted_without_mutating_lease(periodic_repository_factory):
    factory = periodic_repository_factory
    with factory.begin() as session:
        repository = LibraryRepository(session)
        targeted = repository.request_lms_sync(targets=LmsSyncTargets(lessons=frozenset({'known'})), delay_seconds=0)
        claim = repository.claim_next_job(lease_seconds=120, include_lms_sync=True)
        assert claim is not None and claim.id == targeted.id
    running_before = _periodic_job_rows(factory)[claim.id]
    with factory.begin() as session:
        assert LibraryRepository(session).ensure_periodic_lms_sync(interval_seconds=3600) is True
    rows = _periodic_job_rows(factory)
    assert rows[claim.id] == running_before
    waiting = [row for row in rows.values() if row['state'] == 'pending']
    assert len(rows) == 2 and len(waiting) == 1 and waiting[0]['lms_sync_targets'] is None
    waiting_id = waiting[0]['id']
    with factory.begin() as session:
        repository = LibraryRepository(session)
        assert repository.ensure_periodic_lms_sync(interval_seconds=3600) is False
        # Known callbacks cannot narrow the already queued full fallback.
        assert repository.request_lms_sync(targets=LmsSyncTargets(lessons=frozenset({'new-known'})), delay_seconds=0).id == waiting_id
        assert repository.claim_next_job(lease_seconds=120, include_lms_sync=True) is None
    assert _periodic_job_rows(factory)[claim.id] == running_before
    with factory.begin() as session:
        repository = LibraryRepository(session)
        repository.complete_job(job_id=claim.id, lease_fence=claim.lease_fence)
        full = repository.claim_next_job(lease_seconds=120, include_lms_sync=True)
        assert full is not None and full.id == waiting_id and full.lms_sync_targets is None


def test_recent_full_does_not_widen_pending_targeted_scope(periodic_repository_factory):
    factory = periodic_repository_factory
    with factory.begin() as session:
        repository = LibraryRepository(session)
        repository.request_lms_sync(targets=None, delay_seconds=0)
        full = repository.claim_next_job(lease_seconds=120, include_lms_sync=True)
        assert full is not None
        repository.complete_job(job_id=full.id, lease_fence=full.lease_fence)
        targeted = repository.request_lms_sync(targets=LmsSyncTargets(lessons=frozenset({'known'})), delay_seconds=30)
        targeted_id = targeted.id
    before = _periodic_job_rows(factory)
    with factory.begin() as session:
        assert LibraryRepository(session).ensure_periodic_lms_sync(interval_seconds=3600) is False
    assert _periodic_job_rows(factory) == before
    assert LmsSyncTargets.from_json(before[targeted_id]['lms_sync_targets']).lessons == frozenset({'known'})


@pytest.mark.parametrize('running', [False, True])
def test_pending_or_running_full_prevents_periodic_duplicate(periodic_repository_factory, running):
    factory = periodic_repository_factory
    with factory.begin() as session:
        repository = LibraryRepository(session)
        repository.request_lms_sync(targets=None, delay_seconds=0)
        if running:
            assert repository.claim_next_job(lease_seconds=120, include_lms_sync=True) is not None
    before = _periodic_job_rows(factory)
    with factory.begin() as session:
        assert LibraryRepository(session).ensure_periodic_lms_sync(interval_seconds=3600) is False
    assert _periodic_job_rows(factory) == before and len(before) == 1


def test_known_notices_cannot_narrow_periodic_full_pending(periodic_repository_factory):
    factory = periodic_repository_factory
    with factory.begin() as session:
        repository = LibraryRepository(session)
        targeted = repository.request_lms_sync(targets=LmsSyncTargets(lessons=frozenset({'known-0'})), delay_seconds=30)
        pending_id = targeted.id
        assert repository.ensure_periodic_lms_sync(interval_seconds=3600) is True
    for lesson in ('known-1', 'known-2', 'known-3'):
        with factory.begin() as session:
            repository = LibraryRepository(session)
            assert repository.request_lms_sync(targets=LmsSyncTargets(lessons=frozenset({lesson})), delay_seconds=0).id == pending_id
            assert repository.ensure_periodic_lms_sync(interval_seconds=3600) is False
    rows = _periodic_job_rows(factory)
    assert len(rows) == 1 and rows[pending_id]['lms_sync_targets'] is None


def test_local_scope_never_fetches_or_indexes_other_course_content(env, monkeypatch):
    monkeypatch.setenv('RAVEN_SERVICE_AUTH_ENVIRONMENT', 'isolated')
    monkeypatch.setenv('RAVEN_LOCAL_LMS_COURSES', 'some-other-demo-course')
    _queue(env)
    _drain(env)
    assert all(kind == "catalogue" for kind, _ in env.lms.reads)
    assert not _resources(env)
    assert not env.embedder.texts


def test_local_scope_still_indexes_explicitly_allowed_course(env, monkeypatch):
    monkeypatch.setenv('RAVEN_SERVICE_AUTH_ENVIRONMENT', 'isolated')
    monkeypatch.setenv('RAVEN_LOCAL_LMS_COURSES', COURSE)
    _queue(env)
    _drain(env)
    assert set(_resources(env)) == {'Course Lesson:l1:body', 'Course Lesson:l2:body', 'File:F-1'}


# -- F9 (2026-11-05): a new notes index revision restages every lesson note -------


def test_the_notes_digest_binds_text_version_index_revision_and_text() -> None:
    from scr.stores.documents.html_text import LESSON_TEXT_VERSION
    from scr.stores.library import lms_sync

    text_digest = sha256(b"notes").hexdigest()
    pre_f9 = sha256(f"{LESSON_TEXT_VERSION}\x1f{text_digest}".encode("utf-8")).hexdigest()
    current = lms_sync._lesson_notes_digest(text_digest)
    assert lms_sync.LESSON_NOTES_INDEX_REVISION == "notes-index-v3"  # B8
    assert current != pre_f9  # every note synced before F9 is staged (and chunked) again once
    assert current == sha256(
        f"{LESSON_TEXT_VERSION}\x1fnotes-index-v3\x1f{text_digest}".encode("utf-8")
    ).hexdigest()
    assert lms_sync._lesson_notes_digest(sha256(b"other").hexdigest()) != current


def test_a_new_notes_index_revision_restages_only_the_notes_once(env, monkeypatch) -> None:
    from scr.stores.library import lms_sync

    _queue(env)
    _drain(env)
    notes_before = {key: row.active_version_id for key, row in _resources(env).items() if row.component == "notes"}
    monkeypatch.setattr(lms_sync, "LESSON_NOTES_INDEX_REVISION", "notes-index-test-next")
    env.lms.reads.clear()

    report = env.service.run_full_sync()
    _queue(env)
    _drain(env)

    assert (report.staged, report.unchanged, report.failed) == (len(notes_before), 3 - len(notes_before), 0)
    assert not [read for read in env.lms.reads if read[0] == "file"]  # attachments are not fetched again
    for key, old_version in notes_before.items():
        resource = _resources(env)[key]
        assert resource.active_version_id != old_version
        assert _points(env, old_version) == []
        assert _points(env, resource.active_version_id)
    again = env.service.run_full_sync()
    assert (again.staged, again.unchanged, again.failed) == (0, 3, 0)


# -- C2: operator options of an lms_sync job (release 2026-11-08) ---------------------------------


def test_restage_all_stages_unchanged_resources_again_and_default_does_not(env) -> None:
    from scr.stores.library.contracts import LmsSyncOptions

    _queue(env)
    _drain(env)
    versions_before = _count(env, RagLibraryVersion)
    plain = env.service.run_full_sync()
    assert plain.staged == 0 and plain.unchanged == 3

    forced = env.service.run(None, options=LmsSyncOptions(force_restage=True))
    _drain(env)
    assert forced.unchanged == 0 and forced.staged == 3
    assert _count(env, RagLibraryVersion) > versions_before


def test_lms_sync_options_ride_on_the_job_and_merge_with_or(periodic_repository_factory) -> None:
    from scr.stores.library.contracts import LmsSyncOptions

    factory = periodic_repository_factory
    with factory.begin() as session:
        repository = LibraryRepository(session)
        job = repository.request_lms_sync(targets=None, delay_seconds=0, options=LmsSyncOptions(force_restage=True))
        job_id = job.id
        again = repository.request_lms_sync(
            targets=None, delay_seconds=0, options=LmsSyncOptions(confirm_mass_withdrawal=True),
        )
        assert again.id == job_id
    with factory.begin() as session:
        claim = LibraryRepository(session).claim_next_job(lease_seconds=120, include_lms_sync=True)
    assert claim is not None and claim.id == job_id
    assert claim.lms_sync_options == LmsSyncOptions(confirm_mass_withdrawal=True, force_restage=True)


def test_a_job_without_options_claims_none(periodic_repository_factory) -> None:
    factory = periodic_repository_factory
    with factory.begin() as session:
        LibraryRepository(session).request_lms_sync(targets=None, delay_seconds=0)
    with factory.begin() as session:
        claim = LibraryRepository(session).claim_next_job(lease_seconds=120, include_lms_sync=True)
    assert claim is not None and claim.lms_sync_options is None


def test_due_gpu_job_exists_sees_only_due_index_jobs(env) -> None:
    from scr.DB.models.base import utc_now

    with env.factory.begin() as session:
        assert LibraryRepository(session).due_gpu_job_exists(utc_now()) is False
    env.service.run_full_sync()   # stages the index jobs, claims nothing
    with env.factory.begin() as session:
        assert LibraryRepository(session).due_gpu_job_exists(utc_now()) is True
    _drain(env)
    with env.factory.begin() as session:
        assert LibraryRepository(session).due_gpu_job_exists(utc_now()) is False, "all done"


def test_the_attachment_index_revision_changes_every_attachment_digest_once() -> None:
    """B8 (release 2026-11-08): bumping the revision stages every LMS file again."""
    from types import SimpleNamespace
    from scr.stores.library import lms_sync

    listed = SimpleNamespace(digest=None, file="F-1", file_name="a.pdf", content_type="application/pdf",
                             size=10, modified=datetime(2026, 11, 8, tzinfo=UTC))
    hashed = SimpleNamespace(**{**listed.__dict__, "digest": "b" * 64})
    assert lms_sync.LMS_ATTACHMENT_INDEX_REVISION == "attachments-index-v1"
    for attachment in (listed, hashed):
        current = lms_sync._attachment_digest(attachment)
        assert current == lms_sync._attachment_digest(attachment)  # stable
        original = lms_sync.LMS_ATTACHMENT_INDEX_REVISION
        try:
            lms_sync.LMS_ATTACHMENT_INDEX_REVISION = "attachments-index-v2"
            assert lms_sync._attachment_digest(attachment) != current
        finally:
            lms_sync.LMS_ATTACHMENT_INDEX_REVISION = original


def test_a_pdf_attachment_is_a_document_component() -> None:
    """B7: PDF handouts and book chapters are documents, not slides."""
    from scr.stores.library import lms_sync

    assert lms_sync._COMPONENT_BY_TYPE["application/pdf"] == ("document", ".pdf")
    assert lms_sync._COMPONENT_BY_TYPE[
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"][0] == "slides"


def test_retitled_work_survives_interruption_after_catalogue_commit(env, monkeypatch):
    _queue(env)
    _drain(env)
    env.lms.lessons["l1"].title = "Cranial nerve II"
    original = env.service._reindex_retitled
    def interrupted(*args, **kwargs):
        raise RuntimeError("synthetic interruption")
    monkeypatch.setattr(env.service, "_reindex_retitled", interrupted)
    with pytest.raises(RuntimeError, match="synthetic interruption"):
        env.service.sync_lessons(["l2"])
    monkeypatch.setattr(env.service, "_reindex_retitled", original)
    env.service.sync_lessons(["l2"])
    _drain(env)
    resource = _resources(env)["Course Lesson:l1:body"]
    assert resource.title == "Cranial nerve II"
    assert len(_versions(env, resource.id)) == 2
