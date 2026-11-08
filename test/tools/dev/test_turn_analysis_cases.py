"""The labelled turn-analysis cases (plan 2026-11-08 A2) stay well formed."""

from __future__ import annotations

import json
from pathlib import Path

from scr.shared.prompts import turn

CASES = Path(__file__).resolve().parents[3] / "tools" / "dev" / "turn_analysis_cases.json"
EVAL = CASES.with_name("eval_questions.json")
TURN_TYPES = {"study_question", "follow_up", "social", "unclear"}


def _cases() -> list[dict]:
    return json.loads(CASES.read_text(encoding="utf-8"))["cases"]


def test_every_case_is_labelled_with_the_turn_analysis_vocabulary():
    cases = _cases()
    assert len({case["id"] for case in cases}) == len(cases)
    for case in cases:
        turn.TurnFacts.model_validate(case["facts"])
        expect = case["expect"]
        assert expect["turn_types"] and set(expect["turn_types"]) <= TURN_TYPES, case["id"]
        assert isinstance(expect["refers_to_attachment"], bool), case["id"]
        assert expect["refers_to_selected_material"] in (True, False, None), case["id"]
        assert all(role in {"user", "assistant"} for role, _ in case["history"])


def test_the_cases_hold_every_eval_turn_ten_sent_phrasings_and_negatives():
    cases = _cases()
    eval_turns = sum(len(conversation["turns"]) for conversation in json.loads(EVAL.read_text(encoding="utf-8"))["conversations"])
    assert sum(case["source"] == "eval_questions" for case in cases) == eval_turns == 43
    sent = [case for case in cases if case["id"].startswith("sent:")]
    assert len(sent) == 10 and all(case["expect"]["refers_to_attachment"] for case in sent)
    assert all(case["facts"]["images_attached"] == 0 for case in sent)
    negatives = [case for case in cases if case["id"].startswith("negative:")]
    assert negatives and not any(case["expect"]["refers_to_attachment"] for case in negatives)
