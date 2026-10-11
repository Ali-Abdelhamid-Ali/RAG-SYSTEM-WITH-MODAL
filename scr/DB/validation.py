"""Validation shared by persistence schemas and repositories."""

from __future__ import annotations

import string
from typing import Literal, get_args
from uuid import UUID


MAX_TEXT_BYTES = 65_535
MAX_MODEL_NAME_LENGTH = 255
MAX_FEEDBACK_LENGTH = 64
MAX_DATABASE_INTEGER = 2_147_483_647
MAX_MEMORY_FACT_BYTES = 2_048
MAX_MEMORY_FACT_KIND_LENGTH = 32
# Characters, not bytes: ``chats.title`` and ``user_memory_facts.display_title``
# are ``VARCHAR(255)`` on ``utf8mb4``, so the column holds 255 *characters*.
# A byte bound here silently halved the usable length of any non-Latin title
# (Arabic is two UTF-8 bytes per character) while the native rename path
# already bounded the same field by characters.
MAX_CHAT_TITLE_LENGTH = 255
MAX_JOB_SOURCE_IDENTIFIER_LENGTH = 255
MAX_JOB_SITE_LENGTH = 255
MAX_JOB_FAILURE_KIND_LENGTH = 64
# Characters: every native Raven identifier column (site, channel, message) is
# ``VARCHAR(255)`` on ``utf8mb4``.
MAX_RAVEN_IDENTIFIER_LENGTH = 255
VALID_MESSAGE_ROLES = frozenset({"user", "assistant", "system", "tool"})
# Value vocabularies are declared ONCE, as a ``Literal`` (P4, 2026-10-06).  The
# transport contracts annotate with the ``Literal`` and persistence validates
# against the ``frozenset`` derived from it, so an API value set can never be
# wider or narrower than the set the repository finally stores.  Before this,
# ``scr/integrations/api_contracts.py`` restated each one as an inline literal
# and ``scr/integrations/streaming/contracts.py`` and
# ``scr/DB/schemas/native_library.py`` each declared the answer vocabularies.
MemoryFactKind = Literal["preference", "profile"]
ModelRunReviewState = Literal["pending", "approved", "rejected"]
ChatEventType = Literal["open", "focus", "blur", "close"]
MessageFeedbackValue = Literal["like", "dislike"]
# The terminal answer decision, persisted in the job ledger and carried on the
# stream and the bridge's terminal projection.
AnswerOutcome = Literal["model", "no_context", "clarification"]
AnswerFinishReason = Literal["stop", "length", "content_filter", "unknown"]
AnswerFallbackStatus = Literal["none", "reranker_fallback", "rewrite_fallback", "no_context", "clarification"]
VALID_MEMORY_FACT_KINDS = frozenset(get_args(MemoryFactKind))
DEV_SESSION_DIGEST_LENGTH = 64
MAX_ANALYTICS_IDENTIFIER_LENGTH = 255
MAX_ANALYTICS_DETAIL_BYTES = 2_048
MAX_FEEDBACK_REASON_CODE_LENGTH = 64
# ``message_feedback.suggested_answer`` is ``TEXT``; this is the transport and
# repository policy bound for a student-authored replacement answer.  It is a
# byte bound because the storage limit it protects is a byte limit.
MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES = 12_000
VALID_MODEL_RUN_KINDS = frozenset({"answer", "title", "summary", "query_rewrite"})
VALID_MODEL_RUN_OUTCOMES = frozenset({"started", "succeeded", "failed", "cancelled", "uncertain"})
VALID_MODEL_RUN_REVIEW_STATES = frozenset(get_args(ModelRunReviewState))
VALID_MODEL_RUN_USAGE_SOURCES = frozenset({"upstream_reported", "gateway_reported", "unavailable"})
VALID_CHAT_EVENT_TYPES = frozenset(get_args(ChatEventType))
VALID_MESSAGE_FEEDBACK_VALUES = frozenset(get_args(MessageFeedbackValue))
VALID_ANSWER_OUTCOMES = frozenset(get_args(AnswerOutcome))
VALID_ANSWER_FINISH_REASONS = frozenset(get_args(AnswerFinishReason))
VALID_ANSWER_FALLBACK_STATUSES = frozenset(get_args(AnswerFallbackStatus))
VALID_CHAT_TITLE_SOURCES = frozenset({"default", "generated", "manual"})
VALID_RAG_CHAT_JOB_KINDS = frozenset({"answer", "title", "summary"})
VALID_RAG_CHAT_JOB_STATES = frozenset(
    {"pending", "processing", "generating", "answered", "delivering", "delivered", "failed", "uncertain"}
)


