"""Plan 2026-11-23, E25: an answer proves when its conversation cannot need a summary yet."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from scr.DB.crud.jobs import _summary_proved_unneeded
from scr.integrations.raven_job_service import (
    NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES,
    SUMMARY_PRECHECK_MARGIN_MESSAGES,
    _summary_may_be_due,
    native_summary_compaction_needed,
)


def _page(count: int, text: str = "short message") -> list[SimpleNamespace]:
    return [SimpleNamespace(content=text) for _ in range(count)]


def _due(page, *, answer="an answer", revision=0, budget=6000, limit=20) -> bool:
    return _summary_may_be_due(page, answer=answer, source_revision=revision, memory_token_budget=budget,
                               history_limit=limit)


def test_a_short_conversation_is_proved_not_due() -> None:
    assert _due(_page(2)) is False


def test_the_estimate_never_says_no_when_the_summary_would_compact() -> None:
    # The summary reads at most the page, the reply and the margin: any set it
    # could read that needs compaction makes the estimate say "due".
    limit = 20
    threshold = max(2, limit - NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES)
    for size in range(0, threshold + 3):
        page = _page(size)
        summary_reads = [*page, SimpleNamespace(content="an answer")]
        if native_summary_compaction_needed(summary_reads, memory_token_budget=6000, history_limit=limit):
            assert _due(page, limit=limit) is True, size
    # The margin covers one more question and answer in between.
    edge = _page(threshold - 1 - SUMMARY_PRECHECK_MARGIN_MESSAGES)
    assert _due(edge, limit=limit) is True


def test_long_messages_count_by_tokens() -> None:
    assert _due(_page(2, "word " * 4000), budget=6000) is True


def test_an_edited_question_always_gets_its_summary() -> None:
    assert _due(_page(1), revision=2) is True


@pytest.mark.parametrize(("decision", "skipped"), [
    (None, False),
    ("", False),
    ("not json", False),
    (json.dumps({"outcome": "model"}), False),
    (json.dumps({"summary_due": True}), False),
    (json.dumps({"summary_due": False}), True),
    (json.dumps({"summary_due": 0}), False),
])
def test_delivery_skips_the_summary_only_on_an_explicit_false(decision, skipped) -> None:
    assert _summary_proved_unneeded(decision) is skipped


def test_the_decision_round_trips_the_flag_and_old_rows_stay_valid() -> None:
    from dataclasses import replace

    from scr.DB.schemas.native_library import NativeAnswerDecision

    base = NativeAnswerDecision(
        outcome="model", finish_reason="stop", citation_status="not_applicable", valid_citation_count=0,
        unknown_citation_count=0, source_count=0, threshold_status="not_applicable",
        post_processing_status="not_applicable", query_status="not_applicable", fallback_status="none",
        prompt_version="raven-native-answer-v4", cited_sentence_count=0, answer_sentence_count=1,
        sentence_count_overflow=False,
    )
    assert "summary_due" not in base.canonical_json
    flagged = replace(base, summary_due=False)
    assert NativeAnswerDecision.from_canonical_json(flagged.canonical_json).summary_due is False
    assert NativeAnswerDecision.from_canonical_json(base.canonical_json).summary_due is None
    with pytest.raises(ValueError):
        replace(base, summary_due="no")
