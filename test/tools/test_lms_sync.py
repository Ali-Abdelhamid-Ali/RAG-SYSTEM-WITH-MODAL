"""``python -m tools.lms_sync`` (M13, T14).

The pure half drives ``plan`` with the fake LMS of the sync's own tests (the
real contract models) and no database at all.  The MariaDB half runs a real
sync through the real worker (in-memory Qdrant, hash embedders, no gateway),
then reads it back with ``status`` and ``report``.
"""
from __future__ import annotations

import ast
import io
import json
import stat
import warnings
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from qdrant_client import QdrantClient
from sqlalchemy import func, select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

import scr.stores.documents.extraction as extraction
import tools.lms_sync.__main__ as cli
from scr.DB.models.base import utc_now
from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.integrations.lms_contract import LmsCatalogPage
from scr.stores.documents.extraction import DocumentExtractionUnavailable
from scr.stores.library.contracts import LMS_EXTRACTION_POLICY_VERSION, LmsSyncTargets
from scr.stores.library.core import LibraryRepository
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
    _HybridEmbedder,
    _MemoryHybridStore,
    pdf_bytes,
)
from tools.lms_sync.__main__ import EXIT_FAILED, EXIT_OK, EXIT_QUEUED_UNRECORDED, EXIT_REFUSED, main
from tools.lms_sync.operations import (
    MEASURED_CHARS_PER_CHUNK,
    REPORT_DIRECTORY_VARIABLE,
    PlanAssumptions,
    build_plan,
    estimate_chunks,
)

NOW = datetime(2026, 10, 12, 9, 30, tzinfo=UTC)
_REPO = Path(__file__).resolve().parents[2]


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


class _WholeTreeLms(FakeLms):
    """The whole tree listed, chapters and lessons included, whatever the course's flag.

    ``FakeLms`` lists no chapter or lesson at all once ``published`` is false,
    which would leave the course rule of ``_placed_lessons`` untested.
    """

    def __init__(self, *, course_published: bool) -> None:
        super().__init__()
        self.published = course_published

    def catalog_pages(self):
        self.reads.append(("catalogue", "all"))
        items = (
            self._node("course", "C-1", None, self.course_title, 0),
            *(self._node("chapter", name, "C-1", title, index) for index, (name, title) in enumerate(self.chapters.items())),
            *(self._node("lesson", name, lesson.chapter, lesson.title, lesson.order) for name, lesson in self.lessons.items()),
        )
        yield LmsCatalogPage(contract_version="lms-read-v1", items=items, next_cursor=None)


def test_plan_counts_an_unpublished_course_but_places_none_of_its_lessons() -> None:
    lms = _WholeTreeLms(course_published=False)
    plan = build_plan(lms)
    assert plan["catalogue"]["courses"] == 1 and plan["catalogue"]["courses_published"] == 0
    # The lessons are listed, so only the course rule keeps them out.
    assert plan["catalogue"]["chapters"] == 2 and plan["catalogue"]["lessons"] == 2
    assert plan["catalogue"]["chapters_in_published_courses"] == 0
    assert plan["catalogue"]["lessons_placed"] == 0
    assert [kind for kind, _ in lms.reads] == ["catalogue"]


def test_the_same_tree_under_a_published_course_places_every_lesson() -> None:
    # The control for the test above: the fake is not vacuous.
    plan = build_plan(_WholeTreeLms(course_published=True))
    assert plan["catalogue"]["courses_published"] == 1 and plan["catalogue"]["lessons_placed"] == 2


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


def test_the_report_directory_comes_from_the_flag_then_the_environment(tmp_path: Path) -> None:
    from_env = tmp_path / "from-env"
    code, _, err = _cli(["plan", "--catalogue-only"], root=tmp_path / "repo", reader=FakeLms(),
                        environ={REPORT_DIRECTORY_VARIABLE: str(from_env)})
    assert code == EXIT_OK, err
    assert [path.name for path in from_env.iterdir()] == ["plan-20261012T093000Z.json"]
    assert _mode(from_env) == 0o700
    assert not (tmp_path / "repo").exists()
    from_flag = tmp_path / "from-flag"
    code, _, err = _cli(["plan", "--catalogue-only", "--report-dir", str(from_flag)], root=tmp_path / "repo",
                        reader=FakeLms(), environ={REPORT_DIRECTORY_VARIABLE: str(from_env)})
    assert code == EXIT_OK, err
    assert len(list(from_flag.iterdir())) == 1 and len(list(from_env.iterdir())) == 1


