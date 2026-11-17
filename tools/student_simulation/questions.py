"""The reviewed question file a simulation run asks, and its strict loader.

A question file is authored by the project for the isolated stack only: the
student must be synthetic (``@example.invalid``), the site must be the
isolated ``raven.localhost``, and a hard ceiling of ``MAX_QUESTIONS`` keeps a
typo from turning into a cost explosion.  The loader is fail-closed: an
unknown or missing key, a wrong type, a YAML tag, a symlink or an oversized
file is refused.  A refusal names the field path and the error type only --
never the offending value, because the value may be question text.
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from scr.DB.validation import validate_feedback_reason_code
from scr.integrations.raven_job_contract import MAX_QUESTION_CHARS
from tools.student_simulation.json_depth import require_json_depth

SCHEMA_ID = "student-simulation-questions/1"
ISOLATED_SITE = "raven.localhost"
SYNTHETIC_OWNER_SUFFIX = "@example.invalid"
#: Hard size ceiling: every question is at least one answer, one embedding and
#: one rerank call.
MAX_QUESTIONS = 20
MAX_CONVERSATIONS = 10
MAX_QUESTION_FILE_BYTES = 256 * 1024
#: Word fragments of a question that a report value may never contain.  Four,
#: not three: three-letter function words ("the", "and", "for") occur inside
#: random 10-character Raven message names often enough (about 5% of runs) to
#: make a report unwritable for no privacy gain; any content word is longer.
MIN_FRAGMENT_CHARS = 4
QUESTION_SUFFIXES = (".yaml", ".yml", ".json")
DEFAULT_QUESTION_FILE = Path(__file__).resolve().parent / "questions" / "smoke-5.yaml"

_ID = r"^[a-z0-9][a-z0-9-]{0,63}$"
_CHANNEL = r"^[a-z0-9]{1,140}$"
_REASON_CODE = re.compile(r"\A[a-z0-9_-]{1,64}\Z")
_STATE = r"^[a-z_]{1,32}$"
_SAFE_LOCATION_PART = re.compile(r"\A[A-Za-z0-9_-]{1,40}\Z")
_FRAGMENT_SPLIT = re.compile(r"[\W_]+", re.UNICODE)

# Mirrors ``scr.DB.validation.AnswerOutcome`` (pinned by a set-equality test):
# the harness reads the API, which publishes ``outside_sources`` as is (M5.3).
Outcome = Literal["model", "no_context", "clarification", "outside_sources"]
Language = Literal["ar", "en"]


class QuestionFileError(ValueError):
    """The question file is refused.  ``reasons`` hold field paths and error types only."""

    def __init__(self, reasons: tuple[str, ...]) -> None:
        self.reasons = tuple(reasons) or ("question_file: invalid",)
        super().__init__("questions_invalid: " + "; ".join(self.reasons))


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Expectations(_Strict):
    outcome_in: list[Outcome] | None = Field(default=None, min_length=1, max_length=4)
    citations_state_in: list[str] | None = Field(default=None, min_length=1, max_length=8)
    min_cited_labels: int | None = Field(default=None, ge=0, le=64)
    max_cited_labels: int | None = Field(default=None, ge=0, le=64)
    answer_language: Language | None = None

    @field_validator("citations_state_in")
    @classmethod
    def _states_are_identifiers(cls, value: list[str] | None) -> list[str] | None:
        if value is not None and any(re.fullmatch(_STATE, item) is None for item in value):
            raise ValueError("citations state must be a lowercase identifier")
        return value

    @model_validator(mode="after")
    def _bounds_are_ordered(self) -> "Expectations":
        if (
            self.min_cited_labels is not None
            and self.max_cited_labels is not None
            and self.min_cited_labels > self.max_cited_labels
        ):
            raise ValueError("min_cited_labels exceeds max_cited_labels")
        return self


class Question(_Strict):
    id: str = Field(pattern=_ID)
    language: Language
    kind: Literal["in_sources", "follow_up", "out_of_sources"]
    text: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)
    feedback: Literal["like", "dislike"] | None = None
    reason_code: str | None = None
    approve_memory: bool = False
    expect: Expectations | None = None

    @field_validator("text")
    @classmethod
    def _text_is_not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("question text is blank")
        return value

    @model_validator(mode="after")
    def _reason_needs_feedback(self) -> "Question":
        if self.reason_code is not None:
            if self.feedback is None:
                raise ValueError("reason_code requires feedback")
            validate_feedback_reason_code(self.reason_code)
            if _REASON_CODE.fullmatch(self.reason_code) is None:
                raise ValueError("reason_code must be a lowercase identifier")
        return self


class Conversation(_Strict):
    id: str = Field(pattern=_ID)
    questions: list[Question] = Field(min_length=1, max_length=MAX_QUESTIONS)

    @model_validator(mode="after")
    def _opens_with_a_fresh_question(self) -> "Conversation":
        if self.questions[0].kind == "follow_up":
            raise ValueError("a conversation cannot open with a follow_up")
        return self


class Student(_Strict):
    owner_user_id: str = Field(min_length=1, max_length=140)
    parent_channel_id: str = Field(pattern=_CHANNEL)

    @field_validator("owner_user_id")
    @classmethod
    def _synthetic_only(cls, value: str) -> str:
        local = value[: -len(SYNTHETIC_OWNER_SUFFIX)] if value.endswith(SYNTHETIC_OWNER_SUFFIX) else ""
        if not local or re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,120}", local) is None:
            raise ValueError("the student must be a synthetic @example.invalid identity")
        return value


class QuestionFile(_Strict):
    schema_id: Literal["student-simulation-questions/1"] = Field(alias="schema")
    id: str = Field(pattern=_ID)
    site: Literal["raven.localhost"]
    student: Student
    conversations: list[Conversation] = Field(min_length=1, max_length=MAX_CONVERSATIONS)

    @model_validator(mode="after")
    def _file_wide_rules(self) -> "QuestionFile":
        questions = [question for conversation in self.conversations for question in conversation.questions]
        if len(questions) > MAX_QUESTIONS:
            raise ValueError("more than the maximum number of questions")
        identifiers = [question.id for question in questions]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError("question ids must be unique")
        conversation_ids = [conversation.id for conversation in self.conversations]
        if len(set(conversation_ids)) != len(conversation_ids):
            raise ValueError("conversation ids must be unique")
        fragments = question_fragments(question.text for question in questions)
        for identifier in [self.id, *conversation_ids, *identifiers]:
            if contains_fragment(identifier, fragments):
                # Ids are written to every report; one that repeats a word of a
                # question would make the reports unwritable (or leak the word).
                raise ValueError("an id repeats a word of a question")
        return self

    @property
    def questions(self) -> tuple[Question, ...]:
        return tuple(question for conversation in self.conversations for question in conversation.questions)

    @property
    def question_count(self) -> int:
        return len(self.questions)


@dataclass(frozen=True)
class LoadedQuestions:
    """A validated question file, its content digest and where it was read from."""

    file: QuestionFile
    sha256: str
    path: Path


def question_fragments(texts) -> frozenset[str]:
    """Lower-cased word tokens of the questions that a report value may not contain."""

    fragments: set[str] = set()
    for text in texts:
        for token in _FRAGMENT_SPLIT.split(text.lower()):
            if len(token) >= MIN_FRAGMENT_CHARS and any(character.isalpha() for character in token):
                fragments.add(token)
    return frozenset(fragments)


def contains_fragment(value: str, fragments: frozenset[str]) -> bool:
    lowered = value.lower()
    return any(fragment in lowered for fragment in fragments)


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """``safe_load`` semantics plus a refusal of duplicate mapping keys."""


def _construct_unique_mapping(loader: _UniqueKeySafeLoader, node: yaml.MappingNode, deep: bool = False) -> dict:
    keys = [loader.construct_object(key, deep=deep) for key, _value in node.value]
    if len(keys) != len(set(map(repr, keys))):
        raise yaml.constructor.ConstructorError(None, None, "duplicate key", node.start_mark)
    return yaml.SafeLoader.construct_mapping(loader, node, deep=deep)


_UniqueKeySafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)


def _reject_duplicate_json_keys(pairs: list[tuple[str, object]]) -> dict:
    keys = [key for key, _value in pairs]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate key")
    return dict(pairs)


def _known_field_names() -> frozenset[str]:
    names = {"schema"}
    for model in (QuestionFile, Student, Conversation, Question, Expectations):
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
    return ".".join(rendered) or "question_file"


def parse_strict_document(raw: bytes, suffix: str, *, max_bytes: int) -> object:
    """Bound, decode and parse one ``.json`` or ``.yaml``/``.yml`` document, or raise ``QuestionFileError``.

    The one fail-closed parser every reviewed project file goes through (the
    question file here, the answer evaluation set in ``tools.answer_evaluation``):
    more than ``max_bytes``, not UTF-8, a duplicate mapping key (YAML and JSON),
    a YAML tag or an unparseable document is refused.  A refusal carries a code
    only -- parser messages quote the offending line, which may be question text.
    A document nested deeper than the interpreter's recursion limit (``[[[...``
    well under ``max_bytes``) is refused as ``unparseable`` too, never raised as
    a ``RecursionError`` whose exit code a caller would read as a result.
    """

    if len(raw) > max_bytes:
        raise QuestionFileError(("question_file: too_large",))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise QuestionFileError(("question_file: not_utf8",)) from None
    try:
        if suffix == ".json":
            value = json.loads(text, object_pairs_hook=_reject_duplicate_json_keys)
            require_json_depth(value, sys.getrecursionlimit())
            return value
        return yaml.load(text, Loader=_UniqueKeySafeLoader)  # noqa: S506 - a SafeLoader subclass
    except (ValueError, yaml.YAMLError, RecursionError):
        # Parser messages quote the offending line, which may be question text.
        raise QuestionFileError(("question_file: unparseable",)) from None


def _parse(raw: bytes, suffix: str) -> object:
    return parse_strict_document(raw, suffix, max_bytes=MAX_QUESTION_FILE_BYTES)


def load_question_file(path: str | Path) -> LoadedQuestions:
    """Read, bound and validate one question file, or raise ``QuestionFileError``."""

    candidate = Path(path)
    suffix = candidate.suffix.lower()
    if suffix not in QUESTION_SUFFIXES:
        raise QuestionFileError(("question_file: unsupported_extension",))
    try:
        if candidate.is_symlink():
            raise QuestionFileError(("question_file: symlink",))
        if not candidate.is_file():
            raise QuestionFileError(("question_file: not_a_regular_file",))
        if candidate.stat().st_size > MAX_QUESTION_FILE_BYTES:
            raise QuestionFileError(("question_file: too_large",))
        raw = candidate.read_bytes()
    except OSError:
        raise QuestionFileError(("question_file: unreadable",)) from None
    payload = _parse(raw, suffix)
    try:
        model = QuestionFile.model_validate(payload)
    except ValidationError as error:
        reasons = tuple(
            f"{_location(tuple(item.get('loc', ())))}: {item.get('type', 'invalid')}"
            for item in error.errors(include_url=False, include_input=False, include_context=False)
        )
        raise QuestionFileError(reasons) from None
    return LoadedQuestions(file=model, sha256=hashlib.sha256(raw).hexdigest(), path=candidate)
