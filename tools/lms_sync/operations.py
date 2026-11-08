"""What ``python -m tools.lms_sync`` does, without the command line (M13, T14).

Four operations, each taking its collaborators as arguments so a test can
hand it a fake reader or a scratch database:

* ``build_plan(reader, ...)`` -- read-only against the LMS: the catalogue
  pages and every placed lesson's content listing.  It never calls
  ``file_bytes`` (no attachment is downloaded), never opens a database and
  never reaches the model gateway.  The chunk and embedding-time figures are
  **estimates** (see ``PlanAssumptions``), not measurements.
* ``request_full_sync(session_factory)`` -- queues one full ``lms_sync`` job
  (with ``retry_extraction_refusals``, first marks every extraction-refused
  LMS resource for one retry)
  through ``LibraryRepository.request_lms_sync`` (the call the notify route's
  requester makes) and, in the same transaction, makes it due now: a pending
  notice-debounced job it merges into is brought forward too.  It returns the
  job that transaction wrote, so the receipt always names it even when the
  worker claims it at once.  The worker that runs it spends GPU seconds on
  embedding.
* ``collect_status(session_factory)`` -- the current and the last finished
  ``lms_sync`` job, and the LMS resources counted by state.
* ``collect_report(session_factory)`` -- per LMS resource: course, lesson,
  component, accepted and skipped pages with their closed reasons (from the
  latest version's extraction manifest), plus at most ``SAMPLE_CHUNKS`` chunk
  texts returned **separately**, for the 0600 sample file only.  A refused
  extraction (``extraction_needs_review``) stores no page manifest -- the worker
  hands its skipped pages to the trace only, and the core keeps only a
  refusal record with the extraction policy version (M13 F3) -- so the report says
  ``"manifest": "not_recorded"`` for it rather than show an older version's
  pages as the latest attempt; the serving version, when it is an older one,
  is reported separately under ``serving_version``.

Reports are written by ``write_private_json`` in one private directory: the
operator's ``--report-dir`` or ``RAVEN_LMS_SYNC_REPORT_DIR`` (absolute; the
images ship ``/var/lib/raven-lms-sync`` for it, on a volume), else
``<repo>/.cache/lms-sync``.  It is a 0700 directory (created, never
``chmod``-ed when it already exists) holding 0600 files written atomically.
"""
from __future__ import annotations

import json
import math
import os
import stat
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryNode, RagLibraryVersion
from scr.helper import RAG_CHUNK_OVERLAP_TOKENS, RAG_CHUNK_TOKENS
from scr.stores.documents.html_text import LessonBodyRejected, build_lesson_notes_file
from scr.stores.library.contracts import (
    LMS_EXTRACTION_POLICY_VERSION,
    LMS_EXTRACTION_REFUSAL_FORMAT,
    LMS_SYNC_JOB_KIND,
    LmsSyncOptions,
)
from scr.stores.library.core import LibraryRepository, LmsResourceState
from scr.stores.library.lms_sync import lms_sync_actor

__all__ = [
    "DEFAULT_SECONDS_PER_CHUNK",
    "MEASURED_CHARS_PER_CHUNK",
    "MEASURED_SECONDS_PER_CHUNK",
    "REFERENCE_COLD_START_SECONDS",
    "REPORT_DIRECTORY_VARIABLE",
    "REPORT_SUBDIRECTORY",
    "SAMPLE_CHUNKS",
    "PlanAssumptions",
    "ReportDirectoryRefused",
    "build_plan",
    "collect_report",
    "collect_status",
    "estimate_chunks",
    "plan_summary_ar",
    "prepare_report_directory",
    "report_summary_ar",
    "request_full_sync",
    "resource_category",
    "status_summary_ar",
    "write_private_json",
]

REPORT_SUBDIRECTORY = "lms-sync"
#: An absolute report directory, set in the images to a 0700 volume
#: (``/var/lib/raven-lms-sync``) because ``/app`` there is root-owned.
REPORT_DIRECTORY_VARIABLE = "RAVEN_LMS_SYNC_REPORT_DIR"
#: How many chunk texts per resource go to the sample file.
SAMPLE_CHUNKS = 3
#: Characters kept of one sampled chunk (the sample is for a human reader).
SAMPLE_CHUNK_CHARACTERS = 2_000

