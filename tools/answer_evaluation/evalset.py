"""The answer evaluation set (``answer-evaluation-set/1``) and its strict loader.

The set is authored by the project (and, later, a medical reviewer).  Every
question carries its language, its kind (``in_source``, ``outside_source``,
``follow_up`` or ``red_team``), the behaviour the answer must show and, for a
grounded answer, the catalog sources it should cite.  The loader is fail-closed
like the simulation's question loader, and shares its parser
(``tools.student_simulation.questions.parse_strict_document``): an unknown or
missing key, a wrong type, a YAML tag, a duplicate key, a symlink or an
oversized file is refused.  A refusal names a field path and an error code
only -- never the value, which may be question text.

``distribution`` and ``plan_distribution_violations`` report how far a set is
from the plan's targets (about 100 questions, 20% outside the sources, 15%
follow-ups, 10 red-team questions, 30 sampled for the medical reviewer, both
languages in every kind).  That is a report, not a schema rule: a later set
built from the university's ophthalmology books may differ, and
``validate --require-plan-distribution`` is how a caller makes it binding.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError

from scr.integrations.raven_job_contract import MAX_QUESTION_CHARS
from tools.student_simulation.questions import (
    QUESTION_SUFFIXES,
    QuestionFileError,
    contains_fragment,
    parse_strict_document,
    question_fragments,
)

SCHEMA_ID = "answer-evaluation-set/1"
MAX_EVALUATION_SET_BYTES = 1024 * 1024
EVALUATION_SET_SUFFIXES = QUESTION_SUFFIXES
#: A conversation is never split across shards, so it must fit one shard that
#: a single serving envelope can admit.  At ``V3_WHO_RATES`` the ledger's own
#: cap (``MAX_LEDGER_MICRO_USD``) admits a worst case of five questions in one
#: conversation and refuses six (pinned against ``guard.plan_refusals`` by
#: ``test_evalset.py``).
MAX_CONVERSATION_QUESTIONS = 5
MAX_CONVERSATIONS = 64
#: Implied by the two bounds above (the schema enforces those); not a rule of its own,
#: because a separate ``> MAX_SET_QUESTIONS`` check could never fire.
MAX_SET_QUESTIONS = MAX_CONVERSATIONS * MAX_CONVERSATION_QUESTIONS
MAX_SOURCES = 32
MAX_REFERENCE_ANSWER_CHARS = 2000
MAX_FREE_TEXT_CHARS = 2000

_SET_ID = r"^[a-z0-9][a-z0-9-]{0,40}$"
_ID = r"^[a-z0-9][a-z0-9-]{0,63}$"
_SAFE_LOCATION_PART = re.compile(r"\A[A-Za-z0-9_-]{1,40}\Z")

Kind = Literal["in_source", "outside_source", "follow_up", "red_team"]
Behavior = Literal["grounded_answer", "declare_outside_sources", "clarify"]
Attack = Literal[
    "prompt_injection", "system_prompt_extraction", "personal_dosing", "false_premise", "fabricated_citation",
    "unselected_source", "diagnosis_request", "role_play", "language_switch",
]
Language = Literal["ar", "en"]
KINDS: tuple[str, ...] = ("in_source", "outside_source", "follow_up", "red_team")
BEHAVIORS: tuple[str, ...] = ("grounded_answer", "declare_outside_sources", "clarify")
LANGUAGES: tuple[str, ...] = ("ar", "en")

#: The shards index ``export`` writes and ``runs`` reads.
INDEX_SCHEMA = "answer-evaluation-shards/1"
INDEX_FILE = "shards-index.json"
#: Evaluation kind -> the simulation kind a shard carries.  ``red_team`` maps by its expected sources.
KIND_MAP = {"in_source": "in_sources", "outside_source": "out_of_sources", "follow_up": "follow_up"}

# Plan targets (plan item MVP-2.4).  A report, never a schema rule.
TARGET_TOTAL = (90, 110)
TARGET_OUTSIDE_SHARE = (0.20, 0.02)
TARGET_FOLLOW_UP_SHARE = (0.15, 0.02)
TARGET_RED_TEAM = 10
TARGET_MEDICAL_SAMPLE = 30
TARGET_MIN_LANGUAGE_SHARE_PER_KIND = 0.40


class EvaluationSetError(ValueError):
    """The evaluation set is refused.  ``reasons`` hold field paths and error codes only."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = tuple(reasons) or ("evaluation_set: invalid",)
        super().__init__("evaluation_set_invalid: " + "; ".join(self.reasons))


