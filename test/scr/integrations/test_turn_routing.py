"""The turn analysis routes a turn (2026-11-05, plan C1): no word list decides it."""

from __future__ import annotations

import json

import pytest

from scr.integrations.assistant_commands import IMAGE_NOT_ATTACHED, MATERIAL_NOT_FOUND
from scr.integrations.raven_job_service import _question_file_count, _turn_facts, _turn_route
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
    # Student-modes plan 2026-11-09: no fixed "no image arrived" route; the
    # model answers it (the text turn's language rule says no image was sent).
    (turn.TurnAnalysis(turn_type="study_question", refers_to_attachment=True, refers_to_selected_material=False), _facts(), "answer"),
    # An image is the question: it is always answered.
    (turn.TurnAnalysis(turn_type="social", refers_to_attachment=True, refers_to_selected_material=False), _facts(images=1), "answer"),
    (turn.TurnAnalysis(turn_type="follow_up", refers_to_attachment=False, refers_to_selected_material=True), _facts(), "answer"),
    # Harness² round 1: a sent-attachment reference is answered with the fact
    # whatever its turn type, never asked back or chatted away.
    (turn.TurnAnalysis(turn_type="unclear", refers_to_attachment=True, refers_to_selected_material=False), _facts(), "answer"),
    (turn.TurnAnalysis(turn_type="social", refers_to_attachment=True, refers_to_selected_material=False), _facts(), "answer"),
    # ... but "summarize this file" with a file chosen is about that file.
    (turn.TurnAnalysis(turn_type="unclear", refers_to_attachment=True, refers_to_selected_material=True), _facts(), "clarify"),
])
def test_the_one_routing_table(analysis, facts, route):
    assert _turn_route(analysis, facts) == route


def test_a_follow_up_with_nothing_before_it_is_clarified_when_the_setting_is_on():
    """2026-11-19 judge round: "كمل" opening a conversation got an invented topic."""
    follow = turn.TurnAnalysis(turn_type="follow_up", refers_to_attachment=False, refers_to_selected_material=False)
    assert _turn_route(follow, _facts(), earlier_turns=0) == "clarify"  # on by measurement
    assert _turn_route(follow, _facts(), earlier_turns=0, follow_up_needs_history=False) == "answer"
    assert _turn_route(follow, _facts()) == "answer"  # history unknown: never guessed
    assert _turn_route(follow, _facts(), earlier_turns=2, follow_up_needs_history=True) == "answer"
    study = turn.TurnAnalysis(turn_type="study_question", refers_to_attachment=False, refers_to_selected_material=False)
    assert _turn_route(study, _facts(), earlier_turns=0, follow_up_needs_history=True) == "answer"
    image = turn.TurnAnalysis(turn_type="follow_up", refers_to_attachment=False, refers_to_selected_material=False)
    assert _turn_route(image, _facts(images=1), earlier_turns=0, follow_up_needs_history=True) == "answer"


def test_facts_come_from_the_durable_selection_never_from_words():
    assert _turn_facts(None) == _facts(material="none")
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
    assert _turn_facts(selection.canonical_json) == _facts(material="course")


def test_files_sent_with_the_question_are_a_fact():
    """C1 (2026-11-10): the count comes from the job's B9 keys, read before the wait clears them."""

    from types import SimpleNamespace

    from scr.DB.schemas.pending_files import encode_pending_file_keys
    from scr.integrations.frappe_rest.inbox import file_idempotency_key

    keys = [file_idempotency_key(f"msgabcdef{index:04d}") for index in range(2)]
    job = SimpleNamespace(pending_file_keys_json=encode_pending_file_keys(keys))
    assert _question_file_count(job) == 2
    assert _question_file_count(SimpleNamespace(pending_file_keys_json=None)) == 0
    assert _question_file_count(SimpleNamespace()) == 0
    assert _question_file_count(SimpleNamespace(pending_file_keys_json="not json")) == 0
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
    facts = _turn_facts(selection.canonical_json, files_attached=2)
    assert (facts.files_attached, facts.images_attached, facts.material) == (2, 0, "course")
    assert _turn_facts(None, files_attached=1).files_attached == 1