# The one indexing run measured end to end on this stack (2026-10-05, the WHO
# guideline, hybrid-v1, 180 physical pages): 396,241 extracted characters
# became 520 chunks, and the job took 1,044 s from claim to verified index
# (``.cache/interactive-debug-20261005/current-state.json`` ``who_index``,
# ``who_duration_seconds``; ``who-v5-progress.json`` ``text_length``).  That is
# 762 characters a chunk and 2.01 s a chunk; the planning default rounds the
# time up.  A second measurement should replace these, not be averaged in.
MEASURED_CHARS_PER_CHUNK = 762
MEASURED_SECONDS_PER_CHUNK = 2.01
DEFAULT_SECONDS_PER_CHUNK = 2.5
#: The Modal cold start measured on 2026-10-11 (gateway ``/readyz`` 503 -> 200).
REFERENCE_COLD_START_SECONDS = 289

_TEXT_TYPES = frozenset({"text/plain"})
_SUPPORTED_TYPES = frozenset({
    "application/pdf",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "text/plain",
})
_FINISHED_JOB_STATES = ("completed", "failed", "cancelled")
_ACTIVE_JOB_STATES = ("pending", "processing")
NEEDS_REVIEW_CODE = "extraction_needs_review"


class ReportDirectoryRefused(RuntimeError):
    """The report directory is not a private real directory under ``.cache/lms-sync``."""


# ---------------------------------------------------------------------------
# plan
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlanAssumptions:
    """The knobs of the estimate; every one is printed beside the result."""

    chunk_tokens: int = RAG_CHUNK_TOKENS
    overlap_tokens: int = RAG_CHUNK_OVERLAP_TOKENS
    #: UTF-8 bytes per chunker token.  ``RAG_CHUNK_TOKENS`` counts word and
    #: punctuation runs, so four bytes a token over-counts tokens for English
    #: and Arabic alike (conservative: more chunks).
    bytes_per_token: float = 4.0
    #: Share of a binary attachment's (PDF, PPTX, DOCX) bytes assumed to be
    #: extractable text.  An assumption, not a measurement: images and
    #: container overhead make it far below 1.
    binary_text_ratio: float = 0.3
    seconds_per_chunk: float = DEFAULT_SECONDS_PER_CHUNK
    cold_start_seconds: int = REFERENCE_COLD_START_SECONDS

    def __post_init__(self) -> None:
        if not 0 <= self.overlap_tokens < self.chunk_tokens:
            raise ValueError("chunk overlap must be below the chunk size")
        if not 0 < self.bytes_per_token <= 64:
            raise ValueError("bytes per token must be in (0, 64]")
        if not 0 < self.binary_text_ratio <= 1:
            raise ValueError("binary text ratio must be in (0, 1]")
        if not 0 < self.seconds_per_chunk <= 600:
            raise ValueError("seconds per chunk must be in (0, 600]")
        if not 0 <= self.cold_start_seconds <= 3_600:
            raise ValueError("cold start seconds must be 0..3600")


def estimate_chunks(text_bytes: int, assumptions: PlanAssumptions) -> int:
    """Conservative chunk count of one document of ``text_bytes`` text bytes.

    The larger of two estimates: the chunker's window arithmetic
    (``RAG_CHUNK_TOKENS`` with ``RAG_CHUNK_OVERLAP_TOKENS`` of overlap) and the
    density measured on the one real run (``MEASURED_CHARS_PER_CHUNK``,
    counting bytes as characters, which over-counts Arabic).
    """

    if text_bytes <= 0:
        return 0
    tokens = math.ceil(text_bytes / assumptions.bytes_per_token)
    stride = assumptions.chunk_tokens - assumptions.overlap_tokens
    by_window = 1 if tokens <= assumptions.chunk_tokens else 1 + math.ceil((tokens - assumptions.chunk_tokens) / stride)
    by_density = math.ceil(text_bytes / MEASURED_CHARS_PER_CHUNK)
    return max(by_window, by_density)


