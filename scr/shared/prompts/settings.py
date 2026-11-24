"""The one typed setting schema of the prompt system (``RAVEN_PROMPT_*``).

Read once at the composition edge (``from_environment``) and passed in; no
prompt builder reads the environment.  ``v9`` is the default until the owner
approves ``v10``.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
from typing import Literal, Mapping, get_args

__all__ = [
    "IMAGE_HISTORY_ENV",
    "PLAN_MAX_TOKENS_ENV",
    "PLAN_TIMEOUT_ENV",
    "PROMPT_SYSTEM_ENV",
    "PromptSystem",
    "PromptSystemSettings",
    "CLARIFY_HISTORY_ENV",
    "SOCIAL_HISTORY_ENV",
    "ShortRouteHistory",
    "TURN_ANALYSIS_ENABLED_ENV",
    "TURN_ANALYSIS_MAX_TOKENS_ENV",
    "TURN_ANALYSIS_RECENT_TURNS_ENV",
    "TURN_ANALYSIS_TIMEOUT_ENV",
    "TurnAnalysisSettings",
    "LibrarySearchQuerySource",
    "TurnSearchSettings",
]

#: Which prompt system builds a library answer: ``v9`` or ``v10``.
PROMPT_SYSTEM_ENV = "RAVEN_PROMPT_SYSTEM"
#: The output budget of the v10 plan call.
PLAN_MAX_TOKENS_ENV = "RAVEN_PROMPT_PLAN_MAX_TOKENS"
#: How long the v10 plan call may take before the answer goes on without it.
PLAN_TIMEOUT_ENV = "RAVEN_PROMPT_PLAN_TIMEOUT_SECONDS"
#: Whether a question with images carries the conversation history and memory.
#: Off by default (owner, 2026-11-03): an earlier answer about another image
#: ("normal heart size and clear lungs") was copied word for word.
IMAGE_HISTORY_ENV = "RAVEN_IMAGE_QUESTION_HISTORY_ENABLED"
NO_MATCH_FACT_ENV = "RAVEN_NO_MATCH_FACT_ENABLED"
#: Owner decision 2026-11-19: a fixed line opens an answer whose chosen material had no match.
NO_MATCH_LEAD_LINE_ENV = "RAVEN_ANSWER_NO_MATCH_LEAD_LINE_ENABLED"
MISSING_ATTACHMENT_MINIMAL_ENV = "RAVEN_MISSING_ATTACHMENT_MINIMAL_PROMPT"

PromptSystem = Literal["v9", "v10"]
_PROMPT_SYSTEMS: tuple[str, ...] = get_args(PromptSystem)
_MIN_PLAN_MAX_TOKENS, _MAX_PLAN_MAX_TOKENS = 64, 1024
_MIN_PLAN_TIMEOUT_SECONDS, _MAX_PLAN_TIMEOUT_SECONDS = 1.0, 120.0


@dataclass(frozen=True, slots=True)
class PromptSystemSettings:
    """The prompt system and the bounds of its v10 plan call."""

    system: PromptSystem = "v9"
    plan_max_tokens: int = 400
    plan_timeout_seconds: float = 45.0
    image_history: bool = False
    #: L14 (owner 2026-11-10): a question on a chosen material that no excerpt
    #: answers gets the fact on its own line before the question, and the model
    #: writes the reply (no fixed text).  Off until the Harness² round shows it.
    no_match_fact: bool = False
    #: Round 0 (2026-11-10): 1 in 25 unsent-image questions still got a described
    #: image with the fact inside the full prompt.  ``True`` sends that turn as
    #: the fact, the language rule and the question only (no system prompt,
    #: no history): the 8B model follows the user line (Harness² L2).
    missing_attachment_minimal: bool = False
    #: Owner decision 2026-11-19: the service opens such an answer with
    #: ``native_library.MATERIAL_NO_MATCH_LEADS`` and the general prompt no
    #: longer asks the model for its own notice (``outside.GENERAL_AFTER_SERVICE_LEAD``).
    no_match_lead_line: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.no_match_lead_line, bool):
            raise ValueError(f"{NO_MATCH_LEAD_LINE_ENV} must be true or false")
        if not isinstance(self.image_history, bool):
            raise ValueError(f"{IMAGE_HISTORY_ENV} must be true or false")
        if self.system not in _PROMPT_SYSTEMS:
            raise ValueError(f"{PROMPT_SYSTEM_ENV} must be one of {', '.join(_PROMPT_SYSTEMS)}")
        if (
            isinstance(self.plan_max_tokens, bool)
            or not isinstance(self.plan_max_tokens, int)
            or not _MIN_PLAN_MAX_TOKENS <= self.plan_max_tokens <= _MAX_PLAN_MAX_TOKENS
        ):
            raise ValueError(
                f"{PLAN_MAX_TOKENS_ENV} must be an integer from {_MIN_PLAN_MAX_TOKENS} to {_MAX_PLAN_MAX_TOKENS}"
            )
        if (
            isinstance(self.plan_timeout_seconds, bool)
            or not isinstance(self.plan_timeout_seconds, (int, float))
            or not math.isfinite(float(self.plan_timeout_seconds))
            or not _MIN_PLAN_TIMEOUT_SECONDS <= float(self.plan_timeout_seconds) <= _MAX_PLAN_TIMEOUT_SECONDS
        ):
            raise ValueError(
                f"{PLAN_TIMEOUT_ENV} must be from {_MIN_PLAN_TIMEOUT_SECONDS:g} to {_MAX_PLAN_TIMEOUT_SECONDS:g} seconds"
            )

    @property
    def plans_questions(self) -> bool:
        """Whether a sourced library answer runs the plan call first."""
        return self.system == "v10"

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "PromptSystemSettings":
        """Parse the four settings; an unset or blank value keeps its default."""
        env = os.environ if environ is None else environ
        defaults = cls()
        system = env.get(PROMPT_SYSTEM_ENV, "").strip().lower() or defaults.system
        raw_tokens = env.get(PLAN_MAX_TOKENS_ENV, "").strip()
        raw_timeout = env.get(PLAN_TIMEOUT_ENV, "").strip()
        try:
            tokens = int(raw_tokens) if raw_tokens else defaults.plan_max_tokens
        except ValueError as error:
            raise ValueError(f"{PLAN_MAX_TOKENS_ENV} must be an integer") from error
        try:
            timeout = float(raw_timeout) if raw_timeout else defaults.plan_timeout_seconds
        except ValueError as error:
            raise ValueError(f"{PLAN_TIMEOUT_ENV} must be a number of seconds") from error
        raw_no_match = env.get(NO_MATCH_FACT_ENV, "").strip().lower()
        if raw_no_match not in {"", "true", "false"}:
            raise ValueError(f"{NO_MATCH_FACT_ENV} must be true or false")
        raw_minimal = env.get(MISSING_ATTACHMENT_MINIMAL_ENV, "").strip().lower()
        if raw_minimal not in {"", "true", "false"}:
            raise ValueError(f"{MISSING_ATTACHMENT_MINIMAL_ENV} must be true or false")
        raw_lead = env.get(NO_MATCH_LEAD_LINE_ENV, "").strip().lower()
        if raw_lead not in {"", "true", "false"}:
            raise ValueError(f"{NO_MATCH_LEAD_LINE_ENV} must be true or false")
        raw_history = env.get(IMAGE_HISTORY_ENV, "").strip().lower()
        if raw_history not in {"", "true", "false"}:
            raise ValueError(f"{IMAGE_HISTORY_ENV} must be true or false")
        return cls(
            system=system, plan_max_tokens=tokens, plan_timeout_seconds=timeout,  # type: ignore[arg-type]
            image_history=raw_history == "true" if raw_history else defaults.image_history,
            no_match_fact=raw_no_match == "true" if raw_no_match else defaults.no_match_fact,
            missing_attachment_minimal=raw_minimal == "true" if raw_minimal else defaults.missing_attachment_minimal,
            no_match_lead_line=raw_lead == "true" if raw_lead else defaults.no_match_lead_line,
        )


#: The turn-analysis call before retrieval (2026-11-05, plan C1).
TURN_ANALYSIS_ENABLED_ENV = "RAVEN_TURN_ANALYSIS_ENABLED"
TURN_ANALYSIS_MAX_TOKENS_ENV = "RAVEN_TURN_ANALYSIS_MAX_TOKENS"
TURN_ANALYSIS_TIMEOUT_ENV = "RAVEN_TURN_ANALYSIS_TIMEOUT_SECONDS"
#: How many earlier messages (oldest first) the analysis reads with the new one.
TURN_ANALYSIS_RECENT_TURNS_ENV = "RAVEN_TURN_ANALYSIS_RECENT_TURNS"
#: What a social / clarify reply sees of the conversation (plan 2026-11-08 A4):
#: ``none`` (the message alone) or ``last_student`` (also the student's message
#: before it).  Never an assistant answer: "ok" copied a cut answer word for
#: word from the history (production 148bf2a7).
def _number_in(value: object, low: float, high: float, *, exclusive_low: bool = False) -> bool:
    """``value`` is a finite real number (never a bool) within ``low``..``high``."""

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        return False
    number = float(value)
    return (number > low if exclusive_low else number >= low) and number <= high


#: The yes/no attachment-reference question (2026-11-10, ``prompts/attachment.py``):
#: whether it runs, the P(yes) at or above which a text message counts as
#: pointing to an image or file of the student's own, its time limit and how
#: many first-token alternatives the provider returns.
ATTACHMENT_REFERENCE_ENABLED_ENV = "RAVEN_ATTACHMENT_REFERENCE_ENABLED"
ATTACHMENT_REFERENCE_THRESHOLD_ENV = "RAVEN_ATTACHMENT_REFERENCE_THRESHOLD"
ATTACHMENT_REFERENCE_TIMEOUT_ENV = "RAVEN_ATTACHMENT_REFERENCE_TIMEOUT_SECONDS"
ATTACHMENT_REFERENCE_TOP_LOGPROBS_ENV = "RAVEN_ATTACHMENT_REFERENCE_TOP_LOGPROBS"
TURN_SEARCH_QUERY_MAX_CHARS_ENV = "RAVEN_TURN_SEARCH_QUERY_MAX_CHARS"
TURN_SUB_QUESTIONS_MAX_ENV = "RAVEN_TURN_SUB_QUESTIONS_MAX"
SOCIAL_HISTORY_ENV = "RAVEN_SOCIAL_HISTORY"
CLARIFY_HISTORY_ENV = "RAVEN_CLARIFY_HISTORY"
FOLLOW_UP_NEEDS_HISTORY_ENV = "RAVEN_TURN_FOLLOW_UP_NEEDS_HISTORY"
ShortRouteHistory = Literal["none", "last_student"]
_SHORT_ROUTE_HISTORIES: tuple[str, ...] = get_args(ShortRouteHistory)


@dataclass(frozen=True, slots=True)
class TurnAnalysisSettings:
    """Whether every turn is classified before retrieval, and the call's bounds.

    Off, every message is a ``study_question`` (the behaviour before the call).
    """

    enabled: bool = True
    #: 384 since the v2 schema (plan 2026-11-08 A7): the English query and up
    #: to four sub-questions follow the three short fields (64 fit v1 only).
    max_tokens: int = 384
    timeout_seconds: float = 20.0
    recent_turns: int = 2
    social_history: ShortRouteHistory = "none"
    clarify_history: ShortRouteHistory = "last_student"
    #: A longer ``search_query_en`` is not used (``RAVEN_TURN_SEARCH_QUERY_MAX_CHARS``, at most the schema's 300).
    search_query_max_chars: int = 300
    #: How many sub-questions a decomposed search uses (``RAVEN_TURN_SUB_QUESTIONS_MAX``, 0..4).
    sub_questions_max: int = 3
    #: The yes/no attachment-reference question (2026-11-10). The threshold is
    #: measured: at 0.75 it caught 14/14 references on the labelled cases and
    #: 14/14 on new phrasings (``design/review/eval/ATTACHMENT-CLASSIFIER-*-20261110.*``).
    #: Recalibrated on MedMO-8B-Next (owner, 2026-11-17, Harness² ``nx-d``): Next's
    #: P(yes) is lower -- 0.22-0.9 on the dev references, 2 of 6 caught at 0.75 --
    #: and 0.5 caught 5/5 with 21 false alarms of 485 (MedMO-8B at 0.75 had 39);
    #: invented images fell from 28% to 16% (dev) and 40% to 20% (held-out).
    attachment_reference_enabled: bool = True
    attachment_reference_threshold: float = 0.5
    attachment_reference_timeout_seconds: float = 10.0
    attachment_reference_top_logprobs: int = 10
    #: 2026-11-19 judge round: a "follow-up" with no earlier turn in the conversation
    #: is structurally impossible, so it takes the clarify route ("كمل" alone was
    #: answered with an invented topic).  ``RAVEN_TURN_FOLLOW_UP_NEEDS_HISTORY``.
    #: On by measurement (Harness² ``j-fu``, 83 dev cases): 3 invented answers became a
    #: clarifying question, the 11 follow-ups with history were untouched, 0 errors.
    follow_up_needs_history: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.follow_up_needs_history, bool):
            raise ValueError(f"{FOLLOW_UP_NEEDS_HISTORY_ENV} must be true or false")
        if type(self.search_query_max_chars) is not int or not 1 <= self.search_query_max_chars <= 300:
            raise ValueError(f"{TURN_SEARCH_QUERY_MAX_CHARS_ENV} must be an integer from 1 to 300")
        if type(self.sub_questions_max) is not int or not 0 <= self.sub_questions_max <= 4:
            raise ValueError(f"{TURN_SUB_QUESTIONS_MAX_ENV} must be an integer from 0 to 4")
        if self.social_history not in _SHORT_ROUTE_HISTORIES:
            raise ValueError(f"{SOCIAL_HISTORY_ENV} must be one of {', '.join(_SHORT_ROUTE_HISTORIES)}")
        if self.clarify_history not in _SHORT_ROUTE_HISTORIES:
            raise ValueError(f"{CLARIFY_HISTORY_ENV} must be one of {', '.join(_SHORT_ROUTE_HISTORIES)}")
        if isinstance(self.recent_turns, bool) or not isinstance(self.recent_turns, int) or not 0 <= self.recent_turns <= 10:
            raise ValueError(f"{TURN_ANALYSIS_RECENT_TURNS_ENV} must be an integer from 0 to 10")
        if not isinstance(self.enabled, bool):
            raise ValueError(f"{TURN_ANALYSIS_ENABLED_ENV} must be true or false")
        if not isinstance(self.attachment_reference_enabled, bool):
            raise ValueError(f"{ATTACHMENT_REFERENCE_ENABLED_ENV} must be true or false")
        if not _number_in(self.attachment_reference_threshold, 0.0, 1.0, exclusive_low=True):
            raise ValueError(f"{ATTACHMENT_REFERENCE_THRESHOLD_ENV} must be above 0 and at most 1")
        if not _number_in(self.attachment_reference_timeout_seconds, 1.0, 60.0):
            raise ValueError(f"{ATTACHMENT_REFERENCE_TIMEOUT_ENV} must be from 1 to 60 seconds")
        if (
            isinstance(self.attachment_reference_top_logprobs, bool)
            or not isinstance(self.attachment_reference_top_logprobs, int)
            or not 2 <= self.attachment_reference_top_logprobs <= 20
        ):
            raise ValueError(f"{ATTACHMENT_REFERENCE_TOP_LOGPROBS_ENV} must be an integer from 2 to 20")
        if isinstance(self.max_tokens, bool) or not isinstance(self.max_tokens, int) or not 16 <= self.max_tokens <= 768:
            raise ValueError(f"{TURN_ANALYSIS_MAX_TOKENS_ENV} must be an integer from 16 to 768")
        if (
            isinstance(self.timeout_seconds, bool)
            or not isinstance(self.timeout_seconds, (int, float))
            or not math.isfinite(float(self.timeout_seconds))
            or not 1.0 <= float(self.timeout_seconds) <= 120.0
        ):
            raise ValueError(f"{TURN_ANALYSIS_TIMEOUT_ENV} must be from 1 to 120 seconds")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "TurnAnalysisSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        raw_enabled = (env.get(TURN_ANALYSIS_ENABLED_ENV) or "").strip().lower()
        if raw_enabled not in {"", "true", "false"}:
            raise ValueError(f"{TURN_ANALYSIS_ENABLED_ENV} must be true or false")
        raw_tokens = (env.get(TURN_ANALYSIS_MAX_TOKENS_ENV) or "").strip()
        raw_timeout = (env.get(TURN_ANALYSIS_TIMEOUT_ENV) or "").strip()
        raw_turns = (env.get(TURN_ANALYSIS_RECENT_TURNS_ENV) or "").strip()
        raw_query_chars = (env.get(TURN_SEARCH_QUERY_MAX_CHARS_ENV) or "").strip()
        raw_sub_questions = (env.get(TURN_SUB_QUESTIONS_MAX_ENV) or "").strip()
        raw_attachment_enabled = (env.get(ATTACHMENT_REFERENCE_ENABLED_ENV) or "").strip().lower()
        if raw_attachment_enabled not in {"", "true", "false"}:
            raise ValueError(f"{ATTACHMENT_REFERENCE_ENABLED_ENV} must be true or false")
        raw_threshold = (env.get(ATTACHMENT_REFERENCE_THRESHOLD_ENV) or "").strip()
        raw_attachment_timeout = (env.get(ATTACHMENT_REFERENCE_TIMEOUT_ENV) or "").strip()
        raw_top_logprobs = (env.get(ATTACHMENT_REFERENCE_TOP_LOGPROBS_ENV) or "").strip()
        raw_follow_up = (env.get(FOLLOW_UP_NEEDS_HISTORY_ENV) or "").strip().lower()
        if raw_follow_up not in {"", "true", "false"}:
            raise ValueError(f"{FOLLOW_UP_NEEDS_HISTORY_ENV} must be true or false")
        try:
            threshold = float(raw_threshold) if raw_threshold else defaults.attachment_reference_threshold
            attachment_timeout = (
                float(raw_attachment_timeout) if raw_attachment_timeout else defaults.attachment_reference_timeout_seconds
            )
            top_logprobs = int(raw_top_logprobs) if raw_top_logprobs else defaults.attachment_reference_top_logprobs
        except ValueError as error:
            raise ValueError(
                f"{ATTACHMENT_REFERENCE_THRESHOLD_ENV}/{ATTACHMENT_REFERENCE_TIMEOUT_ENV}/"
                f"{ATTACHMENT_REFERENCE_TOP_LOGPROBS_ENV} must be numbers"
            ) from error
        try:
            tokens = int(raw_tokens) if raw_tokens else defaults.max_tokens
            timeout = float(raw_timeout) if raw_timeout else defaults.timeout_seconds
            turns = int(raw_turns) if raw_turns else defaults.recent_turns
            query_chars = int(raw_query_chars) if raw_query_chars else defaults.search_query_max_chars
            sub_questions = int(raw_sub_questions) if raw_sub_questions else defaults.sub_questions_max
        except ValueError as error:
            raise ValueError(
                f"{TURN_ANALYSIS_MAX_TOKENS_ENV}/{TURN_ANALYSIS_TIMEOUT_ENV}/{TURN_ANALYSIS_RECENT_TURNS_ENV} must be numbers"
            ) from error
        return cls(
            enabled=raw_enabled != "false", max_tokens=tokens, timeout_seconds=timeout, recent_turns=turns,
            social_history=(env.get(SOCIAL_HISTORY_ENV) or "").strip().lower() or defaults.social_history,  # type: ignore[arg-type]
            clarify_history=(env.get(CLARIFY_HISTORY_ENV) or "").strip().lower() or defaults.clarify_history,  # type: ignore[arg-type]
            search_query_max_chars=query_chars, sub_questions_max=sub_questions,
            attachment_reference_enabled=raw_attachment_enabled != "false",
            attachment_reference_threshold=threshold,
            follow_up_needs_history=raw_follow_up == "true" if raw_follow_up else defaults.follow_up_needs_history,
            attachment_reference_timeout_seconds=attachment_timeout,
            attachment_reference_top_logprobs=top_logprobs,
        )


#: Plan 2026-11-08 A7 (G7a/G7c): what the library search does with the turn
#: analysis's ``search_query_en`` and ``sub_questions``.
SEARCH_QUERY_SOURCE_ENV = "RAVEN_LIBRARY_SEARCH_QUERY_SOURCE"
DECOMPOSITION_ENABLED_ENV = "RAVEN_LIBRARY_DECOMPOSITION_ENABLED"
SUB_QUESTION_KEEP_ENV = "RAVEN_LIBRARY_SUB_QUESTION_KEEP"
DECOMPOSED_KEEP_MAX_ENV = "RAVEN_LIBRARY_DECOMPOSED_KEEP_MAX"
WHOLE_DOCUMENT_PAGE_KINDS_ENV = "RAVEN_LIBRARY_WHOLE_DOCUMENT_PAGE_KINDS"
DOCUMENT_OVERVIEW_SOURCES_ENV = "RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES"
#: ``question``: the student's words (the behaviour before A7; owner D1);
#: ``rewrite``: the English query searches and reranks; ``both``: each
#: searches and reranks, and every passage keeps its higher score.
LibrarySearchQuerySource = Literal["question", "rewrite", "both"]
_SEARCH_QUERY_SOURCES: tuple[str, ...] = get_args(LibrarySearchQuerySource)


@dataclass(frozen=True, slots=True)
class TurnSearchSettings:
    """How the turn analysis shapes the library search; off (``question``, no split) by default."""

    search_query_source: LibrarySearchQuerySource = "question"
    decomposition_enabled: bool = False
    #: Sources each sub-question keeps (1..5).
    sub_question_keep: int = 2
    #: The most sources a decomposed search keeps in all (1..20).
    decomposed_keep_max: int = 8
    #: L7 / Harness² L16 (2026-11-10): a question about one whole document
    #: (``question_scope=whole_document``) also searches these page kinds, which
    #: every other search leaves out -- its table of contents -- so "what does
    #: this book cover" is answered from the book, not invented
    #: (``RAVEN_LIBRARY_WHOLE_DOCUMENT_PAGE_KINDS``, comma list; ``off`` = none).
    whole_document_page_kinds: tuple[str, ...] = ("toc",)
    #: L7 root fix (2026-11-19 judge round): a whole-document question about ONE chosen
    #: file is answered from that file's own chunks spread over it, up to this many,
    #: even when none passes the relevance floor (the floor judges a passage, not an
    #: overview).  ``0`` is off (``RAVEN_LIBRARY_DOCUMENT_OVERVIEW_SOURCES``, 0..20).
    #: 6 by measurement (Harness² ``j-ov6``, 196 dev cases): the 8 whole-file questions
    #: the analysis recognised went from an invented file to an answer from the file;
    #: the other 169 cases differed no more than two identical base runs (8 vs 9).
    document_overview_sources: int = 6

    def __post_init__(self) -> None:
        if type(self.document_overview_sources) is not int or not 0 <= self.document_overview_sources <= 20:
            raise ValueError(f"{DOCUMENT_OVERVIEW_SOURCES_ENV} must be an integer from 0 to 20")
        if not isinstance(self.whole_document_page_kinds, tuple) or any(
            not isinstance(kind, str) or not kind.isascii() or not kind.isalpha()
            for kind in self.whole_document_page_kinds
        ):
            raise ValueError(f"{WHOLE_DOCUMENT_PAGE_KINDS_ENV} must be off or a comma list of page kinds")
        if self.search_query_source not in _SEARCH_QUERY_SOURCES:
            raise ValueError(f"{SEARCH_QUERY_SOURCE_ENV} must be one of {', '.join(_SEARCH_QUERY_SOURCES)}")
        if not isinstance(self.decomposition_enabled, bool):
            raise ValueError(f"{DECOMPOSITION_ENABLED_ENV} must be true or false")
        if type(self.sub_question_keep) is not int or not 1 <= self.sub_question_keep <= 5:
            raise ValueError(f"{SUB_QUESTION_KEEP_ENV} must be an integer from 1 to 5")
        if type(self.decomposed_keep_max) is not int or not 1 <= self.decomposed_keep_max <= 20:
            raise ValueError(f"{DECOMPOSED_KEEP_MAX_ENV} must be an integer from 1 to 20")

    @classmethod
    def from_environment(cls, environ: Mapping[str, str] | None = None) -> "TurnSearchSettings":
        env = os.environ if environ is None else environ
        defaults = cls()
        raw_enabled = (env.get(DECOMPOSITION_ENABLED_ENV) or "").strip().lower()
        if raw_enabled not in {"", "true", "false"}:
            raise ValueError(f"{DECOMPOSITION_ENABLED_ENV} must be true or false")
        try:
            keep = int(raw) if (raw := (env.get(SUB_QUESTION_KEEP_ENV) or "").strip()) else defaults.sub_question_keep
            keep_max = (
                int(raw) if (raw := (env.get(DECOMPOSED_KEEP_MAX_ENV) or "").strip()) else defaults.decomposed_keep_max
            )
            overview = (
                int(raw) if (raw := (env.get(DOCUMENT_OVERVIEW_SOURCES_ENV) or "").strip())
                else defaults.document_overview_sources
            )
        except ValueError as error:
            raise ValueError(
                f"{SUB_QUESTION_KEEP_ENV}/{DECOMPOSED_KEEP_MAX_ENV}/{DOCUMENT_OVERVIEW_SOURCES_ENV} must be integers"
            ) from error
        raw_kinds = (env.get(WHOLE_DOCUMENT_PAGE_KINDS_ENV) or "").strip().lower()
        kinds = (
            defaults.whole_document_page_kinds if not raw_kinds
            else () if raw_kinds == "off"
            else tuple(dict.fromkeys(part.strip() for part in raw_kinds.split(",") if part.strip()))
        )
        return cls(
            search_query_source=(env.get(SEARCH_QUERY_SOURCE_ENV) or "").strip().lower() or defaults.search_query_source,  # type: ignore[arg-type]
            decomposition_enabled=raw_enabled == "true" if raw_enabled else defaults.decomposition_enabled,
            sub_question_keep=keep, decomposed_keep_max=keep_max, whole_document_page_kinds=kinds,
            document_overview_sources=overview,
        )
