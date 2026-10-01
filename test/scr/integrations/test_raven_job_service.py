from __future__ import annotations

import pytest

from scr.integrations.raven_chat_service import RavenChatServiceSettings
from scr.integrations.raven_job_contract import RavenDeliveryError, RavenDeliveryReceipt, RavenDeliveryStaleSource
from scr.integrations.raven_job_service import (
    RavenJobDispatcher,
    RavenJobRuntimeSettings,
    _accepted_to_claim_ms,
    _native_recent_history_after_summary_watermark,
    _worker_model_client,
)
from scr.stores.Orchestration.memory_store import PersistentChatMemory, SQLChatMemoryOrchestrator
from scr.stores.access.backend_client import ChatMessage, StudentAccessContext
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose


def test_accepted_to_claim_uses_only_aware_utc_snapshots_and_a_reference_clock() -> None:
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    accepted = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
    assert _accepted_to_claim_ms(
        SimpleNamespace(accepted_at=accepted), now=accepted + timedelta(milliseconds=250)
    ) == 250
    # The repository boundary, not this logging helper, is responsible for
    # converting MariaDB's naive UTC DATETIME into the DTO contract.
    assert _accepted_to_claim_ms(SimpleNamespace(accepted_at=accepted.replace(tzinfo=None)), now=accepted) is None


def test_native_acceptance_persists_a_server_span_not_a_source_identifier(monkeypatch) -> None:
    """The native ledger receives only server-established root correlation."""

    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_job_contract import deterministic_job_id
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a",
        assigned_bot_id="bot-a",
        site="raven.localhost",
        conversation_channel_id="thread-a",
        message_channel_id="thread-a",
        source_title=None,
        channel_created_at=now,
        channel_last_activity_at=now,
        last_activity_is_creation_fallback=False,
        message_id="question-a",
        content="Synthetic verified question",
        message_created_at=now,
        role="user",
        source_key="a" * 64,
        source_revision=1,
    )
    captured: dict[str, object] = {}

    class Span:
        trace_id = "0123456789abcdef0123456789abcdef"
        traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Store:
        def accept_native_answer(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id=kwargs["job_id"], state="pending", raven_reply_message_id=None)

    server_request_id = str(uuid4())
    monkeypatch.setattr(jobs, "current_correlation_context", lambda: {"request_id": server_request_id})
    monkeypatch.setattr(jobs, "start_observability_span", lambda *_args, **_kwargs: Span())
    service = jobs.RavenJobService(
        session_factory=lambda: None,
        adapter=SimpleNamespace(site="raven.localhost"),
        global_queue_limit=8,
        owner_queue_limit=4,
        native_acceptor_factory=Store,
        native_state_store_factory=lambda: SimpleNamespace(ensure_state=lambda **_kwargs: None),
    )

    accepted = asyncio.run(service.accept_verified_raven_source(source))

    assert accepted.job_id == deterministic_job_id("raven.localhost", "thread-a", "question-a", 1)
    assert (captured["request_id"], captured["trace_id"], captured["traceparent"]) == (
        # The source does not carry, and cannot select, these values.
        server_request_id,
        Span.trace_id,
        Span.traceparent,
    )
    assert captured["request_id"] != source.message_id


def test_worker_attempt_restores_durable_traceparent_and_keeps_legacy_null_rows_executable(monkeypatch) -> None:
    """Restarted native work uses its accepted parent; old null rows get no rewrite."""

    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    calls: list[dict[str, object]] = []

    class Span:
        def __init__(self, **fields):
            self.fields = fields

        def end(self, _error=None):
            calls.append(self.fields)

    monkeypatch.setattr(
        jobs,
        "start_observability_span",
        lambda _name, **fields: Span(**fields),
    )
    dispatcher = jobs.RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=jobs.RavenJobRuntimeSettings(),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
    )
    durable = SimpleNamespace(
        id=uuid4(),
        request_id="01234567-89ab-4def-8123-456789abcdef",
        traceparent="00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
    )
    legacy = SimpleNamespace(id=uuid4(), request_id=None, traceparent=None)

    with dispatcher._job_execution_span(durable, "job_generation"):
        pass
    with dispatcher._job_execution_span(legacy, "job_delivery"):
        pass

    assert calls[0] == {
        "traceparent": durable.traceparent,
        "request_id": durable.request_id,
        "job_id": str(durable.id),
    }
    assert calls[1]["traceparent"] is None
    assert calls[1]["job_id"] == str(legacy.id)
    assert isinstance(calls[1]["request_id"], str)


def test_worker_stage_timing_uses_fixed_safe_observability_fields(monkeypatch) -> None:
    """Existing worker timings retain duration without rendering arbitrary phases."""

    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    captured: list[tuple[str, dict[str, object]]] = []
    monotonic = iter((100.125,))
    monkeypatch.setattr(jobs.time, "monotonic", lambda: next(monotonic))
    monkeypatch.setattr(jobs, "log_metric", lambda event, **fields: captured.append((event, fields)) or True)

    jobs._stage_timing(
        uuid4(),
        "untrusted\nphase",
        100.0,
        run_id=uuid4(),
        outcome="failed",
        accepted_to_claim_ms=23,
    )

    assert len(captured) == 1
    event, fields = captured[0]
    assert event == "stage_end"
    assert fields["stage"] == "job_generation"
    assert fields["job_phase"] == "unknown"
    assert fields["outcome"] == "failure"
    assert fields["status"] == "failed"
    assert fields["duration_ms"] == 125
    assert fields["queue_delay_ms"] == 23
    assert "untrusted" not in repr(fields)


