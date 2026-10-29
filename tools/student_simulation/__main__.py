"""``python -m tools.student_simulation {plan,preflight,run}`` -- the only entry to the paid path.

* ``plan``      offline: validate the question file and print the expected and
  worst-case paid calls, the smallest envelope that admits them, the envelope
  window the run needs and a Modal seconds estimate.  It refuses (exit 2) a
  plan no envelope can admit: a worst case above the ledger's own cap,
  category ceilings or 4 h window.  No environment, Docker or network.
* ``preflight`` every gate, no wake and no spend.  Needs ``RAVEN_LIVE_STUDENT_E2E=1``.
* ``run``       ``--yes``, then preflight, the scenario and an unconditional
  teardown.  Needs ``RAVEN_LIVE_STUDENT_E2E=1``.

Exit codes: 0 every stage passed and the teardown was confirmed; 2 refused,
nothing started; 3 a stage (or, with ``--strict-quality``, an expectation)
failed but the teardown was confirmed; 4 the teardown was NOT confirmed --
stop the app by hand and run ``tools/check_modal_runtime_cost.py``.  There is
deliberately no pytest wrapper around ``run``: the ordinary suite cannot reach
the paid path.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Sequence, TextIO

from scr.gpu_modal.prepare2 import COST_SOURCE, L4_USD_PER_SECOND, LIVE_SCALEDOWN_WINDOW_SECONDS
from scr.model_cost_ledger import MAX_LEDGER_WINDOW_SECONDS
from tools.student_simulation.driver import EXIT_REFUSED, RunOptions, run_simulation
from tools.student_simulation.guard import (
    DEFAULT_QUESTION_TIMEOUT_SECONDS,
    DEFAULT_WAKE_TIMEOUT_SECONDS,
    MAX_QUESTION_TIMEOUT_SECONDS,
    MAX_WAKE_TIMEOUT_SECONDS,
    Deps,
    PreflightOptions,
    PreflightRefused,
    default_deps,
    embedding_retry_margin,
    minimum_envelope,
    plan_refusals,
    planned_paid_calls,
    preflight,
    require_opt_in,
    run_seconds_needed,
)
from tools.student_simulation.questions import DEFAULT_QUESTION_FILE, QuestionFileError, load_question_file
from tools.student_simulation.reports import ReportDirectoryRefused, report_base

#: Reference cold start measured on 2026-10-11 (gateway ``/readyz`` 503 -> 200).
REFERENCE_COLD_START_SECONDS = 289
#: Planning figure per warm question (the 2026-10-11 runs delivered in 6-13 s).
PLANNED_SECONDS_PER_QUESTION = 15


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D401 - argparse hook
        raise _UsageError(message)


def _bounded(maximum: int):
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError("must be an integer") from None
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f"must be from 1 to {maximum}")
        return value

    return parse


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.student_simulation", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    plan = commands.add_parser("plan", help="offline: validate the questions and print the minimum envelope")
    plan.add_argument("--questions", type=Path, default=DEFAULT_QUESTION_FILE)
    plan.add_argument("--no-prewake", action="store_true",
                      help="plan the cold path: one query-embedding retry per question instead of per conversation")
    plan.add_argument("--question-timeout", type=_bounded(MAX_QUESTION_TIMEOUT_SECONDS),
                      default=DEFAULT_QUESTION_TIMEOUT_SECONDS)
    plan.add_argument("--wake-timeout", type=_bounded(MAX_WAKE_TIMEOUT_SECONDS), default=DEFAULT_WAKE_TIMEOUT_SECONDS)
    for name in ("preflight", "run"):
        sub = commands.add_parser(name, help="run every gate" if name == "preflight" else "run the simulation")
        sub.add_argument("--questions", type=Path, default=DEFAULT_QUESTION_FILE)
        sub.add_argument("--envelope", required=True, help="absolute path under <repo>/.cache/serving-ledger/")
        sub.add_argument("--confirm-allocation", required=True, help="the envelope's allocation_id, repeated exactly")
        sub.add_argument("--question-timeout", type=_bounded(MAX_QUESTION_TIMEOUT_SECONDS),
                         default=DEFAULT_QUESTION_TIMEOUT_SECONDS)
        sub.add_argument("--wake-timeout", type=_bounded(MAX_WAKE_TIMEOUT_SECONDS), default=DEFAULT_WAKE_TIMEOUT_SECONDS)
        sub.add_argument("--no-prewake", action="store_true",
                         help="measure the cold path: no explicit wake (plans one embedding retry per question)")
        if name == "run":
            sub.add_argument("--yes", action="store_true", help="required: this run spends the approved envelope")
            sub.add_argument("--report-dir", default=None, help="a directory under <repo>/.cache (default .cache/student-simulation)")
            sub.add_argument("--strict-quality", action="store_true", help="failed expectations exit 3")
    return parser


def _dollars(micro_usd: int) -> str:
    return f"${micro_usd / 1_000_000:.2f}"


def _plan(
    questions_path: Path,
    out: TextIO,
    *,
    prewake: bool = True,
    question_timeout: int = DEFAULT_QUESTION_TIMEOUT_SECONDS,
    wake_timeout: int = DEFAULT_WAKE_TIMEOUT_SECONDS,
) -> int:
    try:
        loaded = load_question_file(questions_path)
    except QuestionFileError as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    planned = planned_paid_calls(loaded.file, prewake=prewake)
    envelope = minimum_envelope(planned)
    count = loaded.file.question_count
    print(f"questions file {loaded.file.id} sha256={loaded.sha256}", file=out)
    print(f"questions={count} conversations={len(loaded.file.conversations)}", file=out)
    for which in ("expected", "worst"):
        counts = " ".join(f"{category}={planned[category][which]}" for category in sorted(planned))
        total = envelope[f"{which}_micro_usd"]
        print(f"{which}: {counts} cost={_dollars(total)} ({total} micro-USD)", file=out)
    retries = embedding_retry_margin(loaded.file, prewake=prewake)
    print(f"  worst includes embedding +{retries}: one transient query-embedding retry per "
          f"{'conversation' if prewake else 'question (--no-prewake)'}; further retries are NOT planned"
          " and the ledger refuses them fail-closed", file=out)
    refusals = plan_refusals(loaded.file, prewake=prewake, question_timeout=question_timeout, wake_timeout=wake_timeout)
    needed = run_seconds_needed(questions=count, conversations=len(loaded.file.conversations),
                                question_timeout=question_timeout, wake_timeout=wake_timeout)
    print(f"window: the run needs {needed}s of the envelope window (--question-timeout {question_timeout},"
          f" --wake-timeout {wake_timeout}); the ledger allows at most {MAX_LEDGER_WINDOW_SECONDS}s", file=out)
    if refusals:
        # No envelope can admit this plan: printing a "minimum envelope" here
        # would send an approval for one the ledger refuses as invalid.
        for code, detail in refusals:
            print(f"REFUSED {code}: {detail}; split the questions into smaller files", file=out)
        return EXIT_REFUSED
    limits = " ".join(f"{category}={value}" for category, value in sorted(envelope["limits"].items()))
    print(f"minimum envelope: limits {limits} max_estimated_micro_usd={envelope['max_estimated_micro_usd']}", file=out)
    print("  rates (micro-USD per call, V3_WHO_RATES): "
          + " ".join(f"{c}={r}" for c, r in sorted(envelope["estimated_micro_usd_per_call"].items())), file=out)
    print("  ledger figures are a reservation ceiling, not an invoice", file=out)
    low = REFERENCE_COLD_START_SECONDS + PLANNED_SECONDS_PER_QUESTION * count
    high = DEFAULT_WAKE_TIMEOUT_SECONDS + 2 * PLANNED_SECONDS_PER_QUESTION * count + LIVE_SCALEDOWN_WINDOW_SECONDS // 5
    print(
        f"modal estimate: {low}-{high} L4 seconds = ${low * L4_USD_PER_SECOND:.2f}-${high * L4_USD_PER_SECOND:.2f}"
        " (arithmetic from a public price list, not a bill; CPU/RAM/region excluded)",
        file=out,
    )
    print(f"  price source: {COST_SOURCE}", file=out)
    print("  the run ends with `modal app stop`; the next run needs `python -m scr.gpu_modal.prepare2 run --yes` first",
          file=out)
    return 0


def main(argv: Sequence[str] | None = None, *, deps: Deps | None = None, stdout: TextIO | None = None) -> int:
    out = stdout if stdout is not None else (deps.stdout if deps is not None else sys.stdout)
    try:
        args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _UsageError as error:
        print(f"usage error: {error}", file=out)
        return EXIT_REFUSED
    if args.command == "plan":
        return _plan(args.questions, out, prewake=not args.no_prewake, question_timeout=args.question_timeout,
                     wake_timeout=args.wake_timeout)
    if args.command == "run" and not args.yes:
        print("REFUSED run needs --yes: it wakes Modal and spends the approved envelope", file=out)
        return EXIT_REFUSED
    try:
        # The opt-in is checked before default (real) dependencies even exist.
        require_opt_in(deps.environ if deps is not None else os.environ)
    except PreflightRefused as refusal:
        print(f"REFUSED {refusal}: set RAVEN_LIVE_STUDENT_E2E=1 to opt in", file=out)
        return EXIT_REFUSED
    deps = deps if deps is not None else default_deps()
    options = PreflightOptions(
        questions_path=args.questions,
        envelope_path=args.envelope,
        confirm_allocation=args.confirm_allocation,
        question_timeout=args.question_timeout,
        wake_timeout=args.wake_timeout,
        prewake=not args.no_prewake,
    )
    if args.command == "preflight":
        try:
            result = preflight(options, deps)
        except PreflightRefused as refusal:
            print(f"REFUSED {refusal}", file=out)
            return EXIT_REFUSED
        print(f"preflight ok: allocation={result.envelope['allocation_id']} questions={result.loaded.file.question_count}",
              file=out)
        for warning in result.warnings:
            print(f"WARNING {warning}", file=out)
        return 0
    try:
        report_base(deps.repo_root, args.report_dir)
    except ReportDirectoryRefused as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    return run_simulation(
        RunOptions(preflight=options, prewake=not args.no_prewake, report_dir=args.report_dir,
                   strict_quality=args.strict_quality),
        deps,
    )


if __name__ == "__main__":
    raise SystemExit(main())
