from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from scr.integrations.api_contracts import (
    AnalyticsChatEventsResponse,
    AnalyticsChatMetricsResponse,
    AnalyticsLatencyResponse,
    AnalyticsModelRunsResponse,
    AnalyticsPeakHourResponse,
    AnalyticsQuestionScopeResponse,
    AnalyticsRunOutcomesResponse,
    AnalyticsSummaryResponse,
    AnalyticsUsageResponse,
    AnalyticsWindowResponse,
    ChatHeaderResponse,
    ChatMessageResponse,
    MemoryFactCreatePayload,
    NativeConversationReferenceResponse,
    NativeMessageReferenceResponse,
    TrainingReviewItemResponse,
    TrainingNativeLineageResponse,
)


_NOW = datetime.now(UTC)


def test_memory_fact_contract_requires_a_declared_native_source() -> None:
    native = MemoryFactCreatePayload(source="native", native_source_message_id="raven-source-a")
    assert native.native_source_message_id == "raven-source-a"
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="native")
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="native", source_message_id=uuid4())
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="native", native_source_message_id="raven-source-a", expires_at=_NOW - timedelta(seconds=1))
    # The retired projection source (2026-10-06): an explicit ``legacy``, a
    # projected UUID locator, and an omitted source are all refused at
    # validation -- the omitted case exactly as before, when it defaulted to
    # ``legacy`` and then failed the source/locator check.
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(source="legacy", source_message_id=uuid4())
    with pytest.raises(ValidationError):
        MemoryFactCreatePayload(native_source_message_id="raven-source-a")


def test_chat_contracts_expose_exactly_the_native_identity() -> None:
    native_conversation = NativeConversationReferenceResponse(site="raven.localhost", conversation_channel_id="thread-a")
    native_message = NativeMessageReferenceResponse(
        site="raven.localhost", conversation_channel_id="thread-a", message_channel_id="parent-a", message_id="source-a"
    )
    header = ChatHeaderResponse(
        source="native", native_conversation=native_conversation, title=None, title_source=None,
        created_at="2026-10-01T12:00:00Z", last_activity_at="2026-10-01T12:00:00Z",
        last_activity_is_creation_fallback=True,
    )
    message = ChatMessageResponse(source="native", native_message=native_message, role="user", content="question", timestamp="2026-10-01T12:00:00Z")
    assert header.chat_id is None and message.message_id is None
    with pytest.raises(ValidationError):
        ChatHeaderResponse(source="native", native_conversation=native_conversation)
    with pytest.raises(ValidationError):
        ChatMessageResponse(source="native", message_id=uuid4(), native_message=native_message, role="user", content="question", timestamp="now")
    # The retired projection identity is no longer a representable source.
    with pytest.raises(ValidationError):
        ChatHeaderResponse(source="legacy", chat_id=uuid4())
    with pytest.raises(ValidationError):
        ChatMessageResponse(source="legacy", message_id=uuid4(), role="user", content="question", timestamp="now")


def test_analytics_and_training_contracts_reject_lineage_or_count_mismatch() -> None:
    summary = AnalyticsSummaryResponse(
        window=AnalyticsWindowResponse(start_at="2026-10-01T00:00:00Z", end_at="2026-10-02T00:00:00Z"),
        chat_events=AnalyticsChatEventsResponse(count=1, open_count=1, observed_unique_sessions=1, observed_focus_seconds=0, focus_pair_count=0, focus_unmatched_count=1),
        questions=2,
        question_scope=AnalyticsQuestionScopeResponse(legacy_projection_count=0, native_accepted_count=2, native_basis="accepted_native_answer_jobs"),
        model_runs=AnalyticsModelRunsResponse(
            count=1,
            outcomes=AnalyticsRunOutcomesResponse(succeeded=1, failed=0, uncertain=0, started=0, cancelled=0),
            usage=AnalyticsUsageResponse(known_run_count=0, unknown_run_count=1, input_unknown_count=1, output_unknown_count=1, total_unknown_count=1),
        ),
        latency_ms=AnalyticsLatencyResponse(sample_count=0, scope="gateway_call_only"),
        peak_hours=[AnalyticsPeakHourResponse(timezone="Africa/Khartoum", hour_start="2026-10-01T12:00:00Z", event_count=1, observed_unique_sessions=1)],
        chats=[AnalyticsChatMetricsResponse(source="native", native_conversation=NativeConversationReferenceResponse(site="raven.localhost", conversation_channel_id="thread-a"), event_count=1, open_count=1, observed_unique_sessions=1, question_count=2, model_run_count=1)],
    )
    assert summary.questions == 2
    with pytest.raises(ValueError):
        summary.model_copy(update={"questions": 1}).validate_question_provenance_total()

    lineage = TrainingNativeLineageResponse(site="raven.localhost", conversation_channel_id="thread-a", question_message_id="question-a", answer_message_id="answer-a")
    assert TrainingReviewItemResponse(example_id=uuid4(), dataset_version="v1", prompt="q", completion="a", review_state="pending", eligible=False, review_version=0, source="native", native_lineage=lineage).native_lineage == lineage
    with pytest.raises(ValidationError):
        TrainingReviewItemResponse(example_id=uuid4(), dataset_version="v1", prompt="q", completion="a", review_state="pending", eligible=False, review_version=0, source="native")
    with pytest.raises(ValidationError):
        TrainingReviewItemResponse(example_id=uuid4(), dataset_version="v1", prompt="q", completion="a", review_state="pending", eligible=False, review_version=0, source="legacy")
    with pytest.raises(ValidationError):
        AnalyticsChatMetricsResponse(source="legacy", chat_id=uuid4(), event_count=1, open_count=1, observed_unique_sessions=1, question_count=2, model_run_count=1)


