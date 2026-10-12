"""``python -m tools.lms_sync {plan,run,status,report}`` -- the LMS sync operator tool (M13, T14).

* ``plan``    read-only: the LMS catalogue and every placed lesson's listing
  through the signed bridge reader (``FrappeLmsReader``).  No database, no
  GPU, no attachment download.  Prints an Arabic summary and the JSON plan
  (counts, bytes, an estimate of chunks and embedding time) and saves it.
* ``run``     queues one full ``lms_sync`` job (``LmsSyncJobRequester``, no
  debounce).  The library worker that runs it embeds every changed resource
  on Modal, which bills GPU seconds, so it refuses without ``--yes``.
* ``status``  the current and the last finished ``lms_sync`` job, and the LMS
  resources by state (active / needs_review / failed / ...).
* ``report``  per LMS resource: course, lesson, component, accepted and
  skipped pages with their reasons.  Three sample chunks per resource go to a
  0600 file only -- never to stdout or a log -- for human review (ق-K).

Everything is saved under ``<repo>/.cache/lms-sync`` (0700; files 0600).
Exit codes: 0 done; 2 refused or misconfigured, nothing done; 3 a read or the
database failed.  Run it where the worker's environment is (the reader needs
the bridge signing settings, the other commands the database settings).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from sqlalchemy.exc import SQLAlchemyError

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.integrations.lms_reader import FrappeLmsReader, LmsReaderError, LmsReaderSettings
from scr.stores.library.lms_sync import LmsSyncSettings
from tools.lms_sync.operations import (
    DEFAULT_SECONDS_PER_CHUNK,
    REFERENCE_COLD_START_SECONDS,
    PlanAssumptions,
    ReportDirectoryRefused,
    build_plan,
    collect_report,
    collect_status,
    plan_summary_ar,
    prepare_report_directory,
    report_summary_ar,
    request_full_sync,
    status_summary_ar,
    write_private_json,
)

EXIT_OK = 0
EXIT_REFUSED = 2
EXIT_FAILED = 3

REPO_ROOT = Path(__file__).resolve().parents[2]

RUN_WARNING_AR = (
    "تحذير: الأمر ده بيحط job مزامنة كاملة للـLMS. الـlibrary worker هيعمل embedding لكل مورد اتغير "
    "على Modal، وده بيصرف ثواني GPU بتتحسب في فاتورة Modal. "
    "شغّل plan الأول عشان تشوف التقدير، وبعد ما الـjob يخلص شغّل tools/check_modal_runtime_cost.py."
)


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D401 - argparse hook
        raise _UsageError(message)


def _positive(kind: type, maximum: float):
    def parse(raw: str):
        try:
            value = kind(raw)
        except ValueError:
            raise argparse.ArgumentTypeError("must be a number") from None
        if not 0 < value <= maximum:
            raise argparse.ArgumentTypeError(f"must be above 0 and at most {maximum:g}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.lms_sync", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", help="read-only LMS inventory and estimate")
    plan.add_argument("--catalogue-only", action="store_true", help="read the catalogue only, not each lesson")
    plan.add_argument("--seconds-per-chunk", type=_positive(float, 600), default=DEFAULT_SECONDS_PER_CHUNK)
    plan.add_argument("--binary-text-ratio", type=_positive(float, 1), default=PlanAssumptions.binary_text_ratio)
    plan.add_argument("--bytes-per-token", type=_positive(float, 64), default=PlanAssumptions.bytes_per_token)
    plan.add_argument("--cold-start-seconds", type=int, default=REFERENCE_COLD_START_SECONDS)
    plan.add_argument("--json", action="store_true", help="print the JSON plan only")
    run = commands.add_parser("run", help="queue one full LMS sync (spends GPU through the worker)")
    run.add_argument("--yes", action="store_true", help="confirm the GPU spend")
    status = commands.add_parser("status", help="current/last lms_sync job and resources by state")
    status.add_argument("--json", action="store_true", help="print the JSON status only")
    commands.add_parser("report", help="per-resource pages report and a 0600 chunk sample file")
    return parser


def _default_reader() -> Any:
    return FrappeLmsReader(LmsReaderSettings.from_environment())


def _default_session_factory() -> Callable[[], Any]:
    return create_session_factory(DatabaseSettings.from_environment())


def _stamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def main(
    argv: Sequence[str] | None = None,
    *,
    reader_factory: Callable[[], Any] | None = None,
    session_factory_factory: Callable[[], Callable[[], Any]] | None = None,
    repo_root: Path | None = None,
    environ: dict[str, str] | None = None,
    now: Callable[[], datetime] | None = None,
    stdout: TextIO | None = None,
    stderr: TextIO | None = None,
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    try:
        arguments = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _UsageError as error:
        print(f"usage error: {error}", file=err)
        return EXIT_REFUSED
    root = Path(repo_root) if repo_root is not None else REPO_ROOT
    clock = now or (lambda: datetime.now(UTC))
    make_sessions = session_factory_factory or _default_session_factory

    if arguments.command == "run" and not arguments.yes:
        print(RUN_WARNING_AR, file=err)
        print("مرفوض: run محتاج --yes صريح لأنه بيصرف GPU. ما اتحطش أي job.", file=err)
        return EXIT_REFUSED
    try:
        directory = prepare_report_directory(root)
    except ReportDirectoryRefused as error:
        print(f"مرفوض: {error}", file=err)
        return EXIT_REFUSED

    if arguments.command == "plan":
        try:
            assumptions = PlanAssumptions(
                seconds_per_chunk=arguments.seconds_per_chunk,
                binary_text_ratio=arguments.binary_text_ratio,
                bytes_per_token=arguments.bytes_per_token,
                cold_start_seconds=arguments.cold_start_seconds,
            )
        except ValueError as error:
            print(f"usage error: {error}", file=err)
            return EXIT_REFUSED
        try:
            reader = (reader_factory or _default_reader)()
        except (RuntimeError, ValueError) as error:
            # Fixed texts that name the variable, never its value.
            print(f"مرفوض: إعدادات الـLMS reader ناقصة أو غلط: {error}", file=err)
            return EXIT_REFUSED
        try:
            plan = build_plan(reader, assumptions=assumptions, read_lessons=not arguments.catalogue_only)
        except LmsReaderError as error:
            print(f"فشل: قراءة الـcatalogue اترفضت أو وقفت ({getattr(error, 'code', 'error')}).", file=err)
            return EXIT_FAILED
        finally:
            close = getattr(reader, "close", None)
            if callable(close):
                close()
        path = write_private_json(directory, f"plan-{_stamp(clock())}.json", plan)
        if not arguments.json:
            print(plan_summary_ar(plan), file=out)
            print(f"- اتحفظ في: {path}", file=out)
        print(json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=1), file=out)
        return EXIT_OK

    try:
        if arguments.command == "run":
            print(RUN_WARNING_AR, file=err)
            try:
                settings = LmsSyncSettings.from_environment(environ)
            except RuntimeError as error:
                print(f"مرفوض: {error}", file=err)
                return EXIT_REFUSED
            if not settings.enabled:
                print("مرفوض: RAVEN_LMS_SYNC_ENABLED مش true، فمفيش worker هيشغّل الـjob. ما اتحطش أي job.", file=err)
                return EXIT_REFUSED
            receipt = request_full_sync(make_sessions())
            receipt["requested_at"] = clock().astimezone(UTC).isoformat()
            path = write_private_json(directory, f"run-{_stamp(clock())}.json", receipt)
            job = receipt["job"]
            print(f"اتحط job مزامنة كاملة: {None if job is None else job['id']} ({None if job is None else job['state']}).", file=out)
            print(f"- الإيصال: {path}", file=out)
            print("- تابع بـ: python -m tools.lms_sync status", file=out)
            return EXIT_OK
        if arguments.command == "status":
            status = collect_status(make_sessions())
            path = write_private_json(directory, f"status-{_stamp(clock())}.json", status)
            if not arguments.json:
                print(status_summary_ar(status), file=out)
                print(f"- اتحفظ في: {path}", file=out)
            print(json.dumps(status, ensure_ascii=False, sort_keys=True, indent=1), file=out)
            return EXIT_OK
        # report
        report, samples = collect_report(make_sessions())
        stamp = _stamp(clock())
        report_path = write_private_json(directory, f"report-{stamp}.json", report)
        samples_path = write_private_json(directory, f"report-{stamp}-chunk-samples.json", samples)
        print(report_summary_ar(report, report_path=report_path, samples_path=samples_path), file=out)
        return EXIT_OK
    except (RuntimeError, ValueError) as error:
        print(f"مرفوض: إعدادات قاعدة البيانات ناقصة أو غلط: {error}", file=err)
        return EXIT_REFUSED
    except SQLAlchemyError as error:
        print(f"فشل: قاعدة البيانات ({type(error).__name__}).", file=err)
        return EXIT_FAILED


if __name__ == "__main__":  # pragma: no cover - command-line entry
    raise SystemExit(main())
