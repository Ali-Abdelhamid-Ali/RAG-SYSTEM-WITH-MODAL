"""Every prompt is a Python constant in ``scr/shared/prompts``.

``golden_prompts.json`` was captured from the inline literals BEFORE plan P1
moved them; every v9 prompt that still exists must equal it byte for byte, and
both prompt contract digests must be unchanged.  The v10 prompts (English,
behind ``RAVEN_PROMPT_SYSTEM=v10``) are checked for their shape here; their
behaviour is tested next to the builder and the worker.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from scr.shared import prompts
from scr.shared.prompts import answer, image, outside, plan, style, summary, template_fields

GOLDEN = json.loads(Path(__file__).with_name("golden_prompts.json").read_text(encoding="utf-8"))
PROMPTS_ROOT = Path(__file__).resolve().parents[4] / "scr" / "shared" / "prompts"

#: v11 (plan 2026-11-08 A5): the current-question line closes with the language rule.
#: nx-d (owner, 2026-11-17): the firmer language rule.
SOURCE_CONTRACT_SHA256 = "957e26f880bf0f83cee5d34ada518c3f77c9fc4d672b38d908735bcfd8d699a4"  # 2026-11-19: + instructions_after_service_lead
IMAGE_CONTRACT_SHA256 = "d292476bcc7a20973fb2b739c71adc0472b4f913df48bd8709ec3bbd028e865f"

#: Modules whose ``__all__`` holds prompt text and version strings only.
TEXT_MODULES = ("answer", "image", "memory", "outside", "pivot", "social", "style", "summary")
#: Every module of the package (``plan``, ``settings``, ``turn`` and ``attachment`` also hold code).
PROMPT_MODULES = (*TEXT_MODULES, "plan", "settings", "turn", "attachment")
#: Deleted by the owner on 2026-11-02 (prompts v10, part A).
DELETED_MODULES = ("gateway", "rewrite", "structured", "title")

#: The only constants that are templates, and their ``{fields}``.
TEMPLATES = {
    ("answer", "SOURCED_AR"): {"unsupported"},
    ("answer", "SOURCED_EN"): {"unsupported"},
    ("answer", "CURRENT_QUESTION"): {"answer_language", "cite_suffix", "question", "language_rule"},
    ("style", "LANGUAGE_RULE"): {"language"},
    ("answer", "COURSE_OUTLINE_DATA"): {"outline_json"},
    ("pivot", "TRANSLATE_USER"): {"answer"},
    ("answer", "V10_QUESTION"): {"question"},
    ("answer", "V10_PLAN_BLOCK"): {"plan_json"},
    ("summary", "PRIOR"): {"prior_summary"},
    ("summary", "TRANSCRIPT"): {"transcript"},
}


# --- package shape --------------------------------------------------------------

def test_the_package_holds_only_python_modules_and_no_deleted_prompt() -> None:
    files = {path.name for path in PROMPTS_ROOT.iterdir() if path.name != "__pycache__"}
    assert files == {"__init__.py", "_render.py", *(f"{name}.py" for name in PROMPT_MODULES)}
    assert set(PROMPT_MODULES) <= set(prompts.__all__)
    assert not set(DELETED_MODULES) & set(prompts.__all__)
    assert not hasattr(image, "VISUAL_ONLY")
    assert not hasattr(prompts.memory, "RETRIEVED_HEADER")


@pytest.mark.parametrize("module_name", TEXT_MODULES)
def test_every_exported_constant_is_a_non_empty_string_and_only_templates_have_fields(module_name: str) -> None:
    module = getattr(prompts, module_name)
    assert module.__doc__ and module.__doc__.strip()
    assert module.__all__, module_name
    for name in module.__all__:
        value = getattr(module, name)
        assert isinstance(value, str) and value, (module_name, name)
        if name.endswith("VERSION"):
            continue
        assert set(template_fields(value)) == TEMPLATES.get((module_name, name), set()), (module_name, name)


def test_versions_are_the_recorded_labels() -> None:
    versions = GOLDEN["versions"]
    assert answer.VERSION == versions["source"]
    assert image.EDUCATIONAL_VERSION == versions["image_educational"]
    assert image.SOURCE_VERSION == versions["image_mixed"]
    assert style.VERSION == versions["assistant_turn"]
    assert summary.VERSION == versions["summary"]
    assert answer.V10_VERSION == "raven-native-library-answer-v10"
    assert answer.CHAT_V10_VERSION == "raven-native-chat-v10"
    assert plan.VERSION == "raven-native-question-plan-v1"
    assert not hasattr(outside, "VERSION"), "outside-sources answers record the answer version"


# --- golden equality of the v9 prompts that still exist ---------------------------

def test_sourced_and_outside_sources_prompts_are_byte_identical() -> None:
    from scr.stores.library import retrieval_context as rc

    for lang in ("ar", "en"):
        for has_image in (False, True):
            assert rc._instructions(lang, has_image=has_image) == GOLDEN[f"instructions.{lang}.image={has_image}"]
        assert rc._outside_sources_instructions(lang) == GOLDEN[f"outside.{lang}"]
    assert rc._CITE_REMINDER == GOLDEN["cite_reminder"]
    for question, lang in (("What is {glaucoma}? <x>", "en"), ("ما هو الجلوكوما؟", "ar")):
        for cite in (False, True):
            assert rc._current_question_block(question, lang, cite=cite) == GOLDEN[f"current_question.{lang}.cite={cite}"]
    assert rc.SOURCE_GROUNDED_PROMPT_VERSION == GOLDEN["versions"]["source"]


def test_image_contract_prompts_are_byte_identical() -> None:
    from scr.integrations import raven_job_service as rjs

    prefix = "structured.allow_visual_observation=False,has_image=True,legacy_image_reserve=False"
    for image_only in (False, True):
        assert rjs._structured_answer_instruction(image_only=image_only) == GOLDEN[
            f"{prefix},image_only={image_only},educational_image_v3=True"
        ]
    assert rjs._native_library_additional_instruction(has_image=False) is None
    assert rjs._native_library_additional_instruction(has_image=True) == GOLDEN[
        "additional.structured=True,has_image=True,legacy=False"
    ]
    assert rjs._NATIVE_IMAGE_INSTRUCTION == GOLDEN["image.source"]
    assert rjs._NATIVE_IMAGE_EDUCATIONAL_INSTRUCTION == GOLDEN["image.educational"]
    assert rjs._native_memory_policy_byte_budget(None) == GOLDEN["memory_budget.none"]
    assert rjs._native_memory_policy_byte_budget('{"images":[1]}') == GOLDEN["memory_budget.image"]
    assert rjs.NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION == GOLDEN["versions"]["image_educational"]
    assert rjs.NATIVE_IMAGE_MIXED_PROMPT_VERSION == GOLDEN["versions"]["image_mixed"]
    assert rjs.ASSISTANT_TURN_PROMPT_VERSION == GOLDEN["versions"]["assistant_turn"]


def test_style_summary_and_memory_texts_are_byte_identical() -> None:
    from scr.integrations import raven_chat_service as rcs
    from scr.shared.answer_style import STYLE_INSTRUCTION
    from scr.stores.Orchestration import memory_store as ms
    from scr.stores.Orchestration import native_langgraph_memory as nm

    assert STYLE_INSTRUCTION == GOLDEN["style"]
    assert rcs._SUMMARY_SYSTEM_INSTRUCTION == GOLDEN["summary.system"]
    for prior in (None, "  prior {x} facts  "):
        messages = rcs._summary_prompt_from_rendered("USER: hi {there}\nASSISTANT: ok", prior_summary=prior)
        assert [[message.role, message.content] for message in messages] == GOLDEN[f"summary.prompt.prior={prior is not None}"]
    assert ms.MEMORY_POLICY == GOLDEN["memory.policy"]
    assert ms.MEMORY_SUMMARY_HEADER == GOLDEN["literal.memory.summary_header"]
    assert ms.MEMORY_FACTS_HEADER == GOLDEN["literal.memory.facts_header"]
    assert nm._NATIVE_MEMORY_HEADER == GOLDEN["literal.memory.native_header"]


def test_both_prompt_contract_digests_are_unchanged() -> None:
    from scr.integrations.raven_job_service import native_image_prompt_contract_evidence
    from scr.stores.library.retrieval_context import source_grounded_prompt_contract_evidence

    assert dict(source_grounded_prompt_contract_evidence()) == GOLDEN["contract.source"]
    assert GOLDEN["contract.source"]["prompt_contract_sha256"] == SOURCE_CONTRACT_SHA256
    assert native_image_prompt_contract_evidence() == GOLDEN["contract.image"]
    assert GOLDEN["contract.image"]["contract_sha256"] == IMAGE_CONTRACT_SHA256


# --- v10: English sections ----------------------------------------------------------

_ARABIC = re.compile(r"[؀-ۿ]")
V10_SECTIONS = (
    answer.V10_ROLE, answer.V10_SOURCES_AND_CITATIONS, answer.V10_MULTI_PART,
    answer.V10_TEACHING, answer.V10_LANGUAGE, answer.V10_SCOPE_SAFETY,
)


def test_the_v10_system_prompt_is_its_named_sections_in_order_and_english_only() -> None:
    assert answer.V10_SYSTEM == "\n\n".join(V10_SECTIONS)
    for text in (
        answer.V10_SYSTEM, answer.V10_REMINDER, answer.V10_QUESTION, answer.CHAT_V10,
        outside.V10_SYSTEM, outside.V10_REMINDER, plan.INSTRUCTION, plan.REMINDER,
    ):
        assert not _ARABIC.search(text), text[:60]
    # About 800 tokens at most: a conservative four UTF-8 bytes per token.
    assert len(answer.V10_SYSTEM.encode("utf-8")) // 4 < 800
    rules = re.findall(r"^(?:\d\.|-) ", answer.V10_SYSTEM, flags=re.MULTILINE)
    assert len(rules) <= 10


def test_the_v10_sections_carry_the_owner_rules() -> None:
    assert "[S1]" in answer.V10_SOURCES_AND_CITATIONS
    assert "Answer every part of the question" in answer.V10_MULTI_PART
    teaching = answer.V10_TEACHING
    assert teaching.index("Background") < teaching.index("Explanation") < teaching.index("Real life") < teaching.index("Takeaway")
    assert "no label" in teaching and "scientifically correct" in teaching
    assert "language of the student's question" in answer.V10_LANGUAGE
    assert "English" in answer.V10_LANGUAGE
    assert "medical science" in answer.V10_SCOPE_SAFETY
    reminder = answer.V10_REMINDER
    assert "every sub-question" in reminder and "[S1]" in reminder
    assert "language of the student's question" in reminder and "in English" in reminder


def test_the_v10_chat_and_outside_prompts_hold_no_conflicting_rule() -> None:
    assert "ignore the excerpts" not in answer.CHAT_V10
    assert answer.V10_LANGUAGE in answer.CHAT_V10 and answer.V10_SCOPE_SAFETY in answer.CHAT_V10
    assert "not from the course sources" in outside.V10_SYSTEM
    assert "[S#]" in outside.V10_GENERAL and "[S#]" in outside.V10_REMINDER



# --- plan 2026-11-08 A5: the language rule closes the user turn -----------------------

def test_the_language_rule_closes_every_text_question_line_and_names_english_terms() -> None:
    from scr.shared.language import language_rule, question_language, with_language_rule
    from scr.stores.library import retrieval_context as rc

    assert question_language("يعني ايه ؟") == "ar" and question_language("What is it?") == "en"
    assert language_rule("ar") == "(No image was sent with this message.) Reply only in Arabic, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English."
    assert language_rule("en").startswith("(No image was sent with this message.) Reply only in English,")
    for lang, question in (("ar", "ما هو الجلوكوما؟"), ("en", "What is glaucoma?")):
        for cite in (False, True):
            # Harness² L2 (2026-11-09): a labelled line just before the question.
            from scr.shared.language import LANGUAGE_RULE_HEADER
            assert (LANGUAGE_RULE_HEADER + language_rule(lang) + "\n") in rc._current_question_block(question, lang, cite=cite)
        # An image question keeps the image contract's line.
        assert language_rule(lang) not in rc._current_question_block(question, lang, cite=True, language_rule=False)
    assert with_language_rule("لول وجه مين", question="لول وجه مين").startswith(LANGUAGE_RULE_HEADER + "(No image was sent with this message.) Reply only in Arabic, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English.")
    assert not _ARABIC.search(style.LANGUAGE_RULE)