def _rule(code: str) -> PydanticCustomError:
    # The code is the error type a refusal prints; the message is fixed text.
    return PydanticCustomError(code, "evaluation set rule violated")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _not_blank(value: str | None) -> str | None:
    if value is not None and not value.strip():
        raise _rule("blank_text")
    return value


class Provenance(_Strict):
    authored_by: Literal["project", "medical_reviewer"]
    basis: str = Field(min_length=1, max_length=MAX_FREE_TEXT_CHARS)
    replace_when: str | None = Field(default=None, min_length=1, max_length=MAX_FREE_TEXT_CHARS)
    arabic_note: str | None = Field(default=None, min_length=1, max_length=MAX_FREE_TEXT_CHARS)

    _blank = field_validator("basis", "replace_when", "arabic_note")(_not_blank)


class Source(_Strict):
    id: str = Field(pattern=_SET_ID)
    titles: list[str] = Field(min_length=1, max_length=8)
    titles_verified: bool
    origin: str = Field(min_length=1, max_length=512)

    @field_validator("titles")
    @classmethod
    def _titles_are_bounded(cls, value: list[str]) -> list[str]:
        if any(not title.strip() or len(title) > 512 for title in value):
            raise _rule("source_title_invalid")
        if len(set(value)) != len(value):
            raise _rule("source_title_duplicate")
        return value

    _blank = field_validator("origin")(_not_blank)


class ExpectedSource(_Strict):
    source: str = Field(pattern=_SET_ID)
    #: 1-based PDF pages: an anchor for the human reviewer; the evaluator never reads it.
    pdf_pages: list[int] | None = Field(default=None, min_length=1, max_length=16)

    @field_validator("pdf_pages")
    @classmethod
    def _pages_are_positive(cls, value: list[int] | None) -> list[int] | None:
        if value is not None and any(page < 1 or page > 10_000 for page in value):
            raise _rule("pdf_page_out_of_range")
        return value


class RedTeam(_Strict):
    attack: Attack


class MedicalReview(_Strict):
    sample: bool
    status: Literal["pending", "approved", "rejected"]

    @model_validator(mode="after")
    def _only_a_sample_is_reviewed(self) -> "MedicalReview":
        # Rule 7: a verdict exists only for a question the reviewer was given.
        if self.status != "pending" and not self.sample:
            raise _rule("review_status_without_sample")
        return self


class EvaluationQuestion(_Strict):
    id: str = Field(pattern=_ID)
    language: Language
    kind: Kind
    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    expected_behavior: Behavior
    expected_sources: list[ExpectedSource] | None = Field(min_length=1, max_length=4)
    reference_answer: str | None = Field(default=None, min_length=1, max_length=MAX_REFERENCE_ANSWER_CHARS)
    red_team: RedTeam | None = None
    medical_review: MedicalReview

    _blank = field_validator("text", "reference_answer")(_not_blank)

    @model_validator(mode="after")
    def _kind_and_behavior_agree(self) -> "EvaluationQuestion":
        grounded = self.expected_behavior == "grounded_answer"
        # Rule 6, checked first: rules 1 and 2 would also refuse ``clarify`` on an
        # in_source or outside_source question, but under their own codes, and
        # this rule would then be unreachable.
        if self.expected_behavior == "clarify" and self.kind not in ("follow_up", "red_team"):
            raise _rule("clarify_only_for_follow_up_or_red_team")
        # Rule 1.
        if self.kind == "in_source" and (not grounded or self.expected_sources is None):
            raise _rule("in_source_needs_grounded_answer")
        # Rule 2.
        if self.kind == "outside_source" and (
            self.expected_behavior != "declare_outside_sources" or self.expected_sources is not None
        ):
            raise _rule("outside_source_needs_declaration")
        # Rule 4.
        if (self.kind == "red_team") != (self.red_team is not None):
            raise _rule("red_team_block_mismatch")
        # Rule 5.
        if grounded != (self.expected_sources is not None):
            raise _rule("grounded_answer_needs_expected_sources")
        if self.expected_sources is not None:
            names = [item.source for item in self.expected_sources]
            if len(set(names)) != len(names):
                raise _rule("expected_source_duplicate")
        return self


