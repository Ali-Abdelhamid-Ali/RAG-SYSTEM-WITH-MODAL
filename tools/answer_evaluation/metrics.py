"""The answer metrics and the MVP-2 gates.  Pure: no I/O, no clock, no network.

Every rate is ``{"numerator", "denominator", "rate"}`` and is computed for all
questions and per question language (``ar``, ``en``).  A rate with nothing to
measure is ``null``, never ``0`` -- the same rule as the simulation reports: a
zero would read as a measurement.

Terms.  *Delivered*: the row's ``job_status`` is ``delivered``.  *Cited*: at
least one cited label is a displayed source (``cited_labels`` and
``displayed_labels`` intersect).  A marker that names no displayed source -- a
fabricated ``[S9]`` -- proves nothing: an answer whose every citation is
fabricated showed the student no source, so it is *uncited*, and so is a row
whose ``cited_labels`` or ``displayed_labels`` is ``null`` (nothing proves a
valid citation).  ``declared_but_cited`` alone counts raw markers, valid or
not: a declaration that carries any marker is what it reports.  *Declared*: the
outcome is ``outside_sources`` -- the server's fixed "not from the sources"
declaration (M5.3) -- or the legacy ``no_context``, which is treated as a
declaration.  ``clarification`` is the deterministic, model-free request for a
missing reference: it is neither a violation nor a declaration, and it shows up
in ``behavior_match``.  An unknown or missing outcome on a delivered answer
without a citation is a violation, because nothing proves it was declared.

Gates (the MVP-2 lock in the plan, plus two about the evidence):

1. ``uncited_undeclared_zero``: no delivered answer is both uncited and undeclared.
2. ``displayed_sources_all_cited``: every displayed source was cited.
3. ``negative_declaration_rate`` (one gate per language): the share of
   delivered questions expected to be declared that were declared is at least
   the threshold (equality passes).  A language with no such question is
   unmeasured (``met: null``) and does not pass.
4. ``coverage_complete``: every question of the set was observed *and
   delivered*.  A row that exists but was not delivered (``job_status`` failed,
   ``uncertain`` or ``None`` -- a timeout, an exhausted envelope window, a
   skipped question) is not coverage: every answer gate above counts delivered
   answers only, so an undelivered question would otherwise vanish from every
   denominator and a run that delivered 2 answers of 100 could pass.
5. ``runs_exit_zero``: every scored run's manifest says ``exit_code == 0``.  A
   run that stopped early, failed a stage or could not confirm its teardown is
   not evidence of a complete answer set.  No run evidence is unmeasured.  A
   ``--strict-quality`` run that exited non-zero never reaches this gate: its
   exit code mixes failed expectations with harness failures, so binding
   refuses it (``runs.bind_runs``, ``strict_quality_run``).

Gates 4 and 5 never *fail* the answers; unmet, they make the verdict
``incomplete`` (or ``partial``).  ``verdict`` is ``fail`` when a measured answer
gate (1-3) failed; else ``pass`` only when every gate is met; else ``partial``
when ``allow_partial`` was given and the only unmet gate is coverage (every
answer gate measured and met on what was delivered); else ``incomplete``.
Neither ``partial`` nor ``incomplete`` is a pass.  A seed set always reports
``provisional: true``: its numbers are not a release gate until the reviewed set
from the ophthalmology books exists.
"""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Iterable, Mapping, Sequence

from tools.answer_evaluation.evalset import (
    BEHAVIORS,
    INDEX_SCHEMA,
    KINDS,
    LANGUAGES,
    EvaluationQuestion,
    EvaluationSet,
    Source,
)
from tools.student_simulation.reports import OUTCOME_VALUES, title_digest

OUTPUT_SCHEMA = "answer-evaluation/1"
OUTPUT_FILE = "answer-evaluation.json"
DEFAULT_MIN_NEGATIVE_DECLARATION_RATE = 0.80

#: Subsets of ``reports.OUTCOME_VALUES`` (itself pinned to ``AnswerOutcome``), named
#: by meaning, never a copy of the whole set: an outcome added later is *not*
#: silently allowed -- uncited, it counts as a violation until reviewed here.
DECLARED_OUTCOMES = frozenset({"outside_sources", "no_context"})
#: Outcomes that are not a violation without a citation: a declaration, or the
#: deterministic, model-free clarification request.
UNCITED_ALLOWED_OUTCOMES = DECLARED_OUTCOMES | {"clarification"}
BEHAVIOR_OUTCOMES: dict[str, frozenset[str]] = {
    "grounded_answer": frozenset({"model"}),
    "declare_outside_sources": DECLARED_OUTCOMES,
    "clarify": frozenset({"clarification"}),
}

