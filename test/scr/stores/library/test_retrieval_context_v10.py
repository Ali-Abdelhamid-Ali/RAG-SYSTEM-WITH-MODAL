"""The v10 prompt builders (``RAVEN_PROMPT_SYSTEM=v10``) and the v9 default beside them."""
from __future__ import annotations

import json
from uuid import UUID

import pytest

from scr.shared.prompts import answer, outside, plan
from scr.stores.library.retrieval_context import (
    LibrarySelection,
    LibrarySource,
    RetrievalDecision,
    SOURCE_GROUNDED_PROMPT_VERSION,
    build_outside_sources_prompt,
    build_source_grounded_prompt,
    prompt_contract_evidence,
    source_grounded_prompt_contract_evidence,
    source_grounded_v10_prompt_contract_evidence,
    with_question_plan,
)
from scr.stores.library.contracts import LibraryConflict

QUESTION = "ما هو الجلوكوما وما علاجه؟"
HISTORY = (("user", "Tell me about the eye."), ("assistant", "The eye focuses light."))


def _decision(*texts: str) -> RetrievalDecision:
    sources = tuple(
        LibrarySource(
            label=f"S{index}", resource_id=UUID(int=index), version_id=UUID(int=100 + index),
            course_ref="course/a", chapter_ref="chapter/a", scope="public", owner_user_id=None,
            point_id=UUID(int=200 + index), collection_name="university_materials",
            chunk_index=index, page=index, score=0.5, text=text,
        )
        for index, text in enumerate(texts, start=1)
    )
    return RetrievalDecision(selection=LibrarySelection("course/a", frozenset({"chapter/a"})),
                             sources=sources, threshold_status="not_configured", no_context=False)


def _plan() -> plan.QuestionPlan:
    return plan.parse_question_plan(json.dumps({
        "sub_questions": [
            {"id": "q1", "text": "What is glaucoma?", "source_labels": ["S1"]},
            {"id": "q2", "text": "How is it treated?", "source_labels": ["S2"]},
        ],
        "diagnosis": {"likely_gap": "intraocular pressure", "needs_background": True, "prerequisites": ["aqueous humour"]},
        "strategy": "background_first",
        "grounding": "sufficient",
    }), sent_labels=("S1", "S2"))


def _v10(**kwargs):
    return build_source_grounded_prompt(
        question=QUESTION, decision=_decision("Glaucoma damages the optic nerve.", "Drops lower the pressure."),
        prior_messages=HISTORY, prompt_system="v10", **kwargs,
    )


def test_the_v10_prompt_is_one_english_system_and_the_question_is_last_before_the_reminder() -> None:
    prompt = _v10()
    assert prompt.prompt_version == answer.V10_VERSION
    [(system_role, system), (user_role, user)] = prompt.messages
    assert (system_role, user_role) == ("system", "user")
    assert system == answer.V10_SYSTEM
    assert user.endswith("\n\n" + answer.V10_REMINDER)
    assert prompt.question_tail == user[user.index("CURRENT QUESTION"):]
    # History and sources keep the v9 wrappers and come before the question.
    assert user.index("<conversation_history_json>") < user.index("<source_data_json>") < user.index("CURRENT QUESTION")
    question_line = user[user.index("CURRENT QUESTION"):].split("\n")
    assert question_line[0] == "CURRENT QUESTION (answer only this request):"
    assert json.loads(question_line[1]) == QUESTION
    # The code names no answer language: the model reads the question.
    assert "in Arabic" not in user and "in English" not in user.replace(answer.V10_REMINDER, "")


def test_the_v10_plan_call_reads_the_same_data_and_returns_only_json() -> None:
    prompt = _v10()
    [(system_role, system), (user_role, user)] = prompt.plan_messages
    assert (system_role, system) == ("system", plan.INSTRUCTION)
    assert user_role == "user" and user.endswith(plan.REMINDER)
    answer_context = prompt.messages[1][1][: -len(prompt.question_tail)]
    assert user.startswith(answer_context.rstrip())
    assert answer.V10_REMINDER not in user


def test_a_plan_goes_in_before_the_question_as_encoded_data() -> None:
    prompt = _v10()
    planned = with_question_plan(prompt, _plan())
    user = planned.messages[1][1]
    assert planned.messages[0] == prompt.messages[0]
    assert user.endswith(prompt.question_tail)
    assert user.index("</source_data_json>") < user.index("<plan_json>") < user.index("CURRENT QUESTION")
    body = user.split("<plan_json>\n", 1)[1].split("\n</plan_json>", 1)[0]
    assert json.loads(body)["strategy"] == "background_first"
    assert planned.prompt_version == answer.V10_VERSION and planned.sources == prompt.sources


