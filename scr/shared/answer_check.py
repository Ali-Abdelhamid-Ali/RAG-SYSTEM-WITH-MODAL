"""The v10 answer check: measured in code after the answer, never acted on.

Plan P3 (2026-11-02).  After a v10 answer the service compares it with its
question plan and records the result; there is **no** extra model call, no
retry, and the delivered text and status never change because of it (the
model chooses the answer language itself, by the owner's decision).

``check_answer`` measures:

* the plan's sub-question count against the answer's section count (one
  heading per sub-question: a markdown ``#`` heading or a line that is only
  bold text);
* the ``[S#]`` citation markers of each section;
* the script (Arabic or Latin letters) of the answer against the question;
* the provider's ``finish_reason`` (``length`` means a cut answer).

``record_answer_check`` emits it as the safe ``answer_check`` metric and hands
it to the job's trace sink (the ``answer_check`` span of the M8.1 trace).
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Literal
from uuid import UUID

from scr.observability import log_metric
from scr.shared.prompts.plan import QuestionPlan

__all__ = [
    "ANSWER_CHECK_EVENT",
    "AnswerCheck",
    "FinishReason",
    "Script",
    "check_answer",
    "record_answer_check",
    "script_of",
]

#: The safe metric event of one check.
ANSWER_CHECK_EVENT = "answer_check"

Script = Literal["arabic", "latin", "none"]
FinishReason = Literal["stop", "length", "unknown"]

#: Arabic letters at or above this share of all letters make a text Arabic
#: (an Arabic answer keeps its medical terms in English).
_ARABIC_SHARE = 0.3
_ARABIC_LETTER = re.compile(r"[ء-يٱ-ۓۺ-ۿݐ-ݿࢠ-ࣿﭐ-﷿ﹰ-ﻼ]")
_LATIN_LETTER = re.compile(r"[A-Za-zÀ-ɏ]")
_CITATION = re.compile(r"\[S[1-9][0-9]*\]")
_HEADING = re.compile(r"^[ \t]{0,3}(?:#{1,6}[ \t]+\S.*|\*\*[^*\n]+\*\*:?[ \t]*|__[^_\n]+__:?[ \t]*)$", re.MULTILINE)


@dataclass(frozen=True, slots=True)
class AnswerCheck:
    """What one v10 answer looks like against its plan.  Counts only, no text."""

    #: The plan's sub-questions; 0 when the answer had no plan.
    plan_sub_question_count: int
    answer_section_count: int
    #: ``[S#]`` markers per section, in order (empty without a heading).
    section_citation_counts: tuple[int, ...]
    citation_marker_count: int
    question_script: Script
    answer_script: Script
    finish_reason: FinishReason

    @property
    def planned(self) -> bool:
        return self.plan_sub_question_count > 0

    @property
    def sections_match_plan(self) -> bool | None:
        """One section per sub-question; ``None`` without a plan."""
        return self.answer_section_count == self.plan_sub_question_count if self.planned else None

    @property
    def uncited_section_count(self) -> int:
        return sum(1 for count in self.section_citation_counts if count == 0)

    @property
    def script_matches(self) -> bool:
        return self.answer_script == self.question_script

    def attributes(self) -> dict[str, Any]:
        """The scalar fields of the metric and the trace span (no ``None``)."""
        fields: dict[str, Any] = {
            "plan_sub_question_count": self.plan_sub_question_count,
            "answer_section_count": self.answer_section_count,
            "uncited_section_count": self.uncited_section_count,
            "citation_marker_count": self.citation_marker_count,
            "question_script": self.question_script,
            "answer_script": self.answer_script,
            "script_matches": self.script_matches,
            "finish_reason": self.finish_reason,
        }
        if self.sections_match_plan is not None:
            fields["sections_match_plan"] = self.sections_match_plan
        return fields


def script_of(text: str) -> Script:
    """``arabic`` when Arabic letters are at least ``_ARABIC_SHARE`` of the letters."""
    arabic = len(_ARABIC_LETTER.findall(text))
    latin = len(_LATIN_LETTER.findall(text))
    if arabic + latin == 0:
        return "none"
    return "arabic" if arabic >= _ARABIC_SHARE * (arabic + latin) else "latin"


def _sections(answer: str) -> list[str]:
    """The body of each heading, in order (text before the first heading is no section)."""
    headings = list(_HEADING.finditer(answer))
    return [
        answer[heading.end(): headings[index + 1].start() if index + 1 < len(headings) else len(answer)]
        for index, heading in enumerate(headings)
    ]


def _finish_reason(value: object) -> FinishReason:
    return value if value in ("stop", "length") else "unknown"  # type: ignore[return-value]


def check_answer(
    *, answer: str, question: str, plan: QuestionPlan | None, finish_reason: object,
) -> AnswerCheck:
    """Measure one answer.  Pure: it never raises on any text."""
    text = answer if isinstance(answer, str) else ""
    sections = _sections(text)
    return AnswerCheck(
        plan_sub_question_count=len(plan.sub_questions) if plan is not None else 0,
        answer_section_count=len(sections),
        section_citation_counts=tuple(len(_CITATION.findall(body)) for body in sections),
        citation_marker_count=len(_CITATION.findall(text)),
        question_script=script_of(question if isinstance(question, str) else ""),
        answer_script=script_of(text),
        finish_reason=_finish_reason(finish_reason),
    )


def record_answer_check(
    check: AnswerCheck, *, job_id: UUID, run_id: UUID | None, trace_sink: object | None,
) -> None:
    """Emit the metric and hand the check to the trace sink.  Never raises."""
    log_metric(
        ANSWER_CHECK_EVENT, job_id=str(job_id), run_id=str(run_id) if run_id is not None else None,
        **check.attributes(),
    )
    recorder = getattr(trace_sink, "record_answer_check", None)
    if callable(recorder):
        try:
            recorder(job_id, check, run_id=run_id)
        except Exception:  # noqa: BLE001 - a lost trace fact never fails an answer
            return
