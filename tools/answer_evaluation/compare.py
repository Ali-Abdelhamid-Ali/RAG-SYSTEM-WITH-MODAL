"""Compare two evaluation arms that differ in one tunable value (plan item MVP-2.5, M4.10).

An *arm* is one configuration of the two values M4.10 makes tunable -- the
answer cap (``RAVEN_CHAT_MAX_NEW_TOKENS``) and the reranker window
(``RAVEN_LIBRARY_RERANK_CANDIDATES``) -- declared in an ``answer-evaluation-arm/1``
file, plus the simulation runs made with it (the v0 shards, each under its own
approved envelope).  ``build_comparison`` binds both arms to the same set and
shards index, scores each with ``metrics.evaluate``, pairs them question by
question and applies a fixed decision table.  The result is the text-free
``answer-evaluation-comparison/1`` document.

What it refuses (``ComparisonRefused``; ``file: path: code`` only, never a
value):

* ``arms: arms_identical`` / ``arms: arms_confounded`` -- the arms must differ
  in exactly one value, so a difference has one cause;
* ``arms: same_run_in_both_arms``;
* ``arms: arm_code_unknown`` / ``arms: arm_code_differs`` -- every run of both
  arms must carry the same 40-hex ``git_head`` (decision D14); a dirty tree
  makes the document ``provisional``;
* ``arm[<name>] ...`` -- a binding refusal of that arm (``runs.bind_runs``), or
  a latency report whose questions are not the run's
  (``latency_not_the_runs_questions``);
* ``arm[<name>]: arm_config_contradicted`` -- the runs' own logs contradict the
  value the arm declares (``knob_evidence``).

The recommendation is advice, never an action: ``applies`` is always
``manual-reviewed-change`` and ``gpu_validation`` always ``required``.  Nothing
here writes an env or compose file, reads the environment, starts a process or
reaches a network; the module is pure apart from ``load_arm_config``.

Imports: ``runs``, ``metrics`` and ``evalset`` of this package, and
``tools.student_simulation.reports`` (``summarize``,
``SLO_SEND_TO_DELIVERED_P95_MS``) -- no other harness module and no ``scr``
module.  The bounds below are literals; a test pins each to the ``scr``
constant it mirrors (``scr.prompt_budget``, ``retrieval_context``,
``QueryPathSettings``) so the scoring path's import closure stays as stated.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, Literal, Mapping, Sequence

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tools.answer_evaluation.evalset import LANGUAGES, EvaluationSet, LoadedEvaluationSet
from tools.answer_evaluation.metrics import BUCKETS, evaluate, report_exempt
from tools.answer_evaluation.runs import (
    LatencyRow,
    RunEvidence,
    RunRefused,
    ShardsIndex,
    bind_runs,
)
from tools.student_simulation.questions import QuestionFileError, parse_strict_document
from tools.student_simulation.reports import SLO_SEND_TO_DELIVERED_P95_MS, summarize

ARM_SCHEMA = "answer-evaluation-arm/1"
COMPARISON_SCHEMA = "answer-evaluation-comparison/1"
COMPARISON_FILE = "answer-evaluation-comparison.json"
MAX_ARM_FILE_BYTES = 16 * 1024

KNOBS = ("max_new_tokens", "rerank_candidates")
KNOB_ENVIRONMENT = {
    "max_new_tokens": "RAVEN_ISOLATED_MAX_NEW_TOKENS",
    "rerank_candidates": "RAVEN_ISOLATED_RERANK_CANDIDATES",
}
CHOICES = ("baseline", "candidate", "none")
ARM_NAMES = ("baseline", "candidate")
APPLIES = "manual-reviewed-change"
GPU_VALIDATION = "required"

#: = ``scr.prompt_budget.MIN_ANSWER_TOKENS`` (pinned by a test, not imported).
MIN_ANSWER_TOKENS = 64
#: = ``scr.prompt_budget.MAX_ANSWER_TOKENS_CEILING``.
MAX_ANSWER_TOKENS_CEILING = 2_048
#: = ``scr.stores.library.retrieval_context.MIN_CONFIGURED_RERANK_CANDIDATES``.
MIN_RERANK_CANDIDATES = 10
#: = ``scr.stores.library.retrieval_context.MAX_RERANK_CANDIDATES``.
MAX_RERANK_CANDIDATES = 50
#: = the default of ``QueryPathSettings.max_new_tokens``: a cap above it needs a
#: prepare2 redeploy of the GPU app (``RAG_QUERY_MAX_NEW_TOKENS``), outside M4.10.
GPU_SERVED_MAX_NEW_TOKENS = 512
#: Rows 7: the needed latency must be measured on at least this share of the
#: delivered rows of each arm.
MIN_MEASURED_SHARE = Fraction(4, 5)

# Reason codes, one per decision-table outcome.
INSUFFICIENT_EVIDENCE = "insufficient_evidence"
BOTH_ARMS_FAILED_GATES = "both_arms_failed_gates"
CANDIDATE_FAILED_GATES = "candidate_failed_gates"
BASELINE_FAILED_GATES = "baseline_failed_gates"
KNOB_NOT_EXERCISED = "knob_not_exercised"
QUALITY_REGRESSED = "quality_regressed"
LATENCY_UNMEASURED = "latency_unmeasured"
LATENCY_REDUCED_QUALITY_NONINFERIOR = "latency_reduced_quality_noninferior"
NO_MEASURED_BENEFIT = "no_measured_benefit"
QUALITY_IMPROVED_WITHIN_SLO = "quality_improved_within_slo"
NO_QUALITY_GAIN = "no_quality_gain"
SLO_EXCEEDED = "slo_exceeded"
LATENCY_REDUCED_TRUNCATION_ACCEPTABLE = "latency_reduced_truncation_acceptable"
TRUNCATION_EXCEEDED = "truncation_exceeded"
TRUNCATION_REDUCED_WITHIN_SLO = "truncation_reduced_within_slo"
BASELINE_TRUNCATION_ACCEPTABLE = "baseline_truncation_acceptable"
REASON_CODES = (
    INSUFFICIENT_EVIDENCE, BOTH_ARMS_FAILED_GATES, CANDIDATE_FAILED_GATES, BASELINE_FAILED_GATES,
    KNOB_NOT_EXERCISED, QUALITY_REGRESSED, LATENCY_UNMEASURED, LATENCY_REDUCED_QUALITY_NONINFERIOR,
    NO_MEASURED_BENEFIT, QUALITY_IMPROVED_WITHIN_SLO, NO_QUALITY_GAIN, SLO_EXCEEDED,
    LATENCY_REDUCED_TRUNCATION_ACCEPTABLE, TRUNCATION_EXCEEDED, TRUNCATION_REDUCED_WITHIN_SLO,
    BASELINE_TRUNCATION_ACCEPTABLE,
)
#: Reasons that mean "the evidence cannot decide" (CLI exit 3).
UNDECIDED_REASONS = frozenset({INSUFFICIENT_EVIDENCE, KNOB_NOT_EXERCISED, LATENCY_UNMEASURED})
CHANGES = ("same", "regressed", "improved")
LATENCY_FIELDS = ("rerank", "generation", "send_to_delivered", "completion_tokens")

#: Closed values the comparison carries, exempt from the question-word rule.
#: Arm labels are deliberately *not* here: they are written by a person.
COMPARISON_VOCABULARY = frozenset({
    ARM_SCHEMA, COMPARISON_SCHEMA, *KNOBS, *KNOB_ENVIRONMENT.values(), *CHOICES, *ARM_NAMES, *REASON_CODES,
    *CHANGES, APPLIES, GPU_VALIDATION, *LATENCY_FIELDS,
})

_LABEL = r"^[a-z0-9][a-z0-9-]{0,31}$"
_SAFE_LOCATION_PART = re.compile(r"\A[A-Za-z0-9_-]{1,40}\Z")
_HEX40 = re.compile(r"\A[0-9a-f]{40}\Z")


class ComparisonRefused(ValueError):
    """The comparison is refused.  ``reasons`` are ``file: path: code`` only, never a value or a path."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = tuple(reasons) or ("compare: refused",)
        super().__init__("comparison_refused: " + "; ".join(self.reasons))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ArmConfig(_Strict):
    """``answer-evaluation-arm/1``: the two tunable values one arm ran with."""

    schema_id: Literal["answer-evaluation-arm/1"] = Field(alias="schema")
    label: str = Field(pattern=_LABEL)
    max_new_tokens: int = Field(ge=MIN_ANSWER_TOKENS, le=MAX_ANSWER_TOKENS_CEILING)
    rerank_candidates: int = Field(ge=MIN_RERANK_CANDIDATES, le=MAX_RERANK_CANDIDATES)