@pytest.mark.parametrize("directory", ["relative/reports", "/nonexistent-parent-m13/reports"])
def test_a_relative_or_parentless_report_directory_is_refused(tmp_path: Path, directory: str) -> None:
    code, _, err = _cli(["plan", "--report-dir", directory], root=tmp_path, reader=FakeLms())
    assert code == EXIT_REFUSED and "مرفوض" in err


def test_an_unwritable_report_location_is_a_fixed_refusal_not_a_traceback(tmp_path: Path) -> None:
    # The image case: /app is root-owned, so ``<repo>/.cache`` cannot be made.
    # A regular file where the repository root should be raises an OSError too.
    root = tmp_path / "not-a-directory"
    root.write_text("")
    code, out, err = _cli(["status"], root=root)
    assert code == EXIT_REFUSED and out == ""
    assert REPORT_DIRECTORY_VARIABLE in err and "NotADirectoryError" in err


def _queued(job_id: str = "6b0e0e2c-1a54-4c39-9d1a-3f1d2b8d9c11"):
    return lambda sessions: {"format": "lms-sync-run-v1", "job": {"id": job_id, "state": "pending"}}


def test_a_receipt_that_cannot_be_written_says_the_job_is_already_queued(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "request_full_sync", _queued())

    def disk_full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(cli, "write_private_json", disk_full)
    code, out, err = _cli(["run", "--yes"], root=tmp_path, sessions=object(),
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_QUEUED_UNRECORDED and code not in {EXIT_OK, EXIT_REFUSED, EXIT_FAILED}
    # The id reaches stdout before the receipt is attempted.
    assert "6b0e0e2c-1a54-4c39-9d1a-3f1d2b8d9c11" in out
    assert "اتحط بالفعل" in err and "ما اتحطش" not in err


def test_a_database_failure_while_queueing_says_nothing_was_queued(tmp_path: Path, monkeypatch) -> None:
    def down(sessions):
        raise OperationalError("SELECT 1", {}, Exception("connection refused"))

    monkeypatch.setattr(cli, "request_full_sync", down)
    code, out, err = _cli(["run", "--yes"], root=tmp_path, sessions=object(),
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_FAILED and out == "" and "ما اتحطش أي job" in err


def test_a_bad_value_error_after_queueing_is_not_reported_as_a_configuration_refusal(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(cli, "request_full_sync", _queued())

    def invalid(*args, **kwargs):
        raise ValueError("report file name is invalid")

    monkeypatch.setattr(cli, "write_private_json", invalid)
    code, _, err = _cli(["run", "--yes"], root=tmp_path, sessions=object(),
                        environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_QUEUED_UNRECORDED and "إعدادات قاعدة البيانات" not in err


# --------------------------------------------------------------------------
# The image: the tool ships and can write its reports
# --------------------------------------------------------------------------


def test_the_api_image_ships_the_tool_and_a_private_report_directory() -> None:
    dockerfile = (_REPO / "infrastructure/raven_isolated/api.Dockerfile").read_text()
    ignore = (_REPO / "infrastructure/raven_isolated/api.Dockerfile.dockerignore").read_text().splitlines()
    assert "COPY --chown=appuser:appuser tools/lms_sync /app/tools/lms_sync" in dockerfile.splitlines()
    assert "RUN install -d -m 0700 -o appuser -g appuser /var/lib/raven-lms-sync" in dockerfile.splitlines()
    # After useradd (the owner must exist) and before USER (install needs root).
    assert dockerfile.index("useradd") < dockerfile.index("/var/lib/raven-lms-sync") < dockerfile.index("USER 10001")
    assert ignore[ignore.index("*") + 1:].count("!tools/lms_sync/") == 1
    assert "!tools/lms_sync/**" in ignore and "!tools/" not in ignore and "!tools/**" not in ignore


def test_the_shipped_tool_imports_nothing_first_party_the_image_lacks() -> None:
    package = _REPO / "tools" / "lms_sync"
    modules = sorted(package.glob("*.py"))
    assert len(modules) >= 3
    first_party = set()
    for module in modules:
        for node in ast.walk(ast.parse(module.read_text(), filename=str(module))):
            if isinstance(node, ast.Import):
                first_party.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                first_party.add(node.module)
    ours = {name for name in first_party if name.split(".")[0] in {"scr", "tools", "test", "infrastructure"}}
    assert ours and all(name.startswith("scr.") or name.startswith("tools.lms_sync") for name in ours), ours


@pytest.mark.parametrize("compose, service, volume", [
    ("infrastructure/production/compose.yml", "library-worker", "rag-lms-sync-reports"),
    ("infrastructure/raven_isolated/api.compose.yml", "raven-library-worker", "raven-isolated-lms-sync-reports"),
])
def test_the_library_worker_keeps_the_reports_on_a_volume(compose: str, service: str, volume: str) -> None:
    document = yaml.safe_load((_REPO / compose).read_text())
    worker = document["services"][service]
    assert worker["environment"][REPORT_DIRECTORY_VARIABLE] == "/var/lib/raven-lms-sync"
    assert f"{volume}:/var/lib/raven-lms-sync" in worker["volumes"]
    assert volume in document["volumes"]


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
        hybrid = _MemoryHybridStore(client=client)
        hybrid.provision()
    originals = LibraryOriginalStore(tmp_path / "originals")
    lms = FakeLms()
    service = LmsSyncService(reader=lms, session_factory=factory, originals=originals, transient_errors=(TimeoutError,))
    pipeline = LibraryIndexPipeline(
        originals=originals, hybrid_qdrant=hybrid, hybrid_embedder=_HybridEmbedder(),
    )
    worker = LibraryWorker(
        session_factory=factory, pipeline=pipeline, originals=originals, hybrid_qdrant=hybrid,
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


def test_run_brings_a_debounced_pending_job_forward_and_makes_it_full(stack) -> None:
    with stack.factory.begin() as session:
        waiting = LibraryRepository(session).request_lms_sync(
            targets=LmsSyncTargets(frozenset(), frozenset(), frozenset({"l1"}), frozenset()), delay_seconds=600,
        )
        waiting_id = waiting.id
    code, out, err = _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_OK, err
    with stack.factory.begin() as session:
        (job,) = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "lms_sync")).all()
        assert job.id == waiting_id and job.lms_sync_targets is None
        assert job.available_at <= utc_now()
    assert str(waiting_id) in out


def test_the_receipt_names_the_job_even_when_the_worker_claims_it_at_once(stack) -> None:
    made = []

    def sessions():
        session = stack.factory()
        if not made:
            commit = session.commit

            def commit_then_claim():
                commit()
                # A worker claiming the job between the commit and any re-read.
                with stack.factory.begin() as other:
                    other.execute(update(RagLibraryJob).where(RagLibraryJob.kind == "lms_sync").values(
                        state="processing", lease_expires_at=utc_now() + timedelta(seconds=120),
                    ))

            session.commit = commit_then_claim
        made.append(session)
        return session

    code, out, err = _cli(["run", "--yes"], root=stack.root, sessions=sessions,
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_OK, err
    with stack.factory.begin() as session:
        (job,) = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "lms_sync")).all()
        assert job.state == "processing"
    assert f"{job.id} (pending)" in out and "None" not in out
    receipt = json.loads(next((stack.root / ".cache" / "lms-sync").glob("run-*.json")).read_text())
    assert receipt["job"]["id"] == str(job.id)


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
    # An attachment's title is its file name without the extension (M13 F5).
    by_title = {item["title"]: item for item in report["resources"]}
    mixed = by_title["Mixed"]
    assert (mixed["course"], mixed["lesson"], mixed["component"]) == ("Ophthalmology", "The optic nerve", "document")  # B7: a PDF is a document
    assert mixed["extraction_policy"] == "lms_tolerant" and mixed["source_page_count"] == 4
    assert mixed["accepted_pages"] == [1, 4]
    assert mixed["skipped_pages"] == [
        {"page_number": 2, "reason": "no_text"}, {"page_number": 3, "reason": "low_letter_ratio"},
    ]
    scan = by_title["Scan"]
    assert scan["category"] == "needs_review" and scan["latest_job_failure_code"] == "extraction_needs_review"
    # A refused extraction stores no manifest: said so, with no invented pages.
    assert scan["manifest"] == "not_recorded" and scan["manifest_reason"] == "extraction_refused"
    assert "skipped_pages" not in scan and "accepted_pages" not in scan
    assert scan["version"]["active"] is False and scan["serving_version"] is None
    assert scan["resource_id"] not in json.loads(samples_path.read_text())["resources"]
    assert report["totals"]["pages_not_recorded"] == 1
    notes = by_title["The optic nerve"]
    assert notes["component"] == "notes" and notes["category"] == "active"
    samples = json.loads(samples_path.read_text())["resources"]
    mixed_sample = samples[mixed["resource_id"]]["chunks"]
    assert 1 <= len(mixed_sample) <= 3
    assert any("optic nerve" in chunk["text"] for chunk in mixed_sample)
    assert all("x9#" not in chunk["text"] for chunk in mixed_sample)
    assert report["totals"]["skipped_pages"] >= 2


def test_a_refused_update_is_not_reported_with_the_older_serving_versions_pages(stack) -> None:
    stack.lms.files["F-1"] = _File("Mixed.pdf", PDF, pdf_bytes([GOOD, None, GOOD_2]))
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    _drain(stack.worker)
    # The LMS file is replaced by an unreadable one: the new version is refused.
    stack.lms.files["F-1"] = _File("Mixed.pdf", PDF, pdf_bytes([None, GARBAGE, None]),
                                   modified=datetime(2026, 10, 12, 8, 0, tzinfo=UTC))
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    _drain(stack.worker)

    code, out, err = _cli(["report"], root=stack.root, sessions=stack.factory)
    assert code == EXIT_OK, err
    directory = stack.root / ".cache" / "lms-sync"
    report = json.loads(next(path for path in directory.glob("report-*.json") if "samples" not in path.name).read_text())
    mixed = next(item for item in report["resources"] if item["title"] == "Mixed")
    assert mixed["category"] == "needs_review"
    # The latest attempt is the refused version, and it says it has no pages.
    assert mixed["version"]["number"] == 2 and mixed["version"]["active"] is False
    assert mixed["manifest"] == "not_recorded" and "skipped_pages" not in mixed
    # The pages of the version still serving are reported apart, as that version.
    serving = mixed["serving_version"]
    assert serving["number"] == 1 and serving["manifest"] is True
    assert serving["accepted_pages"] == [1, 3]
    assert serving["skipped_pages"] == [{"page_number": 2, "reason": "no_text"}]


# --------------------------------------------------------------------------
# M13 F3: run --retry-needs-review
# --------------------------------------------------------------------------


def test_retry_needs_review_without_yes_refuses_and_marks_nothing(tmp_path: Path, monkeypatch) -> None:
    def must_not_queue(*args, **kwargs):
        raise AssertionError("nothing may be queued or marked without --yes")

    monkeypatch.setattr(cli, "request_full_sync", must_not_queue)
    code, out, err = _cli(["run", "--retry-needs-review"], root=tmp_path, environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_REFUSED and out == ""
    assert "--yes" in err and "GPU" in err and "needs_review" in err and "ولا اتعلّم أي مورد" in err
    assert not (tmp_path / ".cache").exists()


def test_retry_needs_review_with_yes_asks_for_the_retry(tmp_path: Path, monkeypatch) -> None:
    calls = []

    def queued(sessions, **kwargs):
        calls.append(kwargs)
        return {"format": "lms-sync-run-v1", "job": {"id": "j-1", "state": "pending"}, "extraction_retry_requested": 3}

    monkeypatch.setattr(cli, "request_full_sync", queued)
    code, out, err = _cli(["run", "--retry-needs-review", "--yes"], root=tmp_path, sessions=object(),
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_OK, err
    assert calls == [{"retry_extraction_refusals": True}]
    assert "needs_review" in err and ": 3" in out
    # A plain run never asks for it.
    calls.clear()
    assert _cli(["run", "--yes"], root=tmp_path, sessions=object(), environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    assert calls == [{}]


def test_run_retry_needs_review_restages_a_refused_file_once(stack) -> None:
    stack.lms.files["F-2"] = _File("Scan.pdf", PDF, pdf_bytes([None, GARBAGE, None]))
    stack.lms.lessons["l2"].files = ["F-2"]
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    _drain(stack.worker)
    # A plain run under the same policy does not touch it again.
    assert _cli(["run", "--yes"], root=stack.root, sessions=stack.factory,
                environ={"RAVEN_LMS_SYNC_ENABLED": "true"})[0] == EXIT_OK
    _drain(stack.worker)
    with stack.factory.begin() as session:
        assert session.scalar(select(func.count()).select_from(RagLibraryVersion)
                              .join(RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id)
                              .where(RagLibraryResource.lms_source_key == "File:F-2")) == 1

    code, out, err = _cli(["run", "--retry-needs-review", "--yes"], root=stack.root, sessions=stack.factory,
                          environ={"RAVEN_LMS_SYNC_ENABLED": "true"})
    assert code == EXIT_OK, err
    receipt = json.loads(sorted((stack.root / ".cache" / "lms-sync").glob("run-*.json"))[-1].read_text())
    assert receipt["extraction_retry_requested"] == 1
    _drain(stack.worker)
    with stack.factory.begin() as session:
        assert session.scalar(select(func.count()).select_from(RagLibraryVersion)
                              .join(RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id)
                              .where(RagLibraryResource.lms_source_key == "File:F-2")) == 2

    code, out, err = _cli(["report"], root=stack.root, sessions=stack.factory)
    assert code == EXIT_OK, err
    directory = stack.root / ".cache" / "lms-sync"
    report = json.loads(next(path for path in directory.glob("report-*.json") if "samples" not in path.name).read_text())
    scan = next(item for item in report["resources"] if item["title"] == "Scan")
    # Refused again under the current policy: still needs_review, said with its policy version.
    assert scan["category"] == "needs_review" and scan["version"]["number"] == 2
    assert scan["manifest"] == "not_recorded" and scan["manifest_reason"] == "extraction_refused"
    assert scan["extraction_policy_version"] == scan["current_extraction_policy_version"] == LMS_EXTRACTION_POLICY_VERSION
    assert "extraction_retry_requested" not in scan and "skipped_pages" not in scan
    readable = next(item for item in report["resources"] if item["title"] == "Optic nerve")
    assert readable["manifest"] is True and readable["extraction_policy_version"] == LMS_EXTRACTION_POLICY_VERSION


def test_the_default_reader_is_the_rest_reader_and_never_the_bridge(monkeypatch) -> None:
    """2026-11-04 (owner, strict): the tool reads the LMS over REST only."""

    from types import SimpleNamespace

    from tools.lms_sync import __main__ as tool

    rest_reader = object()
    monkeypatch.setattr(tool, "raven_integration_from_environment",
                        lambda: SimpleNamespace(mode="rest", lms_content_reader=lambda: rest_reader))
    assert tool._default_reader() is rest_reader

    monkeypatch.setattr(tool, "raven_integration_from_environment",
                        lambda: SimpleNamespace(mode="legacy_bridge", lms_content_reader=lambda: object()))
    with pytest.raises(RuntimeError, match="must be rest"):
        tool._default_reader()
    assert "FrappeLmsReader" not in vars(tool), "the bridge reader is not even imported"


def test_plan_refuses_a_non_rest_mode_without_reading_anything(monkeypatch, tmp_path) -> None:
    from types import SimpleNamespace

    from tools.lms_sync import __main__ as tool

    monkeypatch.setattr(tool, "raven_integration_from_environment",
                        lambda: SimpleNamespace(mode="legacy_bridge", lms_content_reader=lambda: object()))
    out, err = io.StringIO(), io.StringIO()
    code = tool.main(["plan", "--report-dir", str(tmp_path / "r")], environ={}, stdout=out, stderr=err)
    assert code == tool.EXIT_REFUSED and "must be rest" in err.getvalue()


# -- C2: --confirm-mass-withdrawal and --restage-all (release 2026-11-08) -------------------------


def test_run_options_need_yes_and_ride_on_the_job(tmp_path: Path, monkeypatch) -> None:
    from scr.stores.library.contracts import LmsSyncOptions

    calls = []

    def queued(sessions, **kwargs):
        calls.append(kwargs)
        return {"format": "lms-sync-run-v1", "job": {"id": "j-1", "state": "pending"}}

    monkeypatch.setattr(cli, "request_full_sync", queued)
    env = {"RAVEN_LMS_SYNC_ENABLED": "true"}
    for flag in ("--restage-all", "--confirm-mass-withdrawal"):
        code, out, err = _cli(["run", flag], root=tmp_path, sessions=object(), environ=env)
        assert code == EXIT_REFUSED and calls == [] and "--yes" in err
    code, out, err = _cli(["run", "--restage-all", "--confirm-mass-withdrawal", "--yes"], root=tmp_path,
                          sessions=object(), environ=env)
    assert code == EXIT_OK, err
    assert calls == [{"options": LmsSyncOptions(confirm_mass_withdrawal=True, force_restage=True)}]
    assert "--restage-all" in err
