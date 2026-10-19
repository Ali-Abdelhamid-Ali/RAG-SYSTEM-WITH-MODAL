"""Decide whether a load-test run may start, before Locust sends anything.

NOT EXECUTED -- requires an approved paid allocation.

``plan_run`` combines the scenario parameters (``rag_workload``) with every
safeguard (``rag_loadtest_guard``) and returns the full report and the full
list of refusals.  It is pure apart from reading the question file it is told
to read, so ``test/tools/loadtests/test_rag_loadtest_plan.py`` exercises the
same decision ``rag_locust_common.install`` acts on.  ``install`` only prints
the report and exits on any refusal.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from tools.loadtests import rag_loadtest_guard as guard
from tools.loadtests import rag_workload as workload

QUESTION_FILE_ENV = "RAG_LOADTEST_QUESTION_FILE"
SEED_ENV = "RAG_LOADTEST_SEED"
DEFAULT_SEED = 20261005
SLO_ENV = {
    "ttft_p95": "RAG_LOADTEST_SLO_TTFT_P95_SECONDS",
    "itl_p99": "RAG_LOADTEST_SLO_ITL_P99_SECONDS",
    "error_rate": "RAG_LOADTEST_SLO_ERROR_RATE",
}
_TIMESPAN = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?$")


@dataclass(frozen=True)
class RunPlan:
    scenario: workload.ScenarioConfig | None
    preflight: guard.Preflight
    questions: tuple[str, ...]
    seed: int
    refusals: tuple[str, ...]
    report: tuple[str, ...]

    @property
    def ok(self) -> bool:
        return not self.refusals


def parse_timespan(value: object) -> int | None:
    """Seconds from Locust's ``--run-time`` forms (``600``, ``600s``, ``10m``, ``1h30m``)."""

    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if not isinstance(value, str):
        return None
    match = _TIMESPAN.fullmatch(value.strip().lower())
    if match is None or not any(match.groups()):
        return None
    hours, minutes, seconds = (int(group) if group else 0 for group in match.groups())
    total = hours * 3600 + minutes * 60 + seconds
    return total if total > 0 else None


def plan_run(scenario_name: str, environ: Mapping[str, str]) -> RunPlan:
    refusals: list[str] = []
    try:
        scenario = workload.scenario_from_environment(scenario_name, environ)
        scenario_lines = scenario.describe()
    except workload.ScenarioError as error:
        scenario = None
        scenario_lines = (f"Scenario parameters incomplete: {error}",)
        refusals.append("scenario parameters are incomplete (see report)")

    question_file = environ.get(QUESTION_FILE_ENV, "").strip() or str(workload.DEFAULT_QUESTION_FILE)
    try:
        questions = workload.load_question_pool(Path(question_file))
    except (OSError, ValueError) as error:
        questions = ()
        refusals.append(f"question pool unavailable ({type(error).__name__}); set {QUESTION_FILE_ENV}")

    seed_raw = environ.get(SEED_ENV, "").strip()
    try:
        seed = int(seed_raw) if seed_raw else DEFAULT_SEED
    except ValueError:
        seed = DEFAULT_SEED
        refusals.append(f"{SEED_ENV} must be a whole number")

    slo_lines = tuple(
        f"SLO {name}: {environ.get(env, '').strip() or '<DECISION REQUIRED> -- unset, so no pass/fail verdict'}"
        for name, env in SLO_ENV.items()
    )
    preflight = guard.preflight(environ, scenario=scenario_name, scenario_lines=scenario_lines + slo_lines)
    refusals = list(preflight.refusals) + refusals
    report = preflight.report + (f"Questions: {len(questions)} from {Path(question_file).name}",)
    return RunPlan(
        scenario=scenario,
        preflight=preflight,
        questions=questions,
        seed=seed,
        refusals=tuple(refusals),
        report=report,
    )


def locust_options_refusals(plan: RunPlan, *, host: str | None, headless: object, run_time: object) -> tuple[str, ...]:
    """Checks that need Locust's parsed options; run at Locust's ``init`` event."""

    problems: list[str] = []
    if plan.preflight.target is None or plan.preflight.run_time_seconds is None:
        return ("pre-flight did not complete",)
    mismatch = guard.host_matches(plan.preflight.target, host)
    if mismatch:
        problems.append(mismatch)
    if headless is not True:
        problems.append("run with --headless: the web UI can change the host after this check")
    mismatch = guard.run_time_matches(plan.preflight.run_time_seconds, parse_timespan(run_time))
    if mismatch:
        problems.append(mismatch)
    return tuple(problems)