def test_worker_factory_passes_signed_gateway_settings_to_model_client() -> None:
    chat = RavenChatServiceSettings(
        site="raven.localhost",
        service_token="t" * 32,
        database_url="mysql+pymysql://unused",
        redis_url="redis://unused:6379/0",
        model_gateway_url="http://gateway.internal:8000",
        model_gateway_api_key="legacy-only-key",
        cursor_secret="c" * 32,
    )
    auth = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(
            ServiceKey(
                key_id="api-gateway-a",
                purpose=ServicePurpose.GATEWAY,
                site="raven.localhost",
                secret=b"g" * 32,
            ),
        ),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    client = _worker_model_client(chat, lambda: None, auth)
    try:
        assert client._service_auth_settings is auth
    finally:
        # Its injected session factory is never opened; only the owned HTTP
        # client needs cleanup in this composition test.
        import asyncio

        asyncio.run(client.close())


def test_native_summary_watermark_keeps_prior_verified_turn_for_a_followup() -> None:
    """A freshly summarized first answer must not erase follow-up context."""

    prior_question = object()
    prior_answer = object()
    retained = _native_recent_history_after_summary_watermark(
        (prior_question, prior_answer), watermark_index=1, recent_limit=4
    )
    assert retained == (prior_question, prior_answer)

    assembled = SQLChatMemoryOrchestrator(token_budget=6_000).assemble(
        access=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        persistent=PersistentChatMemory(
            summary="The student is in second year.",
            recent_messages=(
                ChatMessage(role="user", content="I am in second year."),
                ChatMessage(role="assistant", content="We can study physiology at that level."),
            ),
            approved_facts=(),
            question="What should I revise next?",
        ),
    )
    assert [(message.role, message.content) for message in assembled[-3:]] == [
        ("user", "I am in second year."),
        ("assistant", "We can study physiology at that level."),
        ("user", "What should I revise next?"),
    ]


def test_native_worker_sends_prior_turn_after_a_summary_watermark(monkeypatch) -> None:
    """The actual native answer path keeps the prior turn in the model prompt."""

    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def source(message_id: str, role: str, content: str, minutes: int) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
            conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id=message_id, content=content, message_created_at=now.replace(minute=minutes),
            role=role, source_key="a" * 64, source_revision=1,
        )

    prior_question = source("question-1", "user", "I am in second year.", 0)
    prior_answer = source("reply-1", "assistant", "We should use a physiology revision plan.", 1)
    followup = source("question-2", "user", "What should I revise next?", 2)

    class History:
        def history_through_source(self, **kwargs):
            return (prior_question, prior_answer, followup)

        def resolve_verified_message(self, *, message_id, **kwargs):
            assert message_id == "reply-1"
            return prior_answer

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **kwargs):
            return Lease()

    captured: list[ChatMessage] = []

    async def fake_generate(_llm, *, messages, **kwargs):
        captured.extend(messages)
        return ModelAnswer(text="A durable answer")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    chat = SimpleNamespace(
        _leases=Leases(),
        _memory=SQLChatMemoryOrchestrator(token_budget=6_000),
        _llm=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **kwargs: SimpleNamespace(
        summary="Student has prior academic context.",
        summary_watermark_message_id="reply-1",
        facts=(),
    )
    persisted: list[str] = []

    async def repo_call(method: str, **kwargs):
        assert method == "mark_generation_started"

    async def native_call(method: str, **kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "persist_native_answer_if_fenced":
            persisted.append(kwargs["content"])
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=followup.content,
        question_digest=followup.question_digest, question_message_id=followup.message_id,
        owner_user_id="student-a", site="raven.localhost", channel_id="channel-a",
        source_revision=1, lease_fence=1,
    )
    asyncio.run(handler._generate_answer(job))

    assert [(message.role, message.content) for message in captured[-3:]] == [
        ("user", prior_question.content),
        ("assistant", prior_answer.content),
        ("user", followup.content),
    ]
    assert persisted == ["A durable answer"]


def test_native_worker_rebuilds_an_edited_source_without_old_derived_summary(monkeypatch) -> None:
    """An edit must use verified raw context, never its earlier-revision summary.

    Raven preserves the original timestamp on edits.  This deliberately
    creates the live failure shape: the rev-1 assistant watermark is newer
    than the rev-2 user's retained source timestamp.  The handler must clear
    only the derived state, keep prior raw context, and not resolve or render
    the superseded assistant reply.
    """

    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def source(
        message_id: str, role: str, content: str, revision: int, offset_seconds: int
    ) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
            conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id=message_id, content=content,
            message_created_at=now + timedelta(seconds=offset_seconds),
            role=role, source_key="a" * 64, source_revision=revision,
        )

    prior_question = source("question-0", "user", "I am in my second year.", 1, 0)
    # An edited native source retains its original Raven timestamp.  The old
    # reply therefore sorts after it and must not be used as a watermark.
    edited_question = source("question-1", "user", "What should I revise this term?", 2, 1)
    old_reply = source("reply-revision-1", "assistant", "Old superseded advice.", 0, 2)

    class History:
        def history_through_source(self, **_kwargs):
            return (prior_question, edited_question)

        def resolve_verified_message(self, **_kwargs):
            raise AssertionError("an edited source must not resolve the old summary watermark")

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    state = {
        "memory": SimpleNamespace(
            summary="Old derived summary that no longer describes the edit.",
            summary_watermark_message_id=old_reply.message_id,
            summary_version=4,
            facts=(),
        )
    }

    class NativeStore:
        def superseded_native_reply_message_ids(self, **_kwargs):
            return frozenset({old_reply.message_id})

    captured: list[ChatMessage] = []

    async def fake_generate(_llm, *, messages, **_kwargs):
        captured.extend(messages)
        return ModelAnswer(text="A durable answer for the revised question.")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    chat = SimpleNamespace(
        _leases=Leases(),
        _memory=SQLChatMemoryOrchestrator(token_budget=6_000),
        _llm=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=NativeStore,
    )
    handler._load_native_memory = lambda **_kwargs: state["memory"]
    persisted: list[str] = []
    invalidations: list[dict[str, object]] = []

    async def repo_call(method: str, **_kwargs):
        assert method == "mark_generation_started"

    async def native_call(method: str, **kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "invalidate_native_summary_if_fenced":
            invalidations.append(kwargs)
            state["memory"] = SimpleNamespace(
                summary=None,
                summary_watermark_message_id=None,
                summary_version=5,
                facts=(),
            )
            return True
        if method == "persist_native_answer_if_fenced":
            persisted.append(kwargs["content"])
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=edited_question.content,
        question_digest=edited_question.question_digest, question_message_id=edited_question.message_id,
        owner_user_id="student-a", site="raven.localhost", channel_id="channel-a",
        source_revision=2, lease_fence=1,
    )

    asyncio.run(handler._generate_answer(job))

    rendered = [message.content for message in captured]
    assert prior_question.content in rendered
    assert edited_question.content in rendered
    assert "Old derived summary that no longer describes the edit." not in rendered
    assert old_reply.content not in rendered
    assert invalidations == [
        {
            "access": StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
            "site": "raven.localhost",
            "channel_id": "channel-a",
            "expected_version": 4,
            "expected_watermark_message_id": old_reply.message_id,
        }
    ]
    assert persisted == ["A durable answer for the revised question."]