def _placed_lessons(pages: Iterable[Any]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], list[str]]:
    courses: dict[str, Any] = {}
    chapters: dict[str, Any] = {}
    lessons: dict[str, Any] = {}
    for page in pages:
        for item in page.items:
            {"course": courses, "chapter": chapters, "lesson": lessons}[item.kind][item.name] = item
    placed = []
    for name, lesson in lessons.items():
        chapter = chapters.get(lesson.parent or "")
        course = None if chapter is None else courses.get(chapter.parent or "")
        # The sync's own rule (``LmsSyncService.run``): a lesson below a
        # listed chapter of a course that is not unpublished has content.
        if course is not None and course.published is not False:
            placed.append(name)
    return courses, chapters, lessons, sorted(placed)


def build_plan(
    reader: Any,
    *,
    assumptions: PlanAssumptions | None = None,
    read_lessons: bool = True,
    progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Read the LMS catalogue (and lesson listings) and estimate a full sync.

    Only ``reader.catalog_pages`` and ``reader.lesson_content`` are called;
    ``file_bytes`` never is.  The result holds counts, byte totals and closed
    codes only: no title, no lesson body, no file name.
    """

    assumptions = assumptions or PlanAssumptions()
    pages = list(reader.catalog_pages())
    courses, chapters, lessons, placed = _placed_lessons(pages)
    published_courses = {name for name, course in courses.items() if course.published is not False}
    plan: dict[str, Any] = {
        "format": "lms-sync-plan-v1",
        "catalogue": {
            "pages": len(pages),
            "courses": len(courses),
            "courses_published": len(published_courses),
            "chapters": len(chapters),
            "chapters_in_published_courses": sum(
                1 for chapter in chapters.values() if (chapter.parent or "") in published_courses
            ),
            "lessons": len(lessons),
            "lessons_placed": len(placed),
        },
        "lessons_read": read_lessons,
    }
    by_type: dict[str, dict[str, int]] = {}
    unsupported: Counter[str] = Counter()
    lesson_failures: Counter[str] = Counter()
    notes = {"lessons_with_text": 0, "lessons_without_text": 0, "rejected": 0, "bytes": 0, "characters": 0}
    chunks = 0
    files_seen: set[str] = set()
    if read_lessons:
        for position, name in enumerate(placed, start=1):
            if progress is not None:
                progress(position, len(placed))
            try:
                content = reader.lesson_content(name)
            except Exception as error:  # noqa: BLE001 - only the closed code is kept
                code = getattr(error, "code", None)
                lesson_failures[code if isinstance(code, str) else type(error).__name__] += 1
                continue
            try:
                notes_file = build_lesson_notes_file(content.body_html, content.body_format)
            except LessonBodyRejected:
                notes["rejected"] += 1
                notes_file = None
            else:
                if notes_file is None:
                    notes["lessons_without_text"] += 1
                else:
                    notes["lessons_with_text"] += 1
                    notes["bytes"] += len(notes_file.content)
                    notes["characters"] += notes_file.lesson_text.char_count
                    chunks += estimate_chunks(len(notes_file.content), assumptions)
            for attachment in content.attachments:
                if attachment.content_type not in _SUPPORTED_TYPES:
                    unsupported[attachment.content_type] += 1
                    continue
                if attachment.file in files_seen:
                    # The sync keys an attachment by its File name: one
                    # resource, however many lessons list it.
                    continue
                files_seen.add(attachment.file)
                entry = by_type.setdefault(attachment.content_type, {"count": 0, "bytes": 0, "estimated_text_bytes": 0})
                entry["count"] += 1
                entry["bytes"] += attachment.size
                ratio = 1.0 if attachment.content_type in _TEXT_TYPES else assumptions.binary_text_ratio
                text_bytes = math.ceil(attachment.size * ratio)
                entry["estimated_text_bytes"] += text_bytes
                chunks += estimate_chunks(text_bytes, assumptions)
    attachment_bytes = sum(entry["bytes"] for entry in by_type.values())
    embedding_seconds = math.ceil(chunks * assumptions.seconds_per_chunk)
    plan.update({
        "lesson_failures": dict(sorted(lesson_failures.items())),
        "lesson_notes": notes,
        "attachments": {
            "by_type": {key: by_type[key] for key in sorted(by_type)},
            "count": sum(entry["count"] for entry in by_type.values()),
            "bytes": attachment_bytes,
            "unsupported_by_type": dict(sorted(unsupported.items())),
        },
        "total_bytes": attachment_bytes + notes["bytes"],
        "estimate": {
            "kind": "estimate, not a measurement",
            "assumptions": asdict(assumptions),
            "measured_basis": {
                "chars_per_chunk": MEASURED_CHARS_PER_CHUNK,
                "seconds_per_chunk": MEASURED_SECONDS_PER_CHUNK,
                "source": "WHO guideline index, 2026-10-05: 396,241 chars -> 520 chunks in 1,044 s",
            },
            "chunks": chunks,
            "embedding_seconds": embedding_seconds,
            "with_cold_start_seconds": embedding_seconds + (assumptions.cold_start_seconds if chunks else 0),
        },
    })
    return plan


def plan_summary_ar(plan: Mapping[str, Any]) -> str:
    catalogue = plan["catalogue"]
    estimate = plan["estimate"]
    attachments = plan["attachments"]
    lines = [
        "خطة مزامنة الـLMS (قراءة فقط: من غير كتابة، ومن غير GPU، ومن غير DB):",
        f"- الكورسات: {catalogue['courses']} (المنشور منها {catalogue['courses_published']})",
        f"- الـchapters: {catalogue['chapters']} (في كورسات منشورة {catalogue['chapters_in_published_courses']})",
        f"- الـlessons: {catalogue['lessons']} (اللي هتتزامن {catalogue['lessons_placed']})",
    ]
    if plan["lessons_read"]:
        lines.append(f"- نص الـlessons: {plan['lesson_notes']['lessons_with_text']} lesson فيها نص، "
                     f"{plan['lesson_notes']['bytes']} byte")
        lines.append(f"- المرفقات: {attachments['count']} ملف، {attachments['bytes']} byte")
        for content_type, entry in attachments["by_type"].items():
            lines.append(f"    {content_type}: {entry['count']} ملف، {entry['bytes']} byte")
        if plan["lesson_failures"]:
            lines.append(f"- lessons ما اتقريتش: {plan['lesson_failures']}")
    else:
        lines.append("- ما اتقريتش محتويات الـlessons (--catalogue-only)، فالمرفقات والتقدير ناقصين.")
    lines.append(
        f"- تقدير (مش قياس): ~{estimate['chunks']} chunk، ووقت الـembedding ~{estimate['embedding_seconds']} ثانية "
        f"(~{estimate['with_cold_start_seconds']} ثانية مع الـcold start)"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def request_full_sync(
    session_factory: Callable[[], Session], *, retry_extraction_refusals: bool = False,
    options: LmsSyncOptions | None = None,
) -> dict[str, Any]:
    """Queue one full sync due now and return the facts of the job it wrote.

    One transaction: ``request_lms_sync`` either creates the pending job
    (due now) or merges a full scope into the one already pending, keeping
    that job's ``available_at``; an operator's explicit request then brings
    it forward to now, so a notice still waiting out its debounce does not
    delay the run the operator asked for.  The facts are taken from that
    same transaction, so a worker claiming the job right after the commit
    cannot make the receipt lose it.

    ``retry_extraction_refusals`` (``run --retry-needs-review``, M13 F3)
    first marks, in the same transaction, every LMS resource whose latest
    attempt was refused by extraction (``needs_review`` and the other
    extraction refusals) for one retry
    (``LibraryRepository.request_lms_extraction_retry``), so the sync this
    queues stages each of them again even though its LMS content and the
    extraction policy are unchanged.  The receipt says how many were marked.

    ``options`` (C2: ``--confirm-mass-withdrawal``, ``--restage-all``) ride on
    the job (``rag_library_jobs.lms_sync_options``) and are ORed into a
    pending one; the receipt records them.
    """

    session = session_factory()
    try:
        repository = LibraryRepository(session)
        marked = (
            repository.request_lms_extraction_retry(actor=lms_sync_actor()) if retry_extraction_refusals else None
        )
        job = repository.request_lms_sync(targets=None, delay_seconds=0, options=options)
        now = utc_now()
        if job.available_at is None or job.available_at > now:
            job.available_at = now
        session.flush()
        facts = _job_facts(job)
        session.commit()
    except BaseException:
        session.rollback()
        raise
    finally:
        session.close()
    receipt: dict[str, Any] = {"format": "lms-sync-run-v1", "job": facts}
    if marked is not None:
        receipt["extraction_retry_requested"] = marked
    return receipt


# ---------------------------------------------------------------------------
# status
# ---------------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


def _scope(targets: str | None) -> dict[str, Any]:
    if targets is None:
        return {"full": True}
    try:
        decoded = json.loads(targets)
    except ValueError:
        return {"full": False, "invalid": True}
    if not isinstance(decoded, dict):
        return {"full": False, "invalid": True}
    # Counts only: the names are LMS document names, not needed here.
    return {"full": False, **{key: len(value) for key, value in sorted(decoded.items()) if isinstance(value, list)}}


def _job_facts(job: RagLibraryJob) -> dict[str, Any]:
    return {
        "id": str(job.id),
        "state": job.state,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "failure_code": job.failure_code,
        "scope": _scope(job.lms_sync_targets),
        "options": None if job.lms_sync_options is None else json.loads(job.lms_sync_options),
        "created_at": _iso(job.created_at),
        "available_at": _iso(job.available_at),
        "lease_expires_at": _iso(job.lease_expires_at),
        "completed_at": _iso(job.completed_at),
    }


def resource_category(state: LmsResourceState) -> str:
    """One closed category per LMS resource, the action item first."""

    if state.publication_state in {"deletion_pending", "deleted"}:
        return "withdrawn"
    if state.latest_job_state in _ACTIVE_JOB_STATES:
        return "in_progress"
    if state.latest_job_state == "failed" and state.latest_job_failure_code == NEEDS_REVIEW_CODE:
        return "needs_review"
    if state.latest_job_state == "failed" or state.latest_version_state == "failed":
        return "failed"
    if state.active_version_id is not None and state.publication_state == "published":
        return "active"
    return "other"


def _lms_states(session_factory: Callable[[], Session]) -> tuple[LmsResourceState, ...]:
    session = session_factory()
    try:
        return LibraryRepository(session).list_lms_resources(actor=lms_sync_actor())
    finally:
        session.rollback()
        session.close()


def collect_status(session_factory: Callable[[], Session]) -> dict[str, Any]:
    session = session_factory()
    try:
        jobs = list(session.scalars(
            select(RagLibraryJob).where(RagLibraryJob.kind == LMS_SYNC_JOB_KIND)
            .order_by(RagLibraryJob.created_at.desc(), RagLibraryJob.id).limit(50)
        ))
        current = [_job_facts(job) for job in jobs if job.state in _ACTIVE_JOB_STATES]
        finished_job = next((job for job in jobs if job.state in _FINISHED_JOB_STATES), None)
        finished = None if finished_job is None else _job_facts(finished_job)
    finally:
        session.rollback()
        session.close()
    states = _lms_states(session_factory)
    categories = Counter(resource_category(state) for state in states)
    failure_codes = Counter(
        state.latest_job_failure_code for state in states
        if state.latest_job_state == "failed" and state.latest_job_failure_code
    )
    return {
        "format": "lms-sync-status-v1",
        "current_jobs": current,
        "last_finished_job": finished,
        "resources": {
            "total": len(states),
            "serving": sum(1 for state in states if state.active_version_id is not None and state.publication_state == "published"),
            "by_category": {key: categories.get(key, 0) for key in (
                "active", "needs_review", "failed", "in_progress", "withdrawn", "other",
            )},
            "by_component": dict(sorted(Counter(state.component or "none" for state in states).items())),
            "failure_codes": dict(sorted(failure_codes.items())),
        },
    }


def status_summary_ar(status: Mapping[str, Any]) -> str:
    resources = status["resources"]
    categories = resources["by_category"]
    lines = ["حالة مزامنة الـLMS:"]
    if status["current_jobs"]:
        for job in status["current_jobs"]:
            lines.append(f"- job حالي {job['id']}: {job['state']} (محاولة {job['attempts']}/{job['max_attempts']})")
    else:
        lines.append("- مفيش job مزامنة شغال أو مستني دلوقتي.")
    last = status["last_finished_job"]
    if last is not None:
        lines.append(f"- آخر job خلص {last['id']}: {last['state']}"
                     + (f" ({last['failure_code']})" if last["failure_code"] else ""))
    lines.append(
        f"- الموارد: {resources['total']} (شغالة {categories['active']}، محتاجة مراجعة {categories['needs_review']}، "
        f"فشلت {categories['failed']}، قيد التنفيذ {categories['in_progress']}، مسحوبة {categories['withdrawn']}، "
        f"غير ذلك {categories['other']})"
    )
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# report
# ---------------------------------------------------------------------------


def _manifest_facts(manifest_text: str | None) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Page facts and every chunk record of one extraction manifest."""

    if not manifest_text:
        return {"manifest": False}, []
    try:
        manifest = json.loads(manifest_text)
    except ValueError:
        return {"manifest": "invalid"}, []
    if not isinstance(manifest, dict):
        return {"manifest": "invalid"}, []
    if manifest.get("format") == LMS_EXTRACTION_REFUSAL_FORMAT:
        # The core's record of an extraction refusal (M13 F3): no pages, no
        # chunks -- only the policy version that refused it.
        return {"manifest": False, **_policy_facts(manifest)}, []
    chunks = manifest.get("chunks") if isinstance(manifest.get("chunks"), list) else []
    skipped = [
        {"page_number": item["page"] + 1, "reason": item["reason"]}
        for item in manifest.get("skipped_pages", []) or []
        if isinstance(item, dict) and isinstance(item.get("page"), int) and isinstance(item.get("reason"), str)
    ]
    page_count = manifest.get("source_page_count")
    page_count = page_count if isinstance(page_count, int) and not isinstance(page_count, bool) else None
    chunk_pages = sorted({
        record["page"] + 1 for record in chunks
        if isinstance(record, dict) and isinstance(record.get("page"), int) and not isinstance(record.get("page"), bool)
    })
    skipped_numbers = {item["page_number"] for item in skipped}
    accepted = (
        [number for number in range(1, page_count + 1) if number not in skipped_numbers]
        if page_count is not None else chunk_pages
    )
    return {
        "manifest": True,
        "extraction_policy": manifest.get("extraction_policy", "strict"),
        **_policy_facts(manifest),
        "source_page_count": page_count,
        "accepted_page_count": len(accepted),
        "accepted_pages": accepted,
        "skipped_page_count": len(skipped),
        "skipped_pages": skipped,
        "skipped_reasons": dict(sorted(Counter(item["reason"] for item in skipped).items())),
        "chunk_count": len(chunks),
    }, [record for record in chunks if isinstance(record, dict)]


def _policy_facts(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """The extraction policy version a manifest or refusal record names, and a retry request."""

    if manifest.get("extraction_policy") != "lms_tolerant":
        return {}
    version = manifest.get("extraction_policy_version")
    facts: dict[str, Any] = {
        "extraction_policy_version": version if isinstance(version, int) and not isinstance(version, bool) else None,
        "current_extraction_policy_version": LMS_EXTRACTION_POLICY_VERSION,
    }
    if manifest.get("retry_requested") is True:
        facts["extraction_retry_requested"] = True
    return facts


def _sample(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """First, middle and last chunk: a spread, not the opening pages only."""

    if not chunks:
        return []
    positions = sorted({0, len(chunks) // 2, len(chunks) - 1})[:SAMPLE_CHUNKS]
    sample = []
    for position in positions:
        record = chunks[position]
        text = record.get("text")
        if not isinstance(text, str):
            continue
        page = record.get("page")
        sample.append({
            "chunk_index": record.get("index", position),
            "page_number": page + 1 if isinstance(page, int) and not isinstance(page, bool) else None,
            "text": text[:SAMPLE_CHUNK_CHARACTERS],
            "truncated": len(text) > SAMPLE_CHUNK_CHARACTERS,
        })
    return sample


def collect_report(session_factory: Callable[[], Session]) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(report, samples)``: the report holds no chunk text; ``samples`` holds only that.

    For each resource the version reported is the latest one (the highest
    version number, the latest attempt).  Its pages come from its extraction
    manifest.  A refused extraction (``extraction_needs_review`` and the other
    ``DocumentExtractionRejected`` codes) raises before the pipeline builds a
    manifest, and the worker hands its skipped pages to the trace only, so for
    that version the report says ``"manifest": "not_recorded"`` with a closed
    ``manifest_reason`` and no pages: the per-page reasons of a refusal are not
    stored anywhere the report can read.  An older version is never shown as
    the latest attempt; when the serving (active) version is not the latest,
    its page facts appear separately under ``serving_version``.  Samples come
    from the latest version's manifest only.
    """

    states = _lms_states(session_factory)
    session = session_factory()
    try:
        lesson_refs = {state.lesson_ref for state in states if state.lesson_ref}
        course_refs = {state.course_ref for state in states}
        lesson_titles = {
            node.local_alias: node.display_title or node.title
            for node in session.scalars(select(RagLibraryNode).where(
                RagLibraryNode.kind == "lesson", RagLibraryNode.local_alias.in_(sorted(lesson_refs)),
            ))
        } if lesson_refs else {}
        course_titles = {
            node.course_ref: node.display_title or node.title
            for node in session.scalars(select(RagLibraryNode).where(
                RagLibraryNode.kind == "course", RagLibraryNode.course_ref.in_(sorted(course_refs)),
            ))
        } if course_refs else {}
        resource_ids = [state.resource_id for state in states]
        versions: dict[UUID, list[RagLibraryVersion]] = {}
        for start in range(0, len(resource_ids), 200):
            for version in session.scalars(select(RagLibraryVersion).where(
                RagLibraryVersion.resource_id.in_(resource_ids[start:start + 200]),
            )):
                versions.setdefault(version.resource_id, []).append(version)
        items = []
        samples: dict[str, Any] = {}
        for state in states:
            ordered = sorted(versions.get(state.resource_id, []), key=lambda item: item.version_number, reverse=True)
            chosen = next((version for version in ordered if version.id == state.latest_version_id), None)
            if chosen is None and ordered:
                chosen = ordered[0]
            facts, chunks = _manifest_facts(None if chosen is None else chosen.extraction_manifest)
            if chosen is not None and facts["manifest"] is False:
                policy = {key: value for key, value in facts.items() if key != "manifest"}
                facts = {"manifest": "not_recorded", "manifest_reason": _unrecorded_reason(state), **policy}
            serving = None
            if chosen is not None and state.active_version_id is not None and state.active_version_id != chosen.id:
                active = next((version for version in ordered if version.id == state.active_version_id), None)
                if active is not None:
                    serving_facts, _ = _manifest_facts(active.extraction_manifest)
                    serving = {
                        "id": str(active.id), "number": active.version_number, "state": active.state,
                        **serving_facts,
                    }
            items.append({
                "resource_id": str(state.resource_id),
                "course": course_titles.get(state.course_ref),
                "lesson": lesson_titles.get(state.lesson_ref or ""),
                "component": state.component,
                "title": state.title,
                "category": resource_category(state),
                "publication_state": state.publication_state,
                "latest_job_state": state.latest_job_state,
                "latest_job_failure_code": state.latest_job_failure_code,
                "version": None if chosen is None else {
                    "id": str(chosen.id), "number": chosen.version_number, "state": chosen.state,
                    "active": chosen.id == state.active_version_id,
                },
                **facts,
                "serving_version": serving,
            })
            sample = _sample(chunks)
            if sample:
                samples[str(state.resource_id)] = {
                    "course": course_titles.get(state.course_ref),
                    "lesson": lesson_titles.get(state.lesson_ref or ""),
                    "title": state.title,
                    "chunks": sample,
                }
    finally:
        session.rollback()
        session.close()
    items.sort(key=lambda item: (item["course"] or "", item["lesson"] or "", item["component"] or "", item["title"]))
    report = {
        "format": "lms-sync-report-v1",
        "resources": items,
        "totals": {
            "resources": len(items),
            "by_category": dict(sorted(Counter(item["category"] for item in items).items())),
            "skipped_pages": sum(item.get("skipped_page_count", 0) for item in items),
            "accepted_pages": sum(item.get("accepted_page_count", 0) for item in items),
            "skipped_reasons": dict(sorted(sum(
                (Counter(item.get("skipped_reasons", {})) for item in items), Counter(),
            ).items())),
            "pages_not_recorded": sum(1 for item in items if item["manifest"] == "not_recorded"),
            "sampled_resources": len(samples),
        },
    }
    return report, {"format": "lms-sync-chunk-samples-v1", "resources": samples}


def _unrecorded_reason(state: LmsResourceState) -> str:
    """Why the latest version has no manifest: a closed code, never a message."""

    if state.latest_job_state == "failed" or state.latest_version_state == "failed":
        return "extraction_refused" if state.latest_job_failure_code else "failed"
    if state.latest_job_state in _ACTIVE_JOB_STATES:
        return "in_progress"
    return "none"


def report_summary_ar(report: Mapping[str, Any], *, report_path: Path, samples_path: Path) -> str:
    totals = report["totals"]
    return "\n".join([
        "تقرير مزامنة الـLMS (أرقام بس؛ النصوص في ملف العينات):",
        f"- الموارد: {totals['resources']} {totals['by_category']}",
        f"- الصفحات المقبولة: {totals['accepted_pages']}، والمتسابة: {totals['skipped_pages']} {totals['skipped_reasons']}",
        f"- موارد آخر محاولة ليها ما اتسجلتش صفحاتها (استخراج اترفض أو لسه شغال): {totals['pages_not_recorded']}",
        f"- التقرير: {report_path}",
        f"- عينة الـchunks ({totals['sampled_resources']} مورد، 0600، للمراجعة البشرية): {samples_path}",
    ])


# ---------------------------------------------------------------------------
# private files
# ---------------------------------------------------------------------------


def _private_directory(directory: Path) -> None:
    """Create ``directory`` 0700, or require that it already is a private real directory."""

    try:
        info = directory.lstat()
    except FileNotFoundError:
        directory.mkdir(mode=0o700)
        os.chmod(directory, 0o700)
        return
    if not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) & 0o077:
        raise ReportDirectoryRefused(
            f"{directory} must be a private (0700) real directory; it was not changed"
        )


def prepare_report_directory(repo_root: Path, *, directory: Path | str | None = None) -> Path:
    """The private report directory, created 0700 when absent; never ``chmod``-ed when present.

    ``directory`` (the operator's ``--report-dir`` or ``RAVEN_LMS_SYNC_REPORT_DIR``)
    must be absolute and its parent must already exist; without it the
    directory is ``<repo>/.cache/lms-sync``.  ``OSError`` (a read-only or
    root-owned parent, a full disk) propagates for the caller to report.
    """

    if directory is not None and str(directory) != "":
        target = Path(directory)
        if not target.is_absolute():
            raise ReportDirectoryRefused(f"{REPORT_DIRECTORY_VARIABLE} / --report-dir must be an absolute path")
        if not target.parent.is_dir():
            raise ReportDirectoryRefused(f"the parent of {target} must be an existing directory")
        _private_directory(target)
        return target
    cache = Path(repo_root) / ".cache"
    cache.mkdir(parents=True, exist_ok=True)
    target = cache / REPORT_SUBDIRECTORY
    _private_directory(target)
    return target


def write_private_json(directory: Path, name: str, payload: Mapping[str, Any]) -> Path:
    """Atomically write one 0600 JSON file in the private report directory."""

    if "/" in name or name.startswith("."):
        raise ValueError("report file name is invalid")
    _private_directory(directory)
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=1, allow_nan=False) + "\n"
    descriptor, temporary = tempfile.mkstemp(dir=str(directory), prefix=".report-", suffix=".tmp")
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        target = directory / name
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target