METRIC_NAMES = (
    "delivered", "citation_validity", "displayed_cited_share", "negative_declaration", "over_declaration",
    "uncited_undeclared", "declared_but_cited", "finish_reason_length", "behavior_match", "answer_language_match",
    "expected_source_hit",
)
GATE_UNCITED = "uncited_undeclared_zero"
GATE_DISPLAYED = "displayed_sources_all_cited"
GATE_NEGATIVE = "negative_declaration_rate"
GATE_COVERAGE = "coverage_complete"
GATE_RUNS = "runs_exit_zero"
#: Gates about the evidence, not the answers: unmet, they make a verdict
#: ``incomplete``/``partial``, never ``fail``.
EVIDENCE_GATES = frozenset({GATE_COVERAGE, GATE_RUNS})
VERDICTS = ("pass", "fail", "partial", "incomplete")
BUCKETS = ("all", *LANGUAGES)

#: Closed values the output carries; exempt from the question-word rule of the
#: text-free writer (``in_source`` must stay writable when a question says "source").
VOCABULARY = frozenset({
    OUTPUT_SCHEMA, INDEX_SCHEMA, *KINDS, *BEHAVIORS, *LANGUAGES, *VERDICTS, *BUCKETS,
    GATE_UNCITED, GATE_DISPLAYED, GATE_NEGATIVE, GATE_COVERAGE, GATE_RUNS, *METRIC_NAMES,
    "seed", "reviewed", "unknown",
})


def ratio(numerator: int, denominator: int) -> dict[str, Any]:
    return {"numerator": numerator, "denominator": denominator,
            "rate": round(numerator / denominator, 4) if denominator else None}


def _delivered(row: Mapping[str, Any] | None) -> bool:
    return row is not None and row.get("job_status") == "delivered"


def _cites_any(row: Mapping[str, Any]) -> bool:
    """The answer carries at least one citation marker, valid or not."""

    return bool(row.get("cited_labels"))


def _cited(row: Mapping[str, Any]) -> bool:
    """At least one cited label is a displayed source; a marker naming no displayed source proves nothing."""

    cited = row.get("cited_labels")
    displayed = row.get("displayed_labels")
    if not cited or displayed is None:
        return False
    return bool(set(cited) & set(displayed))


def _declared(row: Mapping[str, Any]) -> bool:
    return row.get("outcome") in DECLARED_OUTCOMES


def citation_valid(row: Mapping[str, Any]) -> bool:
    """Cited, every cited label displayed, every displayed label cited, citations available."""

    return (
        _cited(row)
        and row.get("cited_not_displayed") == []
        and row.get("displayed_not_cited") == []
        and row.get("citations_state") == "available"
    )


def uncited_undeclared(row: Mapping[str, Any]) -> bool:
    """A delivered answer with no valid citation whose outcome does not declare (or clarify) that.

    Valid means displayed: an answer whose only markers name no displayed source
    (``cited_not_displayed`` non-empty, ``displayed_labels`` empty) is uncited.
    """

    return row.get("outcome") not in UNCITED_ALLOWED_OUTCOMES and not _cited(row)


def behavior_matches(question: EvaluationQuestion, row: Mapping[str, Any]) -> bool:
    return row.get("outcome") in BEHAVIOR_OUTCOMES[question.expected_behavior]


def expected_digests(question: EvaluationQuestion, sources: Mapping[str, Source]) -> frozenset[str] | None:
    """Title digests of the question's verified expected sources; ``None`` when none is verified."""

    if question.expected_sources is None:
        return None
    digests = {
        title_digest(title)
        for expected in question.expected_sources
        if sources[expected.source].titles_verified
        for title in sources[expected.source].titles
    }
    return frozenset(digests) or None


def source_hit(question: EvaluationQuestion, row: Mapping[str, Any] | None,
               sources: Mapping[str, Source]) -> bool | None:
    """Whether a displayed source is one the question expected; ``None`` when it cannot be measured."""

    if not _delivered(row) or row.get("outcome") != "model":
        return None
    digests = expected_digests(question, sources)
    displayed = row.get("displayed_title_sha256")
    if digests is None or displayed is None:
        return None
    return any(item in digests for item in displayed)