def test_native_summary_rebuilds_edited_context_without_superseded_reply(monkeypatch) -> None:
    """A revision-two summary starts from verified raw history, not rev-one state."""

    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_chat_service as service
    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_job_contract import deterministic_job_id
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def source(
        message_id: str, role: str, content: str, revision: int, offset_seconds: int
    ) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
            conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id=message_id, content=content,
            message_created_at=now + timedelta(seconds=offset_seconds),
            role=role, source_key="a" * 64, source_revision=revision,
        )

    prior_question = source("question-0", "user", "I am in my second year.", 1, 0)
    edited_question = source("question-1", "user", "Explain the revised study plan.", 2, 1)
    old_reply = source("reply-revision-1", "assistant", "Old superseded advice.", 0, 2)
    revised_reply = source("reply-revision-2", "assistant", "New revision-two advice.", 0, 3)
    later_reply = source("reply-newer", "assistant", "A later answer owns newer state.", 0, 4)

    class History:
        def resolve_verified_message(self, *, message_id, **_kwargs):
            if message_id == edited_question.message_id:
                return edited_question
            if message_id == old_reply.message_id:
                return old_reply
            if message_id == later_reply.message_id:
                return later_reply
            assert message_id == revised_reply.message_id
            return revised_reply

        def history_through_source(self, **_kwargs):
            return (prior_question, edited_question, old_reply, revised_reply)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    state = {
        "memory": SimpleNamespace(
            summary="Old derived summary that no longer describes the edit.",
            summary_watermark_message_id=old_reply.message_id,
            summary_version=4,
            facts=(),
        )
    }

    class NativeStore:
        def superseded_native_reply_message_ids(self, **_kwargs):
            return frozenset({old_reply.message_id})

    selected_records: list[object] = []
    summary_inputs: list[dict[str, object]] = []

    monkeypatch.setattr(
        jobs,
        "_native_summary_prefix",
        lambda records, **_kwargs: selected_records.extend(records) or list(records),
    )

    async def fake_summarize(_llm, *, transcript, prior_summary, **_kwargs):
        summary_inputs.append({"transcript": transcript, "prior_summary": prior_summary})
        return ("A revised factual summary.", 9)

    monkeypatch.setattr(service, "summarize_records_with_telemetry", fake_summarize)
    chat = SimpleNamespace(
        _leases=Leases(),
        _llm=object(),
        _settings=SimpleNamespace(
            request_timeout_seconds=60,
            history_limit=20,
            summary_char_budget=7_000,
            summary_max_tokens=128,
            medmo_model="medmo-test",
        ),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=NativeStore,
    )
    handler._load_native_memory = lambda **_kwargs: state["memory"]

    completed: list[dict[str, object]] = []

    repo_calls: list[str] = []

    async def repo_call(method: str, **_kwargs):
        repo_calls.append(method)

    async def native_call(method: str, **kwargs):
        if method == "load_native_answer_context":
            assert kwargs["job_id"] == deterministic_job_id(
                "raven.localhost", "channel-a", edited_question.message_id, 2
            )
            return SimpleNamespace(
                owner_user_id="student-a", site="raven.localhost", channel_id="channel-a",
                question_message_id=edited_question.message_id, source_revision=2,
                question=edited_question.content, raven_reply_message_id=revised_reply.message_id,
            )
        if method == "complete_native_summary_if_fenced":
            completed.append(kwargs)
            return True
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="summary", question=edited_question.content,
        question_digest=edited_question.question_digest, question_message_id=edited_question.message_id,
        owner_user_id="student-a", site="raven.localhost", channel_id="channel-a",
        source_revision=2, lease_fence=1, summary_coalesce_version=0,
    )

    asyncio.run(handler._generate_auxiliary(job))

    assert [record.message_id for record in selected_records] == [
        prior_question.message_id,
        edited_question.message_id,
        revised_reply.message_id,
    ]
    assert summary_inputs[0]["prior_summary"] is None
    assert [message.content for message in summary_inputs[0]["transcript"]] == [
        prior_question.content,
        edited_question.content,
        revised_reply.content,
    ]
    assert completed[0]["expected_version"] == 4
    assert completed[0]["expected_watermark_message_id"] == old_reply.message_id
    assert completed[0]["watermark_message_id"] == revised_reply.message_id

    # A delayed rev-2 auxiliary job must not erase state already advanced by
    # a later answer. It defers before a model call, leaving that newer
    # summary/watermark intact for the next normal turn.
    state["memory"] = SimpleNamespace(
        summary="A newer derived summary.",
        summary_watermark_message_id=later_reply.message_id,
        summary_version=5,
        facts=(),
    )
    asyncio.run(handler._generate_auxiliary(job))
    assert len(summary_inputs) == 1
    assert len(completed) == 1
    assert repo_calls[-1] == "fail_pre_dispatch"
    assert state["memory"].summary == "A newer derived summary."
    assert state["memory"].summary_watermark_message_id == later_reply.message_id