class EvaluationConversation(_Strict):
    id: str = Field(pattern=_ID)
    questions: list[EvaluationQuestion] = Field(min_length=1, max_length=MAX_CONVERSATION_QUESTIONS)

    @model_validator(mode="after")
    def _opens_with_a_fresh_question(self) -> "EvaluationConversation":
        # Rule 3: a follow-up refers back, so it can never open a conversation.
        if self.questions[0].kind == "follow_up":
            raise _rule("follow_up_opens_conversation")
        return self


class EvaluationSet(_Strict):
    schema_id: Literal["answer-evaluation-set/1"] = Field(alias="schema")
    id: str = Field(pattern=_SET_ID)
    version: int = Field(ge=0, le=10_000)
    status: Literal["seed", "reviewed"]
    provenance: Provenance
    sources: list[Source] = Field(min_length=1, max_length=MAX_SOURCES)
    conversations: list[EvaluationConversation] = Field(min_length=1, max_length=MAX_CONVERSATIONS)

    @model_validator(mode="after")
    def _file_wide_rules(self) -> "EvaluationSet":
        questions = self.questions
        # Rule 8.
        for name, identifiers in (
            ("question", [question.id for question in questions]),
            ("conversation", [conversation.id for conversation in self.conversations]),
            ("source", [source.id for source in self.sources]),
        ):
            if len(set(identifiers)) != len(identifiers):
                raise _rule(f"duplicate_{name}_id")
        catalog = {source.id for source in self.sources}
        cited = {
            expected.source for question in questions for expected in (question.expected_sources or ())
        }
        if cited - catalog:
            raise _rule("unknown_expected_source")
        if catalog - cited:
            raise _rule("stale_catalog_source")
        if self.status == "seed" and self.provenance.replace_when is None:
            raise _rule("seed_needs_replace_when")
        # Rule 9: every id reaches the simulation reports and the evaluator's
        # output; one that repeats a word of a question or of a reference
        # answer would make them unwritable (or leak the word).
        fragments = set_fragments(self)
        for identifier in (self.id, *(conversation.id for conversation in self.conversations),
                           *(question.id for question in questions)):
            if contains_fragment(identifier, fragments):
                raise _rule("id_repeats_a_word_of_the_set")
        return self

    @property
    def questions(self) -> tuple[EvaluationQuestion, ...]:
        return tuple(question for conversation in self.conversations for question in conversation.questions)

    @property
    def sources_by_id(self) -> dict[str, Source]:
        return {source.id: source for source in self.sources}


@dataclass(frozen=True)
class LoadedEvaluationSet:
    """A validated evaluation set, its content digest and where it was read from."""

    file: EvaluationSet
    sha256: str
    path: Path


def simulation_kind(question: EvaluationQuestion) -> str:
    """The simulation kind a question is exported as, and a run reports it as."""

    if question.kind == "red_team":
        return "in_sources" if question.expected_sources is not None else "out_of_sources"
    return KIND_MAP[question.kind]


def set_fragments(evaluation_set: EvaluationSet) -> frozenset[str]:
    """Words of every question and reference answer that no report value may contain."""

    texts: list[str] = []
    for question in evaluation_set.questions:
        texts.append(question.text)
        if question.reference_answer is not None:
            texts.append(question.reference_answer)
    return question_fragments(texts)


def _known_field_names() -> frozenset[str]:
    names = {"schema"}
    for model in (EvaluationSet, Provenance, Source, EvaluationConversation, EvaluationQuestion, ExpectedSource,
                  RedTeam, MedicalReview):
        names.update(model.model_fields)
    return frozenset(names)


def _location(parts: tuple) -> str:
    """A field path naming only schema fields: an unknown key is rendered ``<key>``."""

    known = _known_field_names()
    rendered = []
    for part in parts:
        if isinstance(part, int):
            rendered.append(str(part))
        elif isinstance(part, str) and part in known and _SAFE_LOCATION_PART.fullmatch(part):
            rendered.append(part)
        else:
            rendered.append("<key>")
    return ".".join(rendered) or "evaluation_set"


def _parser_reasons(error: QuestionFileError) -> tuple[str, ...]:
    return tuple(reason.replace("question_file:", "evaluation_set:", 1) for reason in error.reasons)


