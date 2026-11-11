"""Mirror test for ``scr/trace_redaction.py`` -- the outbound-trace boundary.

Every assertion about leakage checks **bytes**, not keys: the whole redacted
trace is serialised (keys and values, ASCII-escaped and raw UTF-8) and each
sensitive string -- and each of its words -- must be absent.  The mutation
tests at the bottom neutralise the boundary in several ways and prove the same
checks then fail, so the checks are not vacuous.
"""

from __future__ import annotations

from dataclasses import fields as dataclass_fields
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import re
from uuid import UUID, uuid4

import pytest

import scr.trace_redaction as redaction
from scr.trace_redaction import (
    FULL,
    FULL_TEXT_FIELDS,
    IDENTIFIER_FIELDS,
    IDENTIFIERS_ONLY,
    RawSpan,
    RawTrace,
    RedactedSpan,
    RedactedTrace,
    TraceConfigurationRefused,
    TraceExportSettings,
    TraceRedactor,
    canonical_erp_user_name,
    classify_trace_endpoint,
)

KEY = b"k" * 32
OTHER_KEY = b"z" * 32
TRACE_ID = "0123456789abcdef0123456789abcdef"

# Real-looking student data.  None of it may leave in ``identifiers_only``.
QUESTION = "What are the causes of iron deficiency anaemia in a 4 year old child?"
ANSWER = "Inadequate dietary iron, chronic blood loss and malabsorption are the main causes [1]."
FILE_NAME = "Cardiology_Lecture_07_Heart_Failure.pdf"
ARABIC = "ما هي أسباب فقر الدم عند الأطفال؟"
STUDENT = "ahmed.hassan@student.university.edu"
CHANNEL = "ahmed.hassan@student.university.edu _ rag-assistant"
MESSAGE_ID = "q7r9t2kd1m"
SITE = "lms.medschool.example"
SENSITIVE = (QUESTION, ANSWER, FILE_NAME, ARABIC, STUDENT, CHANNEL, MESSAGE_ID, SITE)


def _words(text: str) -> set[str]:
    """Every word of four or more characters, Arabic included."""
    return {word for word in re.findall(r"\w{4,}", text) if not word.isdigit()}


def _jsonable(item: object) -> object:
    from collections.abc import Mapping

    return dict(item) if isinstance(item, Mapping) else str(item)


def serialised(trace: RedactedTrace) -> tuple[str, str]:
    """The whole exported payload, raw UTF-8 and ASCII-escaped."""

    payload = {
        "trace_id": trace.trace_id,
        "mode": trace.mode,
        "spans": [
            {
                "name": span.name,
                "span_id": span.span_id,
                "parent_span_id": span.parent_span_id,
                "start": span.start_time_utc,
                "end": span.end_time_utc,
                "attributes": {key: value for key, value in span.attributes.items()},
            }
            for span in trace.spans
        ],
    }
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=_jsonable),
        json.dumps(payload, ensure_ascii=True, sort_keys=True, default=_jsonable),
    )


def _values_only(trace: RedactedTrace) -> str:
    """Every exported value (not the schema's own key names), for word checks."""

    values: list[object] = [trace.trace_id]
    for span in trace.spans:
        values += [span.name, span.span_id, span.parent_span_id, span.start_time_utc, span.end_time_utc]
        values += list(span.attributes.values())
    return json.dumps(values, ensure_ascii=False, default=_jsonable)


def assert_no_student_bytes(trace: RedactedTrace | None) -> None:
    assert trace is not None, "the boundary produced no trace at all, so it proves nothing"
    raw, escaped = serialised(trace)
    raw_bytes = raw.encode("utf-8")
    values = _values_only(trace)
    values_escaped = json.dumps(json.loads(values), ensure_ascii=True)
    for secret in SENSITIVE:
        assert secret not in raw and secret not in escaped, secret
        assert secret.encode("utf-8") not in raw_bytes, secret
        escaped_secret = json.dumps(secret, ensure_ascii=True)[1:-1]
        assert escaped_secret not in escaped, secret
        for word in _words(secret):
            assert word not in values, (secret, word)
            assert json.dumps(word, ensure_ascii=True)[1:-1] not in values_escaped, (secret, word)


def hostile_attributes() -> dict[str, object]:
    """Student data under every plausible key, allowed and unknown alike."""

    return {
        # unknown keys -- must be dropped
        "question": QUESTION, "answer": ANSWER, "content": ARABIC, "title": FILE_NAME,
        "source_name": FILE_NAME, "chunk_id": FILE_NAME, "document_id": FILE_NAME, "detail": ARABIC,
        "raven_owner_user_id": STUDENT, "owner_user_id": STUDENT, "channel_id": CHANNEL,
        "question_message_id": MESSAGE_ID, "site": SITE, "error_code": "anaemia", "error_class": "Anaemia",
        # allowed keys fed the wrong kind of value -- must be dropped
        "job_id": FILE_NAME, "run_id": MESSAGE_ID, "request_id": "anaemia_question", "source_id": FILE_NAME,
        "resource_id": FILE_NAME, "version_id": ARABIC, "span_id": "anaemia00anaemia",
        "configured_model": FILE_NAME, "returned_model": ARABIC, "prompt_version": QUESTION,
        "job_kind": QUESTION, "job_state": ARABIC, "kind": "anaemia", "provider": FILE_NAME,
        "outcome": ANSWER, "finish_reason": ARABIC, "feedback": ARABIC, "library_scope": FILE_NAME,
        "job_failure_kind": QUESTION, "run_failure_kind": ARABIC, "score_basis": FILE_NAME,
        "input_tokens": QUESTION, "latency_ms": ARABIC, "vector_score": FILE_NAME, "refused": QUESTION,
        "trace_id": QUESTION, "question_text": QUESTION, "answer_text": ANSWER,
        "prompt_messages": [{"role": "user", "content": QUESTION}, {"role": "assistant", "content": ANSWER}],
        # M8.1 full-text keys -- dropped in identifiers_only like every text key
        "search_query": QUESTION, "rewritten_query": ARABIC, "chunk_text": ANSWER, "source_title": FILE_NAME,
        "source_media_type": FILE_NAME,
        # M8.1 typed keys fed text -- dropped in both modes
        "cited": QUESTION, "chunk_index": ARABIC, "pages": [QUESTION], "query_rewrite_status": QUESTION,
        "index_profile": FILE_NAME, "ingestion_failure_code": ARABIC, "text_origin": QUESTION,
        # pseudonymised keys -- the raw value must never appear
        "student_user_id": STUDENT,
        "conversation_ref": (SITE, CHANNEL),
        "question_ref": (SITE, CHANNEL, MESSAGE_ID, 1),
        # legitimate identifiers -- these must survive
        "evidence_selected": 3, "valid_citation_count": 2, "total_tokens": 512, "answer_outcome": "model",
    }