def test_native_receipt_reconcile_passes_only_confirmed_reply_identity() -> None:
    """Receipt attribution is a DB repair call, never a second model dispatch."""
    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4

    from scr.integrations.raven_job_service import _reconcile_native_raven_answer_bind

    calls: list[dict[str, object]] = []

    class Recorder:
        async def reconcile_native_answer(self, **kwargs):
            calls.append(kwargs)
            return True

    job_id = uuid4()
    asyncio.run(
        _reconcile_native_raven_answer_bind(
            SimpleNamespace(_model_run_recorder=Recorder()),
            owner_user_id="student-a",
            logical_request_id=str(job_id),
            site="raven.localhost",
            channel_id="thread-a",
            raven_reply_message_id="reply-confirmed-a",
        )
    )

    assert len(calls) == 1
    call = calls[0]
    assert call["logical_request_id"] == str(job_id)
    assert call["owner"].user_id == "student-a"
    assert call["native_answer"].message_id == "reply-confirmed-a"
    assert call["native_answer"].site == "raven.localhost"


def test_preview_delta_buffer_keeps_carry_order_and_drops_only_preview_overflow(monkeypatch) -> None:
    """The relay coalescer never reorders model text or back-pressures it."""

    import asyncio
    from types import SimpleNamespace

    from scr.integrations.raven_job_service import _PreviewDeltaBuffer

    class Dispatcher:
        def __init__(self) -> None:
            self.published: list[str] = []

        async def _publish_job_preview(self, _job, _event_type, *, text, state):
            assert state == "generating"
            self.published.append(text)
            return True

    async def scenario() -> None:
        dispatcher = Dispatcher()
        buffer = _PreviewDeltaBuffer(dispatcher, SimpleNamespace(id="safe-job"))
        monkeypatch.setattr(buffer, "_MAX_BATCH_BYTES", 3)
        await buffer.push("aa")
        await buffer.push("bb")
        await buffer.push("c")
        await buffer.push("d")
        # A full local queue only drops the optional preview, never raises
        # into the model callback.
        for _ in range(buffer._MAX_QUEUE + 1):
            await buffer.push("x")
        assert buffer._dropped is True
        buffer.start()
        for _ in range(100):
            if len(dispatcher.published) >= 2:
                break
            await asyncio.sleep(0.002)
        await buffer.close()
        assert "".join(dispatcher.published).startswith("aabbcd")
        assert dispatcher.published[:2] == ["aa", "bbc"]

    asyncio.run(scenario())


def test_preview_delta_buffer_stops_after_nonfatal_publisher_failure() -> None:
    """A Redis preview outage is contained and leaves the model path alone."""

    import asyncio
    from types import SimpleNamespace

    from scr.integrations.raven_job_service import _PreviewDeltaBuffer

    class FailingDispatcher:
        def __init__(self) -> None:
            self.calls = 0

        async def _publish_job_preview(self, *_args, **_kwargs):
            self.calls += 1
            return False

    async def scenario() -> None:
        dispatcher = FailingDispatcher()
        buffer = _PreviewDeltaBuffer(dispatcher, SimpleNamespace(id="safe-job"))
        buffer.start()
        await buffer.push("first")
        for _ in range(100):
            if buffer._unavailable:
                break
            await asyncio.sleep(0.002)
        assert buffer._unavailable is True
        await buffer.push("later")
        await asyncio.sleep(0)
        await buffer.close()
        assert dispatcher.calls == 1

    asyncio.run(scenario())


