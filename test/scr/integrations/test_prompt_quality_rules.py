"""Prompt and routing rules from the production review (plan W2, 2026-11-05)."""

from __future__ import annotations

import re

import pytest

from scr.shared.prompts import style
from scr.stores.library.retrieval_context import _outside_sources_instructions

ARABIC = re.compile(r"[؀-ۿ]")


def test_the_plain_chat_prompt_teaches_and_never_echoes_or_invents():
    text = style.PLAIN_SYSTEM
    assert style.VERSION == "raven-native-answer-v4"
    assert "study assistant of a college of medicine" in text
    assert "never repeat the student's words back" in text
    assert "any question, medical or general" in text and "If you are not sure" not in text
    assert "never repeat a sentence or a list item" in text
    assert "never describe or diagnose content you cannot see" in text
    assert "JSON" not in text and not ARABIC.search(text)
    assert text.endswith(style.STYLE)


def test_the_outside_sources_contract_is_english_and_does_not_invent_material():
    for language in ("ar", "en"):
        text = _outside_sources_instructions(language)
        assert not ARABIC.search(text)
        assert "selected material does not cover this" in text
        assert "in the language of the question" in text
    with pytest.raises(Exception):
        _outside_sources_instructions("fr")


def test_a_stale_source_reason_becomes_a_log_safe_code():
    """Plan W5: the production log keeps the reason a job failed as stale."""
    from scr.integrations.raven_job_service import NativeRavenSourceStale, _stale_reason_code
    from scr.observability import _safe_payload

    code = _stale_reason_code(NativeRavenSourceStale("native image source changed"))
    assert code == "stale_native_image_source_changed"
    payload = _safe_payload("stage_failure", {"stage": "job_generation", "job_phase": "native_memory_assemble",
                                              "outcome": "failure", "error_code": code})
    assert payload["error_code"] == code and payload["job_phase"] == "native_memory_assemble"
    assert _stale_reason_code(NativeRavenSourceStale("")) == "stale_unspecified"


def test_the_no_notice_reply_no_longer_claims_the_question_was_edited():
    from scr.integrations.frappe_rest.settings import DEFAULT_SUPERSEDED_TEXT

    assert "تم تعديل السؤال" not in DEFAULT_SUPERSEDED_TEXT
    assert "ابعت سؤالك تاني" in DEFAULT_SUPERSEDED_TEXT