def hostile_trace(**root_extra: object) -> RawTrace:
    started = datetime(2026, 10, 6, 9, 0, tzinfo=UTC)
    return RawTrace(
        trace_id=TRACE_ID,
        spans=(
            RawSpan("job", "1" * 16, None, started, started + timedelta(seconds=3), {**hostile_attributes(), **root_extra}),
            RawSpan("model_run", "2" * 16, "1" * 16, started, started + timedelta(seconds=2), hostile_attributes()),
            RawSpan("evidence", "3" * 16, "2" * 16, started, started, hostile_attributes()),
            # structural garbage: unknown span name, bad id, orphan parent
            RawSpan(QUESTION, "4" * 16, "1" * 16, None, None, hostile_attributes()),
            RawSpan("evidence", FILE_NAME, "1" * 16, None, None, hostile_attributes()),
            RawSpan("evidence", "5" * 16, "f" * 16, None, None, hostile_attributes()),
        ),
    )


def redactor(mode: str = IDENTIFIERS_ONLY, key: bytes = KEY) -> TraceRedactor:
    return TraceRedactor(mode=mode, pseudonym_key=key)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# identifiers_only carries no student bytes
# ---------------------------------------------------------------------------


def test_identifiers_only_exports_no_byte_of_question_answer_file_name_or_arabic_text() -> None:
    trace = redactor().redact_trace(hostile_trace())

    assert_no_student_bytes(trace)
    assert trace is not None
    assert [span.name for span in trace.spans] == ["job", "model_run", "evidence"]
    root = dict(trace.root.attributes)
    # Only typed survivors, and the anti-vacuity check: something did survive.
    assert root["evidence_selected"] == 3
    assert root["valid_citation_count"] == 2
    assert root["total_tokens"] == 512
    assert root["answer_outcome"] == "model"
    assert set(root) == {
        "evidence_selected", "valid_citation_count", "total_tokens", "answer_outcome",
        "student_pseudonym", "conversation_pseudonym", "question_pseudonym",
    }
    for key in ("student_pseudonym", "conversation_pseudonym", "question_pseudonym"):
        assert re.fullmatch(r"[0-9a-f]{32}", root[key])


def test_every_string_that_survives_is_a_uuid_hex_timestamp_or_closed_vocabulary_value() -> None:
    job_id, run_id = uuid4(), uuid4()
    started = datetime(2026, 10, 6, 9, 0, tzinfo=UTC)
    trace = redactor().redact_trace(RawTrace(TRACE_ID, (
        RawSpan("job", "1" * 16, None, started, None, {
            "job_id": job_id, "job_kind": "answer", "job_state": "delivered", "trace_id": TRACE_ID,
            "student_user_id": STUDENT,
        }),
        RawSpan("model_run", "2" * 16, "1" * 16, started, started, {
            "run_id": str(run_id), "configured_model": "rag-query-medmo", "prompt_version": "raven-native-library-answer-v4",
            "run_outcome": "succeeded", "usage_source": "upstream_reported", "provider": "gateway",
        }),
    )))
    assert trace is not None
    vocabulary_strings = set()
    for values in redaction._ENUMS.values():
        vocabulary_strings |= values
    for span in trace.spans:
        for key, value in span.attributes.items():
            if not isinstance(value, str):
                continue
            assert (
                re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", value)
                or re.fullmatch(r"[0-9a-f]{16}|[0-9a-f]{32}", value)
                or value in vocabulary_strings
                or value in {"gateway", "success", "failure", "cancelled", "stop", "length", "answer"}
            ), (key, value)
    assert trace.root.attributes["job_id"] == str(job_id)
    assert trace.spans[1].attributes["run_id"] == str(run_id)
    assert trace.root.start_time_utc == "2026-10-06T09:00:00.000Z"


def test_unknown_fields_are_dropped_even_when_their_value_is_harmless() -> None:
    assert redactor().redact_attributes({"brand_new_field": 1, "questions_per_hour": 5, "selected_rank": 2}) == {
        "selected_rank": 2
    }


def test_a_naive_or_non_datetime_timestamp_is_not_exported() -> None:
    trace = redactor().redact_trace(RawTrace(TRACE_ID, (
        RawSpan("job", "1" * 16, None, datetime(2026, 10, 6), QUESTION, {}),  # type: ignore[arg-type]
    )))
    assert trace is not None
    assert trace.root.start_time_utc is None and trace.root.end_time_utc is None


def test_a_trace_without_a_job_root_or_with_a_bad_trace_id_is_refused_whole() -> None:
    span = RawSpan("job", "1" * 16, None, None, None, {})
    assert redactor().redact_trace(RawTrace(QUESTION, (span,))) is None
    assert redactor().redact_trace(RawTrace("0" * 32, (span,))) is None
    assert redactor().redact_trace(RawTrace(TRACE_ID, (RawSpan("model_run", "1" * 16, None, None, None, {}),))) is None
    assert redactor().redact_trace(RawTrace(TRACE_ID, ())) is None


def test_redacted_payload_types_cannot_be_built_outside_the_boundary() -> None:
    with pytest.raises(TypeError):
        RedactedSpan("job", "1" * 16, None, None, None, {"question_text": QUESTION})
    with pytest.raises(TypeError):
        RedactedTrace(TRACE_ID, IDENTIFIERS_ONLY, ())


# ---------------------------------------------------------------------------
# full mode
# ---------------------------------------------------------------------------