_ARM_FIELDS = frozenset({"schema", *ArmConfig.model_fields})


@dataclass(frozen=True)
class Thresholds:
    """The decision table's margins (decisions D9-D13)."""

    max_net_regressions: int = 2
    min_net_improvements: int = 3
    min_latency_gain: float = 0.10
    max_truncation_rate: float = 0.02
    slo_delivered_p95_ms: int = SLO_SEND_TO_DELIVERED_P95_MS

    def __post_init__(self) -> None:
        if (
            not _plain_int(self.max_net_regressions) or not 0 <= self.max_net_regressions <= 20
            or not _plain_int(self.min_net_improvements) or not 1 <= self.min_net_improvements <= 50
            or not isinstance(self.min_latency_gain, (int, float)) or isinstance(self.min_latency_gain, bool)
            or not 0 < self.min_latency_gain < 1
            or not isinstance(self.max_truncation_rate, (int, float)) or isinstance(self.max_truncation_rate, bool)
            or not 0 <= self.max_truncation_rate < 1
            or not _plain_int(self.slo_delivered_p95_ms) or self.slo_delivered_p95_ms <= 0
        ):
            raise ValueError("comparison thresholds are out of range")

    def as_dict(self) -> dict[str, Any]:
        return {
            "max_net_regressions": self.max_net_regressions,
            "min_net_improvements": self.min_net_improvements,
            "min_latency_gain": self.min_latency_gain,
            "max_truncation_rate": self.max_truncation_rate,
            "slo_delivered_p95_ms": self.slo_delivered_p95_ms,
        }