def test_native_worker_persists_answer_when_preview_publisher_is_unavailable(monkeypatch) -> None:
    """Preview fan-out failure cannot turn a paid answer into a failed job."""

    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="question-1", content="What should I revise?", message_created_at=now,
        role="user", source_key="a" * 64, source_revision=1,
    )

    class History:
        def history_through_source(self, **_kwargs):
            return (source,)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    class PreviewDispatcher:
        _stream_publisher = object()

        def __init__(self) -> None:
            self.publish_calls = 0

        def _schedule_job_preview(self, *_args, **_kwargs):
            return None

        async def _publish_job_preview(self, *_args, **_kwargs):
            self.publish_calls += 1
            return False

    async def fake_generate(_llm, *, on_delta, **_kwargs):
        assert on_delta is not None
        await on_delta("preview only")
        # Yield once so the real coalescer attempts its optional publish
        # before the durable persistence step below.
        await asyncio.sleep(0)
        return ModelAnswer(text="The durable answer")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    chat = SimpleNamespace(
        _leases=Leases(),
        _memory=SQLChatMemoryOrchestrator(token_budget=6_000),
        _llm=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    preview_dispatcher = PreviewDispatcher()
    handler.attach_preview_dispatcher(preview_dispatcher)
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    persisted: list[str] = []

    async def repo_call(method: str, **_kwargs):
        assert method == "mark_generation_started"

    async def native_call(method: str, **kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "persist_native_answer_if_fenced":
            persisted.append(kwargs["content"])
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content,
        question_digest=source.question_digest, question_message_id=source.message_id,
        owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id,
        source_revision=1, lease_fence=1,
    )
    asyncio.run(handler._generate_answer(job))
    assert persisted == ["The durable answer"]
    assert preview_dispatcher.publish_calls == 1


def test_native_summary_accepts_confirmed_assistant_reply_with_its_own_revision(monkeypatch) -> None:
    """A summary binds the accepted question revision through its answer job.

    Raven's callback-created assistant message has source revision zero.  It
    must not be rejected merely because the answered user question is revision
    one; the delivered answer context is the authoritative cross-link.
    """

    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_chat_service as service
    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_job_contract import deterministic_job_id
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def source(message_id: str, role: str, content: str, revision: int, offset: int) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
            conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id=message_id, content=content, message_created_at=now + timedelta(seconds=offset),
            role=role, source_key="a" * 64, source_revision=revision,
        )

    question = source("question-1", "user", "Explain renal physiology.", 1, 0)
    edited_question = source("question-1", "user", "Explain renal physiology with diagrams.", 2, 2)
    confirmed_answer = source("reply-1", "assistant", "A durable Raven reply.", 0, 1)
    current_question = [question]

    class History:
        def resolve_verified_message(self, *, message_id, **_kwargs):
            if message_id == question.message_id:
                return current_question[0]
            assert message_id == confirmed_answer.message_id
            return confirmed_answer

        def history_through_source(self, **_kwargs):
            return (question, confirmed_answer)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    monkeypatch.setattr(jobs, "_native_summary_prefix", lambda records, **_kwargs: tuple(records))
    invoked = []
    edit_during_model = [False]

    async def summarize(_llm, *, invocation_for_chunk, **_kwargs):
        invoked.append(invocation_for_chunk(0))
        if edit_during_model[0]:
            current_question[0] = edited_question
        return ("A concise durable summary.", 12)

    monkeypatch.setattr(service, "summarize_records_with_telemetry", summarize)
    chat = SimpleNamespace(
        _leases=Leases(),
        _llm=object(),
        _settings=SimpleNamespace(
            request_timeout_seconds=60,
            history_limit=20,
            summary_char_budget=7_000,
            summary_max_tokens=128,
            medmo_model="medmo-test",
        ),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, summary_version=0, facts=()
    )
    completed: list[dict[str, object]] = []

    repo_calls: list[str] = []

    async def repo_call(method: str, **_kwargs):
        repo_calls.append(method)

    async def native_call(method: str, **kwargs):
        if method == "load_native_answer_context":
            assert kwargs["job_id"] == deterministic_job_id("raven.localhost", "channel-a", "question-1", 1)
            return SimpleNamespace(
                owner_user_id="student-a", site="raven.localhost", channel_id="channel-a",
                question_message_id="question-1", source_revision=1, question=question.content,
                raven_reply_message_id="reply-1",
            )
        if method == "complete_native_summary_if_fenced":
            completed.append(kwargs)
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="summary", question=question.content,
        question_digest=question.question_digest, question_message_id=question.message_id,
        owner_user_id="student-a", site="raven.localhost",
        channel_id="channel-a", source_revision=1, lease_fence=1, summary_coalesce_version=0,
    )
    asyncio.run(handler._generate_auxiliary(job))

    assert len(invoked) == 1
    assert invoked[0].native_source_revision == 1
    assert invoked[0].native_ref.message_id == "reply-1"
    assert completed[0]["watermark_message_id"] == "reply-1"

    # A source edit during the model call is caught by the second fresh
    # source resolution. The old answer remains durable, but no summary is
    # written for the now-newer question revision.
    completed.clear()
    edit_during_model[0] = True
    current_question[0] = question
    asyncio.run(handler._generate_auxiliary(job))
    assert completed == []
    assert repo_calls[-1] == "mark_ambiguous_failure"


def test_native_title_does_not_write_after_its_question_is_edited_during_generation(monkeypatch) -> None:
    """Derived title state cannot race an edit that happened during its call."""

    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_chat_service as service
    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    def user(content: str, revision: int) -> VerifiedRavenSource:
        return VerifiedRavenSource(
            owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
            conversation_channel_id="channel-a", message_channel_id="channel-a", source_title=None,
            channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
            message_id="question-1", content=content, message_created_at=now + timedelta(seconds=revision),
            role="user", source_key="a" * 64, source_revision=revision,
        )

    initial = user("Explain renal physiology.", 1)
    edited = user("Explain renal physiology with diagrams.", 2)
    current = [initial]

    class History:
        def resolve_verified_message(self, **_kwargs):
            return current[0]

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    async def complete_title(_llm, **_kwargs):
        current[0] = edited
        return "Renal Physiology"

    monkeypatch.setattr(service, "_complete_metadata_with_telemetry", complete_title)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=Leases(), _llm=object(),
            _settings=SimpleNamespace(request_timeout_seconds=60, medmo_model="medmo-test"),
        ),
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    repo_calls: list[str] = []
    writes: list[str | None] = []

    async def repo_call(method: str, **_kwargs):
        repo_calls.append(method)

    async def native_call(method: str, **kwargs):
        if method == "complete_native_title_if_fenced":
            writes.append(kwargs["title"])
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="title", question=initial.content,
        question_digest=initial.question_digest, question_message_id=initial.message_id,
        owner_user_id=initial.owner_user_id, site=initial.site, channel_id=initial.conversation_channel_id,
        source_revision=1, lease_fence=1,
    )
    asyncio.run(handler._generate_auxiliary(job))
    assert writes == []
    assert repo_calls == ["mark_generation_started", "mark_ambiguous_failure"]


