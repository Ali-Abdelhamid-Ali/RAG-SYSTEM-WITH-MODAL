"""The ``eye_college.api.assistant.ask`` wire contract, reproduced exactly (WS3).

The mobile app talks to ``eye_college`` today; WS3 serves the same contract
from this API so the app changes only its base URL.  Everything here is pure:
the request model, the status vocabulary and the one typed table that maps
our job state and ``AnswerOutcome`` onto it, the success envelope, the turn
payload and the Frappe-shaped error body.  No I/O, no settings.

Success (HTTP 200)::

    {"message": {"data": {...turn...}, "meta": {"server_time": "<ISO-8601 with offset>"}}}

Errors (no envelope, like Frappe)::

    {"exc_type": "<Type>", "_server_messages": "[\\"{\\\\\\"message\\\\\\": \\\\\\"...\\\\\\"}\\"]"}

with 401 ``AuthenticationError``, 403 ``PermissionError``, 404
``DoesNotExistError``, 417 ``ValidationError`` (an invalid body is 417, not
422), 429 ``TooManyRequestsError``; and, for this API's own transient
refusals (identity source or queue unavailable, service not configured),
503 ``ServiceUnavailableError`` with ``Retry-After``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from typing import Any, Literal, get_args
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator

from scr.DB.validation import AnswerOutcome, RagChatJobState
from scr.shared.lms_access import native_lms_name

__all__ = [
    "AssistantAskRequest",
    "CITATION_TYPE",
    "STUDENT_FILE_CITATION_TYPE",
    "ERROR_TYPES",
    "MAX_QUESTION_CHARS",
    "MobileCitation",
    "MAX_SELECTED_FILES",
    "MAX_SELECTED_LESSONS",
    "MobileMaterial",
    "MobileMode",
    "MobileStatus",
    "MODEL_WAKING_MESSAGE",
    "MOBILE_STATUSES",
    "STATUS_MESSAGES",
    "TERMINAL_JOB_STATES",
    "TurnView",
    "envelope",
    "frappe_error_body",
    "iso_with_offset",
    "status_for_job",
    "turn_payload",
]

MAX_QUESTION_CHARS = 4_000
CITATION_TYPE = "published_course_lesson"
#: A citation of the student's own uploaded file (2026-11-04, the developer's question).
STUDENT_FILE_CITATION_TYPE = "student_file"

MobileMode = Literal["answer", "sources"]
#: What a question searches (2026-11-04): ``course`` the whole course (its books
#: and the student's own files, the default), ``selection`` only the named
#: ``lessons`` and ``files``, ``none`` no material at all (the model alone, no
#: citations).  The app's selection tab sends it with every question.
MobileMaterial = Literal["course", "selection", "none"]
#: The most lessons and own files one question may name.
MAX_SELECTED_LESSONS = 50
MAX_SELECTED_FILES = 20
#: ``eye_college``'s status vocabulary, exactly.
MobileStatus = Literal[
    "answered",
    "answer_partial",
    "no_sources",
    "search_incomplete",
    "no_answer",
    "provider_unavailable",
    "provider_invalid",
    "privacy_blocked",
    "invalid_request",
    "request_in_progress",
    "retention_unconfigured",
]
MOBILE_STATUSES: frozenset[str] = frozenset(get_args(MobileStatus))

#: The one fixed, student-facing line per status (``data.message``).
STATUS_MESSAGES: dict[str, str] = {
    "answered": "تمت الإجابة من مصادر المقرر.",
    "answer_partial": "الإجابة جزئية.",
    "no_sources": "لم أجد في مصادر المقرر ما يجيب عن السؤال.",
    "search_incomplete": "تعذّر البحث في مصادر المقرر الآن. حاول مرة أخرى.",
    "no_answer": "تعذّر الوصول إلى إجابة لهذا السؤال.",
    "provider_unavailable": "المساعد غير متاح الآن. حاول بعد قليل.",
    "provider_invalid": "تعذّر إنشاء إجابة صالحة. حاول مرة أخرى.",
    "privacy_blocked": "لا يمكن معالجة هذا الطلب.",
    "invalid_request": "هذا الطلب غير مدعوم.",
    "request_in_progress": "جارٍ تجهيز الإجابة. تابع الطلب بنفس request_id.",
    "retention_unconfigured": "سجل المحادثات غير مُعد.",
}
assert set(STATUS_MESSAGES) == MOBILE_STATUSES
#: B3 (2026-11-05): ``request_in_progress`` while the answer waits for the GPU
#: to wake (scale to zero), in the app's language; Raven's "⏳" says the same.
MODEL_WAKING_MESSAGE = "النموذج يستيقظ الآن، وقد يستغرق ذلك حتى 5 دقائق…"

#: HTTP status -> Frappe ``exc_type``.
ERROR_TYPES: dict[int, str] = {
    401: "AuthenticationError",
    403: "PermissionError",
    404: "DoesNotExistError",
    405: "ValidationError",
    417: "ValidationError",
    429: "TooManyRequestsError",
    500: "ServerError",
    503: "ServiceUnavailableError",
}

#: Job states after which a turn no longer changes.  ``uncertain`` is final
#: for the student: no worker claims it again, so it ends as ``no_answer``.
TERMINAL_JOB_STATES: frozenset[str] = frozenset({"delivered", "failed", "uncertain"})
assert TERMINAL_JOB_STATES <= frozenset(get_args(RagChatJobState))

# -- the one mapping table ---------------------------------------------------

#: A delivered answer's ``AnswerOutcome`` -> status.  ``outside_sources`` is an
#: answer the delivered text cites nothing for (M5.3): it carries the fixed
#: "general knowledge" declaration, so the student is told no course source
#: answered it.  ``no_context`` is the pre-M5.3 model-free refusal.
_OUTCOME_STATUS: dict[str, MobileStatus] = {
    "model": "answered",
    "clarification": "answered",
    "outside_sources": "no_sources",
    "no_context": "no_sources",
}
assert set(_OUTCOME_STATUS) == set(get_args(AnswerOutcome))

#: A failed job's ``failure_kind`` -> status, by exact value, then by prefix.
_FAILURE_STATUS: dict[str, MobileStatus] = {
    "invalid_model_answer": "provider_invalid",
    "invalid_structured_answer_output": "provider_invalid",
    "invalid_library_citation_output": "provider_invalid",
    "incomplete_provider_output": "provider_invalid",
    "query_rewrite_failed": "search_incomplete",
    "gateway_admission_rejected": "provider_unavailable",
    "gateway_signing_unavailable": "provider_unavailable",
    "paid_budget_unavailable": "provider_unavailable",
}
_FAILURE_PREFIX_STATUS: tuple[tuple[str, MobileStatus], ...] = (
    ("library_context", "search_incomplete"),
    ("gateway_", "provider_unavailable"),
    ("provider_", "provider_unavailable"),
    ("upstream_", "provider_unavailable"),
    ("model_", "provider_unavailable"),
)


def status_for_job(state: str | None, *, outcome: str | None = None, failure_kind: str | None = None) -> MobileStatus:
    """The status of one turn from its job: the single typed mapping.

    * no job yet, or any non-terminal state -> ``request_in_progress``;
    * ``delivered`` -> by ``AnswerOutcome`` (``_OUTCOME_STATUS``); a
      delivered answer whose decision is unreadable is still ``answered``;
    * ``failed`` -> by ``failure_kind`` (``_FAILURE_STATUS``, then
      ``_FAILURE_PREFIX_STATUS``), anything else ``no_answer``;
    * ``uncertain`` -> ``no_answer`` (the student may ask again).

    ``answer_partial``, ``privacy_blocked`` and ``retention_unconfigured``
    have no counterpart in this service and are never produced;
    ``invalid_request`` is produced by the API itself (a chat command sent as
    a question), never by a job.
    """

    if state not in TERMINAL_JOB_STATES:
        return "request_in_progress"
    if state == "delivered":
        return _OUTCOME_STATUS.get(outcome or "", "answered")
    if state == "uncertain":
        return "no_answer"
    if failure_kind in _FAILURE_STATUS:
        return _FAILURE_STATUS[failure_kind]
    for prefix, status in _FAILURE_PREFIX_STATUS:
        if isinstance(failure_kind, str) and failure_kind.startswith(prefix):
            return status
    return "no_answer"


# -- request -----------------------------------------------------------------


class AssistantAskRequest(BaseModel):
    """``POST /v1/assistant/ask``.  No student field: identity is the token's (P7)."""

    model_config = ConfigDict(extra="forbid")

    #: The LMS course.  Optional since 2026-11-10 (plan wave 3): a question
    #: with ``material: none`` (the default) or with images may omit it, and
    #: then goes to the student's general conversation (``mobile_general_
    #: channel_id``), which has its own history and needs no enrolment.
    course: StrictStr | None = Field(default=None, min_length=1, max_length=140)
    #: Empty (or omitted) only for a multipart ask that carries images (2026-11-10,
    #: parity with Raven B1): the images are the question.  The service refuses
    #: an empty question without an image (417); the turn digest binds the "".
    question: StrictStr = Field(default="", max_length=MAX_QUESTION_CHARS)
    lesson: StrictStr | None = Field(default=None, min_length=1, max_length=140)
    mode: MobileMode = "answer"
    request_id: UUID
    #: Optional (2026-11-04); omitted, it is ``selection`` when a lesson or a
    #: file is named and ``course`` otherwise, so older requests mean the same.
    material: MobileMaterial | None = None
    #: LMS ``Course Lesson`` names, exactly as the LMS has them.
    lessons: list[StrictStr] = Field(default_factory=list, max_length=MAX_SELECTED_LESSONS)
    #: The student's own ``file_id`` values (``GET /v1/assistant/files``).
    files: list[UUID] = Field(default_factory=list, max_length=MAX_SELECTED_FILES)
    #: W6 (2026-11-05): the app's UUIDv4 of one conversation in the course
    #: (each is its own history, like a Raven thread); omitted, the course's
    #: default conversation, exactly as before.
    conversation_id: UUID | None = None

    @field_validator("course", "lesson")
    @classmethod
    def _lms_name(cls, value: str | None) -> str | None:
        return None if value is None else native_lms_name(value)

    @field_validator("lessons")
    @classmethod
    def _lms_names(cls, values: list[str]) -> list[str]:
        return [native_lms_name(value) for value in values]

    @model_validator(mode="after")
    def _selection_matches_material(self) -> "AssistantAskRequest":
        named = bool(self.selected_lessons or self.files)
        if self.material == "selection" and not named:
            raise ValueError("material selection names no lesson or file")
        if self.material in {"course", "none"} and named:
            raise ValueError("lessons and files need material selection")
        return self

    @property
    def general(self) -> bool:
        """Whether the question names no course (the general conversation)."""

        return self.course is None

    @property
    def selected_lessons(self) -> tuple[str, ...]:
        """``lesson`` and ``lessons`` together, each once, sorted."""

        return tuple(sorted({*self.lessons, *((self.lesson,) if self.lesson else ())}))

    @property
    def selected_files(self) -> tuple[UUID, ...]:
        return tuple(sorted(set(self.files), key=str))

    @property
    def effective_material(self) -> MobileMaterial:
        if self.material is not None:
            return self.material
        # Student-modes plan 2026-11-09 (owner): with nothing named the answer
        # is the model's own (``none``); naming a lesson or a file is a selection.
        return "selection" if self.selected_lessons or self.files else "none"

    @property
    def extends_the_first_contract(self) -> bool:
        """Whether the request uses the 2026-11-04 fields (its turn digest then binds them)."""

        return self.material is not None or bool(self.lessons or self.files)

    @field_validator("question")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        # "" is the image-only question (checked against the images by the
        # service); text made only of spaces is still no question.
        if value and not value.strip():
            raise ValueError("question is blank")
        return value

    @property
    def image_only(self) -> bool:
        """Whether the question has no text (valid only with images)."""

        return self.question == ""

    @field_validator("request_id")
    @classmethod
    def _uuid4(cls, value: UUID) -> UUID:
        if value.version != 4:
            raise ValueError("request_id must be a UUIDv4")
        return value

    @field_validator("conversation_id")
    @classmethod
    def _conversation_uuid4(cls, value: UUID | None) -> UUID | None:
        if value is not None and value.version != 4:
            raise ValueError("conversation_id must be a UUIDv4")
        return value

    @property
    def conversation(self) -> str | None:
        """The conversation as the channel id binds it (``None``: the default one)."""

        return None if self.conversation_id is None else str(self.conversation_id)