@dataclass(frozen=True)
class ArmInput:
    """One arm as loaded: its declaration, its runs and each run's latency rows (same order)."""

    config: ArmConfig
    runs: tuple[RunEvidence, ...]
    latency: tuple[tuple[LatencyRow, ...], ...]


@dataclass(frozen=True)
class _BoundArm:
    name: str
    config: ArmConfig
    runs: tuple[RunEvidence, ...]
    shard_by_run: dict[str, str]
    rows_by_qid: dict[str, dict[str, Any]]
    latency_by_qid: dict[str, LatencyRow]
    evaluation: dict[str, Any] = field(default_factory=dict)


def _plain_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _fraction(value: float | int) -> Fraction:
    return Fraction(str(value))


# ---------------------------------------------------------------------------
# The arm file
# ---------------------------------------------------------------------------


def _location(parts: tuple) -> str:
    rendered = []
    for part in parts:
        if isinstance(part, int):
            rendered.append(str(part))
        elif isinstance(part, str) and part in _ARM_FIELDS and _SAFE_LOCATION_PART.fullmatch(part):
            rendered.append(part)
        else:
            rendered.append("<key>")
    return ".".join(rendered) or "$"


def load_arm_config(path: str | Path, *, name: str = "arm-config") -> ArmConfig:
    """Read one ``answer-evaluation-arm/1`` file (JSON or YAML), or raise ``ComparisonRefused``."""

    candidate = Path(path)
    try:
        if candidate.is_symlink():
            raise ComparisonRefused((f"{name}: symlink",))
        if not candidate.is_file():
            raise ComparisonRefused((f"{name}: not_a_regular_file",))
        if candidate.stat().st_size > MAX_ARM_FILE_BYTES:
            raise ComparisonRefused((f"{name}: too_large",))
        raw = candidate.read_bytes()
    except OSError:
        raise ComparisonRefused((f"{name}: unreadable",)) from None
    try:
        payload = parse_strict_document(raw, candidate.suffix.lower(), max_bytes=MAX_ARM_FILE_BYTES)
    except QuestionFileError as error:
        raise ComparisonRefused(
            tuple(reason.replace("question_file:", f"{name}:", 1) for reason in error.reasons)
        ) from None
    try:
        return ArmConfig.model_validate(payload)
    except ValidationError as error:
        raise ComparisonRefused(tuple(
            f"{name}: {_location(tuple(item.get('loc', ())))}: {item.get('type', 'invalid')}"
            for item in error.errors(include_url=False, include_input=False, include_context=False)
        )) from None


