"""``python -m tools.answer_evaluation {validate,export,score}`` -- offline only.

* ``validate --set FILE [--require-plan-distribution]``: load the set strictly,
  print its digest, its distribution and every deviation from the plan's
  targets.  With ``--require-plan-distribution`` a deviation refuses.
* ``export --set FILE --out-dir DIR [--student-from QUESTION_FILE]``: write the
  set as simulation question files (shards) plus ``shards-index.json`` under
  ``<repo>/.cache/student-simulation/answer-evaluation/``, and print the
  ``python -m tools.student_simulation plan`` command for each shard.  It runs
  none of them: a shard runs only through the simulation harness, under an
  envelope the user approves.
* ``score --set FILE --shards-index FILE --runs DIR [DIR ...]``: bind the runs'
  text-free reports to the set and print the ``answer-evaluation/1`` document
  (also written as ``answer-evaluation.json`` with ``--out``).

Exit codes: 0 ok (``score``: verdict ``pass`` -- every question delivered,
every run ``exit_code == 0`` and every gate met); 1 an answer gate failed;
2 refused (input, binding, destination, an output that is not provably
text-free, or a destination the operating system would not let us write --
``REFUSED <code>``, never the system's message or a path); 3 verdict
``incomplete`` or ``partial``: a question missing or not delivered, a run whose
harness did not exit 0, or a gate unmeasured.  Run the shards without
``--strict-quality``: under it a failed expectation also makes the run exit
non-zero, and ``score`` refuses such a run (``strict_quality_run``) rather than
report a harness failure that did not happen.  ``--allow-partial``
scores what was delivered and reports ``partial`` when that part met every
answer gate; it never turns an incomplete run set into exit 0.
No environment variable, network, Docker or subprocess is used.

The scoring path (``evalset``, ``runs``, ``metrics``) imports no simulation
harness module beyond ``questions`` and ``reports``.  This module also imports
``export``, which imports ``tools.student_simulation.guard`` for its plan
arithmetic, so loading the CLI loads the guard's module closure (``httpx``,
``subprocess``, ``stream``, the probes) -- loaded, never called: no command here
runs a preflight, a process or a request.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence, TextIO

from tools.answer_evaluation.evalset import (
    EvaluationSetError,
    distribution,
    load_evaluation_set,
    plan_distribution_violations,
    set_fragments,
)
from tools.answer_evaluation.export import ExportRefused, write_shards
from tools.answer_evaluation.metrics import (
    DEFAULT_MIN_NEGATIVE_DECLARATION_RATE,
    OUTPUT_FILE,
    build_report,
    evaluate,
    report_exempt,
)
from tools.answer_evaluation.runs import RunRefused, bind_runs, load_run, load_shards_index
from tools.student_simulation.questions import DEFAULT_QUESTION_FILE, QuestionFileError, load_question_file
from tools.student_simulation.reports import (
    ReportDirectoryRefused,
    ReportNotTextFree,
    assert_text_free,
    prepare_report_base,
    write_text_free_json,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
EXIT_OK = 0
EXIT_GATE_FAILED = 1
EXIT_REFUSED = 2
EXIT_INCOMPLETE = 3
#: Fixed refusal codes for an ``OSError`` while writing: the system's message may carry a path.
REFUSED_EXPORT_UNWRITABLE = "export: out_dir_unwritable"
REFUSED_SCORE_UNWRITABLE = "score: out_unwritable"
_HEX = frozenset("0123456789abcdef")


class _UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # noqa: D401 - argparse hook
        raise _UsageError(message)


def _rate(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a number") from None
    if not 0 < value <= 1:
        raise argparse.ArgumentTypeError("must be greater than 0 and at most 1")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="python -m tools.answer_evaluation", description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)
    validate = commands.add_parser("validate", help="load the set strictly and report its distribution")
    validate.add_argument("--set", dest="set_path", type=Path, required=True)
    validate.add_argument("--require-plan-distribution", action="store_true",
                          help="refuse (exit 2) a set that deviates from the plan's targets")
    export = commands.add_parser("export", help="write the set as simulation question files (no run)")
    export.add_argument("--set", dest="set_path", type=Path, required=True)
    export.add_argument("--out-dir", type=Path, required=True,
                        help="a new directory under <repo>/.cache/student-simulation/answer-evaluation/")
    export.add_argument("--student-from", type=Path, default=DEFAULT_QUESTION_FILE,
                        help="a reviewed simulation question file whose synthetic student the shards reuse")
    score = commands.add_parser("score", help="score simulation runs against the set")
    score.add_argument("--set", dest="set_path", type=Path, required=True)
    score.add_argument("--shards-index", type=Path, required=True)
    score.add_argument("--runs", type=Path, nargs="+", required=True)
    score.add_argument("--min-negative-declaration-rate", type=_rate, default=DEFAULT_MIN_NEGATIVE_DECLARATION_RATE)
    score.add_argument("--allow-partial", action="store_true",
                       help="score the questions delivered so far (verdict partial, exit 3; never exit 0)")
    score.add_argument("--out", type=Path, default=None,
                       help="also write answer-evaluation.json to a directory under <repo>/.cache/student-simulation/")
    return parser


def _validate(args: argparse.Namespace, out: TextIO) -> int:
    try:
        loaded = load_evaluation_set(args.set_path)
    except EvaluationSetError as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    report = distribution(loaded.file)
    violations = plan_distribution_violations(loaded.file)
    print(f"evaluation set {loaded.file.id} version={loaded.file.version} status={loaded.file.status}"
          f" sha256={loaded.sha256}", file=out)
    print("distribution " + json.dumps(report, sort_keys=True), file=out)
    print(f"plan_distribution_violations={len(violations)}" + (" " + ",".join(violations) if violations else ""),
          file=out)
    if loaded.file.status == "seed":
        print("status seed: provisional; replace with the reviewed set from the ophthalmology books (plan decision 6)",
              file=out)
    if violations and args.require_plan_distribution:
        print("REFUSED plan_distribution: the set deviates from the plan's targets", file=out)
        return EXIT_REFUSED
    return EXIT_OK


def _export(args: argparse.Namespace, out: TextIO, repo_root: Path) -> int:
    try:
        loaded = load_evaluation_set(args.set_path)
        student_source = load_question_file(args.student_from)
        result = write_shards(loaded, student_source=student_source, out_dir=args.out_dir, repo_root=repo_root)
    except (EvaluationSetError, QuestionFileError, ExportRefused, ReportNotTextFree) as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    except OSError:
        # A read-only or full destination: a refusal (exit 2), never a traceback read as a failed gate.
        print(f"REFUSED {REFUSED_EXPORT_UNWRITABLE}", file=out)
        return EXIT_REFUSED
    print(f"evaluation set {loaded.file.id} sha256={loaded.sha256}: {len(result.shards)} shards", file=out)
    for shard, path in zip(result.shards, result.shard_paths, strict=True):
        print(f"{shard.id} questions={len(shard.question_ids)} conversations={shard.conversation_count}"
              f" expected_micro_usd={shard.expected_micro_usd} worst_micro_usd={shard.worst_micro_usd}", file=out)
        print(f"  python -m tools.student_simulation plan --questions {_display(path, repo_root)}", file=out)
    totals = result.index["planned_micro_usd"]
    print(f"planned total: expected={totals['expected']} worst={totals['worst']} micro-USD"
          " (a reservation ceiling summed over shards, not an invoice; each shard needs its own approved envelope)",
          file=out)
    print(f"index {_display(result.index_path, repo_root)}", file=out)
    print("nothing was run: run each shard only through the simulation harness, under an approved envelope", file=out)
    print("run the shards without --strict-quality: score refuses a strict run that exited non-zero"
          " (strict_quality_run)", file=out)
    return EXIT_OK


def _display(path: Path, repo_root: Path) -> str:
    resolved = path.resolve()
    root = repo_root.resolve()
    return resolved.relative_to(root).as_posix() if resolved.is_relative_to(root) else resolved.name


def _git_head(value: str | None) -> str | None:
    return value if value is not None and len(value) == 40 and set(value) <= _HEX else None


def _score(args: argparse.Namespace, out: TextIO, repo_root: Path) -> int:
    try:
        loaded = load_evaluation_set(args.set_path)
        index = load_shards_index(args.shards_index)
        runs = [load_run(directory) for directory in args.runs]
        bound = bind_runs(loaded, index, runs)
        destination = prepare_report_base(repo_root, args.out) if args.out is not None else None
    except (EvaluationSetError, RunRefused, ReportDirectoryRefused) as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    except OSError:
        print(f"REFUSED {REFUSED_SCORE_UNWRITABLE}", file=out)
        return EXIT_REFUSED
    evaluation = evaluate(loaded.file, bound.rows_by_question_id,
                          run_exit_codes=[run.manifest.exit_code for run in bound.runs],
                          min_negative_declaration_rate=args.min_negative_declaration_rate,
                          allow_partial=args.allow_partial)
    report = build_report(
        set_file=loaded.file, set_sha256=loaded.sha256, evaluation=evaluation,
        runs=[{"run_id": run.manifest.run_id, "shard_id": bound.shard_by_run[run.manifest.run_id],
               "questions_sha256": run.questions_sha256, "git_head": _git_head(run.manifest.git_head),
               "git_dirty": run.manifest.git_dirty, "exit_code": run.manifest.exit_code} for run in bound.runs],
    )
    fragments = set_fragments(loaded.file)
    exempt = report_exempt(loaded.file, shard_ids=[shard.id for shard in index.shards])
    try:
        assert_text_free(report, fragments=fragments, exempt=exempt)
        if destination is not None:
            write_text_free_json(destination / OUTPUT_FILE, report, fragments=fragments, exempt=exempt)
    except (ReportNotTextFree, ReportDirectoryRefused) as error:
        print(f"REFUSED {error}", file=out)
        return EXIT_REFUSED
    except OSError:
        print(f"REFUSED {REFUSED_SCORE_UNWRITABLE}", file=out)
        return EXIT_REFUSED
    print(json.dumps(report, sort_keys=True, indent=1, ensure_ascii=True), file=out)
    verdict = report["verdict"]
    if verdict == "pass":
        return EXIT_OK
    if verdict == "fail":
        return EXIT_GATE_FAILED
    return EXIT_INCOMPLETE


def main(argv: Sequence[str] | None = None, *, stdout: TextIO | None = None, repo_root: Path | None = None) -> int:
    out = stdout if stdout is not None else sys.stdout
    root = repo_root if repo_root is not None else REPO_ROOT
    try:
        args = build_parser().parse_args(list(sys.argv[1:] if argv is None else argv))
    except _UsageError as error:
        print(f"usage error: {error}", file=out)
        return EXIT_REFUSED
    if args.command == "validate":
        return _validate(args, out)
    if args.command == "export":
        return _export(args, out, root)
    return _score(args, out, root)


if __name__ == "__main__":
    raise SystemExit(main())
