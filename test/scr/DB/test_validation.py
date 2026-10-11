"""Mirrors pure limits and normalization in ``scr/DB/validation.py``."""
from __future__ import annotations

import pytest

from scr.DB.validation import (
    DEV_SESSION_DIGEST_LENGTH,
    MAX_ANALYTICS_DETAIL_BYTES,
    validate_analytics_detail,
    validate_dev_session_digest,
    validate_memory_fact_content,
    validate_memory_fact_kind,
    validate_non_negative_int,
    validate_job_source_identifier,
    validate_chat_title,
    validate_analytics_choice,
    validate_access_user_id,
    validate_analytics_identifier,
    validate_bool,
    validate_bounded_identifier,
    validate_chat_title_source,
    validate_feedback,
    validate_job_failure_kind,
    validate_job_site,
    validate_message_role,
    validate_model_used,
    validate_text_content,
    validate_uuid,
)
from uuid import uuid4


def test_text_validation_is_utf8_byte_bounded() -> None:
    assert validate_text_content("طب") == "طب"
    with pytest.raises(ValueError, match="byte limit"):
        validate_text_content("x" * 65_536)


def test_dev_session_digest_is_normalized_but_never_accepts_a_raw_token() -> None:
    digest = "A" * DEV_SESSION_DIGEST_LENGTH
    assert validate_dev_session_digest(digest) == digest.lower()
    with pytest.raises(ValueError, match="SHA-256"):
        validate_dev_session_digest("raw-session-token")


def test_memory_and_analytics_detail_limits_are_independent() -> None:
    assert validate_memory_fact_content("approved preference") == "approved preference"
    assert validate_analytics_detail("x" * MAX_ANALYTICS_DETAIL_BYTES) is not None
    with pytest.raises(ValueError, match="allowed size"):
        validate_memory_fact_content("x" * 2_049)
    with pytest.raises(ValueError, match="bytes"):
        validate_analytics_detail("x" * (MAX_ANALYTICS_DETAIL_BYTES + 1))


def test_validation_rejects_boolean_counts_and_preserves_only_explicit_choices() -> None:
    assert validate_non_negative_int(0, "count") == 0
    assert validate_non_negative_int(None, "count", nullable=True) is None
    assert validate_chat_title("  Concise title  ") == "Concise title"
    assert validate_memory_fact_kind("preference") == "preference"
    assert validate_job_source_identifier("native-message-1", "message_id") == "native-message-1"
    assert validate_analytics_choice("answer", "kind", frozenset({"answer"})) == "answer"
    for invalid in (True, -1, 2_147_483_648):
        with pytest.raises(ValueError, match="non-negative"):
            validate_non_negative_int(invalid, "count")
    with pytest.raises(ValueError, match="title must not be empty"):
        validate_chat_title(" \t ")
    with pytest.raises(ValueError, match="memory fact kind"):
        validate_memory_fact_kind("automatic")
    with pytest.raises(ValueError, match="message_id"):
        validate_job_source_identifier("", "message_id")
    with pytest.raises(ValueError, match="kind is invalid"):
        validate_analytics_choice("summary", "kind", frozenset({"answer"}))


def test_validate_uuid_requires_uuid_instance() -> None:
    identifier = uuid4()
    assert validate_uuid(identifier, "id") == identifier
    with pytest.raises(ValueError, match="UUID"):
        validate_uuid(str(identifier), "id")


def test_validate_message_role_accepts_only_declared_roles() -> None:
    assert validate_message_role("tool") == "tool"
    with pytest.raises(ValueError, match="role"):
        validate_message_role("browser")


def test_validate_model_used_enforces_string_length_without_inventing_default() -> None:
    assert validate_model_used("") == ""
    with pytest.raises(ValueError, match="model_used"):
        validate_model_used("x" * 256)


def test_validate_feedback_accepts_null_and_bounds_explicit_feedback() -> None:
    assert validate_feedback(None) is None
    with pytest.raises(ValueError, match="feedback"):
        validate_feedback("x" * 65)


def test_validate_chat_title_source_allows_only_server_title_states() -> None:
    assert validate_chat_title_source("manual") == "manual"
    with pytest.raises(ValueError, match="title_source"):
        validate_chat_title_source("browser")