def validate_uuid(value: UUID, name: str) -> UUID:
    if not isinstance(value, UUID):
        raise ValueError(f"{name} must be a UUID")
    return value


def validate_message_role(value: str) -> str:
    if not isinstance(value, str) or value not in VALID_MESSAGE_ROLES:
        raise ValueError("role must be one of user, assistant, system, tool")
    return value


def validate_text_content(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("content must be a non-empty string")
    if len(value.encode("utf-8")) > MAX_TEXT_BYTES:
        raise ValueError("content exceeds the MariaDB TEXT byte limit")
    return value


def validate_non_negative_int(value: int | None, name: str, *, nullable: bool = False) -> int | None:
    if value is None and nullable:
        return None
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > MAX_DATABASE_INTEGER
    ):
        suffix = " or None" if nullable else ""
        raise ValueError(f"{name} must be a non-negative integer{suffix}")
    return value


def validate_model_used(value: str) -> str:
    if not isinstance(value, str) or len(value) > MAX_MODEL_NAME_LENGTH:
        raise ValueError("model_used must be a string up to 255 characters")
    return value


def validate_feedback(value: str | None) -> str | None:
    if value is not None and (not isinstance(value, str) or len(value) > MAX_FEEDBACK_LENGTH):
        raise ValueError("feedback must be a string up to 64 characters or None")
    return value


