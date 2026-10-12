"""``python -m tools.lms_sync`` (M13, T14).

The pure half drives ``plan`` with the fake LMS of the sync's own tests (the
real contract models) and no database at all.  The MariaDB half runs a real
sync through the real worker (in-memory Qdrant, hash embedders, no gateway),
then reads it back with ``status`` and ``report``.
"""
from __future__ import annotations

import io
import json
import stat
import warnings
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from qdrant_client import QdrantClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

import scr.stores.documents.extraction as extraction
from scr.DB.models.rag_library import RagLibraryJob
from scr.stores.documents.extraction import DocumentExtractionUnavailable
from scr.stores.library.lms_sync import LmsSyncService
from scr.stores.library.pipeline import LibraryIndexPipeline
from scr.stores.library.storage import LibraryOriginalStore
from scr.stores.library.worker import LibraryWorker
from test.scr.stores.library.test_lms_sync import (
    GARBAGE,
    GOOD,
    GOOD_2,
    PDF,
    FakeLms,
    _File,
    _HashEmbedder,
    _HybridEmbedder,
    _MemoryDenseStore,
    _MemoryHybridStore,
    pdf_bytes,
)
from tools.lms_sync.__main__ import EXIT_OK, EXIT_REFUSED, main
from tools.lms_sync.operations import (
    MEASURED_CHARS_PER_CHUNK,
    PlanAssumptions,
    build_plan,
    estimate_chunks,
)

NOW = datetime(2026, 10, 12, 9, 30, tzinfo=UTC)


def _no_database():
    raise AssertionError("this command must not open the database")


def _no_reader():
    raise AssertionError("this command must not read the LMS")


def _cli(argv, *, root: Path, reader=None, sessions=None, environ=None):
    out, err = io.StringIO(), io.StringIO()
    code = main(
        argv,
        reader_factory=(lambda: reader) if reader is not None else _no_reader,
        session_factory_factory=(lambda: sessions) if sessions is not None else _no_database,
        repo_root=root, environ=environ or {}, now=lambda: NOW, stdout=out, stderr=err,
    )
    return code, out.getvalue(), err.getvalue()


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --------------------------------------------------------------------------
# plan: read-only, no database, no file download
# --------------------------------------------------------------------------


def test_plan_reads_the_catalogue_and_listings_and_writes_nothing_but_its_report(tmp_path: Path) -> None:
    lms = FakeLms()
    lms.files["F-2"] = _File("notes.txt", "text/plain", ("word " * 4_000).encode())
    lms.lessons["l2"].files = ["F-2", "F-1"]  # F-1 is listed twice: one resource

    code, out, err = _cli(["plan"], root=tmp_path, reader=lms)

    assert code == EXIT_OK, err
    # Only reads: the catalogue and each placed lesson, never a file's bytes.
    assert [kind for kind, _ in lms.reads] == ["catalogue", "lesson", "lesson"]
    plan = json.loads(out[out.index("{"):])
    assert plan["catalogue"] == {
        "pages": 2, "courses": 1, "courses_published": 1, "chapters": 2,
        "chapters_in_published_courses": 2, "lessons": 2, "lessons_placed": 2,
    }
    attachments = plan["attachments"]
    assert attachments["count"] == 2
    assert attachments["by_type"][PDF]["count"] == 1
    assert attachments["by_type"]["text/plain"] == {"count": 1, "bytes": 20_000, "estimated_text_bytes": 20_000}
    assert attachments["bytes"] == 20_000 + len(lms.files["F-1"].content)
    assert plan["lesson_notes"]["lessons_with_text"] == 2
    assert plan["total_bytes"] == attachments["bytes"] + plan["lesson_notes"]["bytes"]
    assert plan["estimate"]["chunks"] > 0 and plan["estimate"]["kind"] == "estimate, not a measurement"
    assert plan["estimate"]["with_cold_start_seconds"] == plan["estimate"]["embedding_seconds"] + 289
    assert "خطة مزامنة الـLMS" in out
    # No lesson text, title or file name reaches stdout or the saved plan.
    for secret in (GOOD, "The optic nerve", "Optic nerve.pdf", "notes.txt"):
        assert secret not in out
    directory = tmp_path / ".cache" / "lms-sync"
    (saved,) = list(directory.iterdir())
    assert saved.name == "plan-20261012T093000Z.json"
    assert _mode(directory) == 0o700 and _mode(saved) == 0o600
    assert json.loads(saved.read_text()) == plan


def test_plan_catalogue_only_reads_no_lesson(tmp_path: Path) -> None:
    lms = FakeLms()
    code, out, _ = _cli(["plan", "--catalogue-only", "--json"], root=tmp_path, reader=lms)
    assert code == EXIT_OK
    assert [kind for kind, _ in lms.reads] == ["catalogue"]
    plan = json.loads(out)
    assert plan["lessons_read"] is False and plan["estimate"]["chunks"] == 0


