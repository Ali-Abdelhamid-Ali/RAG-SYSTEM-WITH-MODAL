"""Validation shared by persistence schemas and repositories."""

from __future__ import annotations

import string
from uuid import UUID


MAX_TEXT_BYTES = 65_535
MAX_MODEL_NAME_LENGTH = 255
MAX_FEEDBACK_LENGTH = 64
MAX_DATABASE_INTEGER = 2_147_483_647
MAX_MEMORY_FACT_BYTES = 2_048
MAX_MEMORY_FACT_KIND_LENGTH = 32
MAX_CHAT_TITLE_BYTES = 255
MAX_JOB_SOURCE_IDENTIFIER_LENGTH = 255
MAX_JOB_SITE_LENGTH = 255
MAX_JOB_FAILURE_KIND_LENGTH = 64
VALID_MESSAGE_ROLES = frozenset({"user", "assistant", "system", "tool"})
VALID_MEMORY_FACT_KINDS = frozenset({"preference", "profile"})
DEV_SESSION_DIGEST_LENGTH = 64
MAX_ANALYTICS_IDENTIFIER_LENGTH = 255
MAX_ANALYTICS_DETAIL_BYTES = 2_048
VALID_MODEL_RUN_KINDS = frozenset({"answer", "title", "summary"})
VALID_MODEL_RUN_OUTCOMES = frozenset({"started", "succeeded", "failed", "cancelled", "uncertain"})
VALID_MODEL_RUN_REVIEW_STATES = frozenset({"pending", "approved", "rejected"})
VALID_MODEL_RUN_USAGE_SOURCES = frozenset({"upstream_reported", "gateway_reported", "unavailable"})
VALID_CHAT_EVENT_TYPES = frozenset({"open", "focus", "blur", "close"})
VALID_MESSAGE_FEEDBACK_VALUES = frozenset({"like", "dislike"})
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
    if len(normalized.encode("utf-8")) > MAX_CHAT_TITLE_BYTES:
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


def validate_bool(value: bool, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def validate_access_user_id(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 140:
        raise ValueError("access.user_id must be a non-empty ERP user name up to 140 characters")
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


def validate_analytics_detail(value: str | None, name: str = "detail") -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value.encode("utf-8")) > MAX_ANALYTICS_DETAIL_BYTES:
        raise ValueError(f"{name} must be a string up to {MAX_ANALYTICS_DETAIL_BYTES} bytes or None")
    return value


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