def test_full_mode_adds_only_the_closed_text_keys_and_still_pseudonymises_identity() -> None:
    trace = redactor(FULL).redact_trace(hostile_trace())
    assert trace is not None and trace.mode == FULL
    root = dict(trace.root.attributes)
    assert root["question_text"] == QUESTION
    assert root["answer_text"] == ANSWER
    assert [dict(item) for item in root["prompt_messages"]] == [
        {"role": "user", "content": QUESTION}, {"role": "assistant", "content": ANSWER},
    ]
    raw, _ = serialised(trace)
    # Identity is never text, in any mode: it leaves only as a keyed pseudonym.
    for secret in (STUDENT, CHANNEL, MESSAGE_ID, SITE):
        assert secret not in raw, secret
    # A file name leaves only under the approved text keys (M8.1), never under
    # an unknown or identifier key.
    for span in trace.spans:
        for key, value in span.attributes.items():
            if isinstance(value, str) and FILE_NAME in value:
                assert key in {"source_name", "source_title", "source_media_type"}, key
    assert set(FULL_TEXT_FIELDS) == {
        "question_text", "answer_text", "prompt_messages", "search_query", "rewritten_query", "chunk_text",
        "source_title", "source_name", "source_media_type", "prompt_context", "raw_completion",
        "verification_expectation",
        # Tracing coverage (2026-11-01): an ingestion's placement and title.
        "course_ref", "chapter_ref", "lesson_ref", "resource_title",
    }
    assert set(FULL_TEXT_FIELDS).isdisjoint(IDENTIFIER_FIELDS)


def test_full_mode_rejects_a_malformed_prompt_message_list() -> None:
    result = redactor(FULL).redact_attributes({"prompt_messages": [{"role": "tool", "content": QUESTION}]})
    assert result == {}


# ---------------------------------------------------------------------------
# configuration refuses startup
# ---------------------------------------------------------------------------


def _key_file(tmp_path: Path, content: bytes = KEY + b"\n", mode: int = 0o600) -> str:
    path = tmp_path / "trace-key"
    path.write_bytes(content)
    path.chmod(mode)
    return str(path)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://api.smith.langchain.com",
        "https://eu.api.smith.langchain.com/otel",
        "https://smith.langchain.com",
        "https://langsmith.com",
        "https://traces.example.org",
        "https://8.8.8.8",
        "https://169.254.169.254",
    ],
)
def test_full_mode_with_a_cloud_endpoint_refuses_startup(endpoint: str, tmp_path: Path) -> None:
    environ = {
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_REDACTION_MODE": "full", "RAG_TRACE_ENDPOINT": endpoint,
        "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path),
    }
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings.from_environment(environ)
    # Refused even while tracing is disabled: the combination is loud the day
    # it is written, not the day someone enables export.
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings.from_environment({**environ, "RAG_TRACE_EXPORT_ENABLED": "false"})


def test_a_self_hosted_declaration_cannot_turn_a_hosted_saas_domain_into_ours(tmp_path: Path) -> None:
    assert classify_trace_endpoint("https://api.smith.langchain.com", self_hosted_declared=True) == "cloud"
    with pytest.raises(TraceConfigurationRefused):
        TraceExportSettings.from_environment({
            "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_REDACTION_MODE": "full",
            "RAG_TRACE_ENDPOINT": "https://api.smith.langchain.com", "RAG_TRACE_ENDPOINT_SELF_HOSTED": "true",
            "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path),
        })


@pytest.mark.parametrize(
    ("endpoint", "declared", "expected"),
    [
        ("http://localhost:1984", False, "self_hosted"),
        ("http://127.0.0.1:1984", False, "self_hosted"),
        ("http://[::1]:1984", False, "self_hosted"),
        ("http://10.0.4.7", False, "self_hosted"),
        ("http://192.168.1.20", False, "self_hosted"),
        ("https://langsmith.internal.university.example", False, "cloud"),
        ("https://langsmith.internal.university.example", True, "self_hosted"),
        ("https://api.smith.langchain.com", False, "cloud"),
        ("http://169.254.169.254", True, "cloud"),
    ],
)
def test_endpoint_classification_is_conservative(endpoint: str, declared: bool, expected: str) -> None:
    assert classify_trace_endpoint(endpoint, self_hosted_declared=declared) == expected


def test_full_mode_with_a_declared_self_hosted_endpoint_starts(tmp_path: Path) -> None:
    settings = TraceExportSettings.from_environment({
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_REDACTION_MODE": "full",
        "RAG_TRACE_ENDPOINT": "https://langsmith.internal.university.example",
        "RAG_TRACE_ENDPOINT_SELF_HOSTED": "true", "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path),
    })
    assert settings.mode == FULL and settings.endpoint_class == "self_hosted"


def test_identifiers_only_is_the_default_and_may_use_a_cloud_endpoint(tmp_path: Path) -> None:
    settings = TraceExportSettings.from_environment({
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "https://api.smith.langchain.com",
        "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path),
    })
    assert settings.mode == IDENTIFIERS_ONLY and settings.endpoint_class == "cloud"


def test_tracing_is_disabled_by_default_and_reads_no_key_file() -> None:
    settings = TraceExportSettings.from_environment({"RAG_TRACE_PSEUDONYM_KEY_FILE": "/nonexistent/never-read"})
    assert settings.enabled is False and settings.mode == IDENTIFIERS_ONLY and settings.pseudonym_key == b""


@pytest.mark.parametrize(
    ("environ", "message"),
    [
        ({"RAG_TRACE_EXPORT_ENABLED": "yes"}, "RAG_TRACE_EXPORT_ENABLED"),
        ({"RAG_TRACE_REDACTION_MODE": "everything"}, "RAG_TRACE_REDACTION_MODE"),
        (
            {
                "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
                "LANGSMITH_ENDPOINT": "https://api.smith.langchain.com",
            },
            "same endpoint",
        ),
        ({"RAG_TRACE_CLOUD_FULL_TEXT": "true"}, "RAG_TRACE_CLOUD_FULL_TEXT"),
        ({"RAG_TRACE_ENDPOINT": "https://user:secret@traces.example.org"}, "credentials"),
        ({"RAG_TRACE_ENDPOINT": "https://traces.example.org/?token=abc"}, "query"),
        ({"RAG_TRACE_ENDPOINT": "ftp://traces.example.org"}, "http"),
        ({"RAG_TRACE_ENDPOINT": "http://traces.example.org"}, "https"),
        ({"RAG_TRACE_QUEUE_CAPACITY": "0"}, "RAG_TRACE_QUEUE_CAPACITY"),
        ({"RAG_TRACE_QUEUE_CAPACITY": "-5"}, "RAG_TRACE_QUEUE_CAPACITY"),
        ({"RAG_TRACE_MAX_AGE_SECONDS": "nan"}, "RAG_TRACE_MAX_AGE_SECONDS"),
    ],
)
def test_malformed_configuration_refuses_startup(environ: dict[str, str], message: str) -> None:
    with pytest.raises((TraceConfigurationRefused, RuntimeError), match=message):
        TraceExportSettings.from_environment(environ)