def test_validate_job_site_requires_nonempty_bounded_site() -> None:
    assert validate_job_site("raven.localhost") == "raven.localhost"
    with pytest.raises(ValueError, match="site"):
        validate_job_site("")


def test_validate_job_failure_kind_keeps_null_distinct_from_empty() -> None:
    assert validate_job_failure_kind(None) is None
    with pytest.raises(ValueError, match="failure_kind"):
        validate_job_failure_kind("")


def test_validate_bool_rejects_integer_lookalikes() -> None:
    assert validate_bool(True, "enabled") is True
    with pytest.raises(ValueError, match="boolean"):
        validate_bool(1, "enabled")


def test_validate_access_user_id_enforces_erp_key_limit() -> None:
    assert validate_access_user_id("student@example.invalid") == "student@example.invalid"
    # 140 characters exactly is the column width, so it must be accepted.
    assert validate_access_user_id("s" * 140) == "s" * 140
    with pytest.raises(ValueError, match="access.user_id"):
        validate_access_user_id("x" * 141)


def test_validate_access_user_id_rejects_forms_the_dropped_foreign_key_used_to_catch() -> None:
    """The identity column is now checked here or nowhere.

    Until the database separation, a value this function accepted was still
    checked by a foreign key onto ``tabUser.name``, and an unknown or malformed
    one came back as InnoDB ``1452``.  That key is gone, so whatever gets past
    here is stored.

    ``utf8mb4_unicode_ci`` ignores trailing spaces, so a stored ``"student "``
    is the *same* identity as ``"student"`` to every index and ``WHERE`` clause
    on the column, and a *different* string to Python -- which would let an
    owner-scoped query and an owner-scoped unique constraint disagree about who
    owns a row.  Control characters are rejected for the same class of reason:
    they survive the round trip and make two distinct stored identities
    indistinguishable to anyone reading an audit row.
    """

    for rejected in (
        "student@example.invalid ",
        " student@example.invalid",
        "student\t@example.invalid",
        "student @example.invalid",
        "student\x00@example.invalid",
        "student\n",
        "   ",
    ):
        with pytest.raises(ValueError, match="access.user_id"):
            validate_access_user_id(rejected)

    # A non-Latin identity of full column length is still accepted: the bound
    # counts characters, as ``VARCHAR(140)`` does, not UTF-8 bytes.
    arabic = "ط" * 140
    assert validate_access_user_id(arabic) == arabic


def test_validate_analytics_identifier_distinguishes_nullable_from_required() -> None:
    assert validate_analytics_identifier(None, "provider") is None
    with pytest.raises(ValueError, match="provider"):
        validate_analytics_identifier("", "provider", nullable=False)


def test_validate_bounded_identifier_enforces_per_field_ceiling() -> None:
    assert validate_bounded_identifier("accurate", "reason", 64) == "accurate"
    with pytest.raises(ValueError, match="reason"):
        validate_bounded_identifier("x" * 65, "reason", 64)


def test_validate_raven_identifier_is_the_native_reference_rule_bounded_in_characters() -> None:
    from scr.DB.schemas.raven_provenance import RavenMessageRef
    from scr.DB.validation import MAX_RAVEN_IDENTIFIER_LENGTH, validate_raven_identifier

    assert MAX_RAVEN_IDENTIFIER_LENGTH == 255
    three_byte = "ﻻ"  # ARABIC LIGATURE LAM WITH ALEF, three UTF-8 bytes
    assert len(three_byte.encode("utf-8")) == 3
    accepted = ["m-1", three_byte * 85, three_byte * 86, three_byte * 255, "a b"]
    refused = ["", " m", "m ", "m\x01", "m\n1", three_byte * 256, None, 7]
    for value in accepted:
        assert validate_raven_identifier(value, "message_id") == value
    for value in refused:
        with pytest.raises(ValueError):
            validate_raven_identifier(value, "message_id")

    # One rule, not two: the provenance schema accepts exactly the same set.
    def schema_accepts(value) -> bool:
        try:
            RavenMessageRef(owner_user_id="student-a", site="raven.localhost", channel_id="c-1", message_id=value)
        except ValueError:
            return False
        return True

    assert {repr(value) for value in accepted + refused if schema_accepts(value)} == {repr(value) for value in accepted}