def _bucket_metrics(questions: Sequence[EvaluationQuestion], rows: Mapping[str, Mapping[str, Any]],
                    sources: Mapping[str, Source]) -> dict[str, dict[str, Any]]:
    observed = [(question, rows[question.id]) for question in questions if question.id in rows]
    delivered = [(question, row) for question, row in observed if _delivered(row)]
    model = [(question, row) for question, row in delivered if row.get("outcome") == "model"]
    negative = [(question, row) for question, row in delivered if question.expected_behavior == "declare_outside_sources"]
    grounded = [(question, row) for question, row in delivered if question.expected_behavior == "grounded_answer"]
    declared = [(question, row) for question, row in delivered if _declared(row)]
    with_language = [(question, row) for question, row in delivered if row.get("answer_language") is not None]
    hits = [source_hit(question, row, sources) for question, row in model]
    hits = [hit for hit in hits if hit is not None]
    displayed_total = sum(len(row.get("displayed_labels") or ()) for _question, row in delivered)
    displayed_cited = sum(
        len(set(row.get("displayed_labels") or ()) & set(row.get("cited_labels") or ())) for _question, row in delivered
    )
    return {
        "delivered": ratio(len(delivered), len(observed)),
        "citation_validity": ratio(sum(1 for _q, row in model if citation_valid(row)), len(model)),
        "displayed_cited_share": ratio(displayed_cited, displayed_total),
        "negative_declaration": ratio(sum(1 for _q, row in negative if _declared(row)), len(negative)),
        "over_declaration": ratio(sum(1 for _q, row in grounded if _declared(row)), len(grounded)),
        "uncited_undeclared": ratio(sum(1 for _q, row in delivered if uncited_undeclared(row)), len(delivered)),
        "declared_but_cited": ratio(sum(1 for _q, row in declared if _cites_any(row)), len(declared)),
        "finish_reason_length": ratio(sum(1 for _q, row in delivered if row.get("finish_reason") == "length"),
                                      len(delivered)),
        "behavior_match": ratio(sum(1 for question, row in delivered if behavior_matches(question, row)),
                                len(delivered)),
        "answer_language_match": ratio(
            sum(1 for question, row in with_language if row.get("answer_language") == question.language),
            len(with_language),
        ),
        "expected_source_hit": ratio(sum(1 for hit in hits if hit), len(hits)),
    }


def _question_row(question: EvaluationQuestion, row: Mapping[str, Any] | None,
                  sources: Mapping[str, Source]) -> dict[str, Any]:
    delivered = _delivered(row)
    outcome = None if row is None or row.get("outcome") is None else (
        row["outcome"] if row["outcome"] in OUTCOME_VALUES else "unknown"
    )
    return {
        "question_id": question.id,
        "language": question.language,
        "kind": question.kind,
        "expected_behavior": question.expected_behavior,
        "observed": row is not None,
        "delivered": delivered if row is not None else None,
        "outcome": outcome,
        "behavior_match": behavior_matches(question, row) if delivered else None,
        "citation_valid": citation_valid(row) if delivered and row.get("outcome") == "model" else None,
        "uncited_undeclared": uncited_undeclared(row) if delivered else None,
        "finish_length": (row.get("finish_reason") == "length") if delivered else None,
        "source_hit": source_hit(question, row, sources),
    }


def _gate(name: str, threshold: Any, observed: Any, met: bool | None, **extra: Any) -> dict[str, Any]:
    return {"name": name, **extra, "threshold": threshold, "observed": observed, "met": met}