# -- response ----------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MobileCitation:
    """One displayed (cited) source.  Missing facts are ``None``, never guessed."""

    course: str | None
    lesson: str | None
    title: str
    chapter_number: int | None = None
    lesson_number: int | None = None
    excerpt: str | None = None
    #: The ``{{n}}`` the answer text carries for this source (2026-11-03).
    number: int | None = None
    #: Where in the book: ``ص 44`` / ``ص 44–45`` / ``شريحة 3``; ``None`` for an unpaginated text.
    page: str | None = None
    #: The student's own file (``GET /v1/assistant/files``); ``None`` for a course source.
    file_id: str | None = None

    def payload(self) -> dict[str, Any]:
        return {
            "type": STUDENT_FILE_CITATION_TYPE if self.file_id else CITATION_TYPE,
            "file_id": self.file_id,
            "number": self.number,
            "course": self.course,
            "lesson": self.lesson,
            "title": self.title,
            "page": self.page,
            "chapter_number": self.chapter_number,
            "lesson_number": self.lesson_number,
            "excerpt": self.excerpt,
        }


@dataclass(frozen=True, slots=True)
class TurnView:
    """Everything one turn's ``data`` object is built from."""

    status: MobileStatus
    request_id: UUID
    #: ``None`` for a turn of the general conversation (no course).
    course: str | None
    lesson: str | None
    turn_id: str | None
    created_at: datetime | None
    answer: str | None = None
    citations: tuple[MobileCitation, ...] = ()
    search_truncated: bool = False
    #: The student's question as asked (2026-11-05: the app redraws its
    #: history from it); ``None`` when no stored job carries it.
    question: str | None = None
    #: ``data.message`` when it is not the status's fixed line (B3:
    #: ``MODEL_WAKING_MESSAGE``); ``None`` uses ``STATUS_MESSAGES``.
    message: str | None = None