@pytest.mark.parametrize(
    ("content", "mode"),
    [(b"short", 0o600), (KEY, 0o644), (b"", 0o600), (b"x" * 5000, 0o600)],
)
def test_an_unsafe_or_wrong_size_key_file_refuses_startup(tmp_path: Path, content: bytes, mode: int) -> None:
    with pytest.raises(TraceConfigurationRefused, match="RAG_TRACE_PSEUDONYM_KEY_FILE"):
        TraceExportSettings.from_environment({
            "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
            "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path, content, mode),
        })


def test_a_symlinked_key_file_refuses_startup(tmp_path: Path) -> None:
    target = Path(_key_file(tmp_path))
    link = tmp_path / "link"
    os.symlink(target, link)
    with pytest.raises(TraceConfigurationRefused):
        TraceExportSettings.from_environment({
            "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
            "RAG_TRACE_PSEUDONYM_KEY_FILE": str(link),
        })


def test_the_key_is_never_rendered_by_settings_or_redactor(tmp_path: Path) -> None:
    secret = b"S3cr3t-pseudonym-key-material-0123456789"
    settings = TraceExportSettings.from_environment({
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
        "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path, secret),
    })
    assert settings.pseudonym_key == secret
    rendered = repr(settings) + str(settings) + repr(TraceRedactor.from_settings(settings))
    rendered += repr(redaction._PseudonymKey(secret))
    assert "S3cr3t" not in rendered and "pseudonym-key-material" not in rendered
    assert str(len(secret)) not in repr(settings)


# ---------------------------------------------------------------------------
# pseudonyms
# ---------------------------------------------------------------------------


def test_pseudonyms_are_stable_keyed_and_domain_separated() -> None:
    first, again = redactor().student_pseudonym(STUDENT), redactor().student_pseudonym(STUDENT)
    assert first == again and first is not None and re.fullmatch(r"[0-9a-f]{32}", first)
    assert redactor(key=OTHER_KEY).student_pseudonym(STUDENT) != first
    assert redactor().student_pseudonym("other.student@student.university.edu") != first
    attributes = redactor().redact_attributes({"student_user_id": STUDENT, "conversation_ref": (STUDENT,)})
    # The same text in two roles never collides: the HMAC domain differs.
    assert attributes["student_pseudonym"] != attributes["conversation_pseudonym"]


def test_trailing_space_gives_one_pseudonym_exactly_as_the_collation_compares() -> None:
    """``utf8mb4_unicode_ci`` ignores trailing spaces (CLAUDE.md §5.6)."""

    one = redactor().student_pseudonym("student")
    assert one is not None
    assert redactor().student_pseudonym("student ") == one
    assert redactor().student_pseudonym("student   ") == one
    assert redactor().redact_attributes({"student_user_id": "student "}) == {"student_pseudonym": one}
    conversation = redactor().redact_attributes({"conversation_ref": (SITE, "thread-a")})
    assert redactor().redact_attributes({"conversation_ref": (SITE, "thread-a ")}) == conversation


@pytest.mark.parametrize("refused", [" student", "student\t", "stu dent", "", "x" * 141, "student\n", 7, None])
def test_names_the_identity_layer_refuses_get_no_pseudonym(refused: object) -> None:
    assert canonical_erp_user_name(refused) is None
    assert redactor().student_pseudonym(refused) is None
    assert redactor().redact_attributes({"student_user_id": refused}) == {}


def test_canonicalisation_is_the_identity_layers_own_rule() -> None:
    from scr.DB.validation import validate_access_user_id

    for value in ("student", "طالب@جامعة.edu", "a.b-c_d@x.y"):
        assert canonical_erp_user_name(value) == validate_access_user_id(value)


# ---------------------------------------------------------------------------
# one policy: the trace vocabulary only narrows scr/observability.py
# ---------------------------------------------------------------------------


def test_every_key_the_logging_policy_knows_is_validated_by_it_first() -> None:
    import scr.observability as observability

    for key, kind in IDENTIFIER_FIELDS.items():
        if key in observability._SAFE_FIELDS:
            assert kind.startswith("obs"), f"{key} bypasses scr/observability.py's policy"
        else:
            assert not kind.startswith("obs"), key


def test_a_value_the_logging_policy_rejects_is_never_exported(monkeypatch: pytest.MonkeyPatch) -> None:
    assert redactor().redact_attributes({"latency_ms": 5}) == {"latency_ms": 5}
    monkeypatch.setattr(redaction, "safe_field_value", lambda _key, _value: None)
    assert redactor().redact_attributes({"latency_ms": 5, "job_id": str(uuid4())}) == {}


def test_mirrored_vocabularies_cover_their_sources() -> None:
    import scr.DB.schemas.native_library as native_library
    import scr.observability as observability

    assert native_library._ANSWER_OUTCOMES <= redaction._ANSWER_OUTCOMES
    assert native_library._CITATION_STATUSES <= redaction._CITATION_STATUSES
    assert native_library._PROMPT_VERSIONS <= redaction._PROMPT_VERSIONS
    assert observability._FINITE_VALUES["failure_kind"] <= redaction._TRACE_FAILURE_KINDS
    assert observability._FINITE_VALUES["model"] - {"unknown"} <= redaction._MODEL_NAMES