# --- Transport and repository limits must be one limit --------------------

import ast
import inspect as _inspect

from scr.DB.schemas.analytics import MessageFeedbackUpsert
from scr.DB.schemas.conversation_activity import NativeMessageFeedbackUpsert
from scr.DB.validation import (
    MAX_ANALYTICS_DETAIL_BYTES,
    MAX_CHAT_TITLE_LENGTH,
    MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES,
    validate_analytics_detail,
    validate_chat_title,
    validate_feedback_suggested_answer,
)
from scr.integrations.api_contracts import ChatTitlePatch, MessageFeedbackPayload


# Arabic is two UTF-8 bytes per character, so a character bound at the API and
# a byte bound in the repository disagree by a factor of two for every Arabic
# student.  These helpers build text at an exact character or byte size.
ARABIC = "ط"
assert len(ARABIC.encode("utf-8")) == 2


def _arabic_chars(count: int) -> str:
    return ARABIC * count


def _arabic_bytes(count: int) -> str:
    assert count % 2 == 0
    return ARABIC * (count // 2)


def test_an_arabic_title_the_api_accepts_is_accepted_by_the_repository() -> None:
    """The exact defect: API acceptance must imply repository acceptance.

    A 200-character Arabic title is 400 UTF-8 bytes.  While the API bounded
    characters and ``validate_chat_title`` bounded bytes, this title passed
    validation and then raised inside the repository.
    """

    title = _arabic_chars(200)
    assert len(title) == 200 and len(title.encode("utf-8")) == 400

    accepted = ChatTitlePatch(title=title)
    # The repository validator is the authority; it must agree.
    assert validate_chat_title(accepted.title) == title
    # And so must the native rename path's own bound.
    assert len(accepted.title) <= MAX_CHAT_TITLE_LENGTH


@pytest.mark.parametrize("count", [1, 2, 127, 128, 200, MAX_CHAT_TITLE_LENGTH])
def test_every_arabic_title_length_the_api_accepts_is_accepted_by_the_repository(count) -> None:
    title = _arabic_chars(count)
    assert validate_chat_title(ChatTitlePatch(title=title).title) == title


def test_an_over_long_arabic_title_is_refused_by_the_api_not_by_the_repository() -> None:
    """A rejection must happen at the transport boundary, where it is a 422."""

    title = _arabic_chars(MAX_CHAT_TITLE_LENGTH + 1)
    with pytest.raises(ValidationError):
        ChatTitlePatch(title=title)
    # It would have been rejected downstream too -- that is the point: the
    # downstream rejection is the 500 this moves to the boundary.
    with pytest.raises(ValueError):
        validate_chat_title(title)


def test_an_arabic_feedback_detail_the_api_accepts_is_accepted_by_the_repository() -> None:
    detail = _arabic_bytes(MAX_ANALYTICS_DETAIL_BYTES)
    assert len(detail.encode("utf-8")) == MAX_ANALYTICS_DETAIL_BYTES
    assert len(detail) == MAX_ANALYTICS_DETAIL_BYTES // 2

    payload = MessageFeedbackPayload(feedback="dislike", detail=detail)
    assert validate_analytics_detail(payload.detail) == detail
    assert NativeMessageFeedbackUpsert(**payload.model_dump()).detail == detail
    assert MessageFeedbackUpsert(
        chat_id=uuid4(), message_id=uuid4(), **payload.model_dump()
    ).detail == detail


def test_an_over_long_arabic_feedback_detail_is_refused_by_the_api() -> None:
    detail = _arabic_bytes(MAX_ANALYTICS_DETAIL_BYTES + 2)
    with pytest.raises(ValidationError):
        MessageFeedbackPayload(detail=detail)


def test_an_arabic_suggested_answer_the_api_accepts_is_accepted_by_the_repository() -> None:
    """The widest gap: the API declared 12 000 characters, the native
    repository enforced 2 048 bytes through the generic detail validator."""

    suggested = _arabic_bytes(MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES)
    payload = MessageFeedbackPayload(feedback="dislike", suggested_answer=suggested)
    assert validate_feedback_suggested_answer(payload.suggested_answer) == suggested
    assert NativeMessageFeedbackUpsert(**payload.model_dump()).suggested_answer == suggested
    assert MessageFeedbackUpsert(
        chat_id=uuid4(), message_id=uuid4(), **payload.model_dump()
    ).suggested_answer == suggested
    with pytest.raises(ValidationError):
        MessageFeedbackPayload(suggested_answer=_arabic_bytes(MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES + 2))


def test_the_transport_contract_never_restates_a_repository_limit_as_a_literal() -> None:
    """Guards the fix itself: a literal here is how the two drifted apart."""

    import scr.integrations.api_contracts as contracts

    tree = ast.parse(_inspect.getsource(contracts))
    guarded = {"ChatTitlePatch", "MessageFeedbackPayload"}
    checked = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name not in guarded:
            continue
        checked.add(node.name)
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            for keyword in call.keywords:
                if keyword.arg in {"max_length", "min_length"} and keyword.arg == "max_length":
                    assert isinstance(keyword.value, ast.Name), (
                        f"{node.name} restates a repository limit as a literal"
                    )
    assert checked == guarded


# --- three-byte Arabic at the exact limits ----------------------------------
#
# Arabic letters are two UTF-8 bytes; the presentation-form ligatures are
# three, which is what makes a character bound and a byte bound diverge by the
# most.  ``_arabic_exact_bytes`` builds Arabic-only text of an exact byte size
# so each byte-bounded field is probed at limit - 1, limit and limit + 1.

ARABIC_3 = "ﻻ"  # ARABIC LIGATURE LAM WITH ALEF ISOLATED FORM
assert len(ARABIC_3.encode("utf-8")) == 3


def _arabic_exact_bytes(count: int) -> str:
    threes, remainder = divmod(count, 3)
    if remainder == 1:  # one 3-byte + 1 byte -> two 2-byte letters
        text = ARABIC_3 * (threes - 1) + ARABIC * 2
    else:
        text = ARABIC_3 * threes + ARABIC * (remainder // 2)
    assert len(text.encode("utf-8")) == count
    return text


@pytest.mark.parametrize("count", [85, 86, MAX_CHAT_TITLE_LENGTH])
def test_a_three_byte_arabic_title_is_bounded_by_characters_at_255(count) -> None:
    """85 characters is 255 bytes, 86 is 258, 255 is 765: all within the limit."""

    title = ARABIC_3 * count
    assert len(title.encode("utf-8")) == 3 * count
    assert validate_chat_title(ChatTitlePatch(title=title).title) == title


def test_a_256_character_three_byte_arabic_title_is_refused_by_the_api() -> None:
    title = ARABIC_3 * (MAX_CHAT_TITLE_LENGTH + 1)
    with pytest.raises(ValidationError):
        ChatTitlePatch(title=title)
    with pytest.raises(ValueError):
        validate_chat_title(title)


@pytest.mark.parametrize(
    ("field", "limit"),
    [("detail", MAX_ANALYTICS_DETAIL_BYTES), ("suggested_answer", MAX_FEEDBACK_SUGGESTED_ANSWER_BYTES)],
)
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_byte_bounded_feedback_text_agrees_with_the_repository_at_every_boundary(field, limit, delta) -> None:
    """API acceptance is repository acceptance, byte for byte, either side of the limit."""

    value = _arabic_exact_bytes(limit + delta)
    repository = validate_analytics_detail if field == "detail" else validate_feedback_suggested_answer
    if delta <= 0:
        payload = MessageFeedbackPayload(feedback="dislike", **{field: value})
        assert repository(getattr(payload, field)) == value
        assert getattr(NativeMessageFeedbackUpsert(**payload.model_dump()), field) == value
    else:
        with pytest.raises(ValidationError):
            MessageFeedbackPayload(feedback="dislike", **{field: value})
        with pytest.raises(ValueError):
            repository(value)


@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_the_memory_fact_byte_limit_at_every_boundary(delta) -> None:
    """Memory content has no transport field (it is the resolver-proven message),
    so the repository is the only bound; the route maps its refusal to 422,
    which ``test/api_flow/test_02_validation.py`` proves end to end."""

    from scr.DB.validation import MAX_MEMORY_FACT_BYTES, validate_memory_fact_content

    value = _arabic_exact_bytes(MAX_MEMORY_FACT_BYTES + delta)
    if delta <= 0:
        assert validate_memory_fact_content(value) == value
    else:
        with pytest.raises(ValueError):
            validate_memory_fact_content(value)


# --- the signed job locators are bounded exactly as persistence bounds them ---

_LOCATOR_CANDIDATES = (
    "student-a@example.invalid",
    "a" * 140,
    "a" * 141,
    "student a@example.invalid",       # inner space: the ERP identity rule refuses it
    "student​@example.invalid",   # a non-printable format character
    "student\x01@example.invalid",
    ARABIC_3 * 85,
    ARABIC_3 * 140,
)
_IDENTIFIER_CANDIDATES = (
    "m-1",
    "m\x01",
    "m\x1f1",
    "a b",
    ARABIC_3 * 85,       # 255 bytes
    ARABIC_3 * 86,       # 258 bytes, still 86 characters
    ARABIC_3 * 255,
    ARABIC_3 * 256,
)


def _accepts(build) -> bool:
    try:
        build()
    except ValueError:  # pydantic's ValidationError is a ValueError
        return False
    return True


def _job_contracts():
    from scr.integrations.raven_chat_service import RavenJobStatusRequest, RavenReplyCitationsRequest
    from scr.integrations.raven_job_contract import RavenJobRequest

    return {
        "status": lambda owner, channel, message: RavenJobStatusRequest(
            owner_user_id=owner, channel_id=channel, question_message_id=message),
        "reply": lambda owner, channel, message: RavenReplyCitationsRequest(
            owner_user_id=owner, channel_id=channel, reply_message_id=message),
        "accept": lambda owner, channel, message: RavenJobRequest(
            owner_user_id=owner, channel_id=channel, question_message_id=message, question="q"),
    }


@pytest.mark.parametrize("contract", ["status", "reply", "accept"])
def test_a_job_contract_accepts_exactly_the_owners_the_repository_accepts(contract) -> None:
    from scr.DB.validation import validate_access_user_id

    build = _job_contracts()[contract]
    by_contract = {owner for owner in _LOCATOR_CANDIDATES if _accepts(lambda: build(owner, "c-1", "m-1"))}
    by_repository = {owner for owner in _LOCATOR_CANDIDATES if _accepts(lambda: validate_access_user_id(owner))}
    assert by_contract == by_repository
    assert "student-a@example.invalid" in by_contract and ARABIC_3 * 140 in by_contract  # not vacuous
    assert "student a@example.invalid" not in by_contract


@pytest.mark.parametrize("contract", ["status", "reply", "accept"])
@pytest.mark.parametrize("field", ["channel", "message"])
def test_a_job_contract_accepts_exactly_the_identifiers_the_provenance_schema_accepts(contract, field) -> None:
    from scr.DB.schemas.raven_provenance import RavenMessageRef

    build = _job_contracts()[contract]

    def contract_accepts(value: str) -> bool:
        return _accepts(lambda: build("student-a", value, "m-1") if field == "channel" else build("student-a", "c-1", value))

    def schema_accepts(value: str) -> bool:
        return _accepts(lambda: RavenMessageRef(owner_user_id="student-a", site="raven.localhost",
                                                channel_id=value if field == "channel" else "c-1",
                                                message_id=value if field == "message" else "m-1"))

    by_contract = {value for value in _IDENTIFIER_CANDIDATES if contract_accepts(value)}
    by_schema = {value for value in _IDENTIFIER_CANDIDATES if schema_accepts(value)}
    assert by_contract == by_schema
    assert {"m-1", ARABIC_3 * 86, ARABIC_3 * 255} <= by_contract  # bytes never bound these
    assert "m\x01" not in by_contract and ARABIC_3 * 256 not in by_contract