def iso_with_offset(value: datetime, zone: tzinfo) -> str:
    """ISO-8601, whole seconds, explicit offset (``+00:00`` for UTC, never ``Z``)."""

    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(zone).isoformat(timespec="seconds")


def turn_payload(turn: TurnView, zone: tzinfo) -> dict[str, Any]:
    """The ``data`` object, keys in the contract's order."""

    if turn.status not in MOBILE_STATUSES:
        raise ValueError("unknown mobile status")
    return {
        "status": turn.status,
        "question": turn.question,
        "answer": turn.answer,
        "citations": [citation.payload() for citation in turn.citations],
        "course": turn.course,
        "lesson": turn.lesson,
        "search_truncated": turn.search_truncated,
        "message": turn.message if turn.message is not None else STATUS_MESSAGES[turn.status],
        "turn_id": turn.turn_id,
        "request_id": str(turn.request_id),
        "created_at": iso_with_offset(turn.created_at, zone) if turn.created_at is not None else None,
        "expires_on": None,
    }


def envelope(data: dict[str, Any], *, now: datetime, zone: tzinfo) -> dict[str, Any]:
    """``{"message": {"data": ..., "meta": {"server_time": ...}}}``."""

    return {"message": {"data": data, "meta": {"server_time": iso_with_offset(now, zone)}}}


def frappe_error_body(status_code: int, message: str) -> dict[str, str]:
    """Frappe's error body: ``exc_type`` and the double-encoded ``_server_messages``."""

    exc_type = ERROR_TYPES.get(status_code)
    if exc_type is None:
        raise ValueError("no Frappe exc_type for this status")
    return {"exc_type": exc_type, "_server_messages": json.dumps([json.dumps({"message": message})])}
