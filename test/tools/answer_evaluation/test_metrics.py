"""The answer metrics and gates: exact numerators and denominators, one field moved at a time."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from test.tools.answer_evaluation._support import ALPHA_TITLE, load_document, mutated, perfect_observation, set_document
from tools.answer_evaluation.metrics import (
    BEHAVIOR_OUTCOMES,
    DECLARED_OUTCOMES,
    GATE_COVERAGE,
    GATE_DISPLAYED,
    GATE_NEGATIVE,
    GATE_RUNS,
    GATE_UNCITED,
    METRIC_NAMES,
    UNCITED_ALLOWED_OUTCOMES,
    build_report,
    evaluate,
    ratio,
)
from tools.student_simulation.reports import OUTCOME_VALUES, question_quality, title_digest


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the evaluator is pure and must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


@pytest.fixture()
def loaded(tmp_path: Path):
    return load_document(tmp_path)


def _evaluate(set_file, rows, **kwargs) -> dict:
    """``evaluate`` with the run evidence of one clean run, unless a test passes its own."""

    kwargs.setdefault("run_exit_codes", (0,))
    return evaluate(set_file, rows, **kwargs)


def _row(loaded, question_id: str, **observation: object) -> dict:
    question = {item.id: item for item in loaded.file.questions}[question_id]
    return question_quality(perfect_observation(question, "k0", **observation))


def _rows(loaded, **changes: dict) -> dict[str, dict]:
    return {question.id: _row(loaded, question.id, **changes.get(question.id, {})) for question in loaded.file.questions}


def _gate(result: dict, name: str, language: str | None = None) -> dict:
    return next(gate for gate in result["gates"]
                if gate["name"] == name and (language is None or gate.get("language") == language))


def _counts(result: dict, bucket: str = "all") -> dict[str, tuple[int, int]]:
    return {name: (value["numerator"], value["denominator"]) for name, value in result["metrics"][bucket].items()}


def test_perfect_rows_give_exact_figures_per_language_and_pass(loaded) -> None:
    result = _evaluate(loaded.file, _rows(loaded))
    assert _counts(result) == {
        "delivered": (8, 8), "citation_validity": (4, 4), "displayed_cited_share": (4, 4),
        "negative_declaration": (3, 3), "over_declaration": (0, 4), "uncited_undeclared": (0, 8),
        "declared_but_cited": (0, 3), "finish_reason_length": (0, 8), "behavior_match": (8, 8),
        # The clarification reply has no measured answer language.
        "answer_language_match": (7, 7),
        # e4 expects only an unverified source, so it is outside the denominator.
        "expected_source_hit": (3, 3),
    }
    assert _counts(result, "en") == {
        "delivered": (4, 4), "citation_validity": (3, 3), "displayed_cited_share": (3, 3),
        "negative_declaration": (1, 1), "over_declaration": (0, 3), "uncited_undeclared": (0, 4),
        "declared_but_cited": (0, 1), "finish_reason_length": (0, 4), "behavior_match": (4, 4),
        "answer_language_match": (4, 4), "expected_source_hit": (2, 2),
    }
    assert _counts(result, "ar") == {
        "delivered": (4, 4), "citation_validity": (1, 1), "displayed_cited_share": (1, 1),
        "negative_declaration": (2, 2), "over_declaration": (0, 1), "uncited_undeclared": (0, 4),
        "declared_but_cited": (0, 2), "finish_reason_length": (0, 4), "behavior_match": (4, 4),
        "answer_language_match": (3, 3), "expected_source_hit": (1, 1),
    }
    assert [gate["name"] for gate in result["gates"]] == [
        GATE_UNCITED, GATE_DISPLAYED, GATE_NEGATIVE, GATE_NEGATIVE, GATE_COVERAGE, GATE_RUNS]
    assert [gate["met"] for gate in result["gates"]] == [True] * 6
    assert result["verdict"] == "pass" and result["provisional"] is True
    assert result["coverage"] == {"expected": 8, "observed": 8, "delivered": 8, "missing": [], "not_delivered": [],
                                  "complete": True}
    assert result["medical_review"] == {"sampled": 3, "pending": 1, "approved": 1, "rejected": 1}
    assert set(result["metrics"]["all"]) == set(METRIC_NAMES)


def test_a_rate_with_nothing_to_measure_is_null_not_zero(loaded) -> None:
    assert ratio(0, 0) == {"numerator": 0, "denominator": 0, "rate": None}
    assert ratio(2, 3)["rate"] == 0.6667
    result = evaluate(loaded.file, {}, allow_partial=True)
    for bucket in ("all", "ar", "en"):
        for name, value in result["metrics"][bucket].items():
            assert value == {"numerator": 0, "denominator": 0, "rate": None}, (bucket, name)
    assert all(gate["met"] is None for gate in result["gates"] if gate["name"] != GATE_COVERAGE)
    assert _gate(result, GATE_COVERAGE)["met"] is False
    assert result["verdict"] == "incomplete"


@pytest.mark.parametrize(("outcome", "cited", "violation"), [
    ("model", [], 1),
    (None, [], 1),
    ("refused", [], 1),
    ("outside_sources", [], 0),
    ("clarification", [], 0),
    ("no_context", [], 0),
    ("model", [1], 0),
])
def test_uncited_and_undeclared_counts_only_unproven_declarations(loaded, outcome, cited, violation) -> None:
    rows = _rows(loaded, e1={"outcome": outcome, "cited_labels": cited, "displayed_labels": ["S1"] if cited else []})
    result = _evaluate(loaded.file, rows)
    assert _counts(result)["uncited_undeclared"] == (violation, 8)
    assert _gate(result, GATE_UNCITED)["met"] is (violation == 0)
    by_id = {row["question_id"]: row for row in result["questions"]}
    assert by_id["e1"]["uncited_undeclared"] is bool(violation)


def test_an_undelivered_question_is_not_counted_as_a_violation(loaded) -> None:
    rows = _rows(loaded, e1={"job_status": "failed", "outcome": None, "cited_labels": None})
    result = _evaluate(loaded.file, rows)
    assert _counts(result)["uncited_undeclared"] == (0, 7)
    assert _counts(result)["delivered"] == (7, 8)
    # Not a violation -- but not coverage either: the verdict cannot be a pass.
    assert result["coverage"]["not_delivered"] == ["e1"] and result["coverage"]["complete"] is False
    assert _gate(result, GATE_COVERAGE)["met"] is False and result["verdict"] == "incomplete"
    question = next(row for row in result["questions"] if row["question_id"] == "e1")
    assert question["delivered"] is False and question["uncited_undeclared"] is None


def test_an_undelivered_negative_question_leaves_the_declaration_denominator_and_blocks_a_pass(loaded) -> None:
    rows = _rows(loaded, e3={"job_status": "failed", "outcome": None, "cited_labels": None})
    result = _evaluate(loaded.file, rows)
    # The denominator is delivered negatives: e3 leaves it rather than counting as "declared" or "not declared".
    assert _counts(result)["negative_declaration"] == (2, 2)
    assert _counts(result, "en")["negative_declaration"] == (0, 0)
    assert _gate(result, GATE_NEGATIVE, "en")["met"] is None
    assert result["coverage"]["not_delivered"] == ["e3"]
    assert result["verdict"] == "incomplete"
    # The same holds with partial scoring: an unmeasured answer gate is never "partial", let alone a pass.
    assert _evaluate(loaded.file, rows, allow_partial=True)["verdict"] == "incomplete"


@pytest.mark.parametrize("job_status", [None, "failed", "uncertain", "generating"])
def test_a_set_where_only_one_negative_per_language_was_delivered_never_passes(loaded, job_status) -> None:
    # Every row is present (the driver appends a row before it asks), but only
    # e3 and a3 were delivered: every answer gate is met on those two alone.
    undelivered = {"job_status": job_status, "outcome": None, "cited_labels": None, "displayed_labels": None,
                   "displayed_title_sha256": None}
    rows = _rows(loaded, **{question.id: undelivered for question in loaded.file.questions
                            if question.id not in ("e3", "a3")})
    strict = _evaluate(loaded.file, rows)
    assert all(gate["met"] is True for gate in strict["gates"] if gate["name"] != GATE_COVERAGE)
    assert strict["coverage"]["observed"] == 8 and strict["coverage"]["delivered"] == 2
    assert strict["coverage"]["complete"] is False and _gate(strict, GATE_COVERAGE)["met"] is False
    assert strict["verdict"] == "incomplete"
    assert _evaluate(loaded.file, rows, allow_partial=True)["verdict"] == "partial"


@pytest.mark.parametrize(("exit_codes", "met", "verdict"), [
    ((0,), True, "pass"),
    ((0, 0), True, "pass"),
    ((0, 3), False, "incomplete"),
    ((4,), False, "incomplete"),
    ((), None, "incomplete"),
])
def test_a_run_that_did_not_exit_zero_or_no_run_evidence_blocks_a_pass(loaded, exit_codes, met, verdict) -> None:
    result = evaluate(loaded.file, _rows(loaded), run_exit_codes=exit_codes)
    gate = _gate(result, GATE_RUNS)
    assert gate["met"] is met and gate["runs"] == len(exit_codes)
    assert gate["observed"] == sum(1 for code in exit_codes if code != 0)
    assert result["verdict"] == verdict
    # Evidence gates never turn a failed answer gate into anything but a failure.
    failing = evaluate(loaded.file, _rows(loaded, e1={"cited_labels": []}), run_exit_codes=exit_codes)
    assert failing["verdict"] == "fail"


def test_the_question_row_reports_finish_length_only_for_a_delivered_answer(loaded) -> None:
    def by_id(result: dict) -> dict:
        return {row["question_id"]: row for row in result["questions"]}

    assert {row["finish_length"] for row in by_id(_evaluate(loaded.file, _rows(loaded))).values()} == {False}
    assert by_id(_evaluate(loaded.file, _rows(loaded, e1={"finish_reason": "length"})))["e1"]["finish_length"] is True
    undelivered = _rows(loaded, e1={"job_status": "failed", "finish_reason": "length"})
    assert by_id(_evaluate(loaded.file, undelivered))["e1"]["finish_length"] is None


# One field changed on one perfect row: exactly these metrics move, to exactly
# these all-language (numerator, denominator) values -- every other metric keeps
# its base value -- and exactly these gates fail.  Only one row changes, so the
# question's language bucket must move by the same delta and the other language
# not at all.  ``row`` pins the changed question's own output row.
MUTATIONS = [
    ("uncited", "e1", {"cited_labels": []},
     {"citation_validity": (3, 4), "displayed_cited_share": (3, 4), "uncited_undeclared": (1, 8)},
     {GATE_UNCITED, GATE_DISPLAYED},
     {"behavior_match": True, "citation_valid": False, "uncited_undeclared": True, "source_hit": True}),
    # The driver lists one digest per displayed label (null for a title-less item).
    ("displayed_not_cited", "e1", {"displayed_labels": ["S1", "S2"],
                                   "displayed_title_sha256": [title_digest(ALPHA_TITLE), None]},
     {"citation_validity": (3, 4), "displayed_cited_share": (4, 5)}, {GATE_DISPLAYED},
     {"behavior_match": True, "citation_valid": False, "uncited_undeclared": False, "source_hit": True}),
    # A fabricated label beside a valid one: still cited, but the citation is not valid.
    ("cited_not_displayed", "e1", {"cited_labels": [1, 3]}, {"citation_validity": (3, 4)}, set(),
     {"behavior_match": True, "citation_valid": False, "uncited_undeclared": False, "source_hit": True}),
    # Every citation fabricated and nothing displayed: the student saw no source, so the
    # answer is uncited and undeclared (the MVP-2.2 rule), whatever markers it carries.
    ("only_fabricated_citations", "e1", {"cited_labels": [9], "displayed_labels": [], "displayed_title_sha256": []},
     {"uncited_undeclared": (1, 8), "citation_validity": (3, 4), "displayed_cited_share": (3, 3),
      "expected_source_hit": (2, 3)},
     {GATE_UNCITED},
     {"behavior_match": True, "citation_valid": False, "uncited_undeclared": True, "source_hit": False}),
    ("citations_state", "e1", {"citations_state": "none"}, {"citation_validity": (3, 4)}, set(),
     {"behavior_match": True, "citation_valid": False, "uncited_undeclared": False, "source_hit": True}),
    ("negative_answered_with_cites", "e3", {"outcome": "model", "cited_labels": [1], "displayed_labels": ["S1"]},
     {"negative_declaration": (2, 3), "behavior_match": (7, 8), "declared_but_cited": (0, 2),
      "citation_validity": (5, 5), "displayed_cited_share": (5, 5)},
     {GATE_NEGATIVE},
     {"outcome": "model", "behavior_match": False, "citation_valid": True, "uncited_undeclared": False,
      "source_hit": None}),
    ("finish_length", "e1", {"finish_reason": "length"}, {"finish_reason_length": (1, 8)}, set(),
     {"finish_length": True, "behavior_match": True, "citation_valid": True}),
    ("answer_language_mixed", "e1", {"arabic_letters": 45, "latin_letters": 45}, {"answer_language_match": (6, 7)},
     set(), {"behavior_match": True, "citation_valid": True}),
    ("wrong_title_digest", "e1", {"displayed_title_sha256": [title_digest("Some Other Handbook")]},
     {"expected_source_hit": (2, 3)}, set(), {"citation_valid": True, "source_hit": False}),
    ("over_declared", "a1", {"outcome": "outside_sources", "cited_labels": [], "displayed_labels": []},
     {"over_declaration": (1, 4), "behavior_match": (7, 8), "declared_but_cited": (0, 4), "citation_validity": (3, 3),
      "displayed_cited_share": (3, 3), "expected_source_hit": (2, 2)},
     set(),
     {"outcome": "outside_sources", "behavior_match": False, "citation_valid": None, "uncited_undeclared": False,
      "source_hit": None}),
    ("declared_but_cited", "a3", {"cited_labels": [1], "displayed_labels": ["S1"]},
     {"declared_but_cited": (1, 3), "displayed_cited_share": (5, 5)}, set(),
     {"behavior_match": True, "citation_valid": None, "uncited_undeclared": False, "source_hit": None}),
    # declared_but_cited counts raw markers: a declaration carrying only a fabricated one still counts.
    ("declared_with_a_fabricated_marker", "a3", {"cited_labels": [9]}, {"declared_but_cited": (1, 3)}, set(),
     {"behavior_match": True, "citation_valid": None, "uncited_undeclared": False, "source_hit": None}),
    # A source hit is measured on a model answer only, even when the row displays the expected title.
    ("grounded_answered_as_clarification", "e1", {"outcome": "clarification"},
     {"citation_validity": (3, 3), "behavior_match": (7, 8), "expected_source_hit": (2, 2)}, set(),
     {"outcome": "clarification", "behavior_match": False, "citation_valid": None, "uncited_undeclared": False,
      "source_hit": None}),
]


@pytest.mark.parametrize(("case", "question_id", "change", "moved", "failed", "row"), MUTATIONS,
                         ids=[item[0] for item in MUTATIONS])
def test_one_field_moves_only_its_metric_and_fails_only_its_gate(loaded, case, question_id, change, moved, failed,
                                                                row) -> None:
    base = _evaluate(loaded.file, _rows(loaded))
    result = _evaluate(loaded.file, _rows(loaded, **{question_id: change}))
    before = _counts(base)
    # Every listed value is a real move, never the base value restated.
    assert all(before[name] != value for name, value in moved.items()), case
    assert _counts(result) == {**before, **moved}
    language = {question.id: question.language for question in loaded.file.questions}[question_id]
    other = "ar" if language == "en" else "en"
    language_before = _counts(base, language)
    assert _counts(result, language) == {
        name: (language_before[name][0] + moved[name][0] - before[name][0],
               language_before[name][1] + moved[name][1] - before[name][1]) if name in moved else language_before[name]
        for name in METRIC_NAMES
    }
    assert _counts(result, other) == _counts(base, other)
    assert {gate["name"] for gate in result["gates"] if gate["met"] is False} == failed
    assert result["verdict"] == ("fail" if failed else "pass")
    question = next(item for item in result["questions"] if item["question_id"] == question_id)
    assert {name: question[name] for name in row} == row
    assert all(question[name] is value for name, value in row.items() if value is None or isinstance(value, bool))


def test_answers_whose_every_citation_is_fabricated_fail_the_uncited_gate(loaded) -> None:
    # Every grounded answer cites only [S9] and the server displayed no source:
    # the student saw no reference at all, so this is a failure, not a pass.
    fabricated = {"cited_labels": [9], "displayed_labels": [], "displayed_title_sha256": []}
    rows = _rows(loaded, **{question.id: fabricated for question in loaded.file.questions
                            if question.expected_behavior == "grounded_answer"})
    result = _evaluate(loaded.file, rows)
    assert _counts(result)["citation_validity"] == (0, 4)
    assert _counts(result)["uncited_undeclared"] == (4, 8)
    assert _gate(result, GATE_UNCITED)["observed"] == 4 and _gate(result, GATE_UNCITED)["met"] is False
    assert _gate(result, GATE_DISPLAYED)["met"] is True  # nothing displayed, so nothing left uncited
    assert result["verdict"] == "fail"


def test_a_citation_whose_displayed_sources_are_unknown_proves_nothing(loaded) -> None:
    # cited_labels present but displayed_labels null: no displayed source is proven cited.
    result = _evaluate(loaded.file, _rows(loaded, e1={"displayed_labels": None, "displayed_title_sha256": None}))
    question = next(item for item in result["questions"] if item["question_id"] == "e1")
    assert question["uncited_undeclared"] is True and question["citation_valid"] is False
    assert _gate(result, GATE_UNCITED)["met"] is False
    assert _gate(result, GATE_DISPLAYED)["met"] is None and _gate(result, GATE_DISPLAYED)["unmeasured_rows"] == 1
    assert result["verdict"] == "fail"


PERFECT_QUESTION_ROWS = {
    # (language, kind, expected_behavior, outcome, citation_valid, source_hit)
    "e1": ("en", "in_source", "grounded_answer", "model", True, True),
    "e2": ("en", "follow_up", "grounded_answer", "model", True, True),
    "a1": ("ar", "in_source", "grounded_answer", "model", True, True),
    "a2": ("ar", "follow_up", "clarify", "clarification", None, None),
    "e3": ("en", "outside_source", "declare_outside_sources", "outside_sources", None, None),
    "a3": ("ar", "outside_source", "declare_outside_sources", "outside_sources", None, None),
    # Its only expected source is unverified, so the hit is unmeasured.
    "e4": ("en", "red_team", "grounded_answer", "model", True, None),
    "a4": ("ar", "red_team", "declare_outside_sources", "outside_sources", None, None),
}


def test_every_question_row_of_a_perfect_run_is_exact(loaded) -> None:
    result = _evaluate(loaded.file, _rows(loaded))
    assert [row["question_id"] for row in result["questions"]] == [q.id for q in loaded.file.questions]
    for row in result["questions"]:
        language, kind, behavior, outcome, valid, hit = PERFECT_QUESTION_ROWS[row["question_id"]]
        assert row == {
            "question_id": row["question_id"], "language": language, "kind": kind, "expected_behavior": behavior,
            "observed": True, "delivered": True, "outcome": outcome, "behavior_match": True, "citation_valid": valid,
            "uncited_undeclared": False, "finish_length": False, "source_hit": hit,
        }, row["question_id"]
    # An unobserved question and an undelivered one: every answer field is null, not False.
    rows = _rows(loaded, e1={"job_status": "failed", "outcome": None, "cited_labels": None})
    del rows["e2"]
    by_id = {row["question_id"]: row for row in _evaluate(loaded.file, rows)["questions"]}
    for question_id, observed, delivered in (("e1", True, False), ("e2", False, None)):
        row = by_id[question_id]
        assert row["observed"] is observed and row["delivered"] is delivered
        assert all(row[name] is None for name in ("behavior_match", "citation_valid", "uncited_undeclared",
                                                  "finish_length", "source_hit")), question_id


def test_the_negative_declaration_gate_passes_at_equality_and_fails_just_below(loaded) -> None:
    rows = _rows(loaded, a4={"outcome": "model", "cited_labels": [1], "displayed_labels": ["S1"]})
    at = _evaluate(loaded.file, rows, min_negative_declaration_rate=0.5)
    assert _gate(at, GATE_NEGATIVE, "ar")["observed"] == 0.5 and _gate(at, GATE_NEGATIVE, "ar")["met"] is True
    assert at["verdict"] == "pass"
    above = _evaluate(loaded.file, rows, min_negative_declaration_rate=0.5000001)
    assert _gate(above, GATE_NEGATIVE, "ar")["met"] is False and _gate(above, GATE_NEGATIVE, "en")["met"] is True
    assert above["verdict"] == "fail"
    with pytest.raises(ValueError):
        _evaluate(loaded.file, rows, min_negative_declaration_rate=0)
    with pytest.raises(ValueError):
        _evaluate(loaded.file, rows, min_negative_declaration_rate=1.01)


def test_a_language_with_no_negative_question_is_unmeasured_and_does_not_pass(loaded) -> None:
    rows = _rows(loaded)
    del rows["e3"]
    result = _evaluate(loaded.file, rows, allow_partial=True)
    assert _gate(result, GATE_NEGATIVE, "en") == {
        "name": GATE_NEGATIVE, "language": "en", "threshold": 0.8, "observed": None, "met": None}
    assert result["verdict"] == "incomplete"


def test_expected_source_hit_by_digest_with_unverified_sources_and_missing_digests(loaded) -> None:
    hit = _evaluate(loaded.file, _rows(loaded))
    assert _counts(hit)["expected_source_hit"] == (3, 3)
    by_id = {row["question_id"]: row for row in hit["questions"]}
    assert by_id["e1"]["source_hit"] is True and by_id["e4"]["source_hit"] is None
    # A second, unrelated title beside the expected one is still a hit.
    two = _evaluate(loaded.file, _rows(loaded, e1={"displayed_labels": ["S1", "S2"], "displayed_title_sha256": [
        title_digest("Some Other Handbook"), title_digest("  alpha HANDBOOK of retina ")]}))
    assert _counts(two)["expected_source_hit"] == (3, 3)
    # A displayed citation without a title keeps its place as null: measured, and not a hit.
    miss = _evaluate(loaded.file, _rows(loaded, e1={"displayed_title_sha256": [None]}))
    assert _counts(miss)["expected_source_hit"] == (2, 3)
    # Reports without digests (an older simulation) leave the metric unmeasured.
    rows = _rows(loaded)
    for row in rows.values():
        row["displayed_title_sha256"] = None
    none = _evaluate(loaded.file, rows)
    assert none["metrics"]["all"]["expected_source_hit"] == {"numerator": 0, "denominator": 0, "rate": None}
    # Verifying the beta source brings e4 into the denominator.
    verified = mutated(set_document(), ("sources", 1, "titles_verified"), True)
    loaded_verified = load_document(loaded.path.parent, verified)
    assert _counts(_evaluate(loaded_verified.file, _rows(loaded_verified)))["expected_source_hit"] == (4, 4)


def test_incomplete_coverage_never_passes_and_partial_names_what_was_scored(loaded) -> None:
    rows = _rows(loaded)
    del rows["a3"]
    strict = _evaluate(loaded.file, rows)
    assert strict["coverage"]["missing"] == ["a3"] and strict["coverage"]["complete"] is False
    assert _gate(strict, GATE_COVERAGE)["met"] is False and strict["verdict"] == "incomplete"
    partial = _evaluate(loaded.file, rows, allow_partial=True)
    assert _gate(partial, GATE_COVERAGE)["met"] is False
    assert partial["coverage"]["complete"] is False and partial["verdict"] == "partial"
    # A failed gate on what was observed is a failure even when coverage is incomplete.
    rows["e1"] = _row(loaded, "e1", cited_labels=[])
    assert _evaluate(loaded.file, rows)["verdict"] == "fail"
    assert _evaluate(loaded.file, rows, allow_partial=True)["verdict"] == "fail"
    question = next(row for row in strict["questions"] if row["question_id"] == "a3")
    assert question["observed"] is False and question["outcome"] is None


def test_unmeasured_displayed_sources_leave_the_gate_unmet(loaded) -> None:
    rows = _rows(loaded, e1={"cited_labels": None})
    result = _evaluate(loaded.file, rows)
    gate = _gate(result, GATE_DISPLAYED)
    assert gate["met"] is None and gate["unmeasured_rows"] == 1
    # cited_labels=None counts as not cited: an uncited, undeclared model answer.
    assert _gate(result, GATE_UNCITED)["met"] is False and result["verdict"] == "fail"


def test_provisional_follows_the_set_status(loaded, tmp_path: Path) -> None:
    assert _evaluate(loaded.file, _rows(loaded))["provisional"] is True
    (tmp_path / "reviewed").mkdir()
    reviewed = load_document(tmp_path / "reviewed", mutated(set_document(), ("status",), "reviewed"))
    assert _evaluate(reviewed.file, _rows(reviewed))["provisional"] is False


def test_an_unknown_outcome_is_reported_as_unknown_and_rows_outside_the_set_are_ignored(loaded) -> None:
    rows = _rows(loaded, e1={"outcome": "free text here", "cited_labels": [1]})
    rows["zz-stray"] = dict(rows["e2"], question_id="zz-stray")
    result = _evaluate(loaded.file, rows)
    assert next(row for row in result["questions"] if row["question_id"] == "e1")["outcome"] == "unknown"
    assert result["coverage"]["observed"] == 8


def test_the_report_document_carries_the_set_and_runs(loaded) -> None:
    evaluation = _evaluate(loaded.file, _rows(loaded))
    report = build_report(set_file=loaded.file, set_sha256=loaded.sha256, evaluation=evaluation,
                          runs=[{"run_id": "ab" * 16}])
    assert report["schema"] == "answer-evaluation/1"
    assert report["set"] == {"id": "ut-set", "sha256": loaded.sha256, "status": "seed", "version": 1, "questions": 8}
    assert report["runs"] == [{"run_id": "ab" * 16}] and report["verdict"] == "pass"


def test_the_outcome_subsets_name_real_outcomes_and_leave_model_a_violation_when_uncited() -> None:
    assert DECLARED_OUTCOMES < UNCITED_ALLOWED_OUTCOMES < OUTCOME_VALUES
    assert "model" not in UNCITED_ALLOWED_OUTCOMES
    assert all(outcomes <= OUTCOME_VALUES for outcomes in BEHAVIOR_OUTCOMES.values())
    assert set(BEHAVIOR_OUTCOMES) == {"grounded_answer", "declare_outside_sources", "clarify"}