def changed_knob(baseline: ArmConfig, candidate: ArmConfig) -> str:
    """The one value the arms differ in, or ``ComparisonRefused`` when none or both differ."""

    changed = [knob for knob in KNOBS if getattr(baseline, knob) != getattr(candidate, knob)]
    if not changed:
        raise ComparisonRefused(("arms: arms_identical",))
    if len(changed) > 1:
        raise ComparisonRefused(("arms: arms_confounded",))
    return changed[0]


# ---------------------------------------------------------------------------
# Evidence from the runs' own logs
# ---------------------------------------------------------------------------


def _delivered(row: Mapping[str, Any] | None) -> bool:
    return row is not None and row.get("job_status") == "delivered"


def knob_evidence(knob: str, config: ArmConfig, rows_by_qid: Mapping[str, Mapping[str, Any]],
                  latency_by_qid: Mapping[str, LatencyRow]) -> dict[str, Any]:
    """Whether the runs' measurements contradict, prove or merely fit the declared value.

    ``max_new_tokens = C``: contradicted when a delivered answer used more than
    ``C`` completion tokens, or stopped at ``length`` with a measured count other
    than ``C``; proven when one stopped at ``length`` with exactly ``C``.
    ``rerank_candidates = K``: contradicted when more than ``K`` candidates were
    scored, or (pre-window count measured) the scored count is not
    ``min(pre, K)``; proven when more than ``K`` were retrieved (so exactly ``K``
    were scored).  ``proven`` is ``None``, never ``False``, when nothing proves it.
    """

    if knob not in KNOBS:
        raise ValueError("unknown knob")
    contradicted = False
    proven: bool | None = None
    measured = 0
    if knob == "max_new_tokens":
        cap = config.max_new_tokens
        for question_id, row in rows_by_qid.items():
            if not _delivered(row):
                continue
            latency = latency_by_qid.get(question_id)
            tokens = latency.completion_tokens if latency is not None else None
            if tokens is None:
                continue
            measured += 1
            stopped_at_length = row.get("finish_reason") == "length"
            if tokens > cap or (stopped_at_length and tokens != cap):
                contradicted = True
            elif stopped_at_length and tokens == cap:
                proven = True
    else:
        window = config.rerank_candidates
        for latency in latency_by_qid.values():
            scored = latency.rerank_input_candidates
            if scored is None:
                continue
            measured += 1
            retrieved = latency.rerank_pre_window_candidates
            if scored > window or (retrieved is not None and scored != min(retrieved, window)):
                contradicted = True
            elif retrieved is not None and retrieved > window:
                proven = True
    return {"contradicted": contradicted, "proven": None if contradicted else proven, "measured_rows": measured}