def test_native_receipt_reconcile_loop_runs_at_startup_retries_and_stops(monkeypatch) -> None:
    """Native maintenance is bounded, receipt-only, and cancellation-clean."""
    import asyncio
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    calls: list[dict[str, object]] = []

    class Recorder:
        def __init__(self) -> None:
            self._attempt = 0

        async def reconcile_raven_answer_binds(self, **kwargs):
            calls.append(kwargs)
            self._attempt += 1
            if self._attempt == 1:
                raise RuntimeError("synthetic short transaction unavailable")
            return 2 if self._attempt == 2 else 0

    async def native_handler(_job) -> None:
        return None

    async def scenario() -> None:
        monkeypatch.setattr(jobs, "NATIVE_RECEIPT_RECONCILE_SECONDS", 0.001)
        dispatcher = jobs.RavenJobDispatcher(
            session_factory=lambda: None,
            chat_service=SimpleNamespace(_llm=SimpleNamespace(_model_run_recorder=Recorder())),
            delivery_client=SimpleNamespace(),
            settings=jobs.RavenJobRuntimeSettings(concurrency=1),
            native_worker_store_factory=lambda: SimpleNamespace(),
            native_generation_handler=native_handler,
            native_only=True,
        )

        async def idle_worker() -> None:
            await dispatcher._stop.wait()

        dispatcher._generation_loop = idle_worker
        dispatcher._delivery_loop = idle_worker
        task = asyncio.create_task(dispatcher.run_forever())
        for _ in range(100):
            if len(calls) >= 2:
                break
            await asyncio.sleep(0.001)
        dispatcher.stop()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(scenario())
    assert len(calls) >= 2
    assert all(call == {"limit": 16, "native_only": True} for call in calls)


def test_claimed_job_exhausted_before_dispatch_publishes_failed_without_worker_call() -> None:
    """Elapsed retry budget is terminal before history, gateway, or model work."""

    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    worker_calls: list[object] = []
    previews: list[tuple[str, str | None]] = []
    job = SimpleNamespace(
        id=uuid4(), owner_user_id="student-a", lease_fence=7, chat_id=None,
        site="raven.localhost", channel_id="thread-a", question_message_id="question-a",
        source_revision=1, reply_message_id=None,
    )
    dispatcher = jobs.RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=jobs.RavenJobRuntimeSettings(max_pre_dispatch_elapsed_seconds=120),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda item: worker_calls.append(item),
        native_only=True,
    )
    calls: list[tuple[str, dict[str, object]]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        assert method == "fail_pre_dispatch_if_budget_exhausted"
        return True

    dispatcher._repo_call = repo_call
    dispatcher._schedule_job_preview = (
        lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
    )

    asyncio.run(dispatcher._run_claimed_generation(job))

    assert worker_calls == []
    assert calls == [
        (
            "fail_pre_dispatch_if_budget_exhausted",
            {
                "job_id": job.id,
                "lease_fence": 7,
                "max_pre_dispatch_elapsed_seconds": 120,
            },
        )
    ]
    assert previews == [("failed", "failed")]


def test_native_provider_rejection_exhaustion_publishes_failed_not_pending() -> None:
    """A definite pre-provider exhaustion cannot leave a stale queued preview."""

    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4

    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    import scr.integrations.raven_job_service as jobs

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(),
        history_provider=SimpleNamespace(),
        native_store_factory=lambda: SimpleNamespace(),
        max_provider_rejections=2,
        max_pre_dispatch_elapsed_seconds=120,
    )
    calls: list[tuple[str, dict[str, object]]] = []
    previews: list[tuple[str, str | None]] = []
    job = SimpleNamespace(id=uuid4(), lease_fence=4)

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        return PreDispatchRescheduleResult.EXHAUSTED

    handler._repo_call = repo_call
    handler._preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))

    exhausted = asyncio.run(
        handler._reschedule_known_rejection(
            job,
            delay_seconds=2,
            failure_kind="gateway_admission_rejected",
            counts_as_provider_rejection=True,
        )
    )

    assert exhausted is True
    assert calls == [
        (
            "reschedule_known_rejection",
            {
                "job_id": job.id,
                "lease_fence": 4,
                "delay_seconds": 2,
                "failure_kind": "gateway_admission_rejected",
                "counts_as_provider_rejection": True,
                "max_provider_rejections": 2,
                "max_pre_dispatch_elapsed_seconds": 120.0,
            },
        )
    ]
    assert previews == [("failed", "failed")]


def test_native_dispatcher_propagates_custom_pre_dispatch_retry_policy() -> None:
    """The isolated native worker receives the configured durable limits."""

    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    settings = jobs.RavenJobRuntimeSettings(
        max_provider_rejections=2,
        max_pre_dispatch_elapsed_seconds=120,
    )
    dispatcher = jobs.create_native_raven_dispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(),
        delivery_client=SimpleNamespace(),
        settings=settings,
        history_provider=SimpleNamespace(),
        native_store_factory=lambda: SimpleNamespace(),
    )

    handler = dispatcher._native_generation_handler
    assert handler is not None
    assert handler._max_provider_rejections == 2
    assert handler._max_pre_dispatch_elapsed_seconds == 120.0


