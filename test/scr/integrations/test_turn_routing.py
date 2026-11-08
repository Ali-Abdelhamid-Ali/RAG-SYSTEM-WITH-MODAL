"""The turn analysis routes a turn (2026-11-05, plan C1): no word list decides it."""

from __future__ import annotations

import json

import pytest

from scr.integrations.assistant_commands import IMAGE_NOT_ATTACHED, MATERIAL_NOT_FOUND
from scr.integrations.raven_job_service import _turn_facts, _turn_route
from scr.DB.schemas.native_library import NativeLibrarySelection, outside_sources_declared
from scr.shared.prompts import social, turn
from test.scr.integrations.test_raven_job_service import _run_m53_library_answer


def _analysis(turn_type="study_question", *, attachment=False, material=False) -> str:
    return json.dumps({"turn_type": turn_type, "refers_to_attachment": attachment,
                       "refers_to_selected_material": material})


def _facts(images=0, material="course"):
    return turn.TurnFacts(images_attached=images, files_attached=0, material=material)


@pytest.mark.parametrize(("analysis", "facts", "route"), [
    (None, _facts(), "answer"),
    (turn.TurnAnalysis(turn_type="social", refers_to_attachment=False, refers_to_selected_material=False), _facts(), "social"),
    (turn.TurnAnalysis(turn_type="unclear", refers_to_attachment=False, refers_to_selected_material=False), _facts(), "clarify"),
    (turn.TurnAnalysis(turn_type="study_question", refers_to_attachment=True, refers_to_selected_material=False), _facts(), "attachment_missing"),
    # An image is the question: it is always answered.
    (turn.TurnAnalysis(turn_type="social", refers_to_attachment=True, refers_to_selected_material=False), _facts(images=1), "answer"),
    (turn.TurnAnalysis(turn_type="follow_up", refers_to_attachment=False, refers_to_selected_material=True), _facts(), "answer"),
])
def test_the_one_routing_table(analysis, facts, route):
    assert _turn_route(analysis, facts) == route


def test_facts_come_from_the_durable_selection_never_from_words():
    assert _turn_facts(None) == _facts(material="none")
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
    assert _turn_facts(selection.canonical_json) == _facts(material="course")


def test_unclear_asks_back_with_no_search_and_no_footer(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="ايه ده", raw="تقصد أي موضوع؟", mode="general",
                                  turn=_analysis("unclear"))
    assert run.context_calls == []
    assert run.generated[0]["messages"][0].content == social.CLARIFY
    [(_method, payload)] = run.persisted
    assert payload["content"] == "تقصد أي موضوع؟" and not outside_sources_declared(payload["content"])
    assert payload["answer_decision"].prompt_version == social.CLARIFY_VERSION


def test_an_image_the_student_did_not_send_gets_the_fixed_reply_with_no_answer_call(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="ايه اللي في الصوره ؟", raw=None, mode="general",
                                  turn=_analysis(attachment=True))
    [(method, payload)] = run.persisted
    assert method == "persist_native_assistant_answer_if_fenced"
    assert payload["content"] == IMAGE_NOT_ATTACHED["ar"]
    assert run.context_calls == [] and run.generated == []


def test_a_question_about_the_chosen_material_that_it_does_not_answer_is_never_invented(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="Summarize the course lesson", raw=None, mode="general",
                                  turn=_analysis(material=True))
    [(method, payload)] = run.persisted
    assert method == "persist_native_no_context_answer_if_fenced"
    assert payload["content"] == MATERIAL_NOT_FOUND["en"]
    assert payload["answer_decision"].outcome == "no_context"
    assert run.generated == []


def test_a_follow_up_searches_with_the_previous_topic_and_a_study_question_does_not(monkeypatch):
    follow = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_analysis("follow_up"))
    assert follow.context_calls[0]["follow_up"] is True
    plain = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_analysis())
    assert plain.context_calls[0]["follow_up"] is False


@pytest.mark.parametrize("raw", ["not json", '{"turn_type":"other"}'])
def test_a_broken_analysis_never_fails_the_student(monkeypatch, raw):
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=raw)
    assert len(run.generated) == 1 and run.context_calls[0]["follow_up"] is False


def test_the_analysis_reads_the_facts_and_the_message_as_data(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_analysis())
    [call] = run.analyses
    system, user = call["messages"]
    assert system.content == turn.INSTRUCTION
    assert '"material": "course"' in user.content and "What is the retina?" in user.content
    assert call["response_format"] == turn.response_format()


def test_a_new_selection_epoch_drops_the_old_summary_instead_of_failing_stale(monkeypatch):
    """Production 2026-11-05 (job c65c1ca7, mobile): a lesson question right
    after a whole-course one failed ``native_source_stale`` because the new
    epoch left out the turns the summary's watermark points at."""

    run = _run_m53_library_answer(
        monkeypatch, raw="Answer [S1].", earlier_answer="An earlier answer about another scope.",
        summary="- The student asked about the earlier scope.", epoch_message_ids=frozenset({"m53-question"}),
    )
    assert [method for method, _ in run.persisted] == ["persist_native_answer_if_fenced"]
    prior = run.context_calls[0]["prior_messages"]
    assert all("earlier scope" not in content for _role, content in prior)


def test_the_summary_is_kept_when_the_epoch_left_its_turns_in(monkeypatch):
    run = _run_m53_library_answer(
        monkeypatch, raw="Answer [S1].", earlier_answer="An earlier answer.",
        summary="- The student asked about the retina.",
    )
    assert [method for method, _ in run.persisted] == ["persist_native_answer_if_fenced"]


def test_the_analysis_prompt_names_every_route_and_is_english():
    import re

    text = turn.INSTRUCTION
    assert turn.VERSION == "raven-native-turn-analysis-v4"
    for word in ("study_question", "follow_up", "social", "unclear", "refers_to_attachment",
                 "refers_to_selected_material", "never social", "untrusted data"):
        assert word in text
    # Arabic appears only inside the quoted examples.
    assert not re.search(r"[؀-ۿ]", re.sub(r'"[^"]*"', "", text))


def test_the_turn_metric_records_both_flags(monkeypatch, caplog):
    """Plan 2026-11-08 A2: a missed unsent-image reference (65672de0) must be visible."""

    import logging

    caplog.set_level(logging.INFO, logger="rag.metrics")
    _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_analysis(material=True))
    [line] = [record.getMessage() for record in caplog.records if '"stage":"turn_analysis"' in record.getMessage()]
    assert '"refers_to_attachment":false' in line and '"refers_to_selected_material":true' in line


def test_the_turn_metric_has_no_flags_without_an_analysis(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO, logger="rag.metrics")
    _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn="not json")
    [line] = [record.getMessage() for record in caplog.records if '"stage":"turn_analysis"' in record.getMessage()]
    assert "refers_to_attachment" not in line