def knob_exercised(knob: str, arms: Sequence[_BoundArm]) -> bool:
    """Whether the lower of the two values could have changed anything.

    Rerank: some question retrieved more candidates than the lower window.
    Cap: some answer used more tokens than the lower cap, or the arm with the
    lower cap stopped an answer at ``length``.
    """

    low = min(getattr(arm.config, knob) for arm in arms)
    for arm in arms:
        for question_id, latency in arm.latency_by_qid.items():
            if knob == "rerank_candidates":
                retrieved = latency.rerank_pre_window_candidates
                if retrieved is not None and retrieved > low:
                    return True
            else:
                row = arm.rows_by_qid.get(question_id)
                if not _delivered(row):
                    continue
                if latency.completion_tokens is not None and latency.completion_tokens > low:
                    return True
                if arm.config.max_new_tokens == low and row.get("finish_reason") == "length":
                    return True
    return False


# ---------------------------------------------------------------------------
# Paired per-question changes
# ---------------------------------------------------------------------------


def question_good(row: Mapping[str, Any] | None) -> bool:
    """Every measured signal of one ``evaluate(...)["questions"]`` row is good."""

    if row is None or row.get("delivered") is not True:
        return False
    if row.get("behavior_match") is not True or row.get("uncited_undeclared") is not False:
        return False
    if row.get("outcome") == "model" and row.get("citation_valid") is not True:
        return False
    if row.get("finish_length") is not False:
        return False
    return row.get("source_hit") is not False