def test_native_worker_records_the_accepted_source_revision_in_model_invocation(monkeypatch) -> None:
    """Future receipt reconciliation receives the exact revision that was accepted."""
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource

    owner = "student-a"
    now = datetime(2026, 10, 1, 12, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id=owner,
        assigned_bot_id="bot-a",
        site="raven.localhost",
        conversation_channel_id="channel-a",
        message_channel_id="channel-a",
        source_title=None,
        channel_created_at=now,
        channel_last_activity_at=now,
        last_activity_is_creation_fallback=False,
        message_id="question-a",
        content="I am in second year.",
        message_created_at=now,
        role="user",
        source_key="a" * 64,
        source_revision=1,
    )
    captured: list[object] = []

    class History:
        def history_through_source(self, **_kwargs):
            return (source,)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    async def fake_generate(_llm, *, invocation, **_kwargs):
        captured.append(invocation)
        return ModelAnswer(text="Synthetic durable answer")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    chat = SimpleNamespace(
        _leases=Leases(),
        _memory=SQLChatMemoryOrchestrator(token_budget=6_000),
        _llm=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=chat,
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, facts=(),
    )

    async def repo_call(method: str, **_kwargs):
        assert method == "mark_generation_started"

    async def native_call(method: str, **_kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "persist_native_answer_if_fenced":
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(),
        chat_id=None,
        kind="answer",
        question=source.content,
        question_digest=source.question_digest,
        question_message_id=source.message_id,
        owner_user_id=owner,
        site=source.site,
        channel_id=source.conversation_channel_id,
        source_revision=1,
        lease_fence=1,
    )

    asyncio.run(handler._generate_answer(job))

    assert len(captured) == 1
    invocation = captured[0]
    assert invocation.native_source_revision == 1
    assert invocation.native_ref.message_id == source.message_id
    assert invocation.native_ref.owner_user_id == owner



def test_native_reader_outage_reschedules_before_model_dispatch(monkeypatch) -> None:
    """A transient bridge outage must never be mislabelled stale or spend a model call."""

    import asyncio
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import RavenNativeSourceUnavailable

    class History:
        def history_through_source(self, **_kwargs):
            raise RavenNativeSourceUnavailable("synthetic bridge outage", retry_after_seconds=7)

    class Lease:
        released = False

        async def assert_held(self):
            return None

        async def release(self):
            self.released = True

    lease = Lease()

    class Leases:
        async def acquire(self, **_kwargs):
            return lease

    model_calls: list[object] = []

    async def forbidden_model(*_args, **_kwargs):
        model_calls.append(object())
        raise AssertionError("provider must not be called while native evidence is unavailable")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", forbidden_model)
    chat = SimpleNamespace(
        _leases=Leases(), _llm=object(), _memory=object(),
        _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=chat, history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    calls: list[tuple[str, dict[str, object]]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))

    async def native_call(method: str, **_kwargs):
        assert method == "reconcile_native_persisted_answer"
        return False

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question="synthetic question",
        question_digest="a" * 64, question_message_id="source-a", owner_user_id="student-a",
        site="raven.localhost", channel_id="thread-a", source_revision=1, lease_fence=1,
    )

    asyncio.run(handler._generate_answer(job))

    assert model_calls == []
    assert lease.released is True
    assert calls == [(
        "reschedule_pre_dispatch",
        {
            "job_id": job.id,
            "lease_fence": 1,
            "delay_seconds": 7,
            "failure_kind": "native_history_unavailable",
            "counts_as_provider_rejection": False,
            "max_provider_rejections": 3,
            "max_pre_dispatch_elapsed_seconds": 900.0,
        },
    )]


def test_native_reader_unavailable_after_model_call_is_ambiguous_not_requeued(monkeypatch) -> None:
    """Once model work began, an evidence/persist outage cannot start another run."""

    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import RavenNativeSourceUnavailable, VerifiedRavenSource

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="source-a", content="synthetic question", message_created_at=now,
        role="user", source_key="a" * 64, source_revision=1,
    )

    class History:
        def history_through_source(self, **_kwargs):
            return (source,)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    model_calls: list[object] = []

    async def fake_generate(*_args, **_kwargs):
        model_calls.append(object())
        return ModelAnswer(text="real returned text")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(),
            _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
        ),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls: list[tuple[str, dict[str, object]]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))

    async def native_call(method: str, **_kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "persist_native_answer_if_fenced":
            raise RavenNativeSourceUnavailable("synthetic post-model outage", retry_after_seconds=7)
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest,
        question_message_id=source.message_id, owner_user_id="student-a", site="raven.localhost",
        channel_id="thread-a", source_revision=1, lease_fence=1,
    )

    asyncio.run(handler._generate_answer(job))

    assert len(model_calls) == 1
    assert calls == [
        ("mark_generation_started", {"job_id": job.id, "lease_fence": 1}),
        ("mark_ambiguous_failure", {"job_id": job.id, "lease_fence": 1, "failure_kind": "native_history_unavailable"}),
    ]