def test_a_plan_cannot_go_into_a_v9_prompt() -> None:
    v9 = build_source_grounded_prompt(question=QUESTION, decision=_decision("Glaucoma fact."))
    with pytest.raises(LibraryConflict):
        with_question_plan(v9, _plan())


def test_the_memory_instruction_follows_the_v10_system_prompt() -> None:
    prompt = _v10(additional_system_instruction="[Conversation memory] prefers short answers")
    assert prompt.messages[0][1] == answer.V10_SYSTEM + "\n\n[Conversation memory] prefers short answers"


def test_an_image_question_keeps_the_v9_image_contract_in_v10_mode() -> None:
    prompt = _v10(has_image=True)
    assert prompt.prompt_version == SOURCE_GROUNDED_PROMPT_VERSION
    assert prompt.plan_messages is None and prompt.question_tail is None
    assert prompt.messages[0][1] != answer.V10_SYSTEM


def test_the_v9_default_is_unchanged_by_the_new_parameter() -> None:
    decision = _decision("Glaucoma damages the optic nerve.")
    default = build_source_grounded_prompt(question=QUESTION, decision=decision, prior_messages=HISTORY)
    explicit = build_source_grounded_prompt(question=QUESTION, decision=decision, prior_messages=HISTORY, prompt_system="v9")
    assert default == explicit
    assert default.prompt_version == SOURCE_GROUNDED_PROMPT_VERSION
    assert default.plan_messages is None and default.question_tail is None
    assert "عقد الإجابة بالمصادر v9" in default.messages[0][1]


def test_the_v10_outside_sources_prompt_is_english_and_closes_with_its_reminder() -> None:
    prompt = build_outside_sources_prompt(question=QUESTION, prior_messages=HISTORY, prompt_system="v10")
    assert prompt.prompt_version == answer.V10_VERSION and prompt.sources == ()
    assert prompt.messages[0][1] == outside.V10_SYSTEM
    assert prompt.messages[1][1].endswith("\n\n" + outside.V10_REMINDER)
    assert prompt.plan_messages is None
    v9 = build_outside_sources_prompt(question=QUESTION, prior_messages=HISTORY)
    assert v9.prompt_version == SOURCE_GROUNDED_PROMPT_VERSION


def test_an_unknown_prompt_system_is_refused() -> None:
    with pytest.raises(LibraryConflict):
        build_source_grounded_prompt(question=QUESTION, decision=_decision("x"), prompt_system="v11")
    with pytest.raises(LibraryConflict):
        build_outside_sources_prompt(question=QUESTION, prompt_system="v8")


def test_the_v10_contract_digest_is_separate_and_the_active_one_is_chosen() -> None:
    v9 = source_grounded_prompt_contract_evidence()
    v10 = source_grounded_v10_prompt_contract_evidence()
    # v11 (plan 2026-11-08 A5): the v9 system texts with the language rule closing the question line.
    assert v9["prompt_contract_sha256"] == "a541cff67e3ba708d15983cf6037c05336159b4701db58921633994da6d2504f"
    assert v10["prompt_version"] == answer.V10_VERSION
    assert v10["prompt_contract_sha256"] != v9["prompt_contract_sha256"]
    assert v10 == source_grounded_v10_prompt_contract_evidence()
    assert prompt_contract_evidence("v9") == v9 and prompt_contract_evidence("v10") == v10


def test_the_v10_digest_moves_when_a_section_changes(monkeypatch) -> None:
    from scr.stores.library import retrieval_context

    before = source_grounded_v10_prompt_contract_evidence()["prompt_contract_sha256"]
    monkeypatch.setattr(retrieval_context.answer_prompts, "V10_REMINDER", answer.V10_REMINDER + " ")
    assert source_grounded_v10_prompt_contract_evidence()["prompt_contract_sha256"] != before
    monkeypatch.undo()
    monkeypatch.setattr(retrieval_context.plan_prompts, "INSTRUCTION", plan.INSTRUCTION + " ")
    assert source_grounded_v10_prompt_contract_evidence()["prompt_contract_sha256"] != before


def test_the_assembler_takes_its_prompt_system_from_the_composition_root() -> None:
    from scr.shared.prompts.settings import PromptSystemSettings
    from scr.stores.library.retrieval_context import NativeLibraryContextAssembler

    default = NativeLibraryContextAssembler(actor_resolver=object(), retrieval=object())
    assert default.prompt_settings == PromptSystemSettings()
    v10 = NativeLibraryContextAssembler(
        actor_resolver=object(), retrieval=object(), prompt_settings=PromptSystemSettings(system="v10"),
    )
    assert v10.prompt_settings.system == "v10"
    with pytest.raises(LibraryConflict):
        NativeLibraryContextAssembler(actor_resolver=object(), retrieval=object(), prompt_settings="v10")