def test_plan_counts_an_unpublished_course_but_places_none_of_its_lessons() -> None:
    lms = FakeLms()
    lms.published = False
    plan = build_plan(lms)
    assert plan["catalogue"]["courses"] == 1 and plan["catalogue"]["courses_published"] == 0
    assert plan["catalogue"]["lessons_placed"] == 0
    assert [kind for kind, _ in lms.reads] == ["catalogue"]


def test_plan_reports_a_refused_lesson_by_its_code_only() -> None:
    class Refused(Exception):
        code = "denied"

    lms = FakeLms()
    original = lms.lesson_content

    def lesson_content(name):
        if name == "l2":
            raise Refused("bridge said something about the lesson")
        return original(name)

    lms.lesson_content = lesson_content
    plan = build_plan(lms)
    assert plan["lesson_failures"] == {"denied": 1}


def test_a_bad_reader_configuration_refuses_plan(tmp_path: Path) -> None:
    def broken():
        raise RuntimeError("RAVEN_LMS_SYNC_PRINCIPAL must be <label>@service.invalid")

    out, err = io.StringIO(), io.StringIO()
    code = main(["plan"], reader_factory=broken, session_factory_factory=_no_database,
                repo_root=tmp_path, stdout=out, stderr=err)
    assert code == EXIT_REFUSED and "RAVEN_LMS_SYNC_PRINCIPAL" in err.getvalue()
    assert list((tmp_path / ".cache" / "lms-sync").iterdir()) == []


@pytest.mark.parametrize("text_bytes, expected", [(0, 0), (1, 1), (2_800, 4), (2_801, 4)])
def test_the_chunk_estimate_takes_the_larger_of_the_window_and_the_measured_density(text_bytes, expected) -> None:
    assert estimate_chunks(text_bytes, PlanAssumptions(chunk_tokens=700, overlap_tokens=200)) == expected


def test_the_window_estimate_wins_for_small_chunks() -> None:
    assumptions = PlanAssumptions(chunk_tokens=100, overlap_tokens=50, bytes_per_token=4)
    # 40,000 bytes = 10,000 tokens: 1 + ceil(9,900 / 50) = 199 windows, against 53 by density.
    assert estimate_chunks(40_000, assumptions) == 199
    assert 40_000 // MEASURED_CHARS_PER_CHUNK + 1 < 199


@pytest.mark.parametrize("field, value", [
    ("overlap_tokens", 700), ("bytes_per_token", 0), ("binary_text_ratio", 1.5), ("seconds_per_chunk", 0),
])
def test_plan_assumptions_refuse_nonsense(field, value) -> None:
    with pytest.raises(ValueError):
        PlanAssumptions(**{field: value})


# --------------------------------------------------------------------------
# run: refuses without --yes, before anything else
# --------------------------------------------------------------------------


def test_run_without_yes_refuses_and_touches_nothing(tmp_path: Path) -> None:
    code, out, err = _cli(["run"], root=tmp_path, environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_REFUSED
    assert out == ""
    assert "--yes" in err and "GPU" in err
    assert not (tmp_path / ".cache").exists()


def test_run_refuses_when_no_worker_would_run_the_job(tmp_path: Path) -> None:
    code, _, err = _cli(["run", "--yes"], root=tmp_path, environ={"RAVEN_LMS_SYNC_ENABLED": "false"})
    assert code == EXIT_REFUSED and "RAVEN_LMS_SYNC_ENABLED" in err


def test_an_unknown_command_is_a_usage_refusal(tmp_path: Path) -> None:
    code, _, err = _cli(["sync-now"], root=tmp_path)
    assert code == EXIT_REFUSED and "usage error" in err


def test_a_shared_report_directory_is_refused_and_not_chmodded(tmp_path: Path) -> None:
    directory = tmp_path / ".cache" / "lms-sync"
    directory.mkdir(parents=True)
    directory.chmod(0o755)
    code, _, err = _cli(["plan"], root=tmp_path, reader=FakeLms())
    assert code == EXIT_REFUSED and "0700" in err
    assert _mode(directory) == 0o755


# --------------------------------------------------------------------------
# MariaDB: run, status and report against a real sync
# --------------------------------------------------------------------------


@pytest.fixture
def stack(migrated_native_schema, tmp_path, monkeypatch):
    from qdrant_client.common import client_warnings

    monkeypatch.setattr(client_warnings, "SEEN_MESSAGES", set())

    def unavailable():
        raise DocumentExtractionUnavailable("OCR is not installed in this test")

    monkeypatch.setattr(extraction, "require_ocr_capabilities", unavailable)
    factory = sessionmaker(bind=migrated_native_schema, expire_on_commit=False)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        client = QdrantClient(":memory:")
        store = _MemoryDenseStore(client=client)
        store.provision()
        hybrid = _MemoryHybridStore(client=client)
        hybrid.provision()
    originals = LibraryOriginalStore(tmp_path / "originals")
    lms = FakeLms()
    service = LmsSyncService(reader=lms, session_factory=factory, originals=originals, transient_errors=(TimeoutError,))
    pipeline = LibraryIndexPipeline(
        originals=originals, qdrant=store, embedder=_HashEmbedder(), hybrid_qdrant=hybrid,
        hybrid_embedder=_HybridEmbedder(),
    )
    worker = LibraryWorker(
        session_factory=factory, pipeline=pipeline, originals=originals, qdrant=store, hybrid_qdrant=hybrid,
        lease_seconds=120, lms_sync=service, lms_sync_interval_seconds=3600,
    )
    try:
        yield SimpleNamespace(factory=factory, lms=lms, worker=worker, root=tmp_path / "repo")
    finally:
        client.close()


def _drain(worker, limit: int = 60) -> None:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        for _ in range(limit):
            if worker.run_once().outcome == "idle":
                return
    raise AssertionError("the worker did not become idle")


def test_run_yes_queues_one_full_sync_and_status_reports_it(stack) -> None:
    code, out, err = _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_OK, err
    assert "GPU" in err  # the warning is printed even with --yes
    with stack.factory.begin() as session:
        (job,) = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "lms_sync")).all()
        assert (job.state, job.lms_sync_targets) == ("pending", None)
        assert job.available_at <= datetime.now(UTC).replace(tzinfo=None)
    assert str(job.id) in out
    # A second run merges into the pending job instead of queueing another.
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    code, out, _ = _cli(["status", "--json"], root=stack.root, sessions=stack.factory)
    status = json.loads(out)
    assert [item["id"] for item in status["current_jobs"]] == [str(job.id)]
    assert status["current_jobs"][0]["scope"] == {"full": True}
    assert status["last_finished_job"] is None
    assert status["resources"]["total"] == 0