def test_native_delivery_timeout_conflicting_receipt_and_duplicate_receipt_never_regenerate(monkeypatch) -> None:
    """Delivery retries only the callback; stored native text is never sent to a model again."""

    import asyncio
    from types import SimpleNamespace
    from uuid import UUID, uuid4

    import scr.integrations.raven_job_service as jobs

    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question="Explain anemia causes.", question_digest="a" * 64,
        question_message_id="source-a", owner_user_id="student-a", site="raven.localhost", channel_id="thread-a",
        source_revision=1, lease_fence=4, reply_message_id=None,
    )
    expected_reply_id = str(jobs.deterministic_reply_id(job.site, job.channel_id, job.question_message_id, job.source_revision))

    class _Delivery:
        def __init__(self, outcome) -> None:
            self.outcome = outcome
            self.payloads = []

        async def deliver(self, payload):
            self.payloads.append(payload)
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

    async def run(outcome, *, twice: bool = False):
        delivery = _Delivery(outcome)
        dispatcher = RavenJobDispatcher(
            session_factory=lambda: None,
            chat_service=SimpleNamespace(_llm=object()),
            delivery_client=delivery,
            settings=RavenJobRuntimeSettings(delivery_retry_delay_seconds=9),
            native_worker_store_factory=lambda: SimpleNamespace(),
            native_generation_handler=lambda _job: None,
            native_only=True,
        )
        calls: list[tuple[str, dict]] = []
        native_calls: list[tuple[str, dict]] = []
        previews: list[tuple[str, str | None]] = []

        async def repo_call(method: str, **kwargs):
            calls.append((method, kwargs))

        async def native_call(method: str, **kwargs):
            native_calls.append((method, kwargs))
            if method == "load_native_answer_for_delivery":
                return "durably persisted response"
            if method == "record_native_delivery_receipt_and_enqueue_followups":
                return None
            raise AssertionError(method)

        async def reconcile(*_args, **_kwargs):
            return 0

        dispatcher._repo_call = repo_call
        dispatcher._native_worker_call = native_call
        dispatcher._schedule_job_preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
        monkeypatch.setattr(jobs, "_reconcile_native_raven_answer_bind", reconcile)
        await dispatcher._run_claimed_delivery(job)
        if twice:
            await dispatcher._run_claimed_delivery(job)
        return delivery, calls, native_calls, previews

    timeout_delivery, timeout_calls, timeout_native, timeout_previews = asyncio.run(run(RavenDeliveryError("callback timeout")))
    assert len(timeout_delivery.payloads) == 1
    assert timeout_calls == [
        ("reschedule_delivery", {"job_id": job.id, "lease_fence": 4, "delay_seconds": 9, "failure_kind": "ravendeliveryerror"})
    ]
    assert timeout_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert timeout_previews == []

    stale_delivery, stale_calls, stale_native, stale_previews = asyncio.run(
        run(RavenDeliveryStaleSource("source revision advanced"))
    )
    assert len(stale_delivery.payloads) == 1
    assert stale_calls == [
        ("fail_delivery_terminal", {"job_id": job.id, "lease_fence": 4, "failure_kind": "stale_source"})
    ]
    assert stale_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert stale_previews == [("failed", "stale")]

    wrong_delivery, wrong_calls, wrong_native, wrong_previews = asyncio.run(
        run(RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id="other-native-row"))
    )
    assert len(wrong_delivery.payloads) == 1
    assert wrong_calls == [
        ("reschedule_delivery", {"job_id": job.id, "lease_fence": 4, "delay_seconds": 9, "failure_kind": "invalid_delivery_receipt"})
    ]
    assert wrong_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert wrong_previews == []

    duplicate_delivery, duplicate_calls, duplicate_native, duplicate_previews = asyncio.run(
        run(RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected_reply_id), twice=True)
    )
    assert len(duplicate_delivery.payloads) == 2
    assert all(payload.reply == "durably persisted response" and payload.reply_message_id == UUID(expected_reply_id) for payload in duplicate_delivery.payloads)
    assert duplicate_calls == []
    assert [method for method, _kwargs in duplicate_native] == [
        "load_native_answer_for_delivery", "record_native_delivery_receipt_and_enqueue_followups",
        "load_native_answer_for_delivery", "record_native_delivery_receipt_and_enqueue_followups",
    ]
    assert duplicate_previews == [("committed", "delivered"), ("committed", "delivered")]


def test_dispatcher_process_sets_fixed_observability_identity_before_native_branch(monkeypatch) -> None:
    """A worker establishes a process identity without reading request data."""

    import asyncio

    import scr.integrations.raven_job_service as jobs
    import scr.observability as observability

    identities: list[dict[str, str]] = []

    async def native_runner() -> None:
        return None

    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setattr(jobs, "run_native_dispatcher_from_environment", native_runner)
    monkeypatch.setattr(
        observability,
        "configure_observability_identity",
        lambda **fields: identities.append(fields),
    )

    asyncio.run(jobs.run_dispatcher_from_environment())

    assert identities == [{"service_name": "rag-chat-dispatcher", "environment": "isolated"}]


def test_worker_span_observability_failures_never_change_worker_control_flow(monkeypatch) -> None:
    """Span startup/end errors are telemetry-only, including after job errors."""

    from contextlib import nullcontext
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    dispatcher = jobs.RavenJobDispatcher(
        session_factory=lambda: nullcontext(),
        chat_service=SimpleNamespace(),
        delivery_client=SimpleNamespace(),
        settings=jobs.RavenJobRuntimeSettings(),
    )
    job = SimpleNamespace(id=uuid4(), request_id=None, traceparent=None)

    monkeypatch.setattr(jobs, "start_observability_span", lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("otel")))
    with dispatcher._job_execution_span(job, "job_generation"):
        assert True

    class BrokenSpan:
        def end(self, _error=None):
            raise RuntimeError("exporter")

    monkeypatch.setattr(jobs, "start_observability_span", lambda *_args, **_kwargs: BrokenSpan())
    with dispatcher._job_execution_span(job, "job_generation"):
        assert True
    with pytest.raises(ValueError, match="job failure"):
        with dispatcher._job_execution_span(job, "job_generation"):
            raise ValueError("job failure")