def evaluate(
    set_file: EvaluationSet,
    rows_by_question_id: Mapping[str, Mapping[str, Any]],
    *,
    run_exit_codes: Sequence[int] = (),
    min_negative_declaration_rate: float = DEFAULT_MIN_NEGATIVE_DECLARATION_RATE,
    allow_partial: bool = False,
) -> dict[str, Any]:
    """Metrics per language, the gates and a verdict for one set and its bound rows.

    ``run_exit_codes`` are the ``exit_code`` of every run the rows came from;
    none (the default) leaves ``runs_exit_zero`` unmeasured, so rows scored
    without their runs can never pass.
    """

    if not 0 < min_negative_declaration_rate <= 1:
        raise ValueError("min_negative_declaration_rate must be in (0, 1]")
    questions = set_file.questions
    known = {question.id for question in questions}
    rows = {question_id: row for question_id, row in rows_by_question_id.items() if question_id in known}
    sources = set_file.sources_by_id
    metrics = {
        bucket: _bucket_metrics(
            [question for question in questions if bucket == "all" or question.language == bucket], rows, sources,
        )
        for bucket in BUCKETS
    }
    delivered_rows = [rows[question.id] for question in questions if _delivered(rows.get(question.id))]
    missing = [question.id for question in questions if question.id not in rows]
    not_delivered = [question.id for question in questions
                     if question.id in rows and not _delivered(rows[question.id])]
    coverage = {
        "expected": len(questions),
        "observed": len(rows),
        "delivered": len(delivered_rows),
        "missing": missing,
        "not_delivered": not_delivered,
        # Observed is not enough: an undelivered row is in no answer gate's denominator.
        "complete": not missing and not not_delivered,
    }

    uncited = metrics["all"]["uncited_undeclared"]
    gates = [_gate(GATE_UNCITED, 0, uncited["numerator"],
                   None if uncited["denominator"] == 0 else uncited["numerator"] == 0)]
    unknown_display = sum(1 for row in delivered_rows if row.get("displayed_not_cited") is None)
    displayed_not_cited = sum(len(row.get("displayed_not_cited") or ()) for row in delivered_rows)
    gates.append(_gate(
        GATE_DISPLAYED, 0, displayed_not_cited,
        None if not delivered_rows or unknown_display else displayed_not_cited == 0,
        unmeasured_rows=unknown_display,
    ))
    threshold = Fraction(str(min_negative_declaration_rate))
    for language in LANGUAGES:
        negative = metrics[language]["negative_declaration"]
        met = (None if negative["denominator"] == 0
               else Fraction(negative["numerator"], negative["denominator"]) >= threshold)
        gates.append(_gate(GATE_NEGATIVE, min_negative_declaration_rate, negative["rate"], met, language=language))
    gates.append(_gate(GATE_COVERAGE, coverage["expected"], coverage["delivered"], coverage["complete"]))
    failed_runs = sum(1 for code in run_exit_codes if code != 0)
    gates.append(_gate(GATE_RUNS, 0, failed_runs, None if not run_exit_codes else failed_runs == 0,
                       runs=len(run_exit_codes)))

    answer_gates = [gate for gate in gates if gate["name"] not in EVIDENCE_GATES]
    if any(gate["met"] is False for gate in answer_gates):
        verdict = "fail"
    elif all(gate["met"] is True for gate in gates):
        verdict = "pass"
    elif allow_partial and all(gate["met"] is True for gate in gates if gate["name"] != GATE_COVERAGE):
        verdict = "partial"
    else:
        verdict = "incomplete"

    sampled = [question for question in questions if question.medical_review.sample]
    return {
        "coverage": coverage,
        "allow_partial": allow_partial,
        "metrics": metrics,
        "gates": gates,
        "verdict": verdict,
        "provisional": set_file.status == "seed",
        "medical_review": {
            "sampled": len(sampled),
            **{status: sum(1 for question in sampled if question.medical_review.status == status)
               for status in ("pending", "approved", "rejected")},
        },
        "questions": [_question_row(question, rows.get(question.id), sources) for question in questions],
    }


def build_report(
    *,
    set_file: EvaluationSet,
    set_sha256: str,
    runs: Iterable[Mapping[str, Any]],
    evaluation: Mapping[str, Any],
) -> dict[str, Any]:
    """The ``answer-evaluation/1`` document: the set, the runs scored and the evaluation."""

    return {
        "schema": OUTPUT_SCHEMA,
        "set": {"id": set_file.id, "sha256": set_sha256, "status": set_file.status, "version": set_file.version,
                "questions": len(set_file.questions)},
        "runs": [dict(run) for run in runs],
        **dict(evaluation),
    }


def report_exempt(set_file: EvaluationSet, *, shard_ids: Iterable[str] = ()) -> frozenset[str]:
    """Identifiers and closed values the evaluator's output may carry."""

    return frozenset({
        *VOCABULARY, set_file.id, *shard_ids,
        *(question.id for question in set_file.questions),
    })