def test_status_and_report_after_a_sync_with_a_partial_and_an_unreadable_pdf(stack, capsys, caplog) -> None:
    stack.lms.files["F-1"] = _File("Mixed.pdf", PDF, pdf_bytes([GOOD, None, GARBAGE, GOOD_2]))
    stack.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    stack.lms.lessons["l2"].files = ["F-2"]
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    _drain(stack.worker)

    code, out, err = _cli(["status"], root=stack.root, sessions=stack.factory)
    assert code == EXIT_OK, err
    status = json.loads(out[out.index("{"):])
    assert status["current_jobs"] == []
    assert status["last_finished_job"]["state"] == "completed"
    categories = status["resources"]["by_category"]
    assert categories["active"] == 3 and categories["needs_review"] == 1 and categories["failed"] == 0
    assert status["resources"]["failure_codes"] == {"extraction_needs_review": 1}
    assert "محتاجة مراجعة 1" in out

    caplog.clear()
    with caplog.at_level("DEBUG"):
        code, out, err = _cli(["report"], root=stack.root, sessions=stack.factory)
    assert code == EXIT_OK, err
    captured = capsys.readouterr()
    assert all(text not in caplog.text for text in (GOOD, GOOD_2, "optic nerve carries"))
    # No chunk text anywhere but the sample file: not stdout, not stderr, not a log.
    for text in (GOOD, GOOD_2, "optic nerve carries"):
        assert text not in out and text not in err and text not in captured.out and text not in captured.err
    directory = stack.root / ".cache" / "lms-sync"
    report_path = directory / "report-20261012T093000Z.json"
    samples_path = directory / "report-20261012T093000Z-chunk-samples.json"
    assert str(samples_path) in out
    assert _mode(directory) == 0o700 and _mode(report_path) == 0o600 and _mode(samples_path) == 0o600
    report = json.loads(report_path.read_text())
    assert GOOD not in report_path.read_text()
    by_title = {item["title"]: item for item in report["resources"]}
    mixed = by_title["Mixed.pdf"]
    assert (mixed["course"], mixed["lesson"], mixed["component"]) == ("Ophthalmology", "The optic nerve", "slides")
    assert mixed["extraction_policy"] == "lms_tolerant" and mixed["source_page_count"] == 4
    assert mixed["accepted_pages"] == [1, 4]
    assert mixed["skipped_pages"] == [
        {"page_number": 2, "reason": "no_text"}, {"page_number": 3, "reason": "low_letter_ratio"},
    ]
    scan = by_title["Scan.pdf"]
    assert scan["category"] == "needs_review" and scan["latest_job_failure_code"] == "extraction_needs_review"
    notes = by_title["The optic nerve"]
    assert notes["component"] == "notes" and notes["category"] == "active"
    samples = json.loads(samples_path.read_text())["resources"]
    mixed_sample = samples[mixed["resource_id"]]["chunks"]
    assert 1 <= len(mixed_sample) <= 3
    assert any("optic nerve" in chunk["text"] for chunk in mixed_sample)
    assert all("x9#" not in chunk["text"] for chunk in mixed_sample)
    assert report["totals"]["skipped_pages"] >= 2