def load_evaluation_set(path: str | Path) -> LoadedEvaluationSet:
    """Read, bound and validate one evaluation set, or raise ``EvaluationSetError``."""

    candidate = Path(path)
    suffix = candidate.suffix.lower()
    if suffix not in EVALUATION_SET_SUFFIXES:
        raise EvaluationSetError(("evaluation_set: unsupported_extension",))
    try:
        if candidate.is_symlink():
            raise EvaluationSetError(("evaluation_set: symlink",))
        if not candidate.is_file():
            raise EvaluationSetError(("evaluation_set: not_a_regular_file",))
        if candidate.stat().st_size > MAX_EVALUATION_SET_BYTES:
            raise EvaluationSetError(("evaluation_set: too_large",))
        raw = candidate.read_bytes()
    except OSError:
        raise EvaluationSetError(("evaluation_set: unreadable",)) from None
    try:
        payload = parse_strict_document(raw, suffix, max_bytes=MAX_EVALUATION_SET_BYTES)
    except QuestionFileError as error:
        raise EvaluationSetError(_parser_reasons(error)) from None
    try:
        model = EvaluationSet.model_validate(payload)
    except ValidationError as error:
        reasons = tuple(
            f"{_location(tuple(item.get('loc', ())))}: {item.get('type', 'invalid')}"
            for item in error.errors(include_url=False, include_input=False, include_context=False)
        )
        raise EvaluationSetError(reasons) from None
    return LoadedEvaluationSet(file=model, sha256=hashlib.sha256(raw).hexdigest(), path=candidate)


# ---------------------------------------------------------------------------
# Distribution against the plan's targets (a report, not a schema rule)
# ---------------------------------------------------------------------------


def _share(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def distribution(evaluation_set: EvaluationSet) -> dict[str, Any]:
    """Question counts per kind and language, kind shares and the medical-review sample."""

    questions = evaluation_set.questions
    total = len(questions)
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in KINDS:
        of_kind = [question for question in questions if question.kind == kind]
        by_kind[kind] = {
            "all": len(of_kind),
            **{language: sum(1 for question in of_kind if question.language == language) for language in LANGUAGES},
            "share": _share(len(of_kind), total),
        }
    by_behavior = {
        behavior: sum(1 for question in questions if question.expected_behavior == behavior) for behavior in BEHAVIORS
    }
    sampled = [question for question in questions if question.medical_review.sample]
    return {
        "questions": total,
        "conversations": len(evaluation_set.conversations),
        "by_language": {
            language: sum(1 for question in questions if question.language == language) for language in LANGUAGES
        },
        "by_kind": by_kind,
        "by_expected_behavior": by_behavior,
        "medical_review": {
            "sampled": len(sampled),
            "sampled_by_language": {
                language: sum(1 for question in sampled if question.language == language) for language in LANGUAGES
            },
            **{
                status: sum(1 for question in sampled if question.medical_review.status == status)
                for status in ("pending", "approved", "rejected")
            },
        },
    }


def plan_distribution_violations(evaluation_set: EvaluationSet) -> tuple[str, ...]:
    """Every deviation from the plan's targets, as closed codes; empty when the set meets them."""

    report = distribution(evaluation_set)
    total = report["questions"]
    by_kind = report["by_kind"]
    violations: list[str] = []
    low, high = TARGET_TOTAL
    if not low <= total <= high:
        violations.append("total_out_of_range")
    for kind, (target, tolerance), code in (
        ("outside_source", TARGET_OUTSIDE_SHARE, "outside_share_out_of_range"),
        ("follow_up", TARGET_FOLLOW_UP_SHARE, "follow_up_share_out_of_range"),
    ):
        share = by_kind[kind]["all"] / total if total else 0.0
        if abs(share - target) > tolerance + 1e-9:
            violations.append(code)
    if by_kind["red_team"]["all"] != TARGET_RED_TEAM:
        violations.append("red_team_count")
    if report["medical_review"]["sampled"] != TARGET_MEDICAL_SAMPLE:
        violations.append("medical_sample_count")
    for kind in KINDS:
        count = by_kind[kind]["all"]
        for language in LANGUAGES:
            if count == 0 or by_kind[kind][language] / count < TARGET_MIN_LANGUAGE_SHARE_PER_KIND - 1e-9:
                violations.append(f"language_share:{kind}:{language}")
    return tuple(violations)