def test_outside_sources_and_the_v5_prompt_pass_the_redaction() -> None:
    """M5.3's outcome and prompt version are closed values, kept in both modes."""
    for mode in (IDENTIFIERS_ONLY, FULL):
        # v6 (M13 T19) is the serving version; v5 rows still trace.
        for version in ("raven-native-library-answer-v5", "raven-native-library-answer-v6", "raven-native-library-answer-v7"):
            assert redactor(mode).redact_attributes({
                "answer_outcome": "outside_sources", "prompt_version": version,
            }) == {"answer_outcome": "outside_sources", "prompt_version": version}
    # An unknown neighbour is still dropped, so the set is closed, not open.
    assert redactor().redact_attributes({"answer_outcome": "outside_source"}) == {}


def test_trace_vocabulary_values_hold_no_free_text() -> None:
    for name, values in redaction._ENUMS.items():
        for value in values:
            assert re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,63}", value), (name, value)


# ---------------------------------------------------------------------------
# mutation checks: neutralise the boundary, the leak checks must fail
# ---------------------------------------------------------------------------


def _identity_redact_attributes(self: TraceRedactor, attributes):  # noqa: ANN001
    return dict(attributes)


def _accept_everything_as_text(self: TraceRedactor, key: str, kind: str, value: object):  # noqa: ANN001
    return value if isinstance(value, (str, int, float, bool)) else None


@pytest.mark.parametrize(
    "mutation",
    ["redact_attributes_is_identity", "every_kind_accepts_text", "fields_include_full_text", "pseudonym_is_raw"],
)
def test_neutralising_the_redactor_makes_the_leak_checks_fail(mutation: str, monkeypatch: pytest.MonkeyPatch) -> None:
    boundary = redactor()
    if mutation == "redact_attributes_is_identity":
        monkeypatch.setattr(TraceRedactor, "redact_attributes", _identity_redact_attributes)
    elif mutation == "every_kind_accepts_text":
        monkeypatch.setattr(TraceRedactor, "_value", _accept_everything_as_text)
    elif mutation == "fields_include_full_text":
        boundary._fields = {**IDENTIFIER_FIELDS, **FULL_TEXT_FIELDS}
    elif mutation == "pseudonym_is_raw":
        monkeypatch.setattr(TraceRedactor, "_pseudonym", lambda self, key, value: (key, str(value)))
    trace = boundary.redact_trace(hostile_trace())
    with pytest.raises(AssertionError):
        assert_no_student_bytes(trace)


def test_removing_the_cloud_refusal_makes_the_refusal_test_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    original = TraceExportSettings.__post_init__

    def without_cloud_rule(self: TraceExportSettings) -> None:
        object.__setattr__(self, "endpoint_class", "self_hosted")
        original(self)

    monkeypatch.setattr(TraceExportSettings, "__post_init__", without_cloud_rule)
    with pytest.raises(pytest.fail.Exception):
        test_full_mode_with_a_cloud_endpoint_refuses_startup("https://api.smith.langchain.com", tmp_path)


def test_dropping_trailing_space_canonicalisation_makes_the_pseudonym_test_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(redaction, "canonical_erp_user_name", lambda value: value if isinstance(value, str) and value else None)
    with pytest.raises(AssertionError):
        test_trailing_space_gives_one_pseudonym_exactly_as_the_collation_compares()


def test_the_settings_dataclass_declares_no_field_that_could_carry_text() -> None:
    names = {item.name for item in dataclass_fields(TraceExportSettings)}
    assert names == {
        "enabled", "mode", "endpoint", "endpoint_class", "queue_capacity", "max_age_seconds", "pseudonym_key",
        "cloud_full_text_approved", "export_concurrency",
    }
    assert TraceExportSettings.__dataclass_fields__["export_concurrency"].type in {"int", int}
    # The approval is a boolean: the settings never hold the literal itself.
    assert TraceExportSettings.__dataclass_fields__["cloud_full_text_approved"].type in {"bool", bool}
    assert isinstance(UUID(int=1), UUID)


def test_the_public_logging_policy_view_drops_rather_than_placeholders() -> None:
    """``scr.observability.safe_field_value`` -- the seam this boundary reuses."""

    from scr.observability import safe_field_value

    assert safe_field_value("latency_ms", 12) == 12
    assert safe_field_value("latency_ms", -1) is None
    assert safe_field_value("model", "medmo") == "medmo"
    assert safe_field_value("model", QUESTION) is None, "a [redacted] placeholder must not be forwarded"
    assert safe_field_value("job_id", FILE_NAME) == FILE_NAME, "the logging policy alone accepts id-shaped text ..."
    assert redactor().redact_attributes({"job_id": FILE_NAME}) == {}, "... which is why the trace narrows it to a UUID"
    assert safe_field_value("question", QUESTION) is None
    assert safe_field_value(7, 7) is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# M8.1 (2026-10-12): the owner's explicit opt-in for full text on LangSmith cloud
# ---------------------------------------------------------------------------

APPROVAL = "student-text-to-langsmith-approved"


def _cloud_full_environ(tmp_path: Path, **extra: str) -> dict[str, str]:
    return {
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_REDACTION_MODE": "full",
        "RAG_TRACE_ENDPOINT": "https://api.smith.langchain.com",
        "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path), **extra,
    }


def test_the_approval_literal_is_the_one_in_the_code() -> None:
    assert redaction.CLOUD_FULL_TEXT_APPROVAL == APPROVAL
    assert redaction.ENV_CLOUD_FULL_TEXT == "RAG_TRACE_CLOUD_FULL_TEXT"


@pytest.mark.parametrize(
    "endpoint",
    ["https://api.smith.langchain.com", "https://eu.api.smith.langchain.com", "https://traces.example.org"],
)
def test_full_mode_on_a_cloud_endpoint_starts_only_with_the_exact_approval_literal(endpoint: str, tmp_path: Path) -> None:
    settings = TraceExportSettings.from_environment(
        _cloud_full_environ(tmp_path, RAG_TRACE_ENDPOINT=endpoint, RAG_TRACE_CLOUD_FULL_TEXT=APPROVAL)
    )
    assert settings.mode == FULL and settings.endpoint_class == "cloud" and settings.cloud_full_text_approved is True
    # The same configuration without the literal is the original refusal, unchanged.
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings.from_environment(_cloud_full_environ(tmp_path, RAG_TRACE_ENDPOINT=endpoint))