def test_unclear_asks_back_with_no_search_and_no_footer(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, question="ايه ده", raw="تقصد أي موضوع؟", mode="general",
                                  turn=_analysis("unclear"))
    assert run.context_calls == []
    assert run.generated[0]["messages"][0].content == social.CLARIFY
    [(_method, payload)] = run.persisted
    assert payload["content"] == "تقصد أي موضوع؟" and not outside_sources_declared(payload["content"])
    assert payload["answer_decision"].prompt_version == social.CLARIFY_VERSION


def test_an_image_the_student_did_not_send_is_answered_by_the_model_not_a_fixed_reply(monkeypatch):
    """Student-modes plan 2026-11-09 (owner): no hard-coded reply."""

    run = _run_m53_library_answer(monkeypatch, question="ايه اللي في الصوره ؟", raw="مفيش صورة وصلتني مع الرسالة دي.",
                                  mode="general", turn=_analysis(attachment=True))
    [(_method, payload)] = run.persisted
    assert payload["content"] != IMAGE_NOT_ATTACHED["ar"]
    assert len(run.generated) == 1
    assert "(No image was sent with this message.)" in run.generated[0]["messages"][-1].content
    # The structural fact reaches the model just before the question (production
    # bf37dd4 diagnosed an unsent image without it).
    from scr.shared.prompts import style as style_prompts

    last = run.generated[0]["messages"][-1].content
    assert style_prompts.MISSING_ATTACHMENT_FACT in last
    assert last.index(style_prompts.MISSING_ATTACHMENT_FACT) < last.rindex("ايه اللي في الصوره ؟")


def test_a_question_the_chosen_material_does_not_answer_is_answered_by_the_model(monkeypatch):
    """Student-modes plan 2026-11-09 (owner): the model opens with one sentence
    that the material does not cover it and answers; no fixed reply."""

    raw = "The selected material does not cover this. A lesson summary usually lists its main ideas."
    run = _run_m53_library_answer(monkeypatch, question="Summarize the course lesson", raw=raw, mode="general",
                                  turn=_analysis(material=True))
    [(_method, payload)] = run.persisted
    # Owner decision 2026-11-19: the service's fixed line opens it, then the model's answer.
    from scr.DB.schemas.native_library import MATERIAL_NO_MATCH_LEADS
    assert payload["content"] != MATERIAL_NOT_FOUND["en"]
    assert payload["content"].startswith(MATERIAL_NO_MATCH_LEADS["en"] + "\n\nThe selected material")
    assert payload["answer_decision"].outcome == "outside_sources"
    assert len(run.generated) == 1


def test_a_follow_up_searches_with_the_previous_topic_and_a_study_question_does_not(monkeypatch):
    # A follow-up needs an earlier turn (2026-11-19: with none it is clarified).
    follow = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_analysis("follow_up"),
                                     earlier_answer="The retina is the light-sensitive layer.")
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
    assert turn.VERSION == "raven-native-turn-analysis-v7"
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


def test_a_fact_lands_right_before_the_encoded_question_never_inside_it() -> None:
    """Plan 2026-11-19 (4.2): the library prompt carries the question JSON-encoded."""
    from scr.integrations.raven_chat_service import ChatMessage
    from scr.integrations.raven_job_service import _with_fact_before_question
    from scr.stores.library.retrieval_context import encode_untrusted_text

    fact = "FACT: the chosen material has no excerpt for this."
    for question in ("ما هو قانون سنل؟", 'what is "Snell" [law]?\nexplain', "x"):
        encoded = encode_untrusted_text(question)
        content = f"<history>[]</history>\nCURRENT QUESTION (answer):\nLanguage rule: reply in Arabic.\n{encoded}"
        [message] = _with_fact_before_question([ChatMessage(role="user", content=content)], fact=fact, question=question)
        # The fact is its own line, after the language rule, and the encoded question is untouched.
        assert message.content.endswith(fact + "\n" + encoded)
        assert message.content.index("Language rule") < message.content.index(fact)
    # A plain chat turn (no encoding) still finds the raw question.
    [plain] = _with_fact_before_question([ChatMessage(role="user", content="hi\nwhat now?")], fact=fact, question="what now?")
    assert plain.content == "hi\n" + fact + "\nwhat now?"
