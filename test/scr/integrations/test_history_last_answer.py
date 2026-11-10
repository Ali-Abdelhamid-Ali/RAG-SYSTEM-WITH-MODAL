"""Phase 7 (2026-11-10): the newest earlier answer keeps more words in the prompt."""

from __future__ import annotations

from dataclasses import dataclass

from scr.integrations.raven_job_service import _without_cited_sources_blocks
from scr.shared.answer_quality import AnswerQualitySettings


@dataclass(frozen=True)
class _Message:
    role: str
    content: str


def _turn(role: str, words: int, stem: str) -> _Message:
    return _Message(role=role, content=" ".join(f"{stem}{index}" for index in range(words)) + ".")


def _words(item) -> int:
    return len(item.content.split())


def test_older_answers_are_condensed_and_the_newest_keeps_its_own_bound():
    items = [
        _turn("user", 6, "q"), _turn("assistant", 200, "a"),
        _turn("user", 6, "r"), _turn("assistant", 200, "b"),
        _turn("user", 6, "s"),
    ]
    cleaned = _without_cited_sources_blocks(items, AnswerQualitySettings())
    older, newest = cleaned[1], cleaned[3]
    assert _words(older) <= 81 and _words(newest) == 200
    assert [_words(item) for item in (cleaned[0], cleaned[2], cleaned[4])] == [6, 6, 6]


def test_the_newest_bound_applies_and_zero_means_the_older_limit():
    items = [_turn("user", 6, "q"), _turn("assistant", 500, "a")]
    assert _words(_without_cited_sources_blocks(items, AnswerQualitySettings())[1]) <= 301
    same = AnswerQualitySettings(history_last_answer_max_words=0)
    assert _words(_without_cited_sources_blocks(items, same)[1]) <= 81
    assert AnswerQualitySettings.from_environment(
        {"RAVEN_HISTORY_LAST_ANSWER_MAX_WORDS": "120"}).history_last_answer_max_words == 120