def paired_changes(set_file: EvaluationSet, baseline_rows: Sequence[Mapping[str, Any]],
                   candidate_rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Regressions and improvements question by question, for all questions and per language.

    ``net`` is ``regressions - improvements``: positive means the candidate is
    worse.
    """

    baseline_by_id = {row["question_id"]: row for row in baseline_rows}
    candidate_by_id = {row["question_id"]: row for row in candidate_rows}
    buckets = {bucket: {"regressions": 0, "improvements": 0, "net": 0} for bucket in BUCKETS}
    questions: list[dict[str, Any]] = []
    for question in set_file.questions:
        before = question_good(baseline_by_id.get(question.id))
        after = question_good(candidate_by_id.get(question.id))
        change = "regressed" if before and not after else "improved" if after and not before else "same"
        questions.append({"question_id": question.id, "language": question.language,
                          "baseline_good": before, "candidate_good": after, "change": change})
        for bucket in ("all", question.language):
            if change == "regressed":
                buckets[bucket]["regressions"] += 1
            elif change == "improved":
                buckets[bucket]["improvements"] += 1
    for counts in buckets.values():
        counts["net"] = counts["regressions"] - counts["improvements"]
    return {"buckets": buckets, "questions": questions}


# ---------------------------------------------------------------------------
# The decision table
# ---------------------------------------------------------------------------


def latency_values(arm: _BoundArm, metric: str) -> list[int | None]:
    """One value per delivered row of the arm (``None`` when unmeasured)."""

    values: list[int | None] = []
    for question_id, row in arm.rows_by_qid.items():
        if not _delivered(row):
            continue
        latency = arm.latency_by_qid.get(question_id)
        values.append(getattr(latency, metric) if latency is not None else None)
    return values


def _arm_summary(arm: _BoundArm, knob: str) -> dict[str, Any]:
    return {
        "value": getattr(arm.config, knob),
        "verdict": arm.evaluation["verdict"],
        "metrics": arm.evaluation["metrics"],
        "latency": {metric: latency_values(arm, metric) for metric in LATENCY_FIELDS},
    }


def _measured_enough(values: Sequence[int | None]) -> bool:
    if not values:
        return False
    measured = sum(1 for value in values if value is not None)
    return Fraction(measured, len(values)) >= MIN_MEASURED_SHARE


def _p(values: Sequence[int | None], key: str) -> int | float | None:
    return summarize(list(values))[key]


def _gain_at_least(baseline_p50: int | float | None, candidate_p50: int | float | None, gain: float) -> bool:
    """``(b - c) / b >= gain``, in exact fractions; no gain is provable from a zero baseline."""

    if baseline_p50 is None or candidate_p50 is None or baseline_p50 <= 0:
        return False
    b, c = _fraction(baseline_p50), _fraction(candidate_p50)
    return (b - c) >= _fraction(gain) * b


def _truncation(metrics: Mapping[str, Any]) -> Fraction | None:
    measured = metrics["all"]["finish_reason_length"]
    if not measured["denominator"]:
        return None
    return Fraction(measured["numerator"], measured["denominator"])


def recommend(*, knob: str, baseline: Mapping[str, Any], candidate: Mapping[str, Any],
              paired: Mapping[str, Any], exercised: bool, thresholds: Thresholds) -> dict[str, Any]:
    """Apply the fixed decision table; the first matching row wins.

    ``baseline``/``candidate`` carry ``value`` (the arm's value of ``knob``),
    ``verdict``, ``metrics`` (``evaluate``'s) and ``latency`` (metric -> one
    value per delivered row).  No other measurement is read.
    """

    if knob not in KNOBS:
        raise ValueError("unknown knob")

    def decided(row: int, choice: str, reason: str, *, fallback: bool = False) -> dict[str, Any]:
        return {"decision_row": row, "fallback": fallback, "choice": choice, "reason_codes": [reason]}

    verdicts = (baseline["verdict"], candidate["verdict"])
    if any(verdict in {"incomplete", "partial"} for verdict in verdicts):
        return decided(1, "none", INSUFFICIENT_EVIDENCE)
    if verdicts == ("fail", "fail"):
        return decided(2, "none", BOTH_ARMS_FAILED_GATES)
    if candidate["verdict"] == "fail":
        return decided(3, "baseline", CANDIDATE_FAILED_GATES)
    if baseline["verdict"] == "fail":
        return decided(4, "candidate", BASELINE_FAILED_GATES)
    if not exercised:
        return decided(5, "none", KNOB_NOT_EXERCISED)
    limit = thresholds.max_net_regressions
    buckets = paired["buckets"]
    if buckets["all"]["net"] > limit or any(buckets[language]["net"] > limit for language in LANGUAGES):
        return decided(6, "baseline", QUALITY_REGRESSED)
    lower = candidate["value"] < baseline["value"]
    if knob == "rerank_candidates":
        needed = "rerank" if lower else "send_to_delivered"
    else:
        needed = "generation" if lower else "send_to_delivered"
    if not (_measured_enough(baseline["latency"][needed]) and _measured_enough(candidate["latency"][needed])):
        return decided(7, "none", LATENCY_UNMEASURED)
    slo = thresholds.slo_delivered_p95_ms
    if knob == "rerank_candidates":
        if lower:
            if _gain_at_least(_p(baseline["latency"]["rerank"], "p50"), _p(candidate["latency"]["rerank"], "p50"),
                              thresholds.min_latency_gain):
                return decided(8, "candidate", LATENCY_REDUCED_QUALITY_NONINFERIOR)
            return decided(8, "baseline", NO_MEASURED_BENEFIT, fallback=True)
        if -buckets["all"]["net"] < thresholds.min_net_improvements:
            return decided(9, "baseline", NO_QUALITY_GAIN, fallback=True)
        p95 = _p(candidate["latency"]["send_to_delivered"], "p95")
        if p95 is None or p95 > slo:
            return decided(9, "baseline", SLO_EXCEEDED, fallback=True)
        return decided(9, "candidate", QUALITY_IMPROVED_WITHIN_SLO)
    truncation_baseline = _truncation(baseline["metrics"])
    truncation_candidate = _truncation(candidate["metrics"])
    allowed = _fraction(thresholds.max_truncation_rate)
    if lower:
        if truncation_candidate is None or truncation_candidate > allowed:
            return decided(10, "baseline", TRUNCATION_EXCEEDED, fallback=True)
        if not _gain_at_least(_p(baseline["latency"]["generation"], "p50"),
                              _p(candidate["latency"]["generation"], "p50"), thresholds.min_latency_gain):
            return decided(10, "baseline", NO_MEASURED_BENEFIT, fallback=True)
        return decided(10, "candidate", LATENCY_REDUCED_TRUNCATION_ACCEPTABLE)
    if truncation_baseline is None or truncation_baseline <= allowed:
        return decided(11, "baseline", BASELINE_TRUNCATION_ACCEPTABLE, fallback=True)
    if truncation_candidate is None or not truncation_candidate < truncation_baseline:
        return decided(11, "baseline", NO_MEASURED_BENEFIT, fallback=True)
    p95 = _p(candidate["latency"]["send_to_delivered"], "p95")
    if p95 is None or p95 > slo:
        return decided(11, "baseline", SLO_EXCEEDED, fallback=True)
    return decided(11, "candidate", TRUNCATION_REDUCED_WITHIN_SLO)


def exit_code_for(recommendation: Mapping[str, Any]) -> int:
    """0 a recommendation (either arm), 1 both arms failed a gate, 3 the evidence cannot decide."""

    reasons = set(recommendation["reason_codes"])
    if reasons & UNDECIDED_REASONS:
        return 3
    if BOTH_ARMS_FAILED_GATES in reasons:
        return 1
    return 0


# ---------------------------------------------------------------------------
# Binding and the document
# ---------------------------------------------------------------------------


def _code_identity(arms: Mapping[str, ArmInput]) -> None:
    heads = [run.manifest.git_head for arm in arms.values() for run in arm.runs]
    if not heads or any(head is None or _HEX40.fullmatch(head) is None for head in heads):
        raise ComparisonRefused(("arms: arm_code_unknown",))
    if len(set(heads)) != 1:
        raise ComparisonRefused(("arms: arm_code_differs",))


def _bind_arm(name: str, arm: ArmInput, loaded_set: LoadedEvaluationSet, index: ShardsIndex) -> _BoundArm:
    if len(arm.latency) != len(arm.runs):
        raise ComparisonRefused((f"arm[{name}] latency-report: latency_not_the_runs_questions",))
    try:
        bound = bind_runs(loaded_set, index, list(arm.runs))
    except RunRefused as error:
        raise ComparisonRefused(tuple(f"arm[{name}] {reason}" for reason in error.reasons)) from None
    latency_by_qid: dict[str, LatencyRow] = {}
    for position, (run, rows) in enumerate(zip(arm.runs, arm.latency, strict=True)):
        run_ids = [row.question_id for row in run.rows]
        latency_ids = [row.question_id for row in rows]
        if len(set(latency_ids)) != len(latency_ids) or set(latency_ids) != set(run_ids):
            raise ComparisonRefused(
                (f"arm[{name}] run[{position}]: latency-report: questions: latency_not_the_runs_questions",)
            )
        latency_by_qid.update({row.question_id: row for row in rows})
    return _BoundArm(name=name, config=arm.config, runs=tuple(arm.runs), shard_by_run=dict(bound.shard_by_run),
                     rows_by_qid=dict(bound.rows_by_question_id), latency_by_qid=latency_by_qid)


def _git_head(value: str | None) -> str | None:
    return value if value is not None and _HEX40.fullmatch(value) is not None else None


def build_comparison(*, loaded_set: LoadedEvaluationSet, index: ShardsIndex, baseline: ArmInput,
                     candidate: ArmInput, thresholds: Thresholds | None = None) -> dict[str, Any]:
    """The ``answer-evaluation-comparison/1`` document, or ``ComparisonRefused``."""

    thresholds = thresholds or Thresholds()
    knob = changed_knob(baseline.config, candidate.config)
    inputs = {"baseline": baseline, "candidate": candidate}
    baseline_ids = {run.manifest.run_id for run in baseline.runs}
    candidate_ids = {run.manifest.run_id for run in candidate.runs}
    if baseline_ids & candidate_ids:
        raise ComparisonRefused(("arms: same_run_in_both_arms",))
    _code_identity(inputs)
    arms = {name: _bind_arm(name, arm, loaded_set, index) for name, arm in inputs.items()}
    evidence: dict[str, dict[str, Any]] = {}
    for name, arm in arms.items():
        found = knob_evidence(knob, arm.config, arm.rows_by_qid, arm.latency_by_qid)
        if found["contradicted"]:
            raise ComparisonRefused((f"arm[{name}]: arm_config_contradicted",))
        evidence[name] = found
        arm.evaluation.update(evaluate(
            loaded_set.file, arm.rows_by_qid, run_exit_codes=[run.manifest.exit_code for run in arm.runs],
        ))
    exercised = knob_exercised(knob, list(arms.values()))
    paired = paired_changes(loaded_set.file, arms["baseline"].evaluation["questions"],
                            arms["candidate"].evaluation["questions"])
    summaries = {name: _arm_summary(arm, knob) for name, arm in arms.items()}
    decision = recommend(knob=knob, baseline=summaries["baseline"], candidate=summaries["candidate"],
                         paired=paired, exercised=exercised, thresholds=thresholds)
    chose_candidate = decision["choice"] == "candidate"
    recommendation = {
        **decision,
        "environment_variable": KNOB_ENVIRONMENT[knob] if chose_candidate else None,
        "value": getattr(candidate.config, knob) if chose_candidate else None,
        "applies": APPLIES,
        "gpu_validation": GPU_VALIDATION,
        "requires_gpu_redeploy": candidate.config.max_new_tokens > GPU_SERVED_MAX_NEW_TOKENS,
    }
    dirty = any(run.manifest.git_dirty is True for arm in arms.values() for run in arm.runs)
    set_file = loaded_set.file
    return {
        "schema": COMPARISON_SCHEMA,
        "set": {"id": set_file.id, "sha256": loaded_set.sha256, "status": set_file.status,
                "version": set_file.version, "questions": len(set_file.questions)},
        "provisional": set_file.status == "seed" or dirty,
        "knob": knob,
        "thresholds": thresholds.as_dict(),
        "arms": {
            name: {
                "label": arm.config.label,
                "max_new_tokens": arm.config.max_new_tokens,
                "rerank_candidates": arm.config.rerank_candidates,
                "runs": [
                    {"run_id": run.manifest.run_id, "shard_id": arm.shard_by_run[run.manifest.run_id],
                     "git_head": _git_head(run.manifest.git_head), "git_dirty": run.manifest.git_dirty,
                     "exit_code": run.manifest.exit_code}
                    for run in arm.runs
                ],
                "verdict": arm.evaluation["verdict"],
                "gates": arm.evaluation["gates"],
                "metrics": arm.evaluation["metrics"],
                "latency": {metric: summarize(latency_values(arm, metric)) for metric in LATENCY_FIELDS},
                "knob_evidence": evidence[name],
            }
            for name, arm in arms.items()
        },
        "exercised": exercised,
        "paired": paired["buckets"],
        "questions": paired["questions"],
        "recommendation": recommendation,
    }


def comparison_exempt(set_file: EvaluationSet, *, shard_ids: Sequence[str] = ()) -> frozenset[str]:
    """What the comparison may carry beyond the text-free shapes; arm labels are not exempt."""

    return report_exempt(set_file, shard_ids=shard_ids) | COMPARISON_VOCABULARY