@pytest.mark.parametrize(
    "value",
    [
        "true", "1", "yes", "on", "TRUE", "approved", "student-text-to-langsmith-approved ",
        " student-text-to-langsmith-approved", "Student-Text-To-LangSmith-Approved",
        "student-text-to-langsmith-approve", "student-text-to-langsmith-approved\n", "\u200bstudent-text-to-langsmith-approved",
    ],
)
def test_any_value_other_than_the_exact_literal_refuses_startup(value: str, tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match="RAG_TRACE_CLOUD_FULL_TEXT"):
        TraceExportSettings.from_environment(_cloud_full_environ(tmp_path, RAG_TRACE_CLOUD_FULL_TEXT=value))
    # Refused in every mode, enabled or not: a near miss is loud, never a quiet "no".
    with pytest.raises(TraceConfigurationRefused, match="RAG_TRACE_CLOUD_FULL_TEXT"):
        TraceExportSettings.from_environment({"RAG_TRACE_CLOUD_FULL_TEXT": value})


def test_the_refusal_never_echoes_the_value_it_read(tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused) as refused:
        TraceExportSettings.from_environment({"RAG_TRACE_CLOUD_FULL_TEXT": "S3cr3t-near-miss"})
    assert "S3cr3t" not in str(refused.value)


def test_an_empty_approval_is_no_approval(tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings.from_environment(_cloud_full_environ(tmp_path, RAG_TRACE_CLOUD_FULL_TEXT=""))


def test_the_approval_is_not_needed_for_self_hosted_or_identifiers_only(tmp_path: Path) -> None:
    self_hosted = TraceExportSettings.from_environment(_cloud_full_environ(tmp_path, RAG_TRACE_ENDPOINT="http://localhost:1984"))
    assert self_hosted.endpoint_class == "self_hosted" and self_hosted.cloud_full_text_approved is False
    identifiers = TraceExportSettings.from_environment(
        _cloud_full_environ(tmp_path, RAG_TRACE_REDACTION_MODE="identifiers_only", RAG_TRACE_CLOUD_FULL_TEXT=APPROVAL)
    )
    assert identifiers.mode == IDENTIFIERS_ONLY
    # Approving cloud text does not widen identifiers_only: it still drops every text key.
    trace = TraceRedactor.from_settings(identifiers).redact_trace(hostile_trace())
    assert_no_student_bytes(trace)


def test_the_approval_never_reaches_a_rendering(tmp_path: Path) -> None:
    settings = TraceExportSettings.from_environment(_cloud_full_environ(tmp_path, RAG_TRACE_CLOUD_FULL_TEXT=APPROVAL))
    assert APPROVAL not in repr(settings) and "cloud_full_text_approved=True" in repr(settings)


def test_a_directly_built_settings_object_cannot_skip_the_approval() -> None:
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings(mode=FULL, endpoint="https://api.smith.langchain.com", endpoint_class="cloud")
    with pytest.raises(TraceConfigurationRefused, match="RAG_TRACE_CLOUD_FULL_TEXT"):
        TraceExportSettings(
            mode=FULL, endpoint="https://api.smith.langchain.com", endpoint_class="cloud",
            cloud_full_text_approved="yes",  # type: ignore[arg-type]
        )
    approved = TraceExportSettings(
        mode=FULL, endpoint="https://api.smith.langchain.com", endpoint_class="cloud", cloud_full_text_approved=True,
    )
    assert approved.cloud_full_text_approved is True


def test_accepting_any_value_as_approval_makes_the_refusal_test_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mutation check: a permissive approval parser must turn the refusal test red."""

    monkeypatch.setattr(redaction, "_cloud_full_text_approval", lambda raw: bool(raw))
    with pytest.raises(pytest.fail.Exception):
        test_any_value_other_than_the_exact_literal_refuses_startup("true", tmp_path)


def test_dropping_the_approval_condition_makes_the_no_literal_test_fail(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Mutation check: a settings object that ignores the approval flag must turn the test red."""

    original = TraceExportSettings.__post_init__

    def always_approved(self: TraceExportSettings) -> None:
        object.__setattr__(self, "cloud_full_text_approved", True)
        original(self)

    monkeypatch.setattr(TraceExportSettings, "__post_init__", always_approved)
    with pytest.raises(pytest.fail.Exception):
        test_full_mode_on_a_cloud_endpoint_starts_only_with_the_exact_approval_literal(
            "https://api.smith.langchain.com", tmp_path
        )


# ---------------------------------------------------------------------------
# M8.1: endpoint resolution
# ---------------------------------------------------------------------------


def test_enabled_without_an_endpoint_uses_the_hosted_langsmith_default(tmp_path: Path) -> None:
    settings = TraceExportSettings.from_environment({
        "RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path),
    })
    assert settings.endpoint == "https://api.smith.langchain.com" and settings.endpoint_class == "cloud"
    assert TraceExportSettings.from_environment({}).endpoint is None


def test_langsmith_endpoint_is_the_fallback_and_must_agree_with_ours(tmp_path: Path) -> None:
    base = {"RAG_TRACE_EXPORT_ENABLED": "true", "RAG_TRACE_PSEUDONYM_KEY_FILE": _key_file(tmp_path)}
    eu = TraceExportSettings.from_environment({**base, "LANGSMITH_ENDPOINT": "https://eu.api.smith.langchain.com"})
    assert eu.endpoint == "https://eu.api.smith.langchain.com" and eu.endpoint_class == "cloud"
    same = TraceExportSettings.from_environment({
        **base, "LANGSMITH_ENDPOINT": "http://localhost:1984/", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
    })
    assert same.endpoint == "http://localhost:1984"
    with pytest.raises(TraceConfigurationRefused, match="same endpoint"):
        TraceExportSettings.from_environment({
            **base, "LANGSMITH_ENDPOINT": "https://api.smith.langchain.com", "RAG_TRACE_ENDPOINT": "http://localhost:1984",
        })


def test_full_mode_classifies_the_langsmith_endpoint_too(tmp_path: Path) -> None:
    with pytest.raises(TraceConfigurationRefused, match="full"):
        TraceExportSettings.from_environment({
            "RAG_TRACE_REDACTION_MODE": "full", "LANGSMITH_ENDPOINT": "https://api.smith.langchain.com",
        })


# ---------------------------------------------------------------------------
# M8.1: the widened vocabulary stays typed
# ---------------------------------------------------------------------------


def test_new_identifier_fields_carry_only_numbers_flags_and_closed_values() -> None:
    result = redactor().redact_attributes({
        "cited": True, "chunk_index": 4, "chunk_characters": 1999, "token_count": 120, "pages": (3, 4),
        "query_rewrite_status": "rewrite_used", "index_profile": "hybrid-v1", "source_kind": "file",
        "ingestion_kind": "reindex", "ingestion_outcome": "failed", "ingestion_failure_code": "qdrant_unavailable",
        "text_origin": "extraction_manifest", "chunk_count": 12, "extracted_characters": 50_000,
        "prompt_message_count": 3, "input_candidates": 40,
    })
    assert result == {
        "cited": True, "chunk_index": 4, "chunk_characters": 1999, "token_count": 120, "pages": (3, 4),
        "query_rewrite_status": "rewrite_used", "index_profile": "hybrid-v1", "source_kind": "file",
        "ingestion_kind": "reindex", "ingestion_outcome": "failed", "ingestion_failure_code": "qdrant_unavailable",
        "text_origin": "extraction_manifest", "chunk_count": 12, "extracted_characters": 50_000,
        "prompt_message_count": 3, "input_candidates": 40,
    }
    assert redactor().redact_attributes({"pages": (1, -2)}) == {}
    assert redactor().redact_attributes({"pages": tuple(range(300))}) == {}
    assert redactor().redact_attributes({"pages": (True,)}) == {}


def test_an_ingestion_root_is_accepted_and_a_chunk_cannot_be_a_root() -> None:
    started = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    trace = redactor(FULL).redact_trace(RawTrace(TRACE_ID, (
        RawSpan("ingestion_job", "1" * 16, None, started, started, {"chunk_count": 2, "source_name": FILE_NAME}),
        RawSpan("chunking", "2" * 16, "1" * 16, started, started, {"chunk_count": 2}),
        RawSpan("chunk", "3" * 16, "2" * 16, started, started, {"chunk_index": 0, "chunk_text": QUESTION}),
    )))
    assert trace is not None and [span.name for span in trace.spans] == ["ingestion_job", "chunking", "chunk"]
    assert trace.spans[2].attributes["chunk_text"] == QUESTION
    assert redactor().redact_trace(RawTrace(TRACE_ID, (RawSpan("chunk", "1" * 16, None, None, None, {}),))) is None
    # M13 T12 adds the LMS sync job's one counts-only span.
    assert redaction.ROOT_SPAN_NAMES == frozenset({"job", "ingestion_job", "lms_sync_job"})


def test_the_lms_sync_vocabularies_mirror_their_sources() -> None:
    """M13 T12: the trace keys per skip reason and per sync failure code are exactly the library's."""
    from scr.stores.documents.extraction import LMS_PAGE_SKIP_REASONS
    from scr.stores.library.lms_sync import LMS_SYNC_FAILURE_CODES

    assert frozenset(redaction.LMS_PAGE_SKIP_REASONS) == LMS_PAGE_SKIP_REASONS
    assert frozenset(redaction.LMS_SYNC_FAILURE_CODES) == LMS_SYNC_FAILURE_CODES
    sync_source = (Path(__file__).parents[2] / "scr" / "stores" / "library" / "lms_sync.py").read_text(encoding="utf-8")
    assert set(re.findall(r'code="([a-z_]+)"', sync_source)) <= redaction._INGESTION_FAILURE_CODES


def test_an_lms_sync_trace_carries_counts_and_never_text() -> None:
    from scr.trace_export import LmsSyncTraceRecord, build_lms_sync_trace

    started = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    record = LmsSyncTraceRecord(
        job_id=uuid4(), attempts=1, started_at=started, completed_at=started, full=True,
        catalogue_courses=2, catalogue_chapters=3, catalogue_lessons=4, lessons_read=4,
        staged=3, unchanged=1, reindexed=0, withdrawn=1, failed=1,
        failure_codes=(("lms_file_rejected", 1), ("not-a-code", 9)),
    )
    for mode in (IDENTIFIERS_ONLY, FULL):
        trace = redactor(mode).redact_trace(build_lms_sync_trace(record))
        assert trace is not None and [span.name for span in trace.spans] == ["lms_sync_job"]
        attributes = trace.spans[0].attributes
        assert attributes["lms_staged"] == 3 and attributes["lms_withdrawn"] == 1
        assert attributes["lms_failure_lms_file_rejected"] == 1
        assert attributes["lms_sync_full"] is True
        assert not any(isinstance(value, str) and value not in {"completed"} for key, value in attributes.items()
                       if key not in {"job_id", "trace_id", "span_id"})


def test_an_lms_ingestion_trace_reports_skipped_pages_by_reason() -> None:
    from scr.trace_export import IngestionTraceRecord, build_ingestion_trace

    started = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    record = IngestionTraceRecord(
        job_id=uuid4(), kind="index", resource_id=uuid4(), version_id=uuid4(), started_at=started,
        completed_at=started, chunk_count=2, skipped_pages=((1, "no_text"), (4, "mojibake"), (5, "no_text")),
        source_page_count=6,
    )
    trace = redactor().redact_trace(build_ingestion_trace(record))
    assert trace is not None
    attributes = trace.spans[0].attributes
    assert attributes["skipped_page_count"] == 3
    assert attributes["skipped_pages"] == (2, 5, 6)
    assert attributes["skipped_no_text"] == 2 and attributes["skipped_mojibake"] == 1
    assert attributes["source_page_count"] == 6


def test_the_new_mirrored_vocabularies_cover_their_sources() -> None:
    import scr.DB.schemas.native_library as native_library
    from scr.stores.documents.extraction import DocumentExtractionRejected

    assert native_library._QUERY_STATUSES <= redaction._QUERY_STATUSES
    assert DocumentExtractionRejected._SAFE_CODES <= redaction._INGESTION_FAILURE_CODES
    worker_source = (Path(__file__).parents[2] / "scr" / "stores" / "library" / "worker.py").read_text(encoding="utf-8")
    assert set(re.findall(r'failure_code="([a-z_]+)"', worker_source)) <= redaction._INGESTION_FAILURE_CODES

@pytest.mark.parametrize('mode', [IDENTIFIERS_ONLY,FULL])
def test_v3_raw_kind_and_service_grounding_outcome_are_independent_closed_metadata(mode):
    trace = redactor(mode=mode).redact_trace(RawTrace(TRACE_ID, (
        RawSpan('job','1'*16,None,None,None,{
            'response_kind':'answer','answer_outcome':'outside_sources',
            'service_grounding_outcome':'material_rejected',
            'prompt_version':'raven-native-image-interpretation-mixed-v3',
        }),
        RawSpan('model_run','2'*16,'1'*16,None,None,{
            'response_kind':QUESTION,'service_grounding_outcome':ANSWER,
        }),
    )))
    assert trace.spans[0].attributes['response_kind'] == 'answer'
    assert trace.spans[0].attributes['service_grounding_outcome'] == 'material_rejected'
    assert 'response_kind' not in trace.spans[1].attributes
    assert 'service_grounding_outcome' not in trace.spans[1].attributes


# ---------------------------------------------------------------------------
# Tracing coverage (2026-11-01): structured candidate records and timestamps
# ---------------------------------------------------------------------------


def _candidate_records() -> list[dict[str, object]]:
    point, resource, version = uuid4(), uuid4(), uuid4()
    return [
        {"rank": 1, "point_id": point, "resource_id": resource, "version_id": version, "chunk_index": 4, "page": 2,
         "pages": (2, 3), "vector_score": 0.8, "sparse_score": 3.5, "fused_rank_score": 0.03,
         "chunk_text": f"{QUESTION} {ARABIC}", "student_user_id": STUDENT, "source_name": FILE_NAME},
        {"rank": 2, "point_id": "not-a-uuid", "vector_score": float("nan"), "chunk_text": ANSWER},
    ]


def test_candidate_records_keep_typed_numbers_and_ids_and_drop_text_in_identifiers_only() -> None:
    records = redactor().redact_attributes({"search_candidates": _candidate_records()})["search_candidates"]
    first, second = (dict(item) for item in records)
    assert set(first) == {
        "rank", "point_id", "resource_id", "version_id", "chunk_index", "page", "pages",
        "vector_score", "sparse_score", "fused_rank_score",
    }
    assert first["pages"] == (2, 3) and isinstance(first["point_id"], str)
    # A malformed id or a non-finite score is dropped field by field.
    assert second == {"rank": 2}
    trace = redactor().redact_trace(RawTrace(TRACE_ID, (
        RawSpan("job", "1" * 16, None, None, None, {"job_id": str(uuid4())}),
        RawSpan("qdrant_search", "2" * 16, "1" * 16, None, None, {"search_candidates": _candidate_records()}),
    )))
    assert_no_student_bytes(trace)


def test_candidate_records_carry_their_text_only_in_full_mode_and_never_an_identity() -> None:
    records = redactor(FULL).redact_attributes({"search_candidates": _candidate_records()})["search_candidates"]
    first = dict(records[0])
    assert first["chunk_text"] == f"{QUESTION} {ARABIC}"
    # Unknown sub-fields (an identity, a file name) are dropped even in full mode.
    assert "student_user_id" not in first and "source_name" not in first
    assert STUDENT not in repr(records)


def test_rerank_and_neighbor_records_accept_only_their_closed_vocabularies() -> None:
    redacted = redactor().redact_attributes({
        "rerank_candidates": [
            {"rank": 1, "decision": "kept", "selected_rank": 1, "reranker_score": 2.5},
            {"rank": 2, "decision": "dropped", "drop_reason": "keep_limit"},
            {"rank": 3, "decision": "maybe", "drop_reason": QUESTION},
        ],
        "neighbor_merges": [{"selected_rank": 1, "seed_chunk_index": 4, "chunk_indexes": [3, 4, 5],
                             "merged_chunk_indexes": [3, 5]}],
    })
    assert [dict(item) for item in redacted["rerank_candidates"]] == [
        {"rank": 1, "decision": "kept", "selected_rank": 1, "reranker_score": 2.5},
        {"rank": 2, "decision": "dropped", "drop_reason": "keep_limit"},
        {"rank": 3},
    ]
    assert dict(redacted["neighbor_merges"][0]) == {
        "selected_rank": 1, "seed_chunk_index": 4, "chunk_indexes": (3, 4, 5), "merged_chunk_indexes": (3, 5),
    }


def test_a_record_list_that_is_too_long_or_not_records_is_dropped_whole() -> None:
    too_many = [{"rank": index} for index in range(redaction.MAX_TRACE_RECORDS + 1)]
    assert redactor().redact_attributes({"search_candidates": too_many}) == {}
    assert redactor().redact_attributes({"search_candidates": [QUESTION]}) == {}
    assert redactor().redact_attributes({"search_candidates": QUESTION}) == {}


def test_trace_timestamps_leave_only_as_formatted_utc() -> None:
    aware = datetime(2026, 11, 1, 9, 30, 15, 123456, tzinfo=UTC)
    assert redactor().redact_attributes({"message_created_at": aware, "job_accepted_at": datetime(2026, 11, 1)}) == {
        "message_created_at": "2026-11-01T09:30:15.123Z",
    }
    assert redactor().redact_attributes({"message_created_at": QUESTION}) == {}


def test_the_new_ingestion_texts_leave_only_in_full_mode() -> None:
    values = {"course_ref": "lms-course/cardiology", "chapter_ref": "c", "lesson_ref": "l", "resource_title": FILE_NAME,
              "upload_channel": "student_upload", "source_byte_size": 10, "request_channel": "mobile"}
    assert redactor().redact_attributes(values) == {
        "upload_channel": "student_upload", "source_byte_size": 10, "request_channel": "mobile",
    }
    assert redactor(FULL).redact_attributes(values) == values
    assert redactor().redact_attributes({"upload_channel": "teacher", "request_channel": "email"}) == {}