def validate_chat_title(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("title must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError("title must not be empty")
    if len(normalized) > MAX_CHAT_TITLE_LENGTH:
        raise ValueError("title exceeds the allowed size")
    return normalized


def validate_chat_title_source(value: str) -> str:
    return validate_analytics_choice(value, "title_source", VALID_CHAT_TITLE_SOURCES)


def validate_job_source_identifier(value: str, name: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_JOB_SOURCE_IDENTIFIER_LENGTH:
        raise ValueError(f"{name} must be a non-empty string up to {MAX_JOB_SOURCE_IDENTIFIER_LENGTH} characters")
    return value


def validate_job_site(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_JOB_SITE_LENGTH:
        raise ValueError(f"site must be a non-empty string up to {MAX_JOB_SITE_LENGTH} characters")
    return value


def validate_job_failure_kind(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_JOB_FAILURE_KIND_LENGTH:
        raise ValueError("failure_kind must be a non-empty string up to 64 characters or None")
    return value


def validate_raven_identifier(value: str, name: str) -> str:
    """The one rule for a stored native Raven site, channel or message name.

    Non-empty, no leading or trailing whitespace (the column collation ignores
    trailing spaces, see ``validate_access_user_id``), no C0 control
    character, and at most 255 *characters*.  ``RavenConversationRef`` and
    ``RavenMessageRef`` apply it, and the transport contracts that carry these
    identifiers import it, so an identifier the API accepts is one persistence
    accepts -- a mismatch is a request refused with 422 at the boundary
    instead of a ``ValueError`` raised behind it as a 500.
    """

    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or any(ord(char) < 32 for char in value)
        or len(value) > MAX_RAVEN_IDENTIFIER_LENGTH
    ):
        raise ValueError(
            f"{name} must be non-empty UTF-8 text no longer than {MAX_RAVEN_IDENTIFIER_LENGTH} characters"
        )
    return value


def validate_bool(value: bool, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def validate_access_user_id(value: str) -> str:
    """Bound the locally stored, API-resolved student/channel identity.

    This is now the *last* structural check on the value.  Until the database
    separation, an identity this function accepted was still checked by a
    foreign key onto ``tabUser.name``: an unknown or malformed value was
    rejected by InnoDB with ``1452``.  That key is gone -- our tables live in
    our own database -- so whatever gets past here is stored.  The caller
    remains responsible for the question this function cannot answer (does the
    identity exist, and may it see this channel); the two it *can* answer are
    answered strictly.

    The whitespace rule is not tidiness.  The column is ``utf8mb4_unicode_ci``,
    whose comparison semantics ignore trailing spaces, so ``"student "`` and
    ``"student"`` are one identity to every index and ``WHERE`` clause on the
    column and two different strings to Python.  Accepting both would mean an
    owner-scoped query and an owner-scoped unique constraint could disagree
    about who owns a row.  Control characters are rejected for the same class
    of reason: they survive a round trip, render invisibly, and make two
    distinct stored identities indistinguishable to a human reading an audit
    row.

    The bound is 140 *characters*, matching ``VARCHAR(140)`` on MariaDB, which
    counts characters rather than bytes -- a byte bound would silently halve
    the usable length of any non-Latin identity.
    """

    if not isinstance(value, str) or not value or len(value) > 140:
        raise ValueError("access.user_id must be a non-empty ERP user name up to 140 characters")
    if value != value.strip():
        raise ValueError("access.user_id must not have leading or trailing whitespace")
    if any(character.isspace() or not character.isprintable() for character in value):
        raise ValueError("access.user_id must not contain whitespace or control characters")
    return value


def validate_dev_session_digest(value: str) -> str:
    """Accept only the SHA-256 hex digest, never a bearer capability."""

    if (
        not isinstance(value, str)
        or len(value) != DEV_SESSION_DIGEST_LENGTH
        or any(character not in string.hexdigits for character in value)
    ):
        raise ValueError("dev_session_digest must be a 64-character hexadecimal SHA-256 digest")
    return value.lower()


def validate_analytics_identifier(value: str | None, name: str, *, nullable: bool = True) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value or len(value) > MAX_ANALYTICS_IDENTIFIER_LENGTH:
        suffix = " or None" if nullable else ""
        raise ValueError(f"{name} must be a non-empty string up to {MAX_ANALYTICS_IDENTIFIER_LENGTH} characters{suffix}")
    return value


def validate_bounded_identifier(
    value: str | None, name: str, maximum_length: int, *, nullable: bool = True
) -> str | None:
    if value is None and nullable:
        return None
    if not isinstance(value, str) or not value or len(value) > maximum_length:
        suffix = " or None" if nullable else ""
        raise ValueError(f"{name} must be a non-empty string up to {maximum_length} characters{suffix}")
    return value


def validate_analytics_choice(value: str, name: str, choices: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise ValueError(f"{name} is invalid")
    return value


def validate_analytics_detail(
    value: str | None,
    name: str = "detail",
    *,
    maximum_bytes: int = MAX_ANALYTICS_DETAIL_BYTES,
) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value.encode("utf-8")) > maximum_bytes:
        raise ValueError(f"{name} must be a string up to {maximum_bytes} bytes or None")
    return value


def validate_feedback_reason_code(value: str | None) -> str | None:
    return validate_bounded_identifier(value, "reason_code", MAX_FEEDBACK_REASON_CODE_LENGTH)


def validate_feedback_suggested_answer(value: str | None) -> str | None:
    return validate_analytics_detail(
        value, "suggested_answer", maximum_bytes=MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES
    )


def validate_memory_fact_content(
    value: str, *, name: str = "memory fact", maximum_bytes: int = MAX_MEMORY_FACT_BYTES
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    if len(value.encode("utf-8")) > maximum_bytes:
        raise ValueError(f"{name} exceeds the allowed size")
    return value


def validate_memory_fact_kind(value: str) -> str:
    if not isinstance(value, str) or value not in VALID_MEMORY_FACT_KINDS:
        raise ValueError("memory fact kind is invalid")
    return value
