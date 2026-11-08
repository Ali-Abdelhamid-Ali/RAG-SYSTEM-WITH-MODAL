"""``python -m tools.lms_sync {plan,run,status,report}`` -- the LMS sync operator tool (M13, T14).

* ``plan``    read-only: the LMS catalogue and every placed lesson's listing
  through the REST reader (``FrappeRestLmsReader``, the service account).
  Since 2026-11-04 the tool runs in ``RAVEN_INTEGRATION_MODE=rest`` only and
  refuses any other mode: nothing here may depend on the old bridge (owner).  No database, no
  GPU, no attachment download.  Prints an Arabic summary and the JSON plan
  (counts, bytes, an estimate of chunks and embedding time) and saves it.
* ``run``     queues one full ``lms_sync`` job, due now (a pending one is
  merged into and brought forward).  The library worker that runs it embeds
  every changed resource on Modal, which bills GPU seconds, so it refuses
  without ``--yes``.  The job id is printed before the receipt is written.
  ``run --retry-needs-review --yes`` first marks every LMS resource whose
  latest attempt was refused by extraction (``needs_review`` and the other
  extraction refusals) for one retry, in the same transaction, so that sync
  stages each of them again although its LMS content did not change (M13
  F3).  A refusal made under an older extraction policy
  (``LMS_EXTRACTION_POLICY_VERSION``) is retried by every sync on its own.
  ``run --confirm-mass-withdrawal --yes`` rides on the job and lets that run
  pass the mass-withdrawal circuit breaker (use it only when the withdrawal
  is intended); ``run --restage-all --yes`` stages every resource again
  although its digest is unchanged (a re-index after an embedding-text
  change; GPU).  Both are stored on the job (``lms_sync_options``) and need
  ``--yes``.
* ``status``  the current and the last finished ``lms_sync`` job, and the LMS
  resources by state (active / needs_review / failed / ...).
* ``report``  per LMS resource: course, lesson, component, accepted and
  skipped pages with their reasons.  Three sample chunks per resource go to a
  0600 file only -- never to stdout or a log -- for human review (ق-K).

Everything is saved in one private directory (0700; files 0600):
``--report-dir`` or ``RAVEN_LMS_SYNC_REPORT_DIR`` (absolute; the images set it
to ``/var/lib/raven-lms-sync``, a volume), else ``<repo>/.cache/lms-sync``.
Exit codes: 0 done; 2 refused, misconfigured or the report could not be
written, no job queued; 3 a read or the database failed, no job queued;
4 ``run`` queued the job (its id is on stdout) but could not write the
receipt -- the worker will still run it and spend GPU.  Run it where the
worker's environment is (``dc exec library-worker python -m tools.lms_sync``:
the reader needs the ``FRAPPE_REST_*`` service account, the other commands
the database settings).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

from sqlalchemy.exc import SQLAlchemyError

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.integrations.frappe_rest.composition import raven_integration_from_environment
from scr.integrations.lms_reader import LmsReaderError
from scr.stores.library.contracts import LmsSyncOptions
from scr.stores.library.lms_sync import LmsSyncSettings
from tools.lms_sync.operations import (
    DEFAULT_SECONDS_PER_CHUNK,
    REFERENCE_COLD_START_SECONDS,
    REPORT_DIRECTORY_VARIABLE,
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
#: ``run`` only: the job is queued (committed) but its receipt was not written.
EXIT_QUEUED_UNRECORDED = 4

#: Only the default report location hangs off it (``<repo>/.cache/lms-sync``).
#: In the images ``/app`` is root-owned, so they set ``RAVEN_LMS_SYNC_REPORT_DIR``.
REPO_ROOT = Path(__file__).resolve().parents[2]

RUN_WARNING_AR = (
    "تحذير: الأمر ده بيحط job مزامنة كاملة للـLMS. الـlibrary worker هيعمل embedding لكل مورد اتغير "
    "على Modal، وده بيصرف ثواني GPU بتتحسب في فاتورة Modal. "
    "شغّل plan الأول عشان تشوف التقدير، وبعد ما الـjob يخلص شغّل tools/check_modal_runtime_cost.py."
)
OPTIONS_WARNING_AR = (
    "تحذير: --restage-all بيعمل stage وembedding لكل مورد حتى لو ما اتغيرش (GPU على Modal)، "
    "و--confirm-mass-withdrawal بيعدّي حاجز سحب كمية كبيرة من المكتبة؛ استعملهم بس لو ده المقصود."
)
RETRY_WARNING_AR = (
    "تحذير: --retry-needs-review هيعيد استخراج كل مورد LMS حالته needs_review أو اترفض في الاستخراج، "
    "حتى لو محتواه ما اتغيرش، وكل مورد منهم بيتعمله embedding على Modal لو اتقبل (GPU)."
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
    common = _Parser(add_help=False)
    common.add_argument(
        "--report-dir", default=None,
        help=f"absolute private (0700) report directory; default ${REPORT_DIRECTORY_VARIABLE}, else <repo>/.cache/lms-sync",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan", parents=[common], help="read-only LMS inventory and estimate")
    plan.add_argument("--catalogue-only", action="store_true", help="read the catalogue only, not each lesson")
    plan.add_argument("--seconds-per-chunk", type=_positive(float, 600), default=DEFAULT_SECONDS_PER_CHUNK)
    plan.add_argument("--binary-text-ratio", type=_positive(float, 1), default=PlanAssumptions.binary_text_ratio)
    plan.add_argument("--bytes-per-token", type=_positive(float, 64), default=PlanAssumptions.bytes_per_token)
    plan.add_argument("--cold-start-seconds", type=int, default=REFERENCE_COLD_START_SECONDS)
    plan.add_argument("--json", action="store_true", help="print the JSON plan only")
    run = commands.add_parser("run", parents=[common], help="queue one full LMS sync (spends GPU through the worker)")
    run.add_argument("--yes", action="store_true", help="confirm the GPU spend")
    run.add_argument(
        "--retry-needs-review", action="store_true",
        help="also stage again every LMS resource refused by extraction (needs_review), once",
    )
    run.add_argument(
        "--confirm-mass-withdrawal", action="store_true",
        help="let this run pass the mass-withdrawal circuit breaker (needs --yes)",
    )
    run.add_argument(
        "--restage-all", action="store_true",
        help="stage every resource again although unchanged: a full re-index (GPU; needs --yes)",
    )
    status = commands.add_parser("status", parents=[common], help="current/last lms_sync job and resources by state")
    status.add_argument("--json", action="store_true", help="print the JSON status only")
    commands.add_parser("report", parents=[common], help="per-resource pages report and a 0600 chunk sample file")
    return parser


def _default_reader() -> Any:
    """The REST LMS reader of the worker's environment; any other mode is refused.

    Never the bridge reader, not even as a fallback (owner, 2026-11-04).
    """

    integration = raven_integration_from_environment()
    if integration.mode != "rest":
        raise RuntimeError("RAVEN_INTEGRATION_MODE must be rest; the bridge reader is not used")
    return integration.lms_content_reader()


def _default_session_factory() -> Callable[[], Any]:
    return create_session_factory(DatabaseSettings.from_environment())


def _write_failed(error: OSError | ValueError | ReportDirectoryRefused, directory: Path) -> str:
    # A fixed text: the directory and the error class, never file contents.
    return f"فشل: ما قدرتش أكتب في مجلد التقارير {directory} ({type(error).__name__})."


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
        if arguments.retry_needs_review:
            print(RETRY_WARNING_AR, file=err)
        if arguments.restage_all or arguments.confirm_mass_withdrawal:
            print(OPTIONS_WARNING_AR, file=err)
        print("مرفوض: run محتاج --yes صريح لأنه بيصرف GPU. ما اتحطش أي job ولا اتعلّم أي مورد.", file=err)
        return EXIT_REFUSED
    variables = os.environ if environ is None else environ
    requested_directory = arguments.report_dir or variables.get(REPORT_DIRECTORY_VARIABLE) or None
    try:
        directory = prepare_report_directory(root, directory=requested_directory)
    except ReportDirectoryRefused as error:
        print(f"مرفوض: {error}", file=err)
        return EXIT_REFUSED
    except OSError as error:
        print(
            f"مرفوض: ما قدرتش أجهّز مجلد التقارير ({type(error).__name__}). حدّد مجلد قابل للكتابة "
            f"بـ--report-dir أو {REPORT_DIRECTORY_VARIABLE}. ما اتعملش أي حاجة.",
            file=err,
        )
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
        try:
            path = write_private_json(directory, f"plan-{_stamp(clock())}.json", plan)
        except (OSError, ValueError, ReportDirectoryRefused) as error:
            print(_write_failed(error, directory), file=err)
            return EXIT_REFUSED
        if not arguments.json:
            print(plan_summary_ar(plan), file=out)
            print(f"- اتحفظ في: {path}", file=out)
        print(json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=1), file=out)
        return EXIT_OK

    if arguments.command == "run":
        print(RUN_WARNING_AR, file=err)
        if arguments.retry_needs_review:
            print(RETRY_WARNING_AR, file=err)
        options = LmsSyncOptions(
            confirm_mass_withdrawal=arguments.confirm_mass_withdrawal, force_restage=arguments.restage_all,
        )
        if options.any():
            print(OPTIONS_WARNING_AR, file=err)
        try:
            settings = LmsSyncSettings.from_environment(environ)
        except RuntimeError as error:
            print(f"مرفوض: {error}", file=err)
            return EXIT_REFUSED
        if not settings.enabled:
            print("مرفوض: RAVEN_LMS_SYNC_ENABLED مش true، فمفيش worker هيشغّل الـjob. ما اتحطش أي job.", file=err)
            return EXIT_REFUSED
        # Only the database step is "nothing done" when it fails: once it
        # returns, the job is committed and the worker will run it.
        try:
            request_kwargs: dict[str, Any] = {}
            if arguments.retry_needs_review:
                request_kwargs["retry_extraction_refusals"] = True
            if options.any():
                request_kwargs["options"] = options
            receipt = request_full_sync(make_sessions(), **request_kwargs)
        except (RuntimeError, ValueError) as error:
            print(f"مرفوض: إعدادات قاعدة البيانات ناقصة أو غلط: {error}. ما اتحطش أي job.", file=err)
            return EXIT_REFUSED
        except SQLAlchemyError as error:
            print(f"فشل: قاعدة البيانات ({type(error).__name__}). ما اتحطش أي job.", file=err)
            return EXIT_FAILED
        job = receipt["job"]
        print(f"اتحط job مزامنة كاملة: {job['id']} ({job['state']}).", file=out)
        if "extraction_retry_requested" in receipt:
            print(
                f"- موارد اتعلّمت لإعادة الاستخراج (needs_review / رفض استخراج): {receipt['extraction_retry_requested']}",
                file=out,
            )
        out.flush()
        receipt["requested_at"] = clock().astimezone(UTC).isoformat()
        try:
            path = write_private_json(directory, f"run-{_stamp(clock())}.json", receipt)
        except (OSError, ValueError, ReportDirectoryRefused) as error:
            print(_write_failed(error, directory), file=err)
            print(
                f"تنبيه: الـjob {job['id']} اتحط بالفعل والـworker هيشغّله ويصرف GPU؛ الإيصال بس هو اللي "
                "ما اتكتبش. تابع بـ: python -m tools.lms_sync status",
                file=err,
            )
            return EXIT_QUEUED_UNRECORDED
        print(f"- الإيصال: {path}", file=out)
        print("- تابع بـ: python -m tools.lms_sync status", file=out)
        return EXIT_OK

    try:
        if arguments.command == "status":
            result: Any = collect_status(make_sessions())
        else:
            result = collect_report(make_sessions())
    except (RuntimeError, ValueError) as error:
        print(f"مرفوض: إعدادات قاعدة البيانات ناقصة أو غلط: {error}", file=err)
        return EXIT_REFUSED
    except SQLAlchemyError as error:
        print(f"فشل: قاعدة البيانات ({type(error).__name__}).", file=err)
        return EXIT_FAILED
    stamp = _stamp(clock())
    try:
        if arguments.command == "status":
            path = write_private_json(directory, f"status-{stamp}.json", result)
        else:
            report, samples = result
            report_path = write_private_json(directory, f"report-{stamp}.json", report)
            samples_path = write_private_json(directory, f"report-{stamp}-chunk-samples.json", samples)
    except (OSError, ValueError, ReportDirectoryRefused) as error:
        print(_write_failed(error, directory), file=err)
        return EXIT_REFUSED
    if arguments.command == "status":
        if not arguments.json:
            print(status_summary_ar(result), file=out)
            print(f"- اتحفظ في: {path}", file=out)
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, indent=1), file=out)
        return EXIT_OK
    print(report_summary_ar(report, report_path=report_path, samples_path=samples_path), file=out)
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - command-line entry
    raise SystemExit(main())
