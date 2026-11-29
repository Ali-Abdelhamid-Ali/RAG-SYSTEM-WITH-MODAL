from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import anyio
import pytest

from scr.integrations.raven_chat_service import RavenChatServiceSettings
from scr.shared.language import with_language_rule
from scr.integrations.raven_job_contract import RavenDeliveryError, RavenDeliveryReceipt, RavenDeliveryStaleSource
from scr.integrations.raven_job_service import (
    RavenJobDispatcher,
    RavenJobRuntimeSettings,
    _accepted_to_claim_ms,
    _native_history_for_selection_epoch,
    _native_recent_history_after_summary_watermark,
    _worker_model_client,
)
from scr.integrations.answer_queue_wait import AnswerQueueWaitSettings
from scr.stores.Orchestration.memory_store import PersistentChatMemory, SQLChatMemoryOrchestrator
from scr.stores.access.backend_client import ChatMessage, StudentAccessContext
from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose

from scr.DB.schemas.native_library import ALL_OUTSIDE_SOURCES_FOOTERS, GENERAL_KNOWLEDGE_FOOTERS
from scr.shared.language import LANGUAGE_RULE_HEADER

#: 2026-11-05 (owner): an uncited answer closes with where it comes from.
_GENERAL_EN = GENERAL_KNOWLEDGE_FOOTERS["general"]["en"]



def _split_cited_sources(content: str) -> tuple[str, tuple[str, ...]]:
    """M13 T20: the answer text, and the labels of the «📚 المصادر» block under it."""
    import re

    from scr.DB.schemas.native_library import CITED_SOURCES_HEADER, strip_cited_sources_block

    body = strip_cited_sources_block(content)
    block = content[len(body):]
    if block:
        assert block.startswith("\n\n" + CITED_SOURCES_HEADER + "\n"), block
    return body, tuple(block.split("\n")[3:]) if block else ()



def _expected_human_split(expected, *, page_overrides=None):
    """Known synthetic fixture metadata: source1 page2, source2 page3.

    Keep legacy citation/provenance expectations explicit, but compare actual
    delivery against human source text. No production renderer is called here.
    """
    import re
    body, labels = expected
    names = {label: f"مصدر — ص {(page_overrides or {}).get(label, int(label[1:])+1)}" for label in labels}
    # The owner's display (2026-11-01): {{n}} in order of first citation; one
    # number per distinct book and page; the block maps each number.
    numbers: dict[str, int] = {}
    def marker(match):
        group = match.group()[1:-1]
        parts = [p.strip() for p in re.split(r"[,،]", group)]
        if parts and all(part in names for part in parts):
            shown = dict.fromkeys(numbers.setdefault(names[part], len(numbers) + 1) for part in parts)
            return "".join("{{%d}}" % number for number in shown)
        if re.fullmatch(r"\s*S[0-9]+(?:\s*[,،;؛]\s*S[0-9]+)*\s*", group):
            return ""
        return match.group()
    body = re.sub(r"\[[^\]\n]+\]", marker, body)
    return _expected_no_source(body), tuple("• {{%d}}%s" % (number, name) for name, number in numbers.items())


def _prompt_order(labels) -> tuple[str, ...]:
    return tuple(sorted(labels, key=lambda label: int(label[1:])))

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


def test_native_library_epoch_history_keeps_same_epoch_followups_and_excludes_prior_scope() -> None:
    # A -> B -> A uses a fresh A epoch. The original A records remain visible
    # in Raven, but only records durably associated with the current A epoch
    # may reach the model prompt.
    old_a_question = SimpleNamespace(message_id="a-question-old")
    b_question = SimpleNamespace(message_id="b-question")
    current_a_question = SimpleNamespace(message_id="a-question-current")
    current_a_reply = SimpleNamespace(message_id="a-reply-current")
    sources = (old_a_question, b_question, current_a_reply, current_a_question)
    retained = _native_history_for_selection_epoch(
        sources, current_source=current_a_question,
        epoch_message_ids=frozenset({"a-question-current", "a-reply-current"}),
    )
    assert retained == (current_a_reply, current_a_question)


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
    from scr.integrations.model_telemetry import TraceModelRunRecorder

    class _Sink:
        def record_model_run(self, job_id, fact) -> None:  # pragma: no cover - not dispatched here
            raise AssertionError

    sink = _Sink()
    client = _worker_model_client(chat, auth, sink)
    try:
        assert client._service_auth_settings is auth
        # M8.2: the worker captures every model call for the job trace in
        # process, through the dispatcher's sink; it writes no database row.
        recorder = client._model_run_recorder
        assert isinstance(recorder, TraceModelRunRecorder)
        assert recorder._record.__self__ is sink
    finally:
        # Only the owned HTTP client needs cleanup in this composition test.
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

    # Plan 2026-11-08 A5: the current turn closes with the language rule.
    assert [(message.role, message.content) for message in captured[-3:]] == [
        ("user", prior_question.content),
        ("assistant", prior_answer.content),
        ("user", with_language_rule(followup.content, question=followup.content)),
    ]
    assert persisted == ["A durable answer"]



@pytest.mark.parametrize("framework,stale_watermark", [(False, False), (True, False), (True, True)])
def test_native_library_followup_uses_production_store_epoch_with_summary(monkeypatch, framework, stale_watermark) -> None:
    """The production facade must retain a verified prior turn for v2 memory."""
    from contextlib import contextmanager
    from datetime import UTC, datetime, timedelta
    from dataclasses import replace
    from scr.DB.crud.jobs import RagChatJobNativeStore, RagChatJobRepository
    from scr.DB.schemas.native_library import NativeLibrarySelection, NativeLibraryCourseSelection
    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import PreparedNativeLibraryContext, RetrievalDecision, LibrarySelection

    now = datetime(2026, 10, 5, 10, 7, tzinfo=UTC)
    question = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="question-1", content="Explain myopia.", message_created_at=now,
        role="user", source_key="a" * 64, source_revision=1,
    )
    reply = replace(question, message_id="reply-1", role="assistant", content="Myopia affects distance vision.", message_created_at=now + timedelta(seconds=10))
    followup = replace(question, message_id="question-2", content="What are its causes?", message_created_at=now + timedelta(seconds=30))
    old_scope = replace(question, message_id="old-scope", content="Old material context.", message_created_at=now - timedelta(seconds=30))
    access = StudentAccessContext("student-a", "student", ())
    epoch_calls = []
    sessions = []
    @contextmanager
    def session_factory():
        session = object()
        sessions.append(session)
        yield session
    from sqlalchemy import create_engine
    from scr.stores.Orchestration.native_checkpoint import NativeMySQLCheckpoints
    # A placeholder bind: every repository method below is monkeypatched and
    # the factory yields a bare object, so nothing in this test reaches a
    # database.  It used to be `create_engine("sqlite://")`.
    # `RagChatJobAcceptanceCoordinator` (via `RagChatJobNativeStore`) only
    # requires `isinstance(bind, Engine)`, so SQLite satisfied it -- but the
    # sibling native boundary `NativeMySQLCheckpoints` reads the *same*
    # `session_factory.kw["bind"]` and refuses any dialect but mysql/mariadb,
    # so the placeholder described an engine half of production would reject.
    # `create_engine` resolves a dialect without opening a socket (the engine
    # is lazy), so naming the production dialect keeps this test in-memory and
    # database-free while making the one dialect this file names the real one.
    session_factory.kw = {"bind": create_engine("mysql+pymysql://student:secret@127.0.0.1/rag_nonrag_test_jobs_bind")}
    # Cannot hold on `sqlite://`: this constructor raises ValueError there.
    assert NativeMySQLCheckpoints(session_factory)._engine is session_factory.kw["bind"]
    def epoch_ids(repository, **kwargs):
        assert repository._session in sessions
        epoch_calls.append(kwargs)
        return frozenset({question.message_id, reply.message_id, followup.message_id})
    monkeypatch.setattr(RagChatJobRepository, "native_selection_epoch_message_ids", epoch_ids)
    monkeypatch.setattr(RagChatJobRepository, "superseded_native_reply_message_ids", lambda *args, **kwargs: frozenset())
    # This thread has no failed answer, so no failure-notice reply to exclude.
    monkeypatch.setattr(RagChatJobRepository, "failure_notice_reply_message_ids", lambda *args, **kwargs: frozenset())
    # Nor any course command (M13 T15) to exclude.
    monkeypatch.setattr(RagChatJobRepository, "assistant_turn_message_ids", lambda *args, **kwargs: frozenset())
    # Nor any answer stored incomplete (plan 2026-11-08 A4).
    monkeypatch.setattr(RagChatJobRepository, "incomplete_answer_reply_message_ids", lambda *args, **kwargs: frozenset())
    class History:
        def history_through_source(self, **kwargs): return (old_scope, question, reply, followup)
        def resolve_verified_message(self, **kwargs):
            assert kwargs["message_id"] == reply.message_id
            assert kwargs["expected_role"] == "assistant"
            if stale_watermark:
                raise jobs.NativeRavenSourceStale("verified watermark was deleted")
            return reply
    class Lease:
        async def assert_held(self): pass
        async def release(self): pass
    class Leases:
        async def acquire(self, **kwargs): return Lease()
    class Context:
        calls = []
        def prepare(self, **kwargs):
            self.calls.append(kwargs)
            # A model-free terminal keeps this memory-epoch test offline.
            # Since M5.3 only the deterministic clarification route is
            # model-free; a plain no-context result now calls the model once.
            return PreparedNativeLibraryContext(
                RetrievalDecision(LibrarySelection("course/" + "a" * 64), (), "not_configured", True),
                None, "No context in this offline fixture.", followup.content,
                terminal_outcome="clarification",
            )
    context = Context()
    store = RagChatJobNativeStore(session_factory)
    native_memory = None
    saver = None
    if framework:
        from langgraph.checkpoint.memory import InMemorySaver
        from langgraph.store.memory import InMemoryStore
        from scr.stores.Orchestration.native_langgraph_memory import NativeLangGraphMemory
        saver = InMemorySaver()
        @contextmanager
        def open_saver(): yield saver
        checkpoints = SimpleNamespace(open=open_saver, purge_other_epochs=lambda *args, **kwargs: None)
        class BoundFacts(InMemoryStore):
            namespace = ("raven", "approved-facts", "test-site", "student-a")
        facts = BoundFacts()
        facts.put(facts.namespace, "5f549be8-8e92-4c9b-b3d2-5a2e65007dbf", {"kind": "preference", "content": "Use concise explanations"})
        native_memory = NativeLangGraphMemory(session_factory=session_factory, checkpoints=checkpoints,
            renderer=SQLChatMemoryOrchestrator(token_budget=6000), fact_store_factory=lambda *args, **kwargs: facts)
        if stale_watermark:
            native_memory.assemble(access=access, site="raven.localhost", channel_id="thread-a", selection_epoch=2,
                sources=(question, reply, followup), summary="Prior verified discussion.", summary_version=0, summary_watermark=reply.message_id)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=session_factory,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6000),
            _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="offline")),
        history_provider=History(), native_store_factory=lambda: store, library_context_assembler=context, native_memory=native_memory,
    )
    handler._load_native_memory = lambda **kwargs: SimpleNamespace(summary="Prior verified discussion.", summary_watermark_message_id=reply.message_id, facts=())
    calls = []
    async def capture(method, **kwargs):
        if method == "reconcile_native_persisted_answer": return False
        calls.append((method, kwargs))
    handler._repo_call = capture
    handler._native_call = capture
    selection = NativeLibrarySelection.from_course_selections(course_selections=[NativeLibraryCourseSelection.from_values(course_ref="course/" + "a" * 64)])
    job = SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=followup.content,
        question_digest=followup.question_digest, question_message_id=followup.message_id, owner_user_id=access.user_id,
        site="raven.localhost", channel_id="thread-a", source_revision=1, lease_fence=1,
        rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest,
        rag_library_selection_version=2)
    asyncio.run(handler._generate_answer(job))
    if stale_watermark:
        assert [method for method, _ in calls] == ["fail_pre_dispatch"]
        assert calls[0][1]["failure_kind"] == "native_source_stale"
        assert not list(saver.list(None))
        assert not context.calls
        return
    assert [method for method, _ in calls] == ["persist_native_no_context_answer_if_fenced"]
    assert epoch_calls == [dict(access=access, site=job.site, channel_id=job.channel_id, selection_version=2)]
    assert context.calls[0]["prior_messages"] == (("user", question.content), ("assistant", reply.content))

    if framework:
        instruction = context.calls[0]["additional_system_instruction"]
        assert "Use concise explanations" in instruction
        assert "Prior verified discussion." in instruction
        assert "not document evidence or a citation source" in instruction
        assert len(instruction.encode()) <= 4000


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
    # Plan 2026-11-08 A5: the current turn closes with the language rule.
    assert with_language_rule(edited_question.content, question=edited_question.content) in rendered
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
            rag_library_selection_version=7,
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
            # A one-token memory budget makes compaction due, so this test
            # still exercises the summary call itself (a short history is
            # otherwise resolved without a model call since 2026-10-11).
            memory_token_budget=1,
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
    assert completed[0]["expected_selection_version"] == 7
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
            # A one-token memory budget makes compaction due, so this test
            # still exercises the summary call itself (a short history is
            # otherwise resolved without a model call since 2026-10-11).
            memory_token_budget=1,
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


def test_the_dispatcher_runs_no_model_run_repair_loop() -> None:
    """M8.2: ``model_runs`` is gone, and with it the receipt-time bind and its repair loop."""

    import scr.integrations.raven_job_service as jobs

    for name in (
        "_reconcile_native_raven_answer_bind", "NATIVE_RECEIPT_RECONCILE_SECONDS", "NATIVE_RECEIPT_RECONCILE_LIMIT",
        "NativeRavenTrainingPairResolver",
    ):
        assert not hasattr(jobs, name), name
    for name in ("_reconcile_native_receipt_binds_once", "_native_receipt_reconcile_loop"):
        assert not hasattr(jobs.RavenJobDispatcher, name), name


def test_run_forever_runs_only_the_generation_and_delivery_loops_and_stops_cleanly() -> None:
    """The dispatcher's loops, without the retired receipt repair (M8.2).

    Capacity plan 2026-11-09: one claim loop per kind, whatever the
    concurrency; the loop itself keeps up to that many jobs running.
    """
    import asyncio
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    started: list[str] = []

    async def native_handler(_job) -> None:
        return None

    async def scenario() -> None:
        dispatcher = jobs.RavenJobDispatcher(
            session_factory=lambda: None,
            chat_service=SimpleNamespace(_llm=SimpleNamespace()),
            delivery_client=SimpleNamespace(),
            settings=jobs.RavenJobRuntimeSettings(concurrency=2),
            native_worker_store_factory=lambda: SimpleNamespace(),
            native_generation_handler=native_handler,
            native_only=True,
        )

        def worker(name: str):
            async def run() -> None:
                started.append(name)
                await dispatcher._stop.wait()
            return run

        dispatcher._generation_loop = worker("generation")
        dispatcher._delivery_loop = worker("delivery")
        task = asyncio.create_task(dispatcher.run_forever())
        for _ in range(100):
            if len(started) >= 2:
                break
            await asyncio.sleep(0.001)
        dispatcher.stop()
        await asyncio.wait_for(task, timeout=1)

    asyncio.run(scenario())
    assert sorted(started) == ["delivery", "generation"]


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
            if method == "load_native_answer_lms_provenance_for_delivery":
                return ()
            if method == "load_native_answer_for_delivery":
                return "durably persisted response"
            if method == "record_native_delivery_receipt_and_enqueue_followups":
                return None
            raise AssertionError(method)

        dispatcher._repo_call = repo_call
        dispatcher._native_worker_call = native_call
        dispatcher._schedule_job_preview = lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
        await dispatcher._run_claimed_delivery(job)
        if twice:
            await dispatcher._run_claimed_delivery(job)
        return delivery, calls, native_calls, previews

    timeout_delivery, timeout_calls, timeout_native, timeout_previews = asyncio.run(run(RavenDeliveryError("callback timeout")))
    assert len(timeout_delivery.payloads) == 1
    assert timeout_calls == [
        ("reschedule_delivery", {"job_id": job.id, "lease_fence": 4, "delay_seconds": 9, "failure_kind": "ravendeliveryerror"})
    ]
    assert timeout_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4}), ("load_native_answer_lms_provenance_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert timeout_previews == []

    _, limited_calls, _, _ = asyncio.run(run(RavenDeliveryError("rate limited", retry_after_seconds=60)))
    assert limited_calls[0][1]["delay_seconds"] >= 60

    monkeypatch.setattr(jobs.random, "uniform", lambda _low, high: high)
    job.attempts = 3
    _, retried_calls, _, _ = asyncio.run(run(RavenDeliveryError("callback timeout")))
    assert retried_calls[0][1]["delay_seconds"] == pytest.approx(43.2)
    _, invalid_calls, _, _ = asyncio.run(run(SimpleNamespace(raven_reply_message_id="wrong")))
    assert invalid_calls[0][1]["delay_seconds"] == pytest.approx(43.2)
    job.attempts = 100
    _, capped_calls, _, _ = asyncio.run(run(SimpleNamespace(raven_reply_message_id="wrong")))
    assert capped_calls[0][1]["delay_seconds"] == 300
    del job.attempts

    stale_delivery, stale_calls, stale_native, stale_previews = asyncio.run(
        run(RavenDeliveryStaleSource("source revision advanced"))
    )
    assert len(stale_delivery.payloads) == 1
    assert stale_calls == [
        ("fail_delivery_terminal", {"job_id": job.id, "lease_fence": 4, "failure_kind": "stale_source"})
    ]
    assert stale_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4}), ("load_native_answer_lms_provenance_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert stale_previews == [("failed", "stale")]

    wrong_delivery, wrong_calls, wrong_native, wrong_previews = asyncio.run(
        run(RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id="other-native-row"))
    )
    assert len(wrong_delivery.payloads) == 1
    assert wrong_calls == [
        ("reschedule_delivery", {"job_id": job.id, "lease_fence": 4, "delay_seconds": 9, "failure_kind": "invalid_delivery_receipt"})
    ]
    assert wrong_native == [("load_native_answer_for_delivery", {"job_id": job.id, "lease_fence": 4}), ("load_native_answer_lms_provenance_for_delivery", {"job_id": job.id, "lease_fence": 4})]
    assert wrong_previews == []

    duplicate_delivery, duplicate_calls, duplicate_native, duplicate_previews = asyncio.run(
        run(RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=expected_reply_id), twice=True)
    )
    assert len(duplicate_delivery.payloads) == 2
    assert all(payload.reply == "durably persisted response" and payload.reply_message_id == UUID(expected_reply_id) for payload in duplicate_delivery.payloads)
    assert duplicate_calls == []
    assert [method for method, _kwargs in duplicate_native] == [
        "load_native_answer_for_delivery", "load_native_answer_lms_provenance_for_delivery", "record_native_delivery_receipt_and_enqueue_followups",
        "load_native_answer_for_delivery", "load_native_answer_lms_provenance_for_delivery", "record_native_delivery_receipt_and_enqueue_followups",
    ]
    assert duplicate_previews == [("committed", "delivered"), ("committed", "delivered")]


def test_dispatcher_process_sets_fixed_observability_identity_before_native_branch(monkeypatch) -> None:
    """A worker establishes a process identity without reading request data."""

    import asyncio

    import scr.integrations.raven_job_service as jobs
    import scr.observability as observability

    identities: list[dict[str, str]] = []

    async def native_runner(**_trace_ports) -> None:  # M8.1: the entry point forwards the trace ports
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


def test_the_legacy_projection_dispatcher_cannot_be_constructed() -> None:
    """``native_only=False`` used to build the projection dispatcher.

    It is refused by name now, and a dispatcher without the native ports is a
    construction error -- never a silent fallback to projection work.
    """

    from contextlib import nullcontext
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    common = dict(
        session_factory=lambda: nullcontext(),
        chat_service=SimpleNamespace(),
        delivery_client=SimpleNamespace(),
        settings=jobs.RavenJobRuntimeSettings(),
    )
    native_ports = dict(native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=lambda _job: None)
    with pytest.raises(ValueError, match="legacy projection dispatcher was retired"):
        jobs.RavenJobDispatcher(**common, **native_ports, native_only=False)
    with pytest.raises(ValueError, match="requires explicit native worker stores"):
        jobs.RavenJobDispatcher(**common)
    assert jobs.RavenJobDispatcher(**common, **native_ports)._native_only is True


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
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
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


def test_native_acceptance_forwards_only_a_server_built_library_selection(monkeypatch) -> None:
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="question-library", content="Synthetic question", message_created_at=now,
        role="user", source_key="b" * 64, source_revision=1,
    )
    selection = NativeLibrarySelection.from_values(
        course_ref="course/" + "a" * 64,
        chapter_refs=["academic:chapter:one"],
    )
    captured: dict[str, object] = {}

    class Span:
        trace_id = "0123456789abcdef0123456789abcdef"
        traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
        def __enter__(self): return self
        def __exit__(self, *_args): return False

    class Store:
        def accept_native_answer(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(id=kwargs["job_id"], state="pending", raven_reply_message_id=None)

    monkeypatch.setattr(jobs, "current_correlation_context", lambda: {"request_id": "01234567-89ab-4def-8123-456789abcdef"})
    monkeypatch.setattr(jobs, "start_observability_span", lambda *_args, **_kwargs: Span())
    service = jobs.RavenJobService(
        session_factory=lambda: None, adapter=SimpleNamespace(site="raven.localhost"),
        global_queue_limit=8, owner_queue_limit=4, native_acceptor_factory=Store,
        native_state_store_factory=lambda: SimpleNamespace(ensure_state=lambda **_kwargs: None),
    )

    asyncio.run(service.accept_verified_raven_source(source, library_selection=selection))

    assert captured["library_selection"] is selection


def _run_m53_library_answer(
    monkeypatch,
    *,
    raw: str | None,
    question: str = "What is the retina?",
    mode: str = "sourced",
    structured: bool = False,
    source_text: str = "Retina fact.",
    generate_error: Exception | None = None,
    earlier_answer: str | None = None,
    turn: str | None = None,
    summary: str | None = None,
    epoch_message_ids: frozenset[str] | None = None,
    answer_quality=None,
    retry_sampling=None,
    answer_min_tokens: int = 0,
    citation_support=None,
    citation_scorer=None,
    turn_search=None,
    course_catalog=None,
    answer_pivot=None,
    attachment_logprobs=None,
    turn_analysis=None,
):
    """Drive one native answer for M5.3 without a database.

    ``turn`` is the raw output of the turn-analysis call (plan C1); ``None``
    gives a model client without that call, so every turn is a study question.

    ``mode`` is ``sourced`` (one source ``S1`` in the prompt), ``general`` (no
    excerpt matched: the real v5 general-knowledge prompt), ``no_prompt`` (a
    no-context result missing that prompt), ``clarification`` (the
    deterministic unresolved-reference route), ``image`` (no excerpt matched
    and one verified image is selected; a general prompt is supplied anyway,
    to prove the worker never uses it there), ``sourced_image`` (one source
    ``S1`` and one verified image; the prompt is built by the real
    ``build_source_grounded_prompt`` with the worker's instruction and the
    selection's image flag, as ``prepare`` does), ``general_no_system`` (a
    general prompt whose first message is not the system policy) or ``plain``
    (no library selection at all).  ``raw=None`` makes any model call fail the
    test.
    """
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from hashlib import sha256

    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import (
        LibrarySelection, LibrarySource, PreparedNativeLibraryContext, RetrievalDecision, SourceGroundedPrompt,
        build_outside_sources_prompt, build_source_grounded_prompt, no_context_response,
    )
    from scr.DB.schemas.native_library import NativeLibrarySelection

    if structured:
        monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", "true")
        monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", "true")
    else:
        monkeypatch.delenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", raising=False)
        monkeypatch.delenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", raising=False)
    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="m53-question", content=question, message_created_at=now,
        role="user", source_key="9" * 64, source_revision=1,
    )
    course_ref = "course/" + "a" * 64
    library_source = LibrarySource(
        label="S1", resource_id=uuid4(), version_id=uuid4(), course_ref=course_ref,
        chapter_ref=None, scope="public", owner_user_id=None, point_id=uuid4(),
        collection_name="university_materials", chunk_index=0, page=1, score=0.9, text=source_text,
    )
    language = "ar" if any("؀" <= character <= "ۿ" for character in question) else "en"
    empty = RetrievalDecision(LibrarySelection(course_ref), (), "not_configured", True)

    image_reference = NativeImageAttachmentReference(
        attachment_id="m53-image", source_message_id=source.message_id, source_revision=source.source_revision,
        server_handle="private-image", media_type="image/png", byte_size=3, sha256=sha256(b"png").hexdigest(),
    )
    verified_image = VerifiedNativeImageAttachment(reference=image_reference, content=b"png")

    class Context:
        _serving_context_tokens = 8_192
        _max_answer_tokens = 512
        calls: list[dict] = []

        def prepare(self, **kwargs):
            self.calls.append(kwargs)
            if mode == "sourced_image":
                decision = RetrievalDecision(LibrarySelection(course_ref), (library_source,), "not_configured", False)
                prompt = build_source_grounded_prompt(
                    question=question, decision=decision, prior_messages=kwargs["prior_messages"],
                    max_answer_tokens=512,
                    additional_system_instruction=kwargs["additional_system_instruction"],
                    has_image=bool(NativeLibrarySelection.from_canonical_json(kwargs["selection_json"]).images),
                )
                return PreparedNativeLibraryContext(decision, prompt, None, question)
            if mode == "general_no_system":
                return PreparedNativeLibraryContext(
                    empty, None, no_context_response(language=language), question,
                    general_prompt=SourceGroundedPrompt(
                        messages=(("user", question),), sources=(), max_answer_tokens=512, language=language,
                    ),
                )
            if mode == "sourced":
                prompt = SourceGroundedPrompt(
                    messages=(("system", "source policy"), ("user", question)), sources=(library_source,),
                    max_answer_tokens=512, language=language,
                )
                return PreparedNativeLibraryContext(
                    RetrievalDecision(LibrarySelection(course_ref), (library_source,), "not_configured", False),
                    prompt, None, question,
                )
            if mode == "clarification":
                return PreparedNativeLibraryContext(
                    empty, None, "Which condition or procedure are you referring to?", question,
                    terminal_outcome="clarification",
                )
            return PreparedNativeLibraryContext(
                empty, None, no_context_response(language=language), question,
                general_prompt=None if mode == "no_prompt" else build_outside_sources_prompt(
                    question=question, prior_messages=kwargs["prior_messages"], max_answer_tokens=512,
                    additional_system_instruction=kwargs["additional_system_instruction"],
                ),
            )

    import dataclasses

    earlier = () if earlier_answer is None else (
        dataclasses.replace(source, message_id="m53-earlier-question", content="Describe this image.",
                            message_created_at=now.replace(year=2025, month=1)),
        dataclasses.replace(source, message_id="m53-earlier-answer", content=earlier_answer, role="assistant",
                            message_created_at=now.replace(year=2025, month=2)),
    )

    class History:
        def history_through_source(self, **_kwargs): return (*earlier, source)

        def resolve_verified_message(self, **kwargs):
            return next(item for item in (*earlier, source) if item.message_id == kwargs["message_id"])

    class Lease:
        async def assert_held(self): return None
        async def release(self): return None

    class Leases:
        async def acquire(self, **_kwargs): return Lease()

    generated: list[dict] = []

    # ``raw`` may be a sequence: one answer per model call (plan 2026-11-08,
    # the regeneration of a degenerate answer); an Exception item raises.
    answers = iter(raw) if isinstance(raw, (list, tuple)) else None

    async def fake_generate(_llm, **kwargs):
        if raw is None:
            raise AssertionError("this branch must not call the model")
        generated.append(kwargs)
        if generate_error is not None:
            raise generate_error
        text = next(answers) if answers is not None else raw
        if isinstance(text, Exception):
            raise text
        if isinstance(text, ModelAnswer):
            # A full answer with its own facts (plan 2026-11-08 A3: output tokens).
            return text
        return ModelAnswer(text=text, finish_reason="stop")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    analyses: list[dict] = []

    async def complete_turn_analysis(**kwargs):
        analyses.append(kwargs)
        return ModelAnswer(text=turn, finish_reason="stop")

    attachment_calls: list[dict] = []

    async def complete_attachment_reference(**kwargs):
        # 2026-11-10: the yes/no question's first-token alternatives.
        attachment_calls.append(kwargs)
        return ModelAnswer(text="yes", finish_reason="length", first_token_top_logprobs=tuple(attachment_logprobs))

    llm_methods: dict = {}
    if turn is not None:
        llm_methods["complete_turn_analysis"] = complete_turn_analysis
    if attachment_logprobs is not None:
        llm_methods["complete_attachment_reference"] = complete_attachment_reference
    llm = SimpleNamespace(**llm_methods) if llm_methods else object()
    context = Context()
    if citation_scorer is not None:
        # Plan 2026-11-08 A6: the assembler's record-only scorer.
        context.score_citation_support = citation_scorer
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=llm,
            _settings=SimpleNamespace(
                history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test", max_new_tokens=512,
                retry_sampling=retry_sampling, answer_min_tokens=answer_min_tokens,
            ),
        ),
        answer_quality=answer_quality,
        citation_support=citation_support,
        turn_search=turn_search,
        course_catalog=course_catalog,
        answer_pivot=answer_pivot,
        turn_analysis=turn_analysis,
        history_provider=History(),
        native_store_factory=lambda: SimpleNamespace() if epoch_message_ids is None else SimpleNamespace(
            native_selection_epoch_message_ids=lambda **_kwargs: epoch_message_ids),
        library_context_assembler=context,
        image_resolver=SimpleNamespace(read_verified_image=lambda **_kwargs: verified_image),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=summary, summary_watermark_message_id="m53-earlier-answer" if summary is not None else None, facts=(),
    )
    persisted: list[tuple[str, dict]] = []
    recorded: list[dict] = []
    previews: list[tuple[str, dict]] = []
    calls: list[tuple[str, dict]] = []

    async def repo_call(method, **kwargs):
        calls.append((method, kwargs))

    async def native_call(method, **kwargs):
        if method == "reconcile_native_persisted_answer":
            return False
        if method in {
            "persist_native_answer_if_fenced", "persist_native_no_context_answer_if_fenced",
            "persist_native_assistant_answer_if_fenced",
        }:
            persisted.append((method, kwargs))
            return None
        raise AssertionError(method)

    async def record(**kwargs): recorded.append(kwargs)
    handler._repo_call = repo_call
    handler._native_call = native_call
    handler._record_native_library_retrieval = record
    handler._preview = lambda _job, event_type, **kwargs: previews.append((event_type, kwargs))
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest,
        question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site,
        channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1,
    )
    if mode != "plain":
        selection = NativeLibrarySelection.from_values(
            course_ref=course_ref, images=(image_reference,) if mode in {"image", "sourced_image"} else (),
        )
        job.rag_library_selection_json = selection.canonical_json
        job.rag_library_selection_digest = selection.digest
        job.rag_library_selection_version = 1
    asyncio.run(handler._generate_answer(job))
    return SimpleNamespace(
        generated=generated, persisted=persisted, recorded=recorded, previews=previews, calls=calls,
        context_calls=context.calls, analyses=analyses, attachment_calls=attachment_calls,
    )


# The structured text-answer mode was removed (2026-11-02): free text only.
@pytest.mark.parametrize("structured", (False,))
@pytest.mark.parametrize("question,language", (("What is the retina?", "en"), ("ما وظيفة الشبكية؟", "ar")))
def test_library_answer_with_no_displayed_citation_is_outside_sources_with_the_declaration(
    monkeypatch, structured, question, language,
) -> None:
    """Zero displayed citations: the stored, delivered and previewed text carries the declaration."""
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    model_text = "The retina converts light into neural signals."
    raw = (
        '{"kind":"insufficient_sources","text":"' + model_text + '","citations":[]}' if structured else model_text
    )
    run = _run_m53_library_answer(monkeypatch, raw=raw, question=question, structured=structured)

    expected = _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS[language] + "\n\n" + model_text)
    assert len(run.generated) == 1
    [(method, payload)] = run.persisted
    assert method == "persist_native_answer_if_fenced"
    assert payload["content"] == expected
    assert payload["answer_reason"] == "model"
    decision = payload["answer_decision"]
    assert (decision.outcome, decision.citation_status, decision.valid_citation_count, decision.source_count) == (
        "outside_sources", "missing", 0, 1,
    )
    assert (decision.fallback_status, decision.finish_reason, decision.prompt_version) == (
        "none", "stop", "raven-native-library-answer-v12",
    )
    # Sentences are counted on the model's own text, not on the declaration.
    assert (decision.cited_sentence_count, decision.answer_sentence_count) == (0, 1)
    assert run.recorded[0]["cited_labels"] == ()
    finished = [kwargs for event, kwargs in run.previews if event == "generation_finished"]
    assert finished == [{
        "text": expected, "state": "answered", "answer_outcome": "outside_sources",
        "finish_reason": "stop", "fallback_status": "none", "observation_kind": None,
    }]
    if structured:
        # The reviewed structured contract tells the model how to return it.
        assert "insufficient_sources with citations []" in run.context_calls[0]["additional_system_instruction"]


def test_library_answer_citing_a_sent_source_has_no_declaration(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="The retina converts light [S1].")

    [(_method, payload)] = run.persisted
    assert _split_cited_sources(payload["content"]) == _expected_human_split(("The retina converts light [S1].", ("S1",)))
    assert (payload["answer_decision"].outcome, payload["answer_decision"].citation_status) == ("model", "valid")
    finished = [kwargs for event, kwargs in run.previews if event == "generation_finished"]
    assert (finished[0]["answer_outcome"], finished[0]["text"]) == ("model", payload["content"])


def test_unknown_only_citations_are_stripped_then_declared_outside_sources(monkeypatch) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    run = _run_m53_library_answer(monkeypatch, raw="The retina converts light [S7].")

    [(_method, payload)] = run.persisted
    assert payload["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\nThe retina converts light .")
    decision = payload["answer_decision"]
    assert (decision.outcome, decision.citation_status, decision.unknown_citation_count) == (
        "outside_sources", "unknown_stripped", 1,
    )


def test_a_model_written_declaration_is_not_repeated(monkeypatch) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    already = OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\nThe retina converts light."
    run = _run_m53_library_answer(monkeypatch, raw=already)

    [(_method, payload)] = run.persisted
    assert payload["content"] == _expected_no_source(already)
    assert payload["answer_decision"].outcome == "outside_sources"


# The structured text-answer mode was removed (2026-11-02): free text only.
@pytest.mark.parametrize("structured", (False,))
def test_native_library_no_context_answers_once_from_general_knowledge_under_the_declaration(
    monkeypatch, structured,
) -> None:
    """No matching excerpt: one v5 general-knowledge call, declared, with no source recorded."""
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    model_text = "General answer about the retina."
    raw = (
        '{"kind":"insufficient_sources","text":"' + model_text + '","citations":[]}' if structured else model_text
    )
    run = _run_m53_library_answer(monkeypatch, raw=raw, mode="general", structured=structured)

    assert run.context_calls and run.context_calls[0]["prior_messages"] == ()
    assert len(run.generated) == 1
    generation = run.generated[0]
    assert generation["invocation"].prompt_version == "raven-native-library-answer-v12"
    contents = "\n".join(message.content for message in generation["messages"])
    assert "source_data_json" not in contents
    assert "own medical and general knowledge" in generation["messages"][0].content
    assert generation["messages"][-1].content.startswith("CURRENT QUESTION")
    assert ("response_format" in generation) is structured
    assert [method for method, _ in run.calls] == ["mark_generation_started"]
    [(method, payload)] = run.persisted
    assert method == "persist_native_answer_if_fenced"
    assert payload["answer_reason"] == "model"
    assert payload["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + model_text, no_match_lead=True)
    decision = payload["answer_decision"]
    assert (
        decision.outcome, decision.citation_status, decision.fallback_status, decision.source_count,
        decision.valid_citation_count, decision.unknown_citation_count, decision.finish_reason,
    ) == ("outside_sources", "not_applicable", "no_context", 0, 0, 0, "stop")
    assert run.recorded == []
    finished = [kwargs for event, kwargs in run.previews if event == "generation_finished"]
    assert (finished[0]["answer_outcome"], finished[0]["fallback_status"]) == ("outside_sources", "no_context")


def test_general_knowledge_answer_never_shows_a_marker_with_no_source(monkeypatch) -> None:
    """No source was sent, so a free-text ``[S#]`` names nothing and is removed."""
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    run = _run_m53_library_answer(monkeypatch, raw="General answer [S1].", mode="general")

    [(_method, payload)] = run.persisted
    assert payload["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\nGeneral answer .", no_match_lead=True)
    assert payload["answer_decision"].unknown_citation_count == 0


def test_native_library_no_context_without_a_general_prompt_fails_closed(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw=None, mode="no_prompt")

    assert run.persisted == [] and run.generated == []
    assert [method for method, _ in run.calls] == ["fail_pre_dispatch"]
    assert run.calls[0][1]["failure_kind"] == "library_context_unavailable"


def test_unresolved_reference_clarification_stays_model_free(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw=None, mode="clarification", question="What are its symptoms?")

    [(method, payload)] = run.persisted
    assert method == "persist_native_no_context_answer_if_fenced"
    assert payload["content"] == "Which condition or procedure are you referring to?"
    assert payload["answer_decision"].outcome == "clarification"


def test_a_model_refusal_of_the_request_fails_the_job_at_once_without_retry(monkeypatch) -> None:
    """A 4xx from the model service (e.g. a prompt longer than its window) is
    final: a terminal failure with the student's notice, never a wait, a
    retry or an uncertain state (owner, 2026-11-02)."""
    from scr.integrations.raven_chat_service import ModelRequestRejectedError

    run = _run_m53_library_answer(
        monkeypatch, raw="unused", generate_error=ModelRequestRejectedError("MedMo refused the request"),
    )

    assert run.persisted == [] and len(run.generated) == 1
    assert [method for method, _ in run.calls] == ["mark_generation_started", "fail_generation_terminal"]
    assert run.calls[1][1]["failure_kind"] == "provider_request_rejected"
    assert ("failed", {"state": "failed"}) in run.previews


def test_plain_chat_without_a_library_selection_is_never_declared(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="A plain answer with no marker.", mode="plain")

    assert run.context_calls == []
    [(_method, payload)] = run.persisted
    assert payload["content"] == "A plain answer with no marker."
    assert payload["answer_decision"].outcome == "model"
    assert payload["answer_decision"].prompt_version == "raven-native-answer-v4"


def test_a_declared_answer_over_the_byte_limit_fails_closed(monkeypatch) -> None:
    """The 60,000-byte bound is checked on the delivered uncited answer (no fixed
    declaration is added since the student-modes plan, 2026-11-09)."""
    raw = "a" * 60_010
    run = _run_m53_library_answer(monkeypatch, raw=raw)

    assert run.persisted == []
    assert [method for method, _ in run.calls] == ["mark_generation_started", "mark_ambiguous_failure"]
    assert run.calls[1][1]["failure_kind"] == "invalid_model_answer"
    assert ("uncertain", {"state": "uncertain"}) in run.previews


def test_native_answer_decision_for_outside_sources() -> None:
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    sourced = SimpleNamespace(
        decision=SimpleNamespace(threshold_status="configured", post_processing_status="reranker_fallback"),
        prompt=SimpleNamespace(sources=(object(), object())), query_rewrite_status="deterministic_baseline",
    )
    general = SimpleNamespace(
        decision=SimpleNamespace(threshold_status="not_configured", post_processing_status="vector_baseline"),
        prompt=None, general_prompt=SimpleNamespace(sources=()), query_rewrite_status="rewrite_fallback",
    )
    missing = jobs._native_answer_decision(
        outcome="outside_sources", prompt_version="raven-native-library-answer-v5", library_context=sourced,
        citation_valid_count=0, citation_unknown_count=0, finish_reason=None,
        answer_text="One sentence. Two sentences.",
    )
    overflow = jobs._native_answer_decision(
        outcome="outside_sources", prompt_version="raven-native-library-answer-v5", library_context=sourced,
        citation_valid_count=0, citation_unknown_count=20, citation_unknown_overflow=True, finish_reason="length",
    )
    no_context = jobs._native_answer_decision(
        outcome="outside_sources", prompt_version="raven-native-library-answer-v5", library_context=general,
        citation_valid_count=0, citation_unknown_count=0, finish_reason="stop", answer_text="General.",
    )

    assert (
        missing.citation_status, missing.source_count, missing.fallback_status, missing.finish_reason,
        missing.cited_sentence_count, missing.answer_sentence_count, missing.observation_kind,
    ) == ("missing", 2, "reranker_fallback", "unknown", 0, 2, None)
    assert (overflow.citation_status, overflow.unknown_citation_count) == ("unknown_stripped_overflow", 20)
    assert (no_context.citation_status, no_context.source_count, no_context.fallback_status) == (
        "not_applicable", 0, "no_context",
    )
    # The rewrite fallback is not reported for a general answer: no source was sent.
    assert no_context.query_status == "rewrite_fallback"






def test_a_copied_declaration_behind_an_unknown_marker_fails_as_empty_citation_output(monkeypatch) -> None:
    """``[S9] <declaration>``: the copy opens the text only once ``[S9]`` is stripped.

    It is removed then too, so nothing is left: a terminal citation failure
    with no stored answer, never the ``uncertain`` state a ``LibraryConflict``
    from the declaration step would leave after the paid call.
    """
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    for mode in ("sourced", "general"):
        run = _run_m53_library_answer(monkeypatch, raw="[S9] " + OUTSIDE_SOURCES_DECLARATIONS["en"], mode=mode)

        assert run.persisted == [] and run.recorded == []
        assert [method for method, _ in run.calls] == ["mark_generation_started", "fail_generation_terminal"]
        assert run.calls[1][1]["failure_kind"] == "invalid_library_citation_output"
        assert ("failed", {"state": "failed"}) in run.previews


def test_a_copied_declaration_behind_an_unknown_marker_and_an_answer_is_declared_once(monkeypatch) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    model_text = "The retina converts light."
    for mode in ("sourced", "general"):
        run = _run_m53_library_answer(
            monkeypatch, raw="[S9] " + OUTSIDE_SOURCES_DECLARATIONS["ar"] + "\n\n" + model_text, mode=mode,
        )

        [(_method, payload)] = run.persisted
        assert payload["content"] == _expected_no_source(
            OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + model_text, no_match_lead=mode == "general",
        )
        assert payload["answer_decision"].outcome == "outside_sources"


@pytest.mark.parametrize("invisible", ("\u200b", "\ufeff", "\u200d\u2060", " \u200b\n"))
def test_a_copied_declaration_behind_invisible_characters_is_declared_once(monkeypatch, invisible) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    model_text = "The retina converts light."
    run = _run_m53_library_answer(
        monkeypatch, raw=invisible + OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + model_text,
    )

    [(_method, payload)] = run.persisted
    assert payload["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + model_text)
    assert sum(payload["content"].count(text) for text in OUTSIDE_SOURCES_DECLARATIONS.values()) == 0
    assert sum(payload["content"].count(text) for text in ALL_OUTSIDE_SOURCES_FOOTERS) == 0


def test_a_general_answer_that_is_only_markers_fails_closed(monkeypatch) -> None:
    """No source was sent; once its markers are removed nothing is left, so nothing is stored."""
    run = _run_m53_library_answer(monkeypatch, raw="[S1] [S2]", mode="general")

    assert run.persisted == [] and run.recorded == []
    assert [method for method, _ in run.calls] == ["mark_generation_started", "fail_generation_terminal"]
    assert run.calls[1][1]["failure_kind"] == "invalid_library_citation_output"
    assert ("failed", {"state": "failed"}) in run.previews
    assert not any(event == "generation_finished" for event, _ in run.previews)


@pytest.mark.parametrize("copied", ("ar", "en"))
@pytest.mark.parametrize("separator", ("\n\n", "\n", " "))
def test_a_model_copied_declaration_in_any_language_is_replaced_by_one_in_the_question_language(
    monkeypatch, copied, separator,
) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    model_text = "The retina converts light."
    run = _run_m53_library_answer(
        monkeypatch, raw=OUTSIDE_SOURCES_DECLARATIONS[copied] + separator + model_text,
    )

    [(_method, payload)] = run.persisted
    assert payload["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + model_text)
    assert sum(payload["content"].count(text) for text in OUTSIDE_SOURCES_DECLARATIONS.values()) == 0
    assert sum(payload["content"].count(text) for text in ALL_OUTSIDE_SOURCES_FOOTERS) == 0
    assert payload["answer_decision"].outcome == "outside_sources"
    finished = [kwargs for event, kwargs in run.previews if event == "generation_finished"]
    assert finished[0]["text"] == payload["content"]


# The structured text-answer mode was removed (2026-11-02): free text only.
@pytest.mark.parametrize("structured", (False,))
def test_a_model_copied_declaration_before_a_cited_answer_is_removed(monkeypatch, structured) -> None:
    """A cited answer is ``model``; a copied declaration would contradict it, so it is removed."""
    import json

    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    cited = "The retina converts light [S1]."
    text = OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + OUTSIDE_SOURCES_DECLARATIONS["ar"] + "\n\n" + cited
    raw = (
        '{"kind":"answer","text":' + json.dumps(text) + ',"citations":["S1"]}' if structured else text
    )
    run = _run_m53_library_answer(monkeypatch, raw=raw, structured=structured)

    [(_method, payload)] = run.persisted
    assert _split_cited_sources(payload["content"]) == _expected_human_split((cited, ("S1",)))
    decision = payload["answer_decision"]
    assert (decision.outcome, decision.citation_status, decision.valid_citation_count) == ("model", "valid", 1)
    assert run.recorded[0]["cited_labels"] == ("S1",)
    finished = [kwargs for event, kwargs in run.previews if event == "generation_finished"]
    assert (finished[0]["answer_outcome"], finished[0]["text"]) == ("model", payload["content"])


def test_a_reply_that_is_only_a_copied_declaration_is_an_empty_answer(monkeypatch) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    run = _run_m53_library_answer(monkeypatch, raw=OUTSIDE_SOURCES_DECLARATIONS["ar"] + "\n\n  ")

    assert run.persisted == []
    # Terminal, not ``uncertain`` (T17): an uncertain answer blocks every later
    # question of the thread, and gets no failure notice.
    assert [method for method, _ in run.calls] == ["mark_generation_started", "fail_generation_terminal"]
    assert run.calls[1][1]["failure_kind"] == "invalid_model_answer"
    assert ("failed", {"state": "failed"}) in run.previews


def test_outside_sources_cannot_carry_a_visual_observation() -> None:
    """The decision refuses it, so the worker's own guard is never the only one."""
    from dataclasses import replace

    import scr.integrations.raven_job_service as jobs
    from scr.DB.schemas.native_library import NativeAnswerDecision
    from types import SimpleNamespace

    decision = jobs._native_answer_decision(
        outcome="outside_sources", prompt_version="raven-native-library-answer-v5",
        library_context=SimpleNamespace(decision=None, prompt=None, query_rewrite_status=None),
        citation_valid_count=0, citation_unknown_count=0, finish_reason="stop",
    )
    assert decision.observation_kind is None
    with pytest.raises(ValueError, match="outside-sources"):
        replace(decision, observation_kind="visual_observation")
    with pytest.raises(ValueError):
        NativeAnswerDecision.from_canonical_json(
            decision.canonical_json.replace('"citation_status"', '"observation_kind":"visual_observation","citation_status"')
        )


def test_native_library_non_transport_failure_is_terminal_and_never_calls_model(monkeypatch) -> None:
    """Invalid selection/provenance context never enters the transient retry path."""
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable
    from scr.DB.schemas.native_library import NativeLibrarySelection

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-invalid-context", content="question", message_created_at=now,
        role="user", source_key="c" * 64, source_revision=1,
    )
    class History:
        def history_through_source(self, **_kwargs): return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    class Context:
        def prepare(self, **_kwargs): raise LibraryRetrievalUnavailable("synthetic")
    async def forbidden_model(*_args, **_kwargs): raise AssertionError("model must not run")
    monkeypatch.setattr(jobs, "_generate_with_telemetry", forbidden_model)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls=[]
    async def repo_call(method, **kwargs): calls.append((method, kwargs))
    async def native_call(method, **_kwargs):
        assert method == "reconcile_native_persisted_answer"; return False
    handler._repo_call=repo_call; handler._native_call=native_call
    selection=NativeLibrarySelection.from_values(course_ref="course/" + "a"*64)
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))
    assert calls == [("fail_pre_dispatch", {"job_id": job.id, "lease_fence": 1, "failure_kind": "library_context_unavailable"})]


def test_native_library_access_denial_is_terminal_without_retry_or_model(monkeypatch) -> None:
    """A revoked server-side grant must not be retried as a cold provider."""
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.contracts import LibraryAccessDenied

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-revoked", content="question", message_created_at=now,
        role="user", source_key="e" * 64, source_revision=1,
    )

    class History:
        def history_through_source(self, **_kwargs): return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    class Context:
        def prepare(self, **_kwargs): raise LibraryAccessDenied("synthetic revoke")
    async def forbidden_model(*_args, **_kwargs): raise AssertionError("model must not run")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", forbidden_model)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls=[]
    async def repo_call(method, **kwargs): calls.append((method, kwargs))
    async def native_call(method, **_kwargs):
        assert method == "reconcile_native_persisted_answer"; return False
    handler._repo_call=repo_call; handler._native_call=native_call
    selection=NativeLibrarySelection.from_values(course_ref="course/" + "a"*64)
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))

    assert calls == [("fail_pre_dispatch", {"job_id": job.id, "lease_fence": 1, "failure_kind": "library_context_unavailable"})]


def test_native_library_transient_transport_retries_then_dispatches_once(monkeypatch) -> None:
    """A cold transport retry rechecks the same source before one MedMo call."""
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx
    import scr.integrations.raven_job_service as jobs
    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import (
        LibraryRetrievalUnavailable, LibrarySelection, PreparedNativeLibraryContext,
        RetrievalDecision, SourceGroundedPrompt,
    )

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-cold", content="question", message_created_at=now,
        role="user", source_key="f" * 64, source_revision=1,
    )
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
    prompt = SourceGroundedPrompt(
        messages=(("system", "source policy"), ("user", source.content)),
        sources=(), max_answer_tokens=2_000, language="en",
    )
    prepared = PreparedNativeLibraryContext(
        decision=RetrievalDecision(LibrarySelection(selection.course_ref), (), "not_configured", False),
        prompt=prompt, no_context_answer=None, query=source.content,
    )

    class History:
        calls = 0
        def history_through_source(self, **_kwargs):
            self.calls += 1
            return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    class Context:
        calls = 0
        def prepare(self, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                try:
                    raise httpx.ConnectTimeout("synthetic cold BGE")
                except httpx.TransportError as error:
                    raise LibraryRetrievalUnavailable("library retrieval is unavailable") from error
            return prepared

    generated = []
    async def generate(_llm, *, messages, **_kwargs):
        generated.append(messages)
        return ModelAnswer(text="one answer")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", generate)
    history, context = History(), Context()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=history, native_store_factory=lambda: SimpleNamespace(), library_context_assembler=context,
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls, persisted = [], []
    async def repo_call(method, **kwargs):
        calls.append((method, kwargs))
        if method == "reschedule_pre_dispatch":
            return PreDispatchRescheduleResult.REQUEUED
    async def native_call(method, **kwargs):
        if method == "reconcile_native_persisted_answer": return False
        if method == "persist_native_answer_if_fenced":
            persisted.append(kwargs)
            return None
        raise AssertionError(method)
    handler._repo_call=repo_call; handler._native_call=native_call
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))
    # A fresh durable claim supplies the next fence; the retry revalidates the
    # same source/revision rather than reusing the first attempt's context.
    job.lease_fence = 2
    asyncio.run(handler._generate_answer(job))

    assert history.calls == context.calls == 2
    assert generated and len(generated) == 1
    assert len(persisted) == 1
    assert calls[0] == (
        "reschedule_pre_dispatch",
        {"job_id": job.id, "lease_fence": 1, "delay_seconds": 2.0,
         "failure_kind": "library_context_transient", "counts_as_provider_rejection": True,
         "max_provider_rejections": 3, "max_pre_dispatch_elapsed_seconds": 900.0},
    )
    assert [name for name, _payload in calls].count("mark_generation_started") == 1


def test_native_library_persistent_transport_failure_uses_bounded_pre_dispatch_exit(monkeypatch) -> None:
    """An exhausted cold-provider retry remains model-free and terminal."""
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx
    import scr.integrations.raven_job_service as jobs
    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-persistent-cold", content="question", message_created_at=now,
        role="user", source_key="1" * 64, source_revision=1,
    )
    class History:
        def history_through_source(self, **_kwargs): return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    class Context:
        def prepare(self, **_kwargs):
            try:
                raise httpx.ReadTimeout("synthetic cold BGE")
            except httpx.TransportError as error:
                raise LibraryRetrievalUnavailable("library retrieval is unavailable") from error
    async def forbidden_model(*_args, **_kwargs): raise AssertionError("model must not run")
    monkeypatch.setattr(jobs, "_generate_with_telemetry", forbidden_model)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
        max_provider_rejections=1,
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls=[]
    async def repo_call(method, **kwargs):
        calls.append((method, kwargs))
        if method == "reschedule_pre_dispatch": return PreDispatchRescheduleResult.EXHAUSTED
    async def native_call(method, **_kwargs):
        assert method == "reconcile_native_persisted_answer"; return False
    handler._repo_call=repo_call; handler._native_call=native_call
    selection=NativeLibrarySelection.from_values(course_ref="course/" + "a"*64)
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))

    assert calls == [("reschedule_pre_dispatch", {
        "job_id": job.id, "lease_fence": 1, "delay_seconds": 2.0,
        "failure_kind": "library_context_transient", "counts_as_provider_rejection": True,
        "max_provider_rejections": 1, "max_pre_dispatch_elapsed_seconds": 900.0,
    })]


@pytest.mark.parametrize("transport_error", [
    "UnsupportedProtocol",
    "LocalProtocolError",
])
def test_native_library_retry_classifier_rejects_deterministic_local_transport_errors(transport_error) -> None:
    """Not every httpx TransportError is a cold/unreachable dependency."""
    import httpx
    import scr.integrations.raven_job_service as jobs
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable

    error_type = getattr(httpx, transport_error)
    try:
        raise error_type("synthetic local transport configuration")
    except httpx.TransportError as cause:
        try:
            raise LibraryRetrievalUnavailable("library retrieval is unavailable") from cause
        except LibraryRetrievalUnavailable as unavailable:
            assert jobs._is_transient_library_transport_failure(unavailable) is False


def test_native_library_transient_retry_aborts_if_question_revision_changed(monkeypatch) -> None:
    """The retried claim rechecks Raven evidence before it can reach MedMo."""
    import asyncio
    from dataclasses import replace
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import httpx
    import scr.integrations.raven_job_service as jobs
    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-edited-after-retry", content="question", message_created_at=now,
        role="user", source_key="2" * 64, source_revision=1,
    )
    edited = replace(source, source_revision=2)
    class History:
        calls = 0
        def history_through_source(self, **_kwargs):
            self.calls += 1
            return (source if self.calls == 1 else edited,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    class Context:
        def prepare(self, **_kwargs):
            try:
                raise httpx.ConnectError("synthetic cold BGE")
            except httpx.TransportError as error:
                raise LibraryRetrievalUnavailable("library retrieval is unavailable") from error
    async def forbidden_model(*_args, **_kwargs): raise AssertionError("model must not run")
    monkeypatch.setattr(jobs, "_generate_with_telemetry", forbidden_model)
    history = History()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=history, native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    calls=[]
    async def repo_call(method, **kwargs):
        calls.append((method, kwargs))
        if method == "reschedule_pre_dispatch": return PreDispatchRescheduleResult.REQUEUED
    async def native_call(method, **_kwargs):
        assert method == "reconcile_native_persisted_answer"; return False
    handler._repo_call=repo_call; handler._native_call=native_call
    selection=NativeLibrarySelection.from_values(course_ref="course/" + "a"*64)
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))
    job.lease_fence = 2
    asyncio.run(handler._generate_answer(job))

    assert history.calls == 2
    assert calls[0][0] == "reschedule_pre_dispatch"
    assert calls[1] == (
        "fail_pre_dispatch", {"job_id": job.id, "lease_fence": 2, "failure_kind": "native_source_stale"},
    )


def test_native_library_prompt_persists_only_valid_final_citations_and_records_sources(monkeypatch) -> None:
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import (
        LibrarySelection, LibrarySource, PreparedNativeLibraryContext, RetrievalDecision, SourceGroundedPrompt,
    )
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_multimodal import (
        NativeImageAttachmentReference,
        VerifiedNativeImageAttachment,
    )
    from hashlib import sha256

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-grounded", content="What is the retina?", message_created_at=now,
        role="user", source_key="d" * 64, source_revision=1,
    )
    library_source = LibrarySource(
        label="S1", resource_id=uuid4(), version_id=uuid4(), course_ref="course/" + "a" * 64,
        chapter_ref="chapter:verified", scope="public", owner_user_id=None, point_id=uuid4(), collection_name="university_materials", chunk_index=0, page=2,
        score=0.9, text="The retina is light-sensitive tissue.",
    )
    prompt = SourceGroundedPrompt(
        messages=(("system", "source policy"), ("user", "What is the retina?")),
        sources=(library_source,), max_answer_tokens=2_000, language="en",
    )
    class Context:
        calls=[]
        def prepare(self, **_kwargs):
            self.calls.append(_kwargs)
            from dataclasses import replace
            budgeted_prompt = replace(prompt, messages=(("system", prompt.messages[0][1] + "\n" + (_kwargs["additional_system_instruction"] or "")), *prompt.messages[1:]))
            return PreparedNativeLibraryContext(
                RetrievalDecision(LibrarySelection(library_source.course_ref), (library_source,), "not_configured", False),
                budgeted_prompt, None, "retina",
            )
    class History:
        def history_through_source(self, **_kwargs): return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()
    generated_messages=[]
    generated_invocations=[]
    generated_arguments=[]
    async def fake_generate(_llm, *, messages, **_kwargs):
        generated_messages.extend(messages)
        generated_invocations.append(_kwargs["invocation"])
        generated_arguments.append(_kwargs)
        return ModelAnswer(text="The retina detects light [S1] [S99]")
    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    handler=jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test")),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
        image_resolver=SimpleNamespace(read_verified_image=lambda **_kwargs: verified_image),
    )
    handler._load_native_memory=lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    persisted=[]; recorded=[]
    async def repo_call(method, **kwargs):
        assert method == "mark_generation_started"
    async def native_call(method, **kwargs):
        if method == "reconcile_native_persisted_answer": return False
        if method == "persist_native_answer_if_fenced": persisted.append(kwargs); return None
        raise AssertionError(method)
    async def record(**kwargs): recorded.append(kwargs)
    handler._repo_call=repo_call; handler._native_call=native_call; handler._record_native_library_retrieval=record
    image_reference = NativeImageAttachmentReference(
        attachment_id="image-1", source_message_id=source.message_id, source_revision=source.source_revision,
        server_handle="private-image", media_type="image/png", byte_size=3,
        sha256=sha256(b"png").hexdigest(),
    )
    verified_image = VerifiedNativeImageAttachment(reference=image_reference, content=b"png")
    selection=NativeLibrarySelection.from_values(
        course_ref=library_source.course_ref, chapter_refs=["chapter:verified"]
    )
    job=SimpleNamespace(id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest, question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site, channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1, rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest, rag_library_selection_version=1)

    asyncio.run(handler._generate_answer(job))
    assert [(item.role, item.content) for item in generated_messages[1:]] == list(prompt.messages[1:])
    assert generated_messages[-1].content.count(source.content) == 1
    assert "response_format" not in generated_arguments[0]
    assert generated_messages[-1].image is None
    assert generated_invocations[0].input_attachment is None
    assert _split_cited_sources(persisted[0]["content"]) == _expected_human_split(("The retina detects light [S1] ", ("S1",)), page_overrides={"S1": 3})
    assert persisted[0]["answer_reason"] == "model"
    decision = persisted[0]["answer_decision"]
    assert (
        decision.outcome,
        decision.finish_reason,
        decision.citation_status,
        decision.valid_citation_count,
        decision.unknown_citation_count,
        decision.source_count,
        decision.threshold_status,
        decision.post_processing_status,
        decision.query_status,
        decision.fallback_status,
        decision.prompt_version,
    ) == (
        "model", "unknown", "unknown_stripped", 1, 1, 1,
        "not_configured", "vector_baseline", "deterministic_baseline",
            "none", "raven-native-library-answer-v12",
    )
    assert recorded[0]["sources"] == (library_source,)
    # Only the label the delivered answer still cites is marked cited; the
    # unknown ``[S99]`` was stripped before the answer was persisted.
    assert recorded[0]["cited_labels"] == ("S1",)


def _run_two_source_answer(monkeypatch, *, raw: str, structured: bool, repo_calls: list | None = None):
    """Drive one native library answer over two sent sources ``S1``/``S2``.

    Returns what the worker persisted and what it asked to record, without a
    database: the free-text and structured worker branches choose the cited
    labels themselves, so this pins that choice in the suite that runs
    without MariaDB.  With ``repo_calls`` every job-repository call is
    recorded there instead of only ``mark_generation_started`` being allowed.
    """
    import asyncio
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import (
        LibrarySelection, LibrarySource, PreparedNativeLibraryContext, RetrievalDecision, SourceGroundedPrompt,
    )
    from scr.DB.schemas.native_library import NativeLibrarySelection

    if structured:
        monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", "true")
        monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", "true")
    else:
        monkeypatch.delenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", raising=False)
        monkeypatch.delenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", raising=False)
    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="two-source-cited", content="What is the retina?", message_created_at=now,
        role="user", source_key="f" * 64, source_revision=1,
    )
    library_sources = tuple(
        LibrarySource(
            label=f"S{rank}", resource_id=uuid4(), version_id=uuid4(), course_ref="course/" + "a" * 64,
            chapter_ref=None, scope="public", owner_user_id=None, point_id=uuid4(),
            collection_name="university_materials", chunk_index=rank, page=rank, score=0.9,
            text=f"Retina fact {rank}.",
        )
        for rank in (1, 2)
    )
    prompt = SourceGroundedPrompt(
        messages=(("system", "source policy"), ("user", source.content)), sources=library_sources,
        max_answer_tokens=512, language="en",
    )
    class Context:
        def prepare(self, **_kwargs):
            return PreparedNativeLibraryContext(
                RetrievalDecision(LibrarySelection(library_sources[0].course_ref), library_sources, "not_configured", False),
                prompt, None, "retina",
            )
    class History:
        def history_through_source(self, **_kwargs): return (source,)
    class Lease:
        async def assert_held(self): return None
        async def release(self): return None
    class Leases:
        async def acquire(self, **_kwargs): return Lease()

    async def fake_generate(_llm, **kwargs):
        return ModelAnswer(text=raw)
    monkeypatch.setattr(jobs, "_generate_with_telemetry", fake_generate)
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(),
            _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
        ),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(), library_context_assembler=Context(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(summary=None, summary_watermark_message_id=None, facts=())
    persisted: list[dict] = []
    recorded: list[dict] = []
    async def repo_call(method, **kwargs):
        if repo_calls is not None:
            repo_calls.append((method, kwargs))
            return None
        assert method == "mark_generation_started"
    async def native_call(method, **kwargs):
        if method == "reconcile_native_persisted_answer": return False
        if method == "persist_native_answer_if_fenced": persisted.append(kwargs); return None
        raise AssertionError(method)
    async def record(**kwargs): recorded.append(kwargs)
    handler._repo_call = repo_call
    handler._native_call = native_call
    handler._record_native_library_retrieval = record
    selection = NativeLibrarySelection.from_values(course_ref=library_sources[0].course_ref)
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest,
        question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site,
        channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1,
        rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest,
        rag_library_selection_version=1,
    )
    asyncio.run(handler._generate_answer(job))
    return persisted, recorded, library_sources


@pytest.mark.parametrize(("raw", "delivered", "cited"), [
    # Two sources sent, one cited: only the cited one may be displayed.
    ("The retina detects light [S2] [S99]", "The retina detects light [S2] ", ("S2",)),
    # The same source cited twice is one cited label (the repository refuses
    # duplicates, so a lost dedup would turn a paid answer into ``uncertain``).
    ("Light [S1] and more light [S1].", "Light [S1] and more light [S1].", ("S1",)),
    # A grouped list whose labels were all sent is rewritten in the delivered
    # text and counted.
    ("Light [S1, S2].", "Light [S1][S2].", ("S1", "S2")),
    ("Light [S2،S1].", "Light [S2][S1].", ("S2", "S1")),
    ("Light [ S2 ].", "Light [S2].", ("S2",)),
    # A range is medical notation (sacral roots S2-S4), never a citation: the
    # text is delivered unchanged and only canonical markers count.
    ("Light [S1-S2].", "Light [S1-S2].", ()),
    ("Light [S1-S3].", "Light [S1-S3].", ()),
    ("Pelvic splanchnic nerves arise from [S2-S4] [S1].",
     "Pelvic splanchnic nerves arise from [S2-S4] [S1].", ("S1",)),
    # One unsent label leaves the whole group as written, and none of it counts.
    ("Light [S2, S9].", "Light [S2, S9].", ()),
    # A leading zero never becomes a citation, alone or grouped.
    ("Light [S01, S02] [S2].", "Light [S01, S02] [S2].", ("S2",)),
])
def test_free_text_answer_records_exactly_the_labels_it_shows_as_cited(monkeypatch, raw, delivered, cited) -> None:
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    persisted, recorded, library_sources = _run_two_source_answer(monkeypatch, raw=raw, structured=False)

    # M5.3: an answer that displays no citation carries the declaration.
    # M13 T20: a cited answer carries one «📚 المصادر» line per displayed
    # cited label, in prompt order; an answer outside the sources carries none.
    assert _split_cited_sources(persisted[0]["content"]) == _expected_human_split((
        delivered if cited else OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\n" + delivered,
        _prompt_order(cited),
    ))
    assert recorded[0]["sources"] == library_sources
    assert recorded[0]["cited_labels"] == cited
    decision = persisted[0]["answer_decision"]
    assert decision.outcome == ("model" if cited else "outside_sources")
    assert decision.valid_citation_count == len(cited)
    assert decision.citation_status == (
        "unknown_stripped" if decision.unknown_citation_count else "valid" if cited else "missing"
    )


def test_recording_library_retrieval_passes_the_cited_labels_to_the_repository_unchanged() -> None:
    """The real recorder hands ``cited_labels`` to the evidence repository as given."""
    import asyncio
    from contextlib import contextmanager
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    calls: list[dict] = []

    class Repository:
        def record_native_library_retrieval_results(self, **kwargs):
            calls.append(kwargs)

    class Session:
        @contextmanager
        def begin(self):
            yield self
        def __enter__(self):
            return self
        def __exit__(self, *_exc):
            return False

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=Session,
        chat_service=SimpleNamespace(),
        history_provider=SimpleNamespace(), native_store_factory=lambda: SimpleNamespace(),
        native_answer_evidence_factory=lambda _session: Repository(),
    )
    job = SimpleNamespace(id=uuid4(), lease_fence=7)
    question = object()
    run_id = uuid4()
    sources = (SimpleNamespace(label="S1"), SimpleNamespace(label="S2"), SimpleNamespace(label="S3"))

    asyncio.run(handler._record_native_library_retrieval(
        job=job, source=question, run_id=run_id, sources=sources, cited_labels=("S3", "S1"),
    ))

    assert calls == [{
        "job_id": job.id, "lease_fence": 7, "question": question, "generation_run_id": run_id,
        "sources": sources, "cited_labels": ("S3", "S1"),
    }]


def test_recording_library_retrieval_requires_the_cited_labels() -> None:
    """A caller that forgets ``cited_labels`` fails instead of recording nothing as cited."""
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(),
        history_provider=SimpleNamespace(), native_store_factory=lambda: SimpleNamespace(),
    )
    with pytest.raises(TypeError, match="cited_labels"):
        handler._record_native_library_retrieval(  # type: ignore[call-arg]
            job=SimpleNamespace(id=uuid4(), lease_fence=1), source=object(), run_id=uuid4(), sources=(object(),),
        )




def test_native_answer_decision_keeps_retrieval_diagnostics_and_bounds_hostile_citations() -> None:
    """Terminal metadata distinguishes missing, valid, and capped unknown references."""
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    context = SimpleNamespace(
        decision=SimpleNamespace(
            # Eight hits were found, but the actual bounded model prompt kept
            # only two. Terminal metadata must describe the sent prompt.
            sources=tuple(object() for _ in range(8)), threshold_status="configured", post_processing_status="reranker_fallback_neighbors",
        ),
        prompt=SimpleNamespace(sources=(object(), object())),
        query_rewrite_status="rewrite_fallback",
    )
    missing = jobs._native_answer_decision(
        outcome="model", prompt_version="raven-native-library-answer-v1", library_context=context,
        citation_valid_count=0, citation_unknown_count=0, finish_reason="stop",
    )
    overflow = jobs._native_answer_decision(
        outcome="model", prompt_version="raven-native-library-answer-v1", library_context=context,
        citation_valid_count=1, citation_unknown_count=20, citation_unknown_overflow=True, finish_reason="length",
    )
    no_context = jobs._native_answer_decision(
        outcome="no_context", prompt_version="raven-native-library-answer-v1", library_context=context,
        citation_valid_count=0, citation_unknown_count=0, finish_reason=None,
    )

    assert (missing.citation_status, missing.valid_citation_count, missing.source_count) == ("missing", 0, 2)
    assert (overflow.citation_status, overflow.valid_citation_count, overflow.unknown_citation_count) == (
        "unknown_stripped_overflow", 1, 20,
    )
    assert (no_context.threshold_status, no_context.post_processing_status, no_context.query_status) == (
        "configured", "reranker_fallback_neighbors", "rewrite_fallback",
    )


def test_native_answer_decision_reports_bounded_sentence_citation_coverage_without_grading_claims() -> None:
    """Only sentences carrying accepted labels count; Arabic punctuation is retained."""
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    context = SimpleNamespace(
        decision=SimpleNamespace(threshold_status="configured", post_processing_status="vector_baseline"),
        prompt=SimpleNamespace(sources=(object(),)), query_rewrite_status="deterministic_baseline",
    )
    decision = jobs._native_answer_decision(
        outcome="model", prompt_version="raven-native-library-answer-v2", library_context=context,
        citation_valid_count=2, citation_valid_labels=("S1", "S2"), citation_unknown_count=0,
        answer_text="The optic nerve can be damaged. [S1] ما وظيفة الشبكية؟ [S2] This sentence has no citation.",
        finish_reason="stop",
    )
    empty = jobs._native_answer_decision(
        outcome="model", prompt_version="raven-native-library-answer-v2", library_context=context,
        citation_valid_count=0, citation_unknown_count=1, citation_valid_labels=(), answer_text="",
        finish_reason="stop",
    )

    assert (decision.cited_sentence_count, decision.answer_sentence_count, decision.sentence_count_overflow) == (2, 3, False)
    assert (empty.cited_sentence_count, empty.answer_sentence_count) == (0, 0)


def test_native_library_runtime_composition_is_inert_without_explicit_library_enablement(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.delenv("RAG_LIBRARY_ENABLED", raising=False)
    assert jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    ) == (None, None, None)


def test_native_library_reranker_is_opt_in_and_reserves_the_total_retrieval_budget(monkeypatch) -> None:
    """The dispatcher composes hybrid retrieval and bounds rerank time."""
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS", "20")

    assembler, search, reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    assert search is assembler._retrieval._search
    assert created["search_kwargs"][-1]["qdrant"] is created["hybrid_store"]
    assert created["reranker_kwargs"]["service_auth_settings"] is not None
    assert created["reranker_kwargs"]["request_timeout_seconds"] == 20.0
    assert assembler._policy.search_deadline_seconds == 100.0
    assert assembler._retrieval._post_processor._reranker is reranker

def test_native_library_local_query_overlay_routes_only_query_calls_with_the_reviewed_budget(monkeypatch) -> None:
    """The local model URL changes query providers, never local authorization/Qdrant."""
    import importlib
    import scr.integrations.raven_job_service as jobs
    import scr.stores.library.search_pipeline as search_pipeline_module

    hybrid_embedding_module = importlib.import_module("scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider")
    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)

    def embedding(**kwargs):
        created.setdefault("embedding_kwargs", []).append(kwargs)
        return object()

    def search_client(*, deadline_seconds):
        created.setdefault("embedding_deadlines", []).append(deadline_seconds)
        return object()

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "1")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "http://query-model.internal:8000")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS", "20")
    monkeypatch.setenv("RAG_QUERY_RETRIEVAL_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("RAG_QUERY_END_TO_END_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("RAG_QUERY_LEASE_SECONDS", "720")
    monkeypatch.setenv("RAG_QUERY_SGLANG_CONTEXT_LENGTH", "9000")
    monkeypatch.setenv("RAG_QUERY_MAX_NEW_TOKENS", "640")
    # With a 20-second rerank reserve, the local vector window is forty
    # seconds.  This server-owned cap leaves ten seconds for Qdrant.
    monkeypatch.setenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", "30")
    # Local hybrid serving needs its parity receipt; its own tests pin that gate.
    monkeypatch.setattr(jobs, "_require_local_query_hybrid_parity_receipt", lambda: None)
    monkeypatch.setattr(search_pipeline_module, "build_library_search_embedding_http_client", search_client)
    monkeypatch.setattr(hybrid_embedding_module, "ModalBGEHybridEmbeddingProvider", embedding)

    assembler, _search, _reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    # Twenty seconds are reserved for reranking.  The one BGE request and all
    # local Qdrant reads share the remaining forty seconds; no 660s worker
    # timeout reaches a selected-source request.
    assert set(created["embedding_deadlines"]) == {40.0}
    assert {kwargs["gateway_url"] for kwargs in created["embedding_kwargs"]} == {"http://query-model.internal:8000"}
    assert created["reranker_kwargs"]["gateway_url"] == "http://query-model.internal:8000"
    search_kwargs = created["search_kwargs"][-1]
    assert search_kwargs["qdrant_timeout_seconds"] == 3.0
    assert search_kwargs["safe_retry_count"] == 2
    assert search_kwargs["safe_retry_backoff_seconds"] == 0.2
    assert assembler._policy.search_deadline_seconds == 40.0
    assert assembler._policy.lease_seconds == 720
    assert assembler._serving_context_tokens == 9_000
    assert assembler._max_answer_tokens == 640

def test_native_library_local_query_rejects_hybrid_without_a_parity_receipt(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "1")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "http://query-model.internal:8000")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")

    with pytest.raises(ValueError, match="requires a verified parity receipt"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )


def test_native_library_local_hybrid_parity_receipt_requires_exact_profile_and_canonical_digest(monkeypatch, tmp_path) -> None:
    import hashlib
    import json
    import scr.integrations.raven_job_service as jobs

    receipt = {
        "format_version": 1,
        "profile": "bge-m3-hybrid-v1",
        "embedding": {
            "repository": "BAAI/bge-m3",
            "revision": "5617a9f61b028005a4858fdac845db406aefb181",
            "dimensions": 1024,
            "max_length": 8192,
            "l2_normalized": True,
        },
        "parity": {
            "dense_cosine": 1.0,
            "dense_max_abs_difference": 0.0,
            "sparse_token_ids_exact": True,
            "sparse_values_exact": True,
            "flag_embedding_version": "1.4.2",
            "normalize_embeddings": True,
            "probe_count": 1,
        },
        "measured_at": "2026-10-03T12:00:00Z",
    }
    path = tmp_path / "hybrid-parity.json"
    path.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    digest = hashlib.sha256(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_RECEIPT_PATH", str(path))
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256", digest)

    jobs._require_local_query_hybrid_parity_receipt()

    receipt["parity"]["sparse_values_exact"] = False
    path.write_text(json.dumps(receipt), encoding="utf-8")
    with pytest.raises(ValueError, match="parity receipt"):
        jobs._require_local_query_hybrid_parity_receipt()


def test_native_runtime_policy_evidence_fingerprints_the_local_query_configuration_without_url(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "1")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "http://private-query.internal:8000")
    monkeypatch.setenv("RAG_QUERY_RETRIEVAL_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("RAG_QUERY_LEASE_SECONDS", "720")
    monkeypatch.setenv("RAG_QUERY_END_TO_END_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_DIVERSITY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_REWRITE_ENABLED", "false")

    evidence = jobs.native_library_runtime_policy_evidence()["local_query"]

    assert evidence["enabled"] is True
    assert len(evidence["settings_sha256"]) == 64
    assert evidence["embedding_contract"] == {
        "repository": "BAAI/bge-m3",
        "revision": "5617a9f61b028005a4858fdac845db406aefb181",
        "dimensions": 1024,
        "max_length": 8192,
        "l2_normalized": True,
    }
    assert evidence["retrieval_timeout_seconds"] == 60
    assert evidence["lease_seconds"] == 720
    assert evidence["end_to_end_timeout_seconds"] == 600
    # M13 T18: these are the GPU query service's own rerank caps, now read from
    # its settings (they were literals); the backend's 20/3 cycle is recorded
    # in ``retrieval_cycle``.
    assert (evidence["max_new_tokens"], evidence["rerank_candidates"], evidence["rerank_keep"]) == (8000, 50, 5)
    monkeypatch.setenv("RAG_QUERY_RERANK_TOP_K_IN", "30")
    monkeypatch.setenv("RAG_QUERY_RERANK_TOP_K_OUT", "4")
    moved = jobs.native_library_runtime_policy_evidence()["local_query"]
    assert (moved["rerank_candidates"], moved["rerank_keep"]) == (30, 4)
    assert "private-query" not in repr(evidence)


def test_native_runtime_policy_evidence_preserves_the_legacy_shape_when_local_query_is_disabled(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_DIVERSITY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_REWRITE_ENABLED", "false")

    assert "local_query" not in jobs.native_library_runtime_policy_evidence()


def test_native_runtime_policy_evidence_binds_the_bare_question_rerank_construction(monkeypatch) -> None:
    """M9.7: an enabled reranker's receipt names how its query is built.

    Raw reranker scores depend on the query text, so a frozen evaluation
    receipt must change when the construction changes; the evaluation
    entrypoint refuses a rerank section without it.
    """
    import scr.integrations.raven_job_service as jobs
    from scr.stores.library.evaluation_entrypoint import _normalize_runtime_policy

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS", "20")
    monkeypatch.delenv("RAVEN_LIBRARY_RERANK_CALIBRATION_ENABLED", raising=False)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_DIVERSITY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_REWRITE_ENABLED", "false")

    policy = jobs.native_library_runtime_policy_evidence()

    assert policy["rerank"] == {
        "enabled": True, "timeout_seconds": 20.0, "query_construction": "bare-question-v1",
    }
    assert jobs.RERANK_QUERY_CONSTRUCTION == "bare-question-v1"
    assert _normalize_runtime_policy(policy)["rerank"]["query_construction"] == "bare-question-v1"
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "false")
    assert jobs.native_library_runtime_policy_evidence()["rerank"] == {"enabled": False}


def test_native_library_refuses_to_compose_without_the_hybrid_gate(monkeypatch) -> None:
    """D1: hybrid-v1 is the only index profile; nothing opens without it."""
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=False)

    with pytest.raises(ValueError, match="serves only hybrid-v1"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert "search_kwargs" not in created and "store_kwargs" not in created

def test_native_library_hybrid_search_is_readiness_checked_and_owned_by_the_dispatcher(monkeypatch) -> None:
    import importlib
    import scr.integrations.raven_job_service as jobs
    import scr.integrations.library_access as library_access
    import scr.integrations.vision_context_policy as vision_policy
    import scr.stores.library.hybrid_qdrant as hybrid_qdrant_module
    import scr.stores.library.management as management_module
    import scr.stores.library.search_pipeline as search_pipeline_module

    hybrid_embedding_module = importlib.import_module("scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider")
    created: dict[str, object] = {}

    class HybridReadiness:
        def __init__(self, **_kwargs):
            created["readiness"] = self

        def check_ready(self):
            created["checked"] = True

        def close(self):
            created["readiness_closed"] = True

    class HybridSearch:
        def __init__(self, **_kwargs):
            created["hybrid"] = self

        def close(self):
            created["hybrid_closed"] = True

    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setattr(search_pipeline_module, "HybridLibraryPipelineReadiness", HybridReadiness)
    monkeypatch.setattr(search_pipeline_module, "HybridLibrarySearchPipeline", HybridSearch)
    monkeypatch.setattr(hybrid_qdrant_module, "LibraryHybridQdrantStore", lambda **_kwargs: object())
    monkeypatch.setattr(hybrid_embedding_module, "ModalBGEHybridEmbeddingProvider", lambda **_kwargs: object())
    monkeypatch.setattr(management_module, "LibraryManagementService", lambda _session_factory: object())
    monkeypatch.setattr(library_access, "RavenLibraryIdentityResolver", lambda _session_factory: object())
    monkeypatch.setattr(vision_policy, "isolated_medmo_vision_context_policy", lambda: object())

    assembler, resources, reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    assert reranker is None and created["checked"] is True and created["readiness_closed"] is True
    assert assembler._retrieval._search is created["hybrid"] and resources is created["hybrid"]
    resources.close()
    assert created["hybrid_closed"] is True

def test_native_library_hybrid_readiness_failure_closes_the_readiness_and_opens_no_search(monkeypatch) -> None:
    import importlib
    import scr.integrations.raven_job_service as jobs
    import scr.stores.library.search_pipeline as search_pipeline_module
    import scr.stores.library.hybrid_qdrant as hybrid_qdrant_module

    hybrid_embedding_module = importlib.import_module("scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider")
    closed: list[str] = []

    class FailingReadiness:
        def __init__(self, **_kwargs):
            pass

        def check_ready(self):
            raise RuntimeError("hybrid collections are not provisioned")

        def close(self):
            closed.append("readiness")

    class NoSearch:
        def __init__(self, **_kwargs):
            raise AssertionError("no search pipeline after a failed readiness")

    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setattr(search_pipeline_module, "HybridLibraryPipelineReadiness", FailingReadiness)
    monkeypatch.setattr(search_pipeline_module, "HybridLibrarySearchPipeline", NoSearch)
    monkeypatch.setattr(hybrid_qdrant_module, "LibraryHybridQdrantStore", lambda **_kwargs: object())
    monkeypatch.setattr(hybrid_embedding_module, "ModalBGEHybridEmbeddingProvider", lambda **_kwargs: object())

    with pytest.raises(RuntimeError, match="not provisioned"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert closed == ["readiness"]

def _patch_composition(monkeypatch, *, created: dict[str, object], hybrid: bool) -> None:
    """Replace every store, transport and provider ``compose_native_library_context`` opens."""
    import importlib
    import scr.integrations.library_access as library_access
    import scr.integrations.vision_context_policy as vision_policy
    import scr.stores.library.hybrid_qdrant as hybrid_qdrant_module
    import scr.stores.library.management as management_module
    import scr.stores.library.neighbors as neighbors_module
    import scr.stores.library.search_pipeline as search_pipeline_module

    hybrid_embedding_module = importlib.import_module("scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider")
    reranker_module = importlib.import_module("scr.stores.rerankers.providers.modal_bge_reranker")

    class Search:
        def __init__(self, **kwargs):
            created.setdefault("search_kwargs", []).append(kwargs)
        def check_ready(self): pass
        def close(self): pass

    class FakeNeighbors:
        def __init__(self, **kwargs):
            created["neighbor_kwargs"] = kwargs

    class FakeReranker:
        def __init__(self, **kwargs):
            created["reranker_kwargs"] = kwargs
        def validate_configuration(self): pass
        def close(self): pass

    created["hybrid_store"] = object()
    monkeypatch.setenv("RAG_LIBRARY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    # hybrid-v1 is the only profile (D1): ``hybrid=False`` proves the refusal.
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true" if hybrid else "false")
    monkeypatch.setattr(search_pipeline_module, "HybridLibraryPipelineReadiness", Search)
    monkeypatch.setattr(search_pipeline_module, "HybridLibrarySearchPipeline", Search)
    # The readiness check opens its own store; the search and neighbours share the second.
    import itertools
    hybrid_stores = itertools.cycle((object(), created["hybrid_store"]))

    def hybrid_store(**kwargs):
        created.setdefault("store_kwargs", []).append(kwargs)
        return next(hybrid_stores)

    monkeypatch.setattr(hybrid_qdrant_module, "LibraryHybridQdrantStore", hybrid_store)
    monkeypatch.setattr(hybrid_embedding_module, "ModalBGEHybridEmbeddingProvider", lambda **_kwargs: object())
    monkeypatch.setattr(reranker_module, "ModalBGEReranker", FakeReranker)
    monkeypatch.setattr(management_module, "LibraryManagementService", lambda _session_factory: object())
    monkeypatch.setattr(library_access, "RavenLibraryIdentityResolver", lambda _session_factory: object())
    monkeypatch.setattr(vision_policy, "isolated_medmo_vision_context_policy", lambda: object())
    monkeypatch.setattr(neighbors_module, "LibraryManifestNeighbors", FakeNeighbors)


def test_native_library_hybrid_neighbors_read_the_same_hybrid_store_as_the_search(monkeypatch) -> None:
    """M13 T18 (intended change): hybrid neighbours used to refuse startup
    ("not implemented"); they are now a filtered read of the hybrid store the
    search itself reads, merged into each kept source."""
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    for name in ("RAVEN_LIBRARY_RERANK_CANDIDATES", "RAVEN_LIBRARY_RERANK_KEEP", "RAVEN_LIBRARY_NEIGHBOR_SEEDS",
                 "RAVEN_LIBRARY_NEIGHBORS_ENABLED", "RAVEN_LIBRARY_NEIGHBOR_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)

    assembler, _search, reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    assert reranker is not None
    hybrid_search_kwargs = created["search_kwargs"][-1]
    assert hybrid_search_kwargs["qdrant"] is created["hybrid_store"]
    assert created["neighbor_kwargs"] == {"hybrid_qdrant": created["hybrid_store"], "deadline_seconds": 15.0, "batched": False}
    # D3: both stores take the one typed settings object read at this edge.
    first, second = created["store_kwargs"][:2]
    assert first["settings"] is second["settings"] and second["settings"].live_hnsw_ef == 128
    post_processor = assembler._retrieval._post_processor
    assert post_processor._neighbors is not None
    assert (post_processor._policy.rerank_candidates, post_processor._policy.rerank_keep,
            post_processor._policy.neighbor_seeds, post_processor._policy.neighbors_per_seed) == (20, 8, 8, 2)
    # Only the reranker is reserved from the 120-second envelope, so the
    # reviewed 90-second query embedding still fits.
    assert assembler._policy.search_deadline_seconds == 100.0
    assert assembler._policy.max_sources == 8
    assert assembler._policy.search_limit >= 20
    assert assembler._policy.per_version_limit == 20


def test_native_library_retired_neighbor_gate_refuses_before_any_store_opens(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256", "a" * 64)

    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEIGHBORS_ENABLED is retired"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert "search_kwargs" not in created
    with pytest.raises(ValueError, match="retired"):
        jobs.native_library_runtime_policy_evidence()
    # ``false`` (as the older overlays still say) keeps its meaning: nothing.
    # The retired gate's digest, however, is never silently ignored (T18 review).
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "false")
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256 is retired") as failure:
        jobs._library_post_processing_policy()
    assert "a" * 64 not in str(failure.value)
    monkeypatch.delenv("RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256")
    assert jobs._library_post_processing_policy().neighbor_seeds == 8


@pytest.mark.parametrize("digest", ["a" * 64, "not-a-digest"])
def test_native_library_retired_neighbor_digest_alone_refuses_before_any_store_opens(monkeypatch, digest) -> None:
    """T18 review: a leftover ``RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256`` is
    read by nothing, so it refuses loudly instead of pinning nothing."""
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.delenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", raising=False)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256", digest)

    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256 is retired"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert "search_kwargs" not in created
    with pytest.raises(ValueError, match="RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256 is retired"):
        jobs.native_library_runtime_policy_evidence()
    # Blank is unset.
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256", "   ")
    assert jobs._library_post_processing_policy().neighbor_seeds == 8


@pytest.mark.parametrize(
    "name, value",
    [
        ("RAVEN_LIBRARY_RERANK_CANDIDATES", "0"),
        ("RAVEN_LIBRARY_RERANK_CANDIDATES", "51"),
        # T18 review: above the per-version search cap (20), never filled.
        ("RAVEN_LIBRARY_RERANK_CANDIDATES", "21"),
        ("RAVEN_LIBRARY_RERANK_CANDIDATES", "twenty"),
        ("RAVEN_LIBRARY_RERANK_KEEP", "21"),
        # Seeds are bounded by the resolved keep (8 by default, Harness² k8).
        ("RAVEN_LIBRARY_NEIGHBOR_SEEDS", "9"),
    ],
)
def test_native_library_invalid_retrieval_cycle_refuses_before_any_store_opens(monkeypatch, name, value) -> None:
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=name):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert "search_kwargs" not in created


def test_native_library_retrieval_cycle_is_configurable_and_zero_seeds_turn_the_merge_off(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_CANDIDATES", "12")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_KEEP", "4")
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBOR_SEEDS", "0")

    assembler, _search, _reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    post_processor = assembler._retrieval._post_processor
    assert post_processor._neighbors is None
    assert "neighbor_kwargs" not in created
    assert (post_processor._policy.rerank_candidates, post_processor._policy.rerank_keep,
            post_processor._policy.neighbor_seeds) == (12, 4, 0)
    assert assembler._policy.max_sources == 4
    # One selected version may fill the reranker window.
    assert assembler._policy.per_version_limit == 12
    evidence = jobs.native_library_runtime_policy_evidence()
    assert evidence["retrieval_cycle"] == {
        "candidates": 12, "keep": 4, "neighbor_seeds": 0, "neighbors_per_seed": 2, "min_relevance": 0.1,
        "near_duplicate_threshold": 0.8,
    }
    assert evidence["neighbors"] == {"enabled": False}
    # The relevance floor (2026-11-03) reaches the retrieval policy as the setting's version.
    assert assembler._policy.min_reranker_relevance == 0.1
    assert assembler._policy.reranker_calibration_version == "setting-min-relevance-v1"


def test_native_library_relevance_floor_is_a_setting_and_zero_turns_it_off(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_MIN_RERANK_RELEVANCE", "0.25")
    assembler, _search, _reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )
    assert assembler._policy.min_reranker_relevance == 0.25

    monkeypatch.setenv("RAVEN_LIBRARY_MIN_RERANK_RELEVANCE", "0")
    assembler, _search, _reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )
    assert assembler._policy.min_reranker_relevance is None
    assert assembler._policy.reranker_calibration_version is None


def test_native_library_rerank_window_cannot_exceed_the_local_query_window(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.setattr(jobs, "_require_local_query_hybrid_parity_receipt", lambda: None)
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "http://gateway.invalid")
    monkeypatch.setenv("RAVEN_LIBRARY_SEARCH_EMBEDDING_TIMEOUT_SECONDS", "20")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    monkeypatch.setenv("RAG_QUERY_RERANK_TOP_K_IN", "10")
    monkeypatch.setenv("RAG_QUERY_RERANK_TOP_K_OUT", "5")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_CANDIDATES", "11")

    with pytest.raises(ValueError, match="must not exceed the local query rerank window"):
        jobs.compose_native_library_context(
            session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
        )
    assert "search_kwargs" not in created


def test_native_runtime_policy_evidence_records_the_resolved_retrieval_cycle(monkeypatch) -> None:
    """M13 T18: the receipt states the real cycle (20/5/5/2 by default) and the
    merged-neighbour context policy, never literals."""
    import scr.integrations.raven_job_service as jobs
    from scr.stores.library.evaluation_entrypoint import _normalize_runtime_policy

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "false")
    monkeypatch.setenv("RAVEN_LIBRARY_HYBRID_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_ENABLED", "true")
    for name in ("RAVEN_LIBRARY_RERANK_CANDIDATES", "RAVEN_LIBRARY_RERANK_KEEP", "RAVEN_LIBRARY_NEIGHBOR_SEEDS",
                 "RAVEN_LIBRARY_NEIGHBORS_ENABLED", "RAVEN_LIBRARY_NEIGHBOR_TIMEOUT_SECONDS"):
        monkeypatch.delenv(name, raising=False)

    monkeypatch.delenv("RAVEN_LIBRARY_MIN_RERANK_RELEVANCE", raising=False)
    policy = jobs.native_library_runtime_policy_evidence()

    assert policy["retrieval_cycle"] == {
        "candidates": 20, "keep": 8, "neighbor_seeds": 8, "neighbors_per_seed": 2, "min_relevance": 0.1,
        "near_duplicate_threshold": 0.8,
    }
    assert policy["neighbors"] == {"enabled": True, "timeout_seconds": 15.0, "context": "merged-into-source-v1"}
    assert _normalize_runtime_policy(policy)["retrieval_cycle"] == policy["retrieval_cycle"]
    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_CANDIDATES", "12")
    assert jobs.native_library_runtime_policy_evidence()["retrieval_cycle"]["candidates"] == 12


def test_native_library_rerank_timeout_is_rejected_before_worker_starts(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS", "61")
    with pytest.raises(ValueError, match="must not exceed 60"):
        jobs._library_rerank_timeout_seconds()


def test_native_library_neighbor_merge_is_on_by_default_and_needs_no_evaluation_artifact(monkeypatch) -> None:
    """M13 T18 (intended change): neighbours were default-off and gated by a
    frozen evaluation hash while they were separate sources.  Merged into each
    kept source they are the user's decided default; NEIGHBOR_SEEDS=0 is off."""
    import scr.integrations.raven_job_service as jobs

    for name in ("RAVEN_LIBRARY_NEIGHBORS_ENABLED", "RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256",
                 "RAVEN_LIBRARY_NEIGHBOR_SEEDS", "RAVEN_LIBRARY_RERANK_KEEP", "RAVEN_LIBRARY_RERANK_CANDIDATES"):
        monkeypatch.delenv(name, raising=False)
    policy = jobs._library_post_processing_policy()
    assert jobs._library_neighbor_merge_enabled(policy)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBOR_SEEDS", "0")
    assert not jobs._library_neighbor_merge_enabled(jobs._library_post_processing_policy())
    assert not hasattr(jobs, "_library_neighbors_evaluation_hash")


def test_native_library_page_diversity_is_default_off_and_requires_frozen_development_evidence(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    monkeypatch.delenv("RAVEN_LIBRARY_DIVERSITY_ENABLED", raising=False)
    assert jobs._library_diversity_evaluation_hash() is None

    monkeypatch.setenv("RAVEN_LIBRARY_DIVERSITY_ENABLED", "true")
    with pytest.raises(ValueError, match="frozen SHA-256"):
        jobs._library_diversity_evaluation_hash()
    monkeypatch.setenv("RAVEN_LIBRARY_DIVERSITY_EVALUATION_SHA256", "d" * 64)
    assert jobs._library_diversity_evaluation_hash() == "d" * 64


def test_native_library_neighbors_reuse_the_selected_qdrant_store_outside_the_vector_budget(monkeypatch) -> None:
    """M13 T18 (intended change): the neighbour read is no longer reserved
    from the vector envelope (it ran 120 - 15 = 105 s); it runs after the
    search under its own bound, inside the search lease."""
    import scr.integrations.raven_job_service as jobs

    created: dict[str, object] = {}
    _patch_composition(monkeypatch, created=created, hybrid=True)
    monkeypatch.delenv("RAVEN_LIBRARY_NEIGHBORS_ENABLED", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_NEIGHBOR_SEEDS", raising=False)
    monkeypatch.delenv("RAVEN_LIBRARY_RERANK_ENABLED", raising=False)
    monkeypatch.setenv("RAVEN_LIBRARY_NEIGHBOR_TIMEOUT_SECONDS", "15")

    assembler, _search, reranker = jobs.compose_native_library_context(
        session_factory=object(), service_auth_settings=object(), expected_site="raven.localhost"
    )

    assert reranker is None
    assert created["search_kwargs"][-1]["qdrant"] is created["hybrid_store"]
    assert created["neighbor_kwargs"] == {"hybrid_qdrant": created["hybrid_store"], "deadline_seconds": 15.0, "batched": False}
    assert assembler._policy.search_deadline_seconds == 120.0
    assert assembler._retrieval._post_processor._neighbors is not None
    # No reranker: the vector order is kept, but the student still sees the
    # default keep (5).
    assert assembler._policy.max_sources == 8
    assert assembler._policy.per_version_limit == 8

def test_native_runner_closes_the_dedicated_reranker_client() -> None:
    import scr.integrations.raven_job_service as jobs

    closed: list[str] = []

    class AsyncResource:
        def __init__(self, name):
            self.name = name

        async def close(self):
            closed.append(self.name)

    class SyncResource:
        def __init__(self, name):
            self.name = name

        def close(self):
            closed.append(self.name)

    asyncio.run(jobs._close_native_runner_resources(
        delivery=AsyncResource("delivery"),
        stream_store=AsyncResource("stream"),
        library_context_assembler=SyncResource("assembler"),
        library_search_pipeline=SyncResource("search"),
        library_reranker=SyncResource("reranker"),
        ports=SyncResource("ports"),
        llm=AsyncResource("llm"),
        leases=AsyncResource("leases"),
    ))
    assert closed == ["delivery", "stream", "assembler", "search", "reranker", "ports", "llm", "leases"]


def test_native_library_actor_resolver_rechecks_site_owner_and_course_grant() -> None:
    import scr.integrations.raven_job_service as jobs
    from scr.stores.library.contracts import LibraryAccessDenied, LibraryActor

    class Identity:
        def resolve(self, *, owner_user_id):
            assert owner_user_id == "student-a"
            return LibraryActor(owner_user_id, frozenset(), frozenset({"course/a"}))

    resolver = jobs._NativeLibraryActorResolver(identity_resolver=Identity(), expected_site="raven.localhost")
    assert resolver.resolve_native_actor(
        owner_user_id="student-a", site="raven.localhost", channel_id="thread-a", course_ref="course/a"
    ).owner_user_id == "student-a"
    with pytest.raises(LibraryAccessDenied):
        resolver.resolve_native_actor(
            owner_user_id="student-a", site="other.site", channel_id="thread-a", course_ref="course/a"
        )
    with pytest.raises(LibraryAccessDenied):
        resolver.resolve_native_actor(
            owner_user_id="student-a", site="raven.localhost", channel_id="thread-a", course_ref="course/b"
        )


def test_selected_library_deadline_uses_immutable_acceptance_not_retry_fields() -> None:
    """A later retry marker cannot manufacture another selected-library window."""

    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    accepted = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
    job = SimpleNamespace(
        rag_library_selection_json="{}",
        accepted_at=accepted,
        first_pre_dispatch_at=accepted + timedelta(hours=4),
        attempts=9,
    )
    assert jobs._native_library_accepted_deadline(job) == accepted + timedelta(seconds=600)
    assert jobs._native_library_remaining_seconds(job, now=accepted + timedelta(seconds=601)) < 0


def test_selected_library_deadline_exhaustion_stops_claim_before_native_handler() -> None:
    """An aged selected-library queue row cannot reach history or MedMo."""

    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_job_service as jobs

    accepted = datetime.now(UTC) - timedelta(seconds=601)
    job = SimpleNamespace(
        id=uuid4(), owner_user_id="student-a", lease_fence=7, chat_id=None,
        site="raven.localhost", channel_id="thread-a", question_message_id="question-a",
        source_revision=1, reply_message_id=None, rag_library_selection_json="{}", accepted_at=accepted,
    )
    handled: list[object] = []
    calls: list[tuple[str, dict[str, object]]] = []
    previews: list[tuple[str, str | None]] = []
    dispatcher = jobs.RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=jobs.RavenJobRuntimeSettings(max_pre_dispatch_elapsed_seconds=120),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda item: handled.append(item),
        native_only=True,
    )

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        assert method == "fail_native_library_pre_dispatch_if_deadline_exhausted"
        return True

    dispatcher._repo_call = repo_call
    dispatcher._schedule_job_preview = (
        lambda _job, event_type, *, state=None, **_kwargs: previews.append((event_type, state))
    )
    asyncio.run(dispatcher._run_claimed_generation(job))

    assert handled == []
    assert calls == [
        (
            "fail_native_library_pre_dispatch_if_deadline_exhausted",
            {"job_id": job.id, "lease_fence": 7, "accepted_deadline": accepted + timedelta(seconds=600)},
        )
    ]
    assert previews == [("failed", "failed")]


def test_local_query_profile_deadline_covers_native_image_only_or_empty_selection(monkeypatch) -> None:
    """The explicit local profile cannot leave image/no-source jobs unbounded."""

    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", "1")
    accepted = datetime(2026, 10, 3, 12, 0, tzinfo=UTC)
    job = SimpleNamespace(rag_library_selection_json=None, accepted_at=accepted)
    assert jobs._native_library_accepted_deadline(job) == accepted + timedelta(seconds=600)
    assert jobs._native_library_remaining_seconds(job, now=accepted + timedelta(seconds=601)) < 0


def test_native_library_local_hybrid_rejects_nonidentical_dense_receipt(monkeypatch, tmp_path) -> None:
    """Backend and query service share the exact dense/sparse parity gate."""

    import hashlib
    import json
    import scr.integrations.raven_job_service as jobs

    receipt = {
        "format_version": 1,
        "profile": "bge-m3-hybrid-v1",
        "embedding": {
            "repository": "BAAI/bge-m3",
            "revision": "5617a9f61b028005a4858fdac845db406aefb181",
            "dimensions": 1024,
            "max_length": 8192,
            "l2_normalized": True,
        },
        "parity": {
            "dense_cosine": 1.0 - 1e-9,
            "dense_max_abs_difference": 1e-9,
            "sparse_token_ids_exact": True,
            "sparse_values_exact": True,
            "flag_embedding_version": "1.4.2",
            "normalize_embeddings": True,
            "probe_count": 1,
        },
        "measured_at": "2026-10-03T12:00:00Z",
    }
    path = tmp_path / "nonidentical.json"
    path.write_text(json.dumps(receipt), encoding="utf-8")
    digest = hashlib.sha256(
        json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_RECEIPT_PATH", str(path))
    monkeypatch.setenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256", digest)

    with pytest.raises(ValueError, match="parity receipt"):
        jobs._require_local_query_hybrid_parity_receipt()


def _native_acceptance_fixture(monkeypatch, store_factory):
    """A native acceptance service with every port injected and no backoff wait."""

    from datetime import UTC, datetime
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="question-a", content="Synthetic verified question", message_created_at=now, role="user",
        source_key="a" * 64, source_revision=1,
    )
    sleeps: list[float] = []

    async def no_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(jobs.anyio, "sleep", no_sleep)
    service = jobs.RavenJobService(
        session_factory=lambda: None, adapter=SimpleNamespace(site="raven.localhost"),
        global_queue_limit=8, owner_queue_limit=4, native_acceptor_factory=store_factory,
        native_state_store_factory=lambda: SimpleNamespace(ensure_state=lambda **_kwargs: None),
    )
    return jobs, service, source, sleeps


def test_native_acceptance_maps_a_full_queue_to_the_route_mappable_error(monkeypatch) -> None:
    """``JobQueueFull`` on the native path is ``RavenJobQueueFull`` (route: 503
    ``job_queue_full``), never an unmapped 500 -- after a bounded number of
    attempts, because a queue that is genuinely full stays full."""

    import asyncio

    from scr.DB.crud.jobs import JobQueueFull

    attempts: list[int] = []

    class FullStore:
        def accept_native_answer(self, **_kwargs):
            attempts.append(1)
            raise JobQueueFull("student rag chat queue is full")

    jobs, service, source, sleeps = _native_acceptance_fixture(monkeypatch, FullStore)
    with pytest.raises(jobs.RavenJobQueueFull) as raised:
        asyncio.run(service.accept_verified_raven_source(source))
    assert isinstance(raised.value.__cause__, JobQueueFull)
    assert len(attempts) == len(jobs._NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS) + 1
    assert len(sleeps) == len(jobs._NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS)
    assert sum(sleeps) <= 1.5 * sum(jobs._NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS)


def test_a_busy_quota_lock_coalesces_an_identical_submission_onto_the_winners_job(monkeypatch) -> None:
    """A racer that finds the zero-wait advisory lock held retries and then
    reaches the idempotent replay path: it gets the same job, not an error."""

    import asyncio
    from types import SimpleNamespace

    from scr.DB.crud.jobs import JobQueueFull

    attempts: list[int] = []

    class BusyThenReplayStore:
        def accept_native_answer(self, **kwargs):
            attempts.append(1)
            if len(attempts) < 3:
                raise JobQueueFull("rag chat queue is busy")
            return SimpleNamespace(id=kwargs["job_id"], state="pending", raven_reply_message_id=None)

    jobs, service, source, sleeps = _native_acceptance_fixture(monkeypatch, BusyThenReplayStore)
    accepted = asyncio.run(service.accept_verified_raven_source(source))
    from scr.integrations.raven_job_contract import deterministic_job_id

    assert accepted.job_id == deterministic_job_id("raven.localhost", "thread-a", "question-a", 1)
    assert len(attempts) == 3 and len(sleeps) == 2


def test_other_native_acceptance_failures_are_not_retried(monkeypatch) -> None:
    import asyncio

    attempts: list[int] = []

    class BrokenStore:
        def accept_native_answer(self, **_kwargs):
            attempts.append(1)
            raise RuntimeError("synthetic database outage")

    _jobs, service, source, sleeps = _native_acceptance_fixture(monkeypatch, BrokenStore)
    with pytest.raises(RuntimeError, match="synthetic database outage"):
        asyncio.run(service.accept_verified_raven_source(source))
    assert attempts == [1] and sleeps == []


def _record(content: str, role: str = "user"):
    return SimpleNamespace(content=content, role=role)


def test_a_summary_is_due_only_when_the_prompt_budget_or_the_history_page_requires_it() -> None:
    from scr.integrations.raven_job_service import NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES, native_summary_compaction_needed

    short = [_record("What is heart failure?"), _record("A short answer.", "assistant")]
    assert native_summary_compaction_needed(short, memory_token_budget=6_000, history_limit=20) is False
    # Tokens: more than half the memory budget (conservative UTF-8 count).
    arabic = [_record("ما هو قصور القلب؟ " * 40), _record("إجابة طويلة. " * 60, "assistant")]
    total = sum(len(item.content.encode("utf-8")) for item in arabic)
    assert native_summary_compaction_needed(arabic, memory_token_budget=2 * total + 2, history_limit=20) is False
    assert native_summary_compaction_needed(arabic, memory_token_budget=2 * total - 2, history_limit=20) is True
    # Messages: before the bounded history page can overflow.
    limit = 20
    page = [_record("q"), _record("a", "assistant")] * ((limit - NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES) // 2)
    assert native_summary_compaction_needed(page[:-1], memory_token_budget=6_000, history_limit=limit) is False
    assert native_summary_compaction_needed(page, memory_token_budget=6_000, history_limit=limit) is True
    for bad in ({"memory_token_budget": 0, "history_limit": 20}, {"memory_token_budget": 10, "history_limit": True}):
        with pytest.raises(ValueError):
            native_summary_compaction_needed(short, **bad)


class _Readiness:
    def __init__(self, *states: str) -> None:
        self.states = list(states)
        self.calls = 0
        self.require_verified: list[bool] = []

    async def state(self, *, require_verified: bool = False) -> str:
        """Play ``ModelGatewayReadiness.state``.

        ``ready-unproven`` is a 200 that does not prove the upstream serving
        (``is_verified_ready`` false): ``ready`` to a plain caller and
        ``starting`` to one that demands proof, as the real client maps it.
        """
        self.calls += 1
        self.require_verified.append(require_verified)
        state = self.states.pop(0) if self.states else "ready"
        if state == "ready-unproven":
            return "starting" if require_verified else "ready"
        return state


def _queue_settings(max_wait: float = 480.0) -> RavenJobRuntimeSettings:
    return RavenJobRuntimeSettings(queue_wait=AnswerQueueWaitSettings(max_wait_seconds=max_wait, poll_seconds=5.0))


def _cold_dispatcher(readiness, *, budget: float = 480.0):
    from scr.DB.crud.jobs import PreDispatchRescheduleResult

    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=_queue_settings(budget),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
        model_readiness=readiness,
    )
    calls: list[tuple[str, dict]] = []
    previews: list[tuple[str, str | None]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))
        return PreDispatchRescheduleResult.REQUEUED

    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    dispatcher._schedule_job_preview = lambda job, event, **kwargs: previews.append((event, kwargs.get("state")))  # type: ignore[method-assign]
    return dispatcher, calls, previews


def _cold_job(*, kind: str = "answer", waited_seconds: float = 10.0, naive: bool = False):
    from datetime import UTC, datetime, timedelta

    first = datetime.now(UTC) - timedelta(seconds=waited_seconds)
    stored = first.replace(tzinfo=None) if naive else first
    return SimpleNamespace(
        id=uuid4(), kind=kind, lease_fence=3, owner_user_id="student-a",
        accepted_at=stored, first_pre_dispatch_at=stored,
    )


def test_a_cold_model_reschedules_the_answer_without_counting_a_rejection_and_announces_once() -> None:
    readiness = _Readiness("starting", "starting")
    dispatcher, calls, previews = _cold_dispatcher(readiness)
    job = _cold_job(naive=True)  # MariaDB DATETIME is zone-less UTC

    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert [method for method, _ in calls] == ["reschedule_pre_dispatch", "reschedule_pre_dispatch"]
    for _, kwargs in calls:
        assert kwargs["failure_kind"] == "model_cold_start"
        assert kwargs["counts_as_provider_rejection"] is False
        # The doubling backoff, from the time already spent since the first
        # claim (10 s here), capped at 30 s.
        assert kwargs["delay_seconds"] == pytest.approx(10.0, abs=0.5)
    assert previews == [("snapshot", "starting")]


@pytest.mark.parametrize("state", ["ready", "unknown", "unavailable"])
def test_any_answer_but_starting_proceeds_immediately(state) -> None:
    dispatcher, calls, previews = _cold_dispatcher(_Readiness(state))
    assert asyncio.run(dispatcher._defer_for_cold_model(_cold_job())) is False
    assert calls == [] and previews == []


def test_past_the_queue_deadline_a_starting_model_fails_the_answer_with_the_usual_notice() -> None:
    """One deadline, 480 s from acceptance: then the existing student-facing failure."""
    from scr.integrations.raven_job_contract import FAILURE_NOTICE_GENERAL, failure_notice_text

    dispatcher, calls, previews = _cold_dispatcher(_Readiness("starting"))
    job = _cold_job(waited_seconds=481.0)
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert calls == [("fail_pre_dispatch", {"job_id": job.id, "lease_fence": 3, "failure_kind": "model_cold_start"})]
    assert previews == [("failed", "failed")]
    assert failure_notice_text("model_cold_start") == failure_notice_text("model_capacity") == FAILURE_NOTICE_GENERAL


def test_the_deadline_is_measured_from_acceptance_not_from_the_first_claim() -> None:
    from datetime import UTC, datetime, timedelta

    dispatcher, calls, _ = _cold_dispatcher(_Readiness("starting"))
    job = _cold_job(waited_seconds=5.0)  # claimed only 5 s ago ...
    job.accepted_at = datetime.now(UTC) - timedelta(seconds=490)  # ... but accepted 490 s ago
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert [method for method, _ in calls] == ["fail_pre_dispatch"]


@pytest.mark.parametrize(("kind", "budget", "readiness"), [
    ("title", 480.0, True), ("summary", 480.0, True), ("answer", 0.0, True), ("answer", 480.0, False),
])
def test_only_answers_with_a_probe_and_a_budget_ever_wait(kind, budget, readiness) -> None:
    probe = _Readiness("starting")
    dispatcher, calls, _ = _cold_dispatcher(probe if readiness else None, budget=budget)
    assert asyncio.run(dispatcher._defer_for_cold_model(_cold_job(kind=kind))) is False
    assert probe.calls == 0 and calls == []


def test_a_deferred_claim_holds_no_owner_slot_and_never_reaches_the_handler() -> None:
    readiness = _Readiness("starting")
    handled: list[object] = []
    dispatcher, calls, _ = _cold_dispatcher(readiness)

    async def handler(job):
        handled.append(job)

    dispatcher._native_generation_handler = handler  # type: ignore[assignment]

    async def repo_call(method: str, **kwargs):
        from scr.DB.crud.jobs import PreDispatchRescheduleResult

        calls.append((method, kwargs))
        if method.startswith("fail_"):
            return False
        return PreDispatchRescheduleResult.REQUEUED

    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    job = _cold_job()
    job.rag_library_selection_json = None
    job.chat_id = None
    asyncio.run(dispatcher._run_claimed_generation_in_span(job))
    assert handled == []
    assert dispatcher._active_owners == set()
    assert [method for method, _ in calls] == ["fail_pre_dispatch_if_budget_exhausted", "reschedule_pre_dispatch"]


def test_runtime_settings_refuse_a_queue_wait_that_would_eat_the_pre_dispatch_budget(monkeypatch) -> None:
    monkeypatch.setenv("RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS", "500")
    monkeypatch.setenv("RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS", "480")
    with pytest.raises(ValueError, match="RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS"):
        RavenJobRuntimeSettings.from_environment()
    monkeypatch.delenv("RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS")
    monkeypatch.delenv("RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS")
    active = RavenJobRuntimeSettings.from_environment()
    assert active.queue_wait == AnswerQueueWaitSettings()
    assert active.queue_wait.max_wait_seconds == 480.0
    # The pre-dispatch budget outlasts the queue deadline, so it never cuts it short.
    assert active.max_pre_dispatch_elapsed_seconds >= active.queue_wait.max_wait_seconds + 60


def test_a_retired_cold_start_setting_is_ignored_with_a_warning(monkeypatch, caplog) -> None:
    monkeypatch.setenv("RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS", "360")
    with caplog.at_level("WARNING", logger="raven.job_service"):
        active = RavenJobRuntimeSettings.from_environment()
    assert active.queue_wait.max_wait_seconds == 480.0
    assert "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS" in caplog.text


def test_a_job_that_waited_proceeds_only_on_a_verified_ready() -> None:
    """After one cold wait, an unproven 200 keeps the job waiting (M13 T4)."""
    readiness = _Readiness("starting", "ready-unproven", "ready")
    dispatcher, calls, previews = _cold_dispatcher(readiness)
    job = _cold_job()

    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True   # starting
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True   # an unproven 200: still waiting
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is False  # verified ready
    # The first claim asks the ordinary question; every later one demands proof.
    assert readiness.require_verified == [False, True, True]
    assert [kwargs["failure_kind"] for _, kwargs in calls] == ["model_cold_start"] * 2
    assert all(kwargs["counts_as_provider_rejection"] is False for _, kwargs in calls)
    assert previews == [("snapshot", "starting")]


@pytest.mark.parametrize("state", ["unknown", "unavailable"])
def test_a_job_that_waited_proceeds_at_once_when_waiting_cannot_help(state) -> None:
    """Gateway unreachable or circuit open after a wait: the old failure path, not 360 s more."""
    readiness = _Readiness("starting", state)
    dispatcher, calls, _ = _cold_dispatcher(readiness)
    job = _cold_job()

    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is False
    assert readiness.require_verified == [False, True]
    assert len(calls) == 1


def test_a_job_that_waited_on_another_dispatcher_still_demands_proof() -> None:
    """"Has waited" is the durable failure_kind, not only this process's memory."""
    readiness = _Readiness("ready-unproven")
    dispatcher, calls, _ = _cold_dispatcher(readiness)  # a fresh process: nothing in memory
    job = _cold_job()
    job.failure_kind = "model_cold_start"

    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert readiness.require_verified == [True]
    assert [kwargs["failure_kind"] for _, kwargs in calls] == ["model_cold_start"]

    # A capacity wait is a wait too.
    busy = _Readiness("ready-unproven")
    third, third_calls, _ = _cold_dispatcher(busy)
    waited_busy = _cold_job()
    waited_busy.failure_kind = "model_capacity"
    assert asyncio.run(third._defer_for_cold_model(waited_busy)) is True
    assert busy.require_verified == [True] and [method for method, _ in third_calls] == ["reschedule_pre_dispatch"]

    other = _Readiness("ready-unproven")
    fresh, fresh_calls, _ = _cold_dispatcher(other)
    unwaited = _cold_job()
    unwaited.failure_kind = "library_context_transient"
    assert asyncio.run(fresh._defer_for_cold_model(unwaited)) is False
    assert other.require_verified == [False] and fresh_calls == []


def test_a_job_that_waited_fails_once_the_deadline_is_spent() -> None:
    readiness = _Readiness("starting", "ready-unproven")
    dispatcher, calls, previews = _cold_dispatcher(readiness)
    job = _cold_job(waited_seconds=10.0)
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    from datetime import UTC, datetime, timedelta
    job.accepted_at = job.first_pre_dispatch_at = datetime.now(UTC) - timedelta(seconds=481.0)
    assert asyncio.run(dispatcher._defer_for_cold_model(job)) is True
    assert [method for method, _ in calls] == ["reschedule_pre_dispatch", "fail_pre_dispatch"]
    assert calls[-1][1]["failure_kind"] == "model_cold_start"
    assert previews == [("snapshot", "starting"), ("failed", "failed")]


def test_model_waits_have_no_count_cap_only_the_deadline() -> None:
    """The old cap of two cold-upstream requeues is gone (owner, 2026-11-01)."""
    import scr.integrations.raven_job_service as jobs

    assert not hasattr(jobs, "MAX_COLD_UPSTREAM_DEFERRALS")
    dispatcher, calls, _ = _cold_dispatcher(_Readiness())
    job = _cold_job(waited_seconds=200.0)
    results = [
        asyncio.run(dispatcher.wait_for_model(job, failure_kind=kind))
        for kind in ("model_cold_start", "model_capacity") * 5
    ]
    assert results == [True] * 10
    assert [method for method, _ in calls] == ["reschedule_pre_dispatch"] * 10
    assert [kwargs["failure_kind"] for _, kwargs in calls] == ["model_cold_start", "model_capacity"] * 5
    assert all(kwargs["counts_as_provider_rejection"] is False for _, kwargs in calls)
    # Backed off to the 30 s cap (the job has waited 200 s already).
    assert all(kwargs["delay_seconds"] == 30.0 for _, kwargs in calls)


def test_a_generation_refused_before_dispatch_waits_in_the_queue_and_fails_only_at_the_deadline() -> None:
    """The job is ``generating``: the requeue clears that, the deadline fails it terminal."""
    dispatcher, calls, previews = _cold_dispatcher(_Readiness())
    job = _cold_job(waited_seconds=30.0)
    assert asyncio.run(dispatcher.wait_for_model(job, failure_kind="model_capacity", generation_started=True)) is True
    assert [(method, kwargs["failure_kind"], kwargs["counts_as_provider_rejection"]) for method, kwargs in calls] == [
        ("reschedule_known_rejection", "model_capacity", False),
    ]
    late = _cold_job(waited_seconds=481.0)
    assert asyncio.run(dispatcher.wait_for_model(late, failure_kind="model_capacity", generation_started=True)) is True
    assert calls[-1] == (
        "fail_generation_terminal", {"job_id": late.id, "lease_fence": 3, "failure_kind": "model_capacity"},
    )
    assert ("failed", "failed") in previews


def _hybrid_gateway_error(status: int, *, marked: bool = False) -> BaseException:
    """The real hybrid client's error for one gateway answer of ``status``."""
    import json

    import httpx
    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider

    headers = {"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "2"} if marked else {}
    client = httpx.Client(transport=httpx.MockTransport(
        lambda request: httpx.Response(status, json={"error": "x"}, headers=headers, request=request)
    ))
    provider = ModalBGEHybridEmbeddingProvider(http_client=client)
    provider.gateway_url = "https://gateway.example"
    provider._gateway_request = lambda payload: (  # type: ignore[method-assign]
        json.dumps(payload, separators=(",", ":")).encode(), {"content-type": "application/json"}
    )
    try:
        provider.embed_texts_with_provenance(["question"], timeout_seconds=5)
    except Exception as error:  # noqa: BLE001 - the error is the subject
        return error
    finally:
        client.close()
    raise AssertionError("the gateway failure did not raise")


def _wrapped(cause: BaseException, *, suppress: bool = False):
    """Wrap ``cause`` the way ``retrieval_context`` does (``from None`` for rerank)."""
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable

    try:
        try:
            raise cause
        except BaseException:
            if suppress:
                raise LibraryRetrievalUnavailable("library reranker unavailable") from None
            raise LibraryRetrievalUnavailable("library retrieval is unavailable") from cause
    except LibraryRetrievalUnavailable as error:
        return error


def _wait_kind(error):
    import scr.integrations.raven_job_service as jobs

    return jobs._model_wait_kind_for_upstream_failure(error)


@pytest.mark.parametrize(("status", "marked"), [(502, False), (503, False), (503, True), (504, False)])
def test_a_gateway_502_503_504_from_the_real_embedding_client_is_a_cold_upstream(monkeypatch, status, marked) -> None:
    assert _wait_kind(_wrapped(_hybrid_gateway_error(status, marked=marked))) == "model_cold_start"


def test_a_marked_429_from_the_real_embedding_client_is_a_capacity_wait() -> None:
    assert _wait_kind(_wrapped(_hybrid_gateway_error(429, marked=True))) == "model_capacity"


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_other_gateway_statuses_keep_their_existing_path(monkeypatch, status) -> None:
    # An unmarked 429 is not a proof of refusal before dispatch.
    assert _wait_kind(_wrapped(_hybrid_gateway_error(status))) is None


def test_a_reranker_502_is_a_cold_upstream_even_behind_a_from_none_wrapper(monkeypatch) -> None:
    import httpx
    import scr.integrations.raven_job_service as jobs
    from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker

    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    signing = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    def failure(status: int, headers: dict[str, str] | None = None) -> BaseException:
        http = httpx.Client(transport=httpx.MockTransport(
            lambda _request: httpx.Response(status, json={}, headers=headers or {})
        ))
        try:
            ModalBGEReranker(http_client=http, service_auth_settings=signing).score("q", ["d"])
        except Exception as error:  # noqa: BLE001 - the error is the subject
            return error
        finally:
            http.close()
        raise AssertionError("the gateway failure did not raise")

    assert jobs._model_wait_kind_for_upstream_failure(_wrapped(failure(502), suppress=True)) == "model_cold_start"
    assert jobs._model_wait_kind_for_upstream_failure(_wrapped(failure(500), suppress=True)) is None
    marked = {"X-RAG-Dispatch-State": "not-dispatched", "Retry-After": "1"}
    assert jobs._model_wait_kind_for_upstream_failure(_wrapped(failure(429, marked), suppress=True)) == "model_capacity"
    assert jobs._model_wait_kind_for_upstream_failure(_wrapped(failure(429), suppress=True)) is None


def _is_cold(error) -> bool:
    return _wait_kind(error) == "model_cold_start"


def test_a_transport_failure_seen_by_this_process_is_never_a_cold_upstream() -> None:
    """The gateway turns an unreachable upstream into a 502; a ConnectError here is not that.

    It means this process could not reach the gateway itself, Qdrant or another
    service: the bounded transient path, not up to 360 s of cold-start wait.
    """
    import httpx
    import scr.integrations.raven_job_service as jobs
    from qdrant_client.http.exceptions import ResponseHandlingException

    assert _is_cold(_wrapped(httpx.ConnectError("refused"))) is False
    assert _is_cold(
        _wrapped(ResponseHandlingException(httpx.ConnectError("qdrant refused")))
    ) is False
    assert jobs._is_transient_library_transport_failure(_wrapped(httpx.ConnectError("refused"))) is True
    assert _is_cold(_wrapped(httpx.ReadTimeout("slow"))) is False
    assert _is_cold(_wrapped(ValueError("bad provenance"))) is False
    # An implicit context (an unrelated error raised while handling another)
    # is not followed: only ``__cause__`` and a suppressed ``from None``.
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable
    try:
        try:
            raise _hybrid_gateway_error(502)
        except Exception:
            raise LibraryRetrievalUnavailable("native library selection digest is invalid")
    except LibraryRetrievalUnavailable as error:
        assert _is_cold(error) is False


def _cold_upstream_world(
    monkeypatch, *, failures: int, readiness, waited_seconds: float = 10.0,
    error=lambda: _wrapped(_hybrid_gateway_error(502)), at_rerank: bool = False,
):
    """One answer job whose first ``failures`` retrievals fail with ``error()``.

    Each ``prepare`` is one paid query embedding; with ``at_rerank`` the
    failure comes after the embedding, from the rerank, so each failed
    retrieval cost an embedding *and* a rerank.
    """
    from datetime import UTC, datetime, timedelta

    import scr.integrations.raven_job_service as jobs
    from scr.DB.crud.jobs import PreDispatchRescheduleResult
    from scr.DB.schemas.native_library import NativeLibrarySelection
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.integrations.raven_native_source import VerifiedRavenSource
    from scr.stores.library.retrieval_context import (
        LibraryRetrievalUnavailable, LibrarySelection, PreparedNativeLibraryContext,
        RetrievalDecision, SourceGroundedPrompt,
    )

    now = datetime(2026, 10, 1, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="library-cold-upstream", content="question", message_created_at=now,
        role="user", source_key="c" * 64, source_revision=1,
    )
    selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
    prepared = PreparedNativeLibraryContext(
        decision=RetrievalDecision(LibrarySelection(selection.course_ref), (), "not_configured", False),
        prompt=SourceGroundedPrompt(
            messages=(("system", "source policy"), ("user", source.content)),
            sources=(), max_answer_tokens=2_000, language="en",
        ),
        no_context_answer=None, query=source.content,
    )

    class History:
        def history_through_source(self, **_kwargs):
            return (source,)

    class Lease:
        async def assert_held(self): return None
        async def release(self): return None

    class Leases:
        async def acquire(self, **_kwargs): return Lease()

    class Context:
        def preflight(self, **_kwargs):
            return True

        # One ``prepare`` is one query embedding, then one rerank: the paid
        # retrieval calls.
        embeddings = 0
        reranks = 0

        def prepare(self, **_kwargs):
            self.embeddings += 1
            if self.embeddings <= failures and not at_rerank:
                raise error()
            self.reranks += 1
            if self.embeddings <= failures:
                raise error()
            return prepared

    generated: list[object] = []

    async def generate(_llm, *, messages, **_kwargs):
        generated.append(messages)
        return ModelAnswer(text="one answer")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", generate)
    context = Context()
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(
            _leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6_000), _llm=object(),
            _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60, medmo_model="medmo-test"),
        ),
        history_provider=History(), native_store_factory=lambda: SimpleNamespace(),
        library_context_assembler=context,
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, facts=(),
    )
    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=_queue_settings(),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=handler,
        native_only=True,
        model_readiness=readiness,
    )
    handler.attach_preview_dispatcher(dispatcher)
    calls: list[tuple[str, dict]] = []
    persisted: list[dict] = []
    previews: list[tuple[str, str | None]] = []

    async def repo_call(method, **kwargs):
        calls.append((method, kwargs))
        if method in {"fail_pre_dispatch_if_budget_exhausted", "fail_native_library_pre_dispatch_if_deadline_exhausted"}:
            return False
        if method in {"reschedule_pre_dispatch", "reschedule_known_rejection"}:
            # Durable, like the row the next claim reads back.
            job.failure_kind = kwargs["failure_kind"]
            return PreDispatchRescheduleResult.REQUEUED
        return None

    async def native_call(method, **kwargs):
        if method == "fail_native_library_pre_dispatch_if_deadline_exhausted":
            return False
        if method == "reconcile_native_persisted_answer":
            return False
        if method == "persist_native_answer_if_fenced":
            persisted.append(kwargs)
            return None
        raise AssertionError(method)

    handler._repo_call = repo_call
    handler._native_call = native_call
    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    dispatcher._schedule_job_preview = lambda job, event, **kwargs: previews.append((event, kwargs.get("state")))  # type: ignore[method-assign]
    job = SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question=source.content, question_digest=source.question_digest,
        question_message_id=source.message_id, owner_user_id=source.owner_user_id, site=source.site,
        channel_id=source.conversation_channel_id, source_revision=1, lease_fence=1,
        rag_library_selection_json=selection.canonical_json, rag_library_selection_digest=selection.digest,
        rag_library_selection_version=1,
        # No ``accepted_at``: like the other selected-library fakes, the queue
        # deadline then falls back to the first claim.
        first_pre_dispatch_at=datetime.now(UTC) - timedelta(seconds=waited_seconds),
    )
    return SimpleNamespace(
        dispatcher=dispatcher, job=job, calls=calls, persisted=persisted, previews=previews,
        generated=generated, context=context,
    )


def _claims(world, count: int) -> None:
    for fence in range(1, count + 1):  # durable claims, one per requeue
        world.job.lease_fence = fence
        asyncio.run(world.dispatcher._run_claimed_generation_in_span(world.job))


def test_a_ready_gateway_whose_upstream_still_answers_502_defers_the_answer_and_delivers_it_later(monkeypatch) -> None:
    """M13 T4: the gateway says ready, the upstream refuses twice, the student still gets the answer."""
    readiness = _Readiness("ready", "ready-unproven", "ready", "ready")
    world = _cold_upstream_world(monkeypatch, failures=2, readiness=readiness)

    _claims(world, 4)

    # The first claim asks the ordinary question; after the first refusal
    # every claim demands proof, and the unproven 200 is one more wait.
    assert readiness.require_verified == [False, True, True, True]
    reschedules = [kwargs for method, kwargs in world.calls if method == "reschedule_pre_dispatch"]
    assert [
        (kwargs["lease_fence"], kwargs["failure_kind"], kwargs["counts_as_provider_rejection"], kwargs["delay_seconds"])
        for kwargs in reschedules
    ] == [
        # Backed off from the 10 s the job has already spent since its first
        # claim (the test clock does not move between claims).
        (1, "model_cold_start", False, pytest.approx(10.0, abs=0.5)),  # upstream refusal 1
        (2, "model_cold_start", False, pytest.approx(10.0, abs=0.5)),  # unproven 200: no retrieval
        (3, "model_cold_start", False, pytest.approx(10.0, abs=0.5)),  # upstream refusal 2
    ]
    assert not any(method == "fail_pre_dispatch" for method, _ in world.calls)
    assert [method for method, _ in world.calls].count("mark_generation_started") == 1
    # No extra paid call: one query embedding per retrieval (two refused by
    # the gateway, one served), and exactly one answer generation.
    assert world.context.embeddings == 3
    assert len(world.generated) == 1 and len(world.persisted) == 1
    assert world.previews.count(("snapshot", "starting")) == 1
    assert ("failed", "failed") not in world.previews
    assert world.dispatcher._active_owners == set()


@pytest.mark.parametrize(("status", "marked"), [(502, False), (503, False), (503, True), (504, False), (429, True)])
def test_a_gateway_that_keeps_refusing_keeps_the_answer_waiting_until_the_deadline(monkeypatch, status, marked) -> None:
    """No count cap any more: a long cold start or a full GPU is waited out.

    Readiness keeps saying verified ready, so only the queue deadline stops
    the loop: every refusal requeues the answer (no provider rejection), and
    once 480 s have passed since acceptance the job fails with the model
    wait's kind and the usual notice -- never ``library_context_unavailable``.
    """
    from datetime import UTC, datetime, timedelta

    world = _cold_upstream_world(
        monkeypatch, failures=100, readiness=_Readiness(),
        error=lambda: _wrapped(_hybrid_gateway_error(status, marked=marked)),
    )
    kind = "model_capacity" if status == 429 else "model_cold_start"

    _claims(world, 6)
    reschedules = [kwargs for method, kwargs in world.calls if method == "reschedule_pre_dispatch"]
    assert [(kwargs["failure_kind"], kwargs["counts_as_provider_rejection"]) for kwargs in reschedules] == [
        (kind, False),
    ] * 6
    assert not any(method == "fail_pre_dispatch" for method, _ in world.calls)
    assert world.context.embeddings == 6 and world.generated == []

    world.job.first_pre_dispatch_at = datetime.now(UTC) - timedelta(seconds=481)
    world.job.lease_fence = 7
    asyncio.run(world.dispatcher._run_claimed_generation_in_span(world.job))
    assert world.calls[-1] == ("fail_pre_dispatch", {"job_id": world.job.id, "lease_fence": 7, "failure_kind": kind})
    assert world.generated == [] and ("failed", "failed") in world.previews


def test_a_rerank_refusal_repeats_the_whole_retrieval_while_it_waits(monkeypatch) -> None:
    """A rerank 502 requeues the whole retrieval: each retry repeats one embedding and one rerank."""
    import httpx
    from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker

    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.internal:8000")
    monkeypatch.setenv("RAVEN_CHAT_SITE", "raven.localhost")
    signing = ServiceAuthSettings(
        mode="signed", environment="isolated", authority="api.internal:8080",
        keys=(ServiceKey("api-gateway", ServicePurpose.GATEWAY, "raven.localhost", b"g" * 32),),
        replay_redis_url="redis://replay:6379/0", allow_insecure_same_host_http=True,
    )

    def rerank_502() -> BaseException:
        http = httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(502, json={})))
        try:
            ModalBGEReranker(http_client=http, service_auth_settings=signing).score("q", ["d"])
        except Exception as error:  # noqa: BLE001 - the error is the subject
            return _wrapped(error, suppress=True)
        finally:
            http.close()
        raise AssertionError("the gateway failure did not raise")

    twice = _cold_upstream_world(monkeypatch, failures=2, readiness=_Readiness(), error=rerank_502, at_rerank=True)
    _claims(twice, 3)
    assert (twice.context.embeddings, twice.context.reranks, len(twice.generated)) == (3, 3, 1)

    always = _cold_upstream_world(monkeypatch, failures=100, readiness=_Readiness(), error=rerank_502, at_rerank=True)
    _claims(always, 3)  # no count cap: each refusal is one more wait
    assert (always.context.embeddings, always.context.reranks, len(always.generated)) == (3, 3, 0)
    assert not any(method == "fail_pre_dispatch" for method, _ in always.calls)


def test_a_connect_error_inside_retrieval_keeps_the_transient_path(monkeypatch) -> None:
    """Gateway or Qdrant unreachable from here: a counted transient retry, never a cold wait."""
    import httpx

    world = _cold_upstream_world(
        monkeypatch, failures=1, readiness=_Readiness(), error=lambda: _wrapped(httpx.ConnectError("refused")),
    )
    _claims(world, 1)

    reschedules = [kwargs for method, kwargs in world.calls if method == "reschedule_pre_dispatch"]
    assert [(kwargs["failure_kind"], kwargs["counts_as_provider_rejection"]) for kwargs in reschedules] == [
        ("library_context_transient", True),
    ]
    assert ("snapshot", "starting") not in world.previews


def test_a_cold_upstream_past_the_deadline_fails_with_the_usual_notice(monkeypatch) -> None:
    world = _cold_upstream_world(monkeypatch, failures=1, readiness=_Readiness(), waited_seconds=481.0)

    asyncio.run(world.dispatcher._run_claimed_generation_in_span(world.job))

    assert [method for method, _ in world.calls if not method.endswith("_exhausted")] == ["fail_pre_dispatch"]
    assert world.calls[-1][1]["failure_kind"] == "model_cold_start"
    assert world.context.embeddings == 1 and world.generated == []
    assert ("failed", "failed") in world.previews


def test_a_cold_upstream_with_the_wait_disabled_fails_as_before(monkeypatch) -> None:
    world = _cold_upstream_world(monkeypatch, failures=1, readiness=None)

    asyncio.run(world.dispatcher._run_claimed_generation_in_span(world.job))

    assert world.calls[-1] == (
        "fail_pre_dispatch",
        {"job_id": world.job.id, "lease_fence": 1, "failure_kind": "library_context_unavailable"},
    )
    assert world.generated == []


# Every failure kind a native answer can end ``failed`` with (dispatcher and
# repository literals).  The four excluded ones never reach the notice path.
_NOTICE_FAILURE_KINDS = (
    "library_context_unavailable", "library_context_invalid", "native_library_e2e_deadline_exceeded",
    "pre_dispatch_retry_exhausted", "incomplete_provider_output", "invalid_library_citation_output",
    "invalid_structured_answer_output", "invalid_delivery", "missing_persisted_answer",
)


class _NoticeDelivery:
    def __init__(self, outcome) -> None:
        self.outcome = outcome
        self.payloads: list[object] = []

    async def deliver(self, payload):
        self.payloads.append(payload)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome(payload)


def _notice_dispatcher(delivery):
    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=delivery,
        settings=RavenJobRuntimeSettings(),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
    )
    calls: list[tuple[str, dict]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))

    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    return dispatcher, calls


def _failed_job(failure_kind: str):
    from hashlib import sha256

    question = "سؤال الطالب عن قصور القلب"
    return SimpleNamespace(
        id=uuid4(), kind="answer", chat_id=None, site="raven.localhost", channel_id="thread-a",
        owner_user_id="student-a", question_message_id="question-a", source_revision=0,
        question=question, question_digest=sha256(question.encode("utf-8")).hexdigest(),
        lease_fence=4, failure_kind=failure_kind, request_id=None, traceparent=None,
    )


@pytest.mark.parametrize("failure_kind", _NOTICE_FAILURE_KINDS)
def test_every_terminal_failure_delivers_the_closed_arabic_notice_through_the_signed_callback(failure_kind) -> None:
    from scr.integrations.raven_job_contract import (
        FAILURE_NOTICE_GENERAL,
        FAILURE_NOTICE_LIBRARY,
        RavenDeliveryCallback,
        deterministic_reply_id,
        failure_notice_text,
    )

    delivery = _NoticeDelivery(lambda payload: RavenDeliveryReceipt(payload.job_id, str(payload.reply_message_id)))
    dispatcher, calls = _notice_dispatcher(delivery)
    job = _failed_job(failure_kind)
    asyncio.run(dispatcher._run_claimed_failure_notice(job))

    assert len(delivery.payloads) == 1
    payload = delivery.payloads[0]
    assert isinstance(payload, RavenDeliveryCallback)  # the success path's own wire contract
    expected = FAILURE_NOTICE_LIBRARY if failure_kind.startswith("library_context") else FAILURE_NOTICE_GENERAL
    assert payload.reply == failure_notice_text(failure_kind) == expected
    assert payload.reply_message_id == deterministic_reply_id("raven.localhost", "thread-a", "question-a", 0)
    assert payload.question_digest == job.question_digest
    # No internal detail and no student text in what Raven receives.
    assert failure_kind not in payload.reply and job.question not in payload.reply
    assert [method for method, _ in calls] == ["record_failure_notice_receipt"]
    assert calls[0][1]["raven_reply_message_id"] == str(payload.reply_message_id)


def test_a_terminal_bridge_refusal_abandons_the_notice_and_a_transient_one_retries() -> None:
    from scr.integrations.raven_job_contract import RavenDeliveryError, RavenDeliveryTerminal

    for outcome, expected in (
        (RavenDeliveryStaleSource("edited"), "abandon_failure_notice"),
        (RavenDeliveryTerminal("gone"), "abandon_failure_notice"),
        (RavenDeliveryError("bridge down"), "reschedule_failure_notice"),
        # A 2xx naming any other Raven message cannot establish delivery.
        (lambda payload: RavenDeliveryReceipt(payload.job_id, "another-message"), "reschedule_failure_notice"),
        (lambda payload: RavenDeliveryReceipt(payload.job_id, None), "reschedule_failure_notice"),
    ):
        dispatcher, calls = _notice_dispatcher(_NoticeDelivery(outcome))
        asyncio.run(dispatcher._run_claimed_failure_notice(_failed_job("library_context_unavailable")))
        assert [method for method, _ in calls] == [expected], outcome


def test_a_lost_notice_lease_is_logged_not_raised() -> None:
    from scr.DB.crud.jobs import JobLeaseLost

    delivery = _NoticeDelivery(lambda payload: RavenDeliveryReceipt(payload.job_id, str(payload.reply_message_id)))
    dispatcher, _ = _notice_dispatcher(delivery)

    async def lost(method: str, **kwargs):
        raise JobLeaseLost("another worker owns it")

    dispatcher._repo_call = lost  # type: ignore[method-assign]
    asyncio.run(dispatcher._run_claimed_failure_notice(_failed_job("pre_dispatch_retry_exhausted")))


def test_the_delivery_loop_prefers_answers_and_repositories_without_notices_opt_out() -> None:
    claimed: list[str] = []

    class Repository:
        def claim_next_delivery(self, **_kwargs):
            claimed.append("delivery")
            return None

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def begin(self):
            return self

    dispatcher = RavenJobDispatcher(
        session_factory=Session,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=RavenJobRuntimeSettings(),
        repository_factory=lambda _session: Repository(),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
    )

    async def no_generation(method: str, **kwargs):
        if method == "claim_next_delivery":
            return Repository().claim_next_delivery()
        return None

    dispatcher._repo_call = no_generation  # type: ignore[method-assign]
    dispatcher._quarantine_expired_generations = lambda: asyncio.sleep(0)  # type: ignore[method-assign]
    assert asyncio.run(dispatcher.run_once()) is False
    assert claimed == ["delivery"]


def test_history_drops_the_cited_sources_block_of_replies_only() -> None:
    """M13 T20: «📚 المصادر» is delivered, but never history for a later prompt or summary."""
    from dataclasses import dataclass as _dataclass

    from scr.DB.schemas.native_library import CITED_SOURCES_HEADER
    from scr.integrations.raven_job_service import _without_cited_sources_blocks

    @_dataclass(frozen=True)
    class Item:
        role: str
        content: str

    block = "\n\n" + CITED_SOURCES_HEADER + "\n[S1] 📕 Atlas — ص 4"
    question = Item("user", "Quote this:" + block)
    reply = Item("assistant", "Loop diuretics [S1]." + block)
    plain = Item("assistant", "No sources here.")
    stripped = _without_cited_sources_blocks((question, reply, plain))
    assert isinstance(stripped, tuple)
    # A student's own text is never rewritten; a reply loses only its block.
    assert stripped[0] is question and stripped[2] is plain
    assert stripped[1] == Item("assistant", "Loop diuretics [S1].")
    assert isinstance(_without_cited_sources_blocks([reply]), list)


def test_history_drops_the_outside_sources_declaration_of_replies_only() -> None:
    """T17: a declared reply fed back verbatim made MedMo answer with the declaration alone."""
    from dataclasses import dataclass as _dataclass

    from scr.DB.schemas.native_library import OUTSIDE_SOURCES_DECLARATIONS, OUTSIDE_SOURCES_SEPARATOR
    from scr.integrations.raven_job_service import _without_cited_sources_blocks

    @_dataclass(frozen=True)
    class Item:
        role: str
        content: str

    declared = OUTSIDE_SOURCES_DECLARATIONS["ar"] + OUTSIDE_SOURCES_SEPARATOR
    question = Item("user", declared + "سؤال الطالب كما كتبه")
    reply = Item("assistant", declared + "الضغط داخل العين هو عامل الخطر الأساسي.")
    english = Item("assistant", OUTSIDE_SOURCES_DECLARATIONS["en"] + OUTSIDE_SOURCES_SEPARATOR + "Salbutamol first.")
    only = Item("assistant", OUTSIDE_SOURCES_DECLARATIONS["ar"])
    stripped = _without_cited_sources_blocks((question, reply, english, only))

    # A student's own text is never rewritten; a reply keeps its answer only.
    assert stripped[0] is question
    assert stripped[1] == Item("assistant", "الضغط داخل العين هو عامل الخطر الأساسي.")
    assert stripped[2] == Item("assistant", "Salbutamol first.")
    # 2026-11-08: nothing would be left, so the reply stays out of the prompt
    # (fed back alone, the declaration was copied as a whole answer, T17).
    assert len(stripped) == 3


# ---------------------------------------------------------------------------
# M13 T20 review fixes
# ---------------------------------------------------------------------------


def test_a_free_text_copy_of_the_sources_block_never_counts_as_a_citation(monkeypatch) -> None:
    """Free text is rewritten: the copy is removed before citations are read."""
    from scr.DB.schemas.native_library import CITED_SOURCES_HEADER
    from scr.stores.library.retrieval_context import OUTSIDE_SOURCES_DECLARATIONS

    raw = "Light without any marker.\n\n" + CITED_SOURCES_HEADER + "\n[S1] 📕 Atlas — ص 4"
    persisted, recorded, _sources = _run_two_source_answer(monkeypatch, raw=raw, structured=False)

    assert persisted[0]["content"] == _expected_no_source(OUTSIDE_SOURCES_DECLARATIONS["en"] + "\n\nLight without any marker.")
    assert recorded[0]["cited_labels"] == ()
    assert persisted[0]["answer_decision"].outcome == "outside_sources"


def test_the_summary_transcript_never_carries_a_reply_sources_block(monkeypatch) -> None:
    """M13 T20 (4): «📚 المصادر» is delivered text, but never summarized."""
    import asyncio
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    import scr.integrations.raven_chat_service as service
    import scr.integrations.raven_job_service as jobs
    from scr.DB.schemas.native_library import CITED_SOURCES_HEADER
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

    question = source("question-1", "user", "How are loop diuretics used?", 1, 0)
    answer = source(
        "reply-1", "assistant",
        "Loop diuretics relieve congestion [S1].\n\n" + CITED_SOURCES_HEADER + "\n[S1] 📕 Heart failure atlas — ص 4",
        0, 1,
    )

    class History:
        def resolve_verified_message(self, *, message_id, **_kwargs):
            return question if message_id == question.message_id else answer

        def history_through_source(self, **_kwargs):
            return (question, answer)

    class Lease:
        async def assert_held(self):
            return None

        async def release(self):
            return None

    class Leases:
        async def acquire(self, **_kwargs):
            return Lease()

    monkeypatch.setattr(jobs, "_native_summary_prefix", lambda records, **_kwargs: tuple(records))
    transcripts: list = []

    async def summarize(_llm, *, transcript, **_kwargs):
        transcripts.append(transcript)
        return ("A concise durable summary.", 12)

    monkeypatch.setattr(service, "summarize_records_with_telemetry", summarize)
    chat = SimpleNamespace(
        _leases=Leases(), _llm=object(),
        _settings=SimpleNamespace(
            request_timeout_seconds=60, history_limit=20, summary_char_budget=7_000, summary_max_tokens=128,
            medmo_model="medmo-test",
            # Compaction due, so the summary call itself runs (§5.14).
            memory_token_budget=1,
        ),
    )
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None, chat_service=chat, history_provider=History(),
        native_store_factory=lambda: SimpleNamespace(),
    )
    handler._load_native_memory = lambda **_kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, summary_version=0, facts=()
    )
    completed: list = []

    async def repo_call(method: str, **_kwargs):
        return None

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

    assert len(transcripts) == 1 and completed and completed[0]["watermark_message_id"] == "reply-1"
    contents = [message.content for message in transcripts[0]]
    # The answer body is summarized; its block is not.
    assert "Loop diuretics relieve congestion [S1]." in contents
    assert all(CITED_SOURCES_HEADER not in content and "📕" not in content for content in contents), contents


def test_mixed_unknown_group_cannot_escape_next_to_valid_native_citation(monkeypatch):
    persisted,recorded,_=_run_two_source_answer(monkeypatch,
        raw='Evidence [S1,S999] then [S1].',structured=False)
    content=persisted[0]['content']
    assert 'S999' not in content and '[S1]' not in content
    assert 'ص 2' in content
    assert recorded[0]['cited_labels']==('S1',)












def test_educational_versions_and_historical_observation_survive_trace_redaction():
    # This list is closed; new policy names need the same trace contract as history.
    from scr import trace_redaction
    for version in ('raven-native-image-observation-v1', 'raven-native-image-educational-v1', 'raven-native-image-educational-v2',
                    'raven-native-image-educational-mixed-v1'):
        assert version in trace_redaction._PROMPT_VERSIONS
        for mode in (trace_redaction.IDENTIFIERS_ONLY, trace_redaction.FULL):
            redactor = trace_redaction.TraceRedactor(mode=mode, pseudonym_key=b'x' * 32)
            assert redactor.redact_attributes({'prompt_version': version}) == {'prompt_version': version}







def _expected_no_source(legacy, *, no_match_lead: bool = False):
    from scr.DB.schemas.native_library import MATERIAL_NO_MATCH_LEADS, OUTSIDE_SOURCES_DECLARATIONS
    for language, notice in OUTSIDE_SOURCES_DECLARATIONS.items():
        if legacy.startswith(notice + "\n\n"):
            # Student-modes plan 2026-11-09 (owner): no fixed footer.  Owner
            # decision 2026-11-19: a chosen material with no match opens with
            # one fixed line, in the question's language (English here).
            answer = legacy[len(notice)+2:].rstrip()
            return (MATERIAL_NO_MATCH_LEADS["en"] + "\n\n" + answer) if no_match_lead else answer
    return legacy


def test_a_generation_refusal_marked_429_is_a_capacity_wait_and_503_a_cold_one() -> None:
    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_job_contract import GatewayAdmissionRejected

    kind = jobs._model_wait_kind_for_admission_rejection
    assert kind(GatewayAdmissionRejected("refused", status_code=429)) == "model_capacity"
    assert kind(GatewayAdmissionRejected("refused", status_code=503)) == "model_cold_start"
    assert kind(GatewayAdmissionRejected()) == "model_cold_start"




def test_a_text_question_is_free_text_even_with_the_image_structured_gate_on(monkeypatch) -> None:
    """The gate now covers only the v3 image contract: a text answer sends no schema."""
    monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", "true")
    monkeypatch.setenv("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", "true")
    run = _run_m53_library_answer(monkeypatch, raw="The retina converts light [S1].")

    assert [call.get("response_format") for call in run.generated] == [None]
    [(_method, payload)] = run.persisted
    assert payload["answer_decision"].outcome == "model"
    assert payload["answer_decision"].prompt_version == "raven-native-library-answer-v12"


def test_no_title_job_and_no_query_rewrite_remain_in_the_worker() -> None:
    import inspect

    import scr.integrations.raven_job_service as jobs
    from scr.DB.crud.jobs import RagChatJobRepository

    source = inspect.getsource(jobs)
    assert "title_job_id" not in source and "query_rewriter" not in source
    assert not hasattr(jobs, "TITLE_PROMPT_VERSION") and not hasattr(jobs, "QUERY_REWRITE_PROMPT_VERSION")
    assert "title_job_id" not in inspect.signature(
        RagChatJobRepository.record_native_delivery_receipt_and_enqueue_followups).parameters
    assert not hasattr(RagChatJobRepository, "accept_native_thread_title_intent")
    assert not hasattr(RagChatJobRepository, "complete_native_title_if_fenced")


# -- v4 (2026-11-03): an image question answers in free text -------------------------


@pytest.mark.parametrize("mode", ("image", "sourced_image"))
def test_an_image_goes_to_the_model_as_its_card_shows(monkeypatch, mode):
    """Student-modes plan 2026-11-09 (owner): the images and the student's text
    in one user message -- no system prompt, no search, no material, no fixed
    declaration -- whether or not a material was chosen."""
    text = "A round dark structure is visible in the centre; it may be the pupil, but this is uncertain."
    run = _run_m53_library_answer(monkeypatch, raw=text, mode=mode)

    [generation] = run.generated
    assert generation["invocation"].prompt_version == "raven-native-image-v6"
    assert generation.get("response_format") is None, "MedMO is never asked for JSON"
    assert [message.role for message in generation["messages"]] == ["user"]
    assert generation["messages"][-1].image is not None
    assert run.context_calls == [], "an image question searches no material"
    [(_method, payload)] = run.persisted
    assert payload["content"] == text
    decision = payload["answer_decision"]
    assert decision.prompt_version == "raven-native-image-v6" and decision.response_kind is None
    assert decision.valid_citation_count == 0


@pytest.mark.parametrize("mode", ("image", "sourced_image"))
def test_an_image_question_never_carries_an_earlier_answer(monkeypatch, mode):
    """v5 (2026-11-03): an earlier "normal" answer about another image was copied word for word."""
    earlier = "The chest X-ray shows a normal heart size and clear lungs."
    run = _run_m53_library_answer(monkeypatch, raw="Visible opacity.", mode=mode, earlier_answer=earlier)

    [generation] = run.generated
    assert all(earlier not in message.content for message in generation["messages"])
    # The image comes in the one user message (student-modes plan 2026-11-09).
    assert [message.role for message in generation["messages"]] == ["user"]


def test_a_text_question_still_carries_its_history(monkeypatch):
    earlier = "The retina converts light into signals."
    run = _run_m53_library_answer(monkeypatch, raw="Retina [S1].", mode="sourced", earlier_answer=earlier)

    assert any(content == earlier for _role, content in run.context_calls[0]["prior_messages"])


def test_an_image_with_material_cites_nothing_because_no_material_is_sent(monkeypatch):
    """Student-modes plan 2026-11-09: an image question reads no material, so a
    label the model writes anyway names nothing and is removed."""
    text = "A dark round structure is visible. The retina converts light [S1]."
    run = _run_m53_library_answer(monkeypatch, raw=text, mode="sourced_image")

    [(_method, payload)] = run.persisted
    assert "[S1]" not in payload["content"] and "{{1}}" not in payload["content"]
    assert payload["answer_decision"].valid_citation_count == 0
    assert run.context_calls == []


def test_an_image_only_answer_never_shows_a_label_no_source_backs(monkeypatch):
    run = _run_m53_library_answer(monkeypatch, raw="A dark round structure is visible [S1].", mode="image")

    [(_method, payload)] = run.persisted
    assert "[S1]" not in payload["content"] and "A dark round structure is visible" in payload["content"]


def test_the_v4_image_instructions_ask_for_uncertain_plain_text():
    import scr.integrations.raven_job_service as jobs
    from scr.shared.prompts import image

    instruction = jobs._native_library_additional_instruction(has_image=True)
    assert instruction == image.SOURCE_FREE
    for prompt in (image.SOURCE_FREE, image.EDUCATIONAL_FREE):
        assert "uncertainty" in prompt and "Plain text only" in prompt and "under 300 words" in prompt
    assert "[S#]" in image.SOURCE_FREE and "use no [S#] labels" in image.EDUCATIONAL_FREE


def test_text_only_memory_keeps_its_historical_allowance_and_an_image_reserves_its_instruction():
    import scr.integrations.raven_job_service as jobs
    from scr.shared.prompts import image

    assert jobs._native_memory_policy_byte_budget(None) == 4000 - 2 - 1037 == 2961
    reserve = max(len(image.SOURCE_FREE.encode("utf-8")), len(image.EDUCATIONAL_FREE.encode("utf-8")))
    assert jobs._native_memory_policy_byte_budget('{"images":[{}]}') == 4000 - 2 - reserve


def test_a_looping_plain_answer_is_cut_before_its_first_repeat(monkeypatch) -> None:
    """Plan W3 (2026-11-05): the production loop never reaches the student or history."""
    loop = "تشريح العين يشمل عدة أجزاء، منها:\n1. القرنية: طبقة شفافة.\n" + "\n".join(
        f"{n}. الجسم النقطي: وهو الجزء الداخلي للعين، ويحتوي على العدسة والجسم النقطي." for n in range(2, 21)
    )
    run = _run_m53_library_answer(monkeypatch, raw=loop, mode="plain")

    [(_method, payload)] = run.persisted
    content = payload["content"]
    assert content.count("الجسم النقطي:") == 1
    # One service footer (its language follows the question), after the cut.
    assert sum(content.count(text) for text in ALL_OUTSIDE_SOURCES_FOOTERS) == 0
    assert "1. القرنية" in content


# --- plan 2026-11-08 A1 (G1): ``min_tokens`` on study routes only ---------------------

def _turn_json(turn_type="study_question", *, attachment=False, material=False) -> str:
    import json

    return json.dumps({"turn_type": turn_type, "refers_to_attachment": attachment,
                       "refers_to_selected_material": material})


@pytest.mark.parametrize("turn_type", ["study_question", "follow_up"])
def test_a_study_answer_carries_min_tokens(monkeypatch, turn_type) -> None:
    # A follow-up needs an earlier turn (2026-11-19: with none it is clarified).
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_turn_json(turn_type), answer_min_tokens=48,
                                  earlier_answer="The retina is the light-sensitive layer.")
    assert run.generated[0]["min_tokens"] == 48


def test_a_failed_analysis_is_a_study_answer_with_min_tokens(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn="not json", answer_min_tokens=48)
    assert run.generated[0]["min_tokens"] == 48


@pytest.mark.parametrize("turn_type", ["social", "unclear"])
def test_social_and_clarify_never_carry_min_tokens(monkeypatch, turn_type) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="Hello!", mode="general", turn=_turn_json(turn_type),
                                  answer_min_tokens=48)
    assert "min_tokens" not in run.generated[0]


def test_an_image_answer_never_carries_min_tokens(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="The image shows a retina.", mode="image", answer_min_tokens=48)
    assert "min_tokens" not in run.generated[0]


def test_min_tokens_off_sends_nothing(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_turn_json())
    assert "min_tokens" not in run.generated[0]


def test_the_regeneration_inherits_min_tokens(monkeypatch) -> None:
    from scr.integrations.raven_chat_service import SamplingProfile
    from scr.shared.answer_quality import AnswerQualitySettings

    run = _run_m53_library_answer(
        monkeypatch, raw=["", "A full answer about the retina [S1]."], turn=_turn_json(), answer_min_tokens=48,
        retry_sampling=SamplingProfile(name="retry", temperature=0.7),
        answer_quality=AnswerQualitySettings(regeneration_timeout_seconds=5),
    )
    assert [call.get("min_tokens") for call in run.generated] == [48, 48]


# --- plan 2026-11-08 A4 (G5): social and clarify see no earlier answer ---------------

CUT_ANSWER = "The layers of the cornea that can regenerate are"


def test_a_social_reply_sees_only_its_message_never_the_cut_answer(monkeypatch) -> None:
    """Production 148bf2a7: "ok" after a cut answer copied it word for word."""

    from scr.shared.prompts import social

    run = _run_m53_library_answer(
        monkeypatch, question="ok", raw="You're welcome!", mode="plain", turn=_turn_json("social"),
        earlier_answer=CUT_ANSWER,
    )
    messages = run.generated[0]["messages"]
    assert [message.role for message in messages] == ["system", "user"]
    assert messages[0].content == social.SOCIAL
    assert all(CUT_ANSWER not in message.content for message in messages)
    assert messages[-1].content.endswith("ok")


def test_a_clarify_reply_sees_the_last_student_message_and_no_answer(monkeypatch) -> None:
    run = _run_m53_library_answer(
        monkeypatch, question="يعني ايه ؟", raw="تقصد أي جزء؟", mode="plain", turn=_turn_json("unclear"),
        earlier_answer=CUT_ANSWER,
    )
    messages = run.generated[0]["messages"]
    assert [message.role for message in messages] == ["system", "user", "user"]
    assert messages[1].content == "Describe this image."
    assert all(CUT_ANSWER not in message.content for message in messages)


def test_the_short_route_history_is_a_setting() -> None:
    from types import SimpleNamespace

    from scr.integrations.raven_job_service import _short_route_messages
    from scr.shared.prompts.settings import TurnAnalysisSettings

    history = (SimpleNamespace(role="user", content="earlier question"), SimpleNamespace(role="assistant", content="answer"))
    assert [m.content for m in _short_route_messages("S", history=history, question="q", history_mode="none")] == ["S", "q"]
    assert [m.content for m in _short_route_messages("S", history=history, question="q", history_mode="last_student")] == [
        "S", "earlier question", "q",
    ]
    defaults = TurnAnalysisSettings.from_environment({})
    assert (defaults.social_history, defaults.clarify_history) == ("none", "last_student")
    configured = TurnAnalysisSettings.from_environment({"RAVEN_SOCIAL_HISTORY": "last_student", "RAVEN_CLARIFY_HISTORY": "none"})
    assert (configured.social_history, configured.clarify_history) == ("last_student", "none")
    with pytest.raises(ValueError, match="RAVEN_SOCIAL_HISTORY"):
        TurnAnalysisSettings.from_environment({"RAVEN_SOCIAL_HISTORY": "all"})


def test_answers_stored_incomplete_never_reenter_the_prompt(monkeypatch) -> None:
    """Plan 2026-11-08 A4: the store's incomplete replies join the excluded set."""

    import scr.integrations.raven_job_service as jobs

    seen: list[dict] = []
    original = jobs.NativeRavenJobGenerationHandler._incomplete_answer_reply_message_ids

    async def incomplete(self, **kwargs):
        seen.append(kwargs)
        return frozenset({"m53-earlier-answer"})

    monkeypatch.setattr(jobs.NativeRavenJobGenerationHandler, "_incomplete_answer_reply_message_ids", incomplete)
    run = _run_m53_library_answer(monkeypatch, raw="A full answer.", mode="plain", turn=_turn_json(),
                                  earlier_answer=CUT_ANSWER)
    assert seen and all(CUT_ANSWER not in message.content for message in run.generated[0]["messages"])
    assert original is not incomplete


def test_the_incomplete_lookup_is_bounded_by_the_history_limit() -> None:
    import asyncio
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    calls: list[dict] = []
    handler = object.__new__(jobs.NativeRavenJobGenerationHandler)
    handler._native_store_factory = lambda: SimpleNamespace(
        incomplete_answer_reply_message_ids=lambda **kwargs: calls.append(kwargs) or frozenset({"r1"}))
    handler._chat = SimpleNamespace(_settings=SimpleNamespace(history_limit=12))
    job = SimpleNamespace(site="s.test", channel_id="c1")
    result = asyncio.run(handler._incomplete_answer_reply_message_ids(access="a", job=job))
    assert result == frozenset({"r1"}) and calls == [{"access": "a", "site": "s.test", "channel_id": "c1", "limit": 12}]


# --- plan 2026-11-08 A5 (G3): the last user turn carries the language rule -----------

_AR_RULE = "(No image was sent with this message.) Reply only in Arabic, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English."
_EN_RULE = "(No image was sent with this message.) Reply only in English, whatever the topic, even when the message is off-topic, unclear or a greeting. In an Arabic reply keep every medical term and name in English."


@pytest.mark.parametrize(("mode", "turn_type", "raw"), [
    ("plain", "study_question", "إجابة كاملة عن القرنية."),
    ("plain", "social", "أهلًا!"),
    ("plain", "unclear", "تقصد أي جزء؟"),
    ("general", "study_question", "إجابة من المعرفة العامة."),
])
def test_every_text_path_closes_the_user_turn_with_the_language_rule(monkeypatch, mode, turn_type, raw) -> None:
    run = _run_m53_library_answer(
        monkeypatch, question="يعني ايه القرنية ؟", raw=raw, mode=mode, turn=_turn_json(turn_type),
    )
    last = run.generated[0]["messages"][-1]
    assert last.role == "user" and last.content.count(LANGUAGE_RULE_HEADER + _AR_RULE) == 1


def test_an_english_question_gets_the_english_rule(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, question="What is the cornea?", raw="The cornea is clear.",
                                  mode="plain", turn=_turn_json())
    assert run.generated[0]["messages"][-1].content.count(LANGUAGE_RULE_HEADER + _EN_RULE) == 1


def test_the_plain_turn_and_the_short_routes_record_the_new_labels(monkeypatch) -> None:
    from scr.shared.prompts import social, style

    assert (style.VERSION, social.SOCIAL_VERSION, social.CLARIFY_VERSION) == (
        "raven-native-answer-v4", "raven-native-social-v2", "raven-native-clarify-v2",
    )
    run = _run_m53_library_answer(monkeypatch, question="ok", raw="You're welcome!", mode="plain",
                                  turn=_turn_json("social"))
    [(_method, payload)] = run.persisted
    assert payload["answer_decision"].prompt_version == "raven-native-social-v2"


def test_the_language_is_read_from_the_script_in_one_place() -> None:
    import inspect

    import scr.integrations.raven_job_service as jobs
    import scr.stores.library.retrieval_context as rc

    assert jobs._reply_language("لول وجه مين 😂") == "ar" and jobs._reply_language("ok") == "en"
    for module in (jobs, rc):
        assert "u0600-\\u06ff" not in inspect.getsource(module)



# --- plan 2026-11-08 A6 (G8): the record-only citation-support check -----------------

def test_citation_support_is_absent_when_off(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="The retina senses light [S1].")
    [(_method, payload)] = run.persisted
    assert payload["answer_decision"].citation_support_status is None


def test_citation_support_is_recorded_and_never_changes_the_answer(monkeypatch) -> None:
    from scr.shared.citation_support import CitationSupportRecord, CitationSupportSettings

    calls: list[dict] = []

    def scorer(**kwargs):
        calls.append(kwargs)
        return CitationSupportRecord(status="scored", supported_count=1, low_support_count=0)

    baseline = _run_m53_library_answer(monkeypatch, raw="The retina senses light [S1].")
    run = _run_m53_library_answer(
        monkeypatch, raw="The retina senses light [S1].", citation_support=CitationSupportSettings(enabled=True),
        citation_scorer=scorer,
    )
    [(_method, payload)] = run.persisted
    [(_method, base_payload)] = baseline.persisted
    assert payload["content"] == base_payload["content"]
    decision = payload["answer_decision"]
    assert (decision.citation_support_status, decision.citation_supported_count, decision.citation_low_support_count) == (
        "scored", 1, 0,
    )
    assert calls[0]["cited_labels"] == ("S1",) and calls[0]["min_score"] == 0.1 and calls[0]["max_sentences"] == 8


def test_a_failed_scorer_is_unavailable_and_the_answer_is_unchanged(monkeypatch) -> None:
    from scr.shared.citation_support import CitationSupportSettings

    def broken(**_kwargs):
        raise RuntimeError("reranker down")

    baseline = _run_m53_library_answer(monkeypatch, raw="The retina senses light [S1].")
    run = _run_m53_library_answer(
        monkeypatch, raw="The retina senses light [S1].", citation_support=CitationSupportSettings(enabled=True),
        citation_scorer=broken,
    )
    [(_method, payload)] = run.persisted
    assert payload["content"] == baseline.persisted[0][1]["content"]
    assert payload["answer_decision"].citation_support_status == "unavailable"


def test_an_uncited_answer_is_not_scored(monkeypatch) -> None:
    from scr.shared.citation_support import CitationSupportSettings

    def never(**_kwargs):
        raise AssertionError("an uncited answer is never scored")

    run = _run_m53_library_answer(
        monkeypatch, raw="No citation here.", citation_support=CitationSupportSettings(enabled=True), citation_scorer=never,
    )
    [(_method, payload)] = run.persisted
    assert payload["answer_decision"].citation_support_status == "off"



# --- plan 2026-11-08 A7 (G7): the turn analysis shapes the search ---------------------

def _turn_v2(*, scope="passage", query="", parts=(), turn_type="study_question", material=False) -> str:
    import json

    return json.dumps({
        "turn_type": turn_type, "refers_to_attachment": False, "refers_to_selected_material": material,
        "search_query_en": query, "question_scope": scope, "sub_questions": list(parts),
    })


def test_the_search_is_unchanged_with_the_default_settings(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_turn_v2(query="myopia", parts=("a?", "b?")))
    assert not {"search_query", "search_query_source", "sub_queries"} & set(run.context_calls[0])


def test_the_english_query_and_the_parts_reach_the_search_when_enabled(monkeypatch) -> None:
    from scr.shared.prompts.settings import TurnSearchSettings

    run = _run_m53_library_answer(
        monkeypatch, raw="Answer [S1].", turn=_turn_v2(query="myopia vs hyperopia", parts=("a?", "b?", "c?", "d?")),
        turn_search=TurnSearchSettings(search_query_source="both", decomposition_enabled=True),
    )
    call = run.context_calls[0]
    assert (call["search_query"], call["search_query_source"]) == ("myopia vs hyperopia", "both")
    # RAVEN_TURN_SUB_QUESTIONS_MAX (3) bounds the parts.
    assert call["sub_queries"] == ("a?", "b?", "c?") and (call["sub_question_keep"], call["decomposed_keep_max"]) == (2, 8)


def test_an_arabic_or_empty_rewrite_reaches_the_search_as_none(monkeypatch) -> None:
    from scr.integrations.raven_job_service import _turn_search_arguments
    from scr.shared.prompts import turn
    from scr.shared.prompts.settings import TurnAnalysisSettings, TurnSearchSettings

    analysis = turn.parse_turn_analysis(_turn_v2(query="قصر النظر", parts=("one?",)))
    arguments = _turn_search_arguments(
        analysis, TurnSearchSettings(search_query_source="rewrite", decomposition_enabled=True), TurnAnalysisSettings(),
    )
    # One part is not a decomposition.
    assert arguments == {"search_query_source": "rewrite", "search_query": None}
    assert _turn_search_arguments(None, TurnSearchSettings(search_query_source="rewrite"), TurnAnalysisSettings()) == {}


class _Outline:
    def __init__(self, chapters):
        from scr.integrations.library_access import CourseOutline, CourseOutlineChapter

        self.outline = (CourseOutline("Optics 101", tuple(CourseOutlineChapter(title, lessons) for title, lessons in chapters)),)
        self.calls: list[dict] = []

    def course_outline(self, **kwargs):
        self.calls.append(kwargs)
        return self.outline


def test_a_whole_course_question_is_answered_from_the_outline_with_no_search(monkeypatch) -> None:
    from scr.DB.schemas.native_library import GENERAL_KNOWLEDGE_FOOTERS
    from scr.shared.prompts import answer

    outline = _Outline((("Refraction", ("Myopia", "Hyperopia")), ("Lenses", ("Spectacles",))))
    run = _run_m53_library_answer(
        monkeypatch, question="المقرر ده بيغطي ايه؟", raw="المقرر بيغطي Refraction وLenses.",
        turn=_turn_v2(scope="whole_course", material=True), course_catalog=outline,
    )
    assert run.context_calls == [] and outline.calls[0]["course_refs"] == ("course/" + "a" * 64,)
    system, user = run.generated[0]["messages"]
    assert system.content == answer.COURSE_OUTLINE_SYSTEM
    assert "Myopia" in user.content and "<course_outline_json>" in user.content
    assert user.content.count(LANGUAGE_RULE_HEADER + _AR_RULE) == 1
    [(_method, payload)] = run.persisted
    assert not payload["content"].endswith(GENERAL_KNOWLEDGE_FOOTERS["course_outline"]["ar"])
    decision = payload["answer_decision"]
    assert (decision.prompt_version, decision.outcome, decision.citation_status) == (
        answer.COURSE_OUTLINE_VERSION, "model", "not_applicable",
    )


@pytest.mark.parametrize("catalog", [None, "empty", "broken"])
def test_no_outline_falls_back_to_the_search(monkeypatch, catalog) -> None:
    class _Broken:
        def course_outline(self, **_kwargs):
            raise RuntimeError("catalog down")

    port = None if catalog is None else _Outline((("Empty", ()),)) if catalog == "empty" else _Broken()
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_turn_v2(scope="whole_course"),
                                  course_catalog=port)
    assert len(run.context_calls) == 1


def test_a_whole_document_question_uses_the_normal_search(monkeypatch) -> None:
    outline = _Outline((("Refraction", ("Myopia",)),))
    run = _run_m53_library_answer(monkeypatch, raw="Answer [S1].", turn=_turn_v2(scope="whole_document"),
                                  course_catalog=outline)
    assert len(run.context_calls) == 1 and outline.calls == []


def test_the_outline_adapter_keeps_only_lessons_the_student_may_read() -> None:
    from types import SimpleNamespace

    from scr.integrations.raven_job_service import _NativeLibraryActorResolver
    from scr.stores.library.contracts import LibraryActor, canonical_lms_course_ref

    lessons = (SimpleNamespace(lesson="L1", title="Myopia"), SimpleNamespace(lesson="L2", title="Secret"))
    authorized: list[dict] = []

    class Identity:
        def resolve(self, *, owner_user_id):
            return LibraryActor(owner_user_id, frozenset(), frozenset())

        def authorize_lms_lessons(self, **kwargs):
            authorized.append(kwargs)
            return frozenset({"L1"})

    management = SimpleNamespace(
        list_selectable_courses=lambda actor: (
            SimpleNamespace(ref="key-a", title="Optics", course_refs=("course/x",), lms_course="OPT-101"),
            SimpleNamespace(ref="key-b", title="Other", course_refs=("course/y",), lms_course=None),
        ),
        list_course_lessons=lambda actor, course_key: (SimpleNamespace(title="Refraction", lessons=lessons),),
    )
    resolver = _NativeLibraryActorResolver(identity_resolver=Identity(), expected_site="s", management=management)
    [outline] = resolver.course_outline(owner_user_id="student-a", course_refs=(canonical_lms_course_ref("OPT-101"),))
    assert outline.course_title == "Optics" and outline.chapters[0].lessons == ("Myopia",)
    assert authorized == [{"owner_user_id": "student-a", "course": "OPT-101", "lessons": ("L1", "L2")}]



# --- plan 2026-11-08 A8 (G6): English then Arabic (off by default) ---------------------

_ARABIC_ANSWER = "الـ Cornea طبقة شفافة في مقدمة العين بتكسر الضوء وبتحمي العين."


def test_the_pivot_is_off_by_default(monkeypatch) -> None:
    run = _run_m53_library_answer(monkeypatch, question="ما هي القرنية؟", raw=_ARABIC_ANSWER, mode="plain",
                                  turn=_turn_json())
    assert len(run.generated) == 1 and run.persisted[0][1]["answer_decision"].pivot_status is None


def test_an_arabic_question_is_drafted_in_english_then_translated(monkeypatch) -> None:
    from scr.integrations.raven_answer_pivot import AnswerPivotSettings
    from scr.shared.prompts import pivot

    run = _run_m53_library_answer(
        monkeypatch, question="ما هي القرنية؟", raw=["The cornea is the clear front layer of the eye.", _ARABIC_ANSWER],
        mode="plain", turn=_turn_json(), answer_pivot=AnswerPivotSettings(language="en"),
    )
    draft_call, translate_call = run.generated
    assert draft_call["messages"][-1].content.count(LANGUAGE_RULE_HEADER + _EN_RULE) == 1 and draft_call["on_delta"] is None
    assert translate_call["messages"][0].content == pivot.TRANSLATE_SYSTEM
    assert "The cornea is the clear front layer" in translate_call["messages"][1].content
    assert translate_call["invocation"].prompt_version == pivot.VERSION and translate_call["max_tokens"] == 8000
    [(_method, payload)] = run.persisted
    assert payload["content"].startswith(_ARABIC_ANSWER)
    assert payload["answer_decision"].pivot_status == "translated"


def test_a_translation_that_drops_a_label_keeps_the_english_draft(monkeypatch) -> None:
    from scr.integrations.raven_answer_pivot import AnswerPivotSettings

    run = _run_m53_library_answer(
        monkeypatch, question="ما وظيفة الشبكية؟", raw=["The retina senses light [S1].", "الشبكية بتحس بالضوء."],
        turn=_turn_json(), answer_pivot=AnswerPivotSettings(language="en"),
    )
    assert run.context_calls[0]["answer_language"] == "en"
    [(_method, payload)] = run.persisted
    assert payload["content"].startswith("The retina senses light [S1]") or "The retina senses light" in payload["content"]
    assert payload["answer_decision"].pivot_status == "rejected"


def test_a_failed_translation_keeps_the_english_draft(monkeypatch) -> None:
    from scr.integrations.raven_answer_pivot import AnswerPivotSettings

    run = _run_m53_library_answer(
        monkeypatch, question="ما هي القرنية؟", raw=["The cornea is clear.", RuntimeError("gateway down")],
        mode="plain", turn=_turn_json(), answer_pivot=AnswerPivotSettings(language="en"),
    )
    [(_method, payload)] = run.persisted
    assert payload["content"].startswith("The cornea is clear.") and payload["answer_decision"].pivot_status == "failed"


@pytest.mark.parametrize(("question", "turn_type"), [("What is the cornea?", "study_question"), ("شكرا", "social")])
def test_an_english_question_or_a_social_turn_is_never_pivoted(monkeypatch, question, turn_type) -> None:
    from scr.integrations.raven_answer_pivot import AnswerPivotSettings

    run = _run_m53_library_answer(monkeypatch, question=question, raw="Fine.", mode="plain",
                                  turn=_turn_json(turn_type), answer_pivot=AnswerPivotSettings(language="en"))
    assert len(run.generated) == 1 and run.persisted[0][1]["answer_decision"].pivot_status is None


# --- Capacity plan 2026-11-09 (phase 3.1) ----------------------------------


def test_the_dispatch_concurrency_is_a_typed_range_up_to_512(monkeypatch) -> None:
    """Was a hard "must not exceed 2"; the production value is 300."""
    for value in ("1", "300", "512"):
        monkeypatch.setenv("RAVEN_JOB_DISPATCH_CONCURRENCY", value)
        assert RavenJobRuntimeSettings.from_environment().concurrency == int(value)
    monkeypatch.setenv("RAVEN_JOB_DISPATCH_CONCURRENCY", "513")
    with pytest.raises(ValueError, match="between 1 and 512"):
        RavenJobRuntimeSettings.from_environment()
    monkeypatch.setenv("RAVEN_JOB_DISPATCH_CONCURRENCY", "300")
    monkeypatch.setenv("RAVEN_JOB_DELIVERY_CONCURRENCY", "8")
    monkeypatch.setenv("RAVEN_JOB_GLOBAL_QUEUE_LIMIT", "600")
    settings = RavenJobRuntimeSettings.from_environment()
    assert (settings.capacity.delivery_concurrency, settings.global_queue_limit) == (8, 600)


class _BurstRepository:
    """Hands out ``answers`` generation jobs and ``deliveries`` delivery jobs, then nothing."""

    def __init__(self, *, answers: int = 0, deliveries: int = 0) -> None:
        self.answers = [SimpleNamespace(id=uuid4(), kind="answer") for _ in range(answers)]
        self.deliveries = [SimpleNamespace(id=uuid4(), kind="answer") for _ in range(deliveries)]
        self.calls: dict[str, int] = {}

    async def call(self, method: str, **_kwargs):
        self.calls[method] = self.calls.get(method, 0) + 1
        if method == "claim_next_generation":
            return self.answers.pop() if self.answers else None
        if method == "claim_next_delivery":
            return self.deliveries.pop() if self.deliveries else None
        return None


def _burst_dispatcher(repository: _BurstRepository, **settings) -> RavenJobDispatcher:
    from scr.integrations.raven_job_capacity import CachedReadinessGate

    async def handler(_job) -> None:
        return None

    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(),
        settings=RavenJobRuntimeSettings(polling_seconds=0.01, **settings),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=handler,
        native_only=True,
        gpu_gate=CachedReadinessGate(lambda: True, cache_seconds=60),
    )
    dispatcher._repo_call = repository.call  # type: ignore[method-assign]

    async def no_notice():
        return None

    dispatcher._claim_failure_notice = no_notice  # type: ignore[method-assign]
    return dispatcher


def _track_running(dispatcher: RavenJobDispatcher, method: str, release: asyncio.Event) -> dict[str, int]:
    seen = {"now": 0, "most": 0, "done": 0}

    async def run(_job) -> None:
        seen["now"] += 1
        seen["most"] = max(seen["most"], seen["now"])
        await release.wait()
        seen["now"] -= 1
        seen["done"] += 1

    setattr(dispatcher, method, run)
    return seen


def test_three_hundred_claimed_answers_run_at_once_from_one_claim_loop() -> None:
    """One claimer keeps up to RAVEN_JOB_DISPATCH_CONCURRENCY answers running."""
    repository = _BurstRepository(answers=310)
    dispatcher = _burst_dispatcher(repository, concurrency=300)

    async def scenario() -> dict[str, int]:
        release = asyncio.Event()
        seen = _track_running(dispatcher, "_run_claimed_generation", release)
        loop = asyncio.create_task(dispatcher._generation_loop())
        for _ in range(500):
            if seen["now"] == 300:
                break
            await asyncio.sleep(0.001)
        claimed_while_full = repository.calls["claim_next_generation"]
        await asyncio.sleep(0.05)
        # Every slot busy: nothing more is claimed until one frees.
        assert repository.calls["claim_next_generation"] == claimed_while_full
        release.set()
        for _ in range(500):
            if seen["done"] == 310:
                break
            await asyncio.sleep(0.001)
        dispatcher.stop()
        await asyncio.wait_for(loop, timeout=1)
        return seen

    seen = asyncio.run(scenario())
    assert (seen["most"], seen["done"]) == (300, 310)


def test_deliveries_run_in_parallel_up_to_their_own_small_bound() -> None:
    """RAVEN_JOB_DELIVERY_CONCURRENCY protects the university's Frappe."""
    repository = _BurstRepository(deliveries=20)
    dispatcher = _burst_dispatcher(repository, capacity=_capacity(delivery_concurrency=3))

    async def scenario() -> dict[str, int]:
        release = asyncio.Event()
        seen = _track_running(dispatcher, "_run_claimed_delivery", release)
        loop = asyncio.create_task(dispatcher._delivery_loop())
        for _ in range(200):
            if seen["now"] == 3:
                break
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)
        assert seen["now"] == 3
        release.set()
        for _ in range(500):
            if seen["done"] == 20:
                break
            await asyncio.sleep(0.001)
        dispatcher.stop()
        await asyncio.wait_for(loop, timeout=1)
        return seen

    seen = asyncio.run(scenario())
    assert (seen["most"], seen["done"]) == (3, 20)


def _capacity(**values):
    from scr.integrations.raven_job_capacity import DispatcherCapacitySettings

    return DispatcherCapacitySettings(**values)


def test_a_closed_gpu_gate_claims_nothing_and_its_answer_is_reused() -> None:
    from scr.integrations.raven_job_capacity import CachedReadinessGate

    checks: list[int] = []
    repository = _BurstRepository(answers=1)
    dispatcher = _burst_dispatcher(repository, capacity=_capacity(gpu_gate_retry_seconds=0.1))

    def closed() -> bool:
        checks.append(1)
        return False

    dispatcher._gpu_gate = CachedReadinessGate(closed, cache_seconds=60)

    async def scenario() -> None:
        loop = asyncio.create_task(dispatcher._generation_loop())
        await asyncio.sleep(0.35)
        dispatcher.stop()
        await asyncio.wait_for(loop, timeout=1)

    asyncio.run(scenario())
    assert "claim_next_generation" not in repository.calls
    assert len(checks) == 1


def test_a_worker_error_still_ends_the_dispatcher_and_frees_its_slot() -> None:
    repository = _BurstRepository(answers=1)
    dispatcher = _burst_dispatcher(repository, concurrency=2)

    async def broken(_job) -> None:
        raise RuntimeError("worker bug")

    dispatcher._run_claimed_generation = broken  # type: ignore[method-assign]
    with pytest.raises(ExceptionGroup):
        asyncio.run(asyncio.wait_for(dispatcher._generation_loop(), timeout=1))


def test_acceptance_with_a_lock_wait_asks_the_acceptor_once_and_names_the_wait(monkeypatch) -> None:
    """RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS: the burst waits in MariaDB, not in a client backoff."""
    from datetime import UTC, datetime

    import scr.integrations.raven_job_service as jobs
    from scr.integrations.raven_native_source import VerifiedRavenSource

    now = datetime(2026, 11, 9, 12, 0, tzinfo=UTC)
    source = VerifiedRavenSource(
        owner_user_id="student-a", assigned_bot_id="bot-a", site="raven.localhost",
        conversation_channel_id="thread-a", message_channel_id="thread-a", source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id="question-a", content="Synthetic verified question", message_created_at=now, role="user",
        source_key="a" * 64, source_revision=1,
    )
    attempts: list[dict[str, object]] = []

    class BusyStore:
        def accept_native_answer(self, **kwargs):
            attempts.append(kwargs)
            raise type("JobQueueFull", (RuntimeError,), {})("rag chat queue is busy")

    def service(wait: float):
        return jobs.RavenJobService(
            session_factory=lambda: None, adapter=SimpleNamespace(site="raven.localhost"),
            global_queue_limit=600, owner_queue_limit=8, native_acceptor_factory=BusyStore,
            native_state_store_factory=lambda: SimpleNamespace(ensure_state=lambda **_kwargs: None),
            accept_lock_wait_seconds=wait,
        )

    monkeypatch.setattr(jobs, "_NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS", (0.0, 0.0))
    with pytest.raises(jobs.RavenJobQueueFull):
        asyncio.run(service(30).accept_verified_raven_source(source))
    assert [attempt["lock_wait_seconds"] for attempt in attempts] == [30.0]
    attempts.clear()
    with pytest.raises(jobs.RavenJobQueueFull):
        asyncio.run(service(0).accept_verified_raven_source(source))
    # 0 keeps the zero-wait lock (no keyword) and the short client backoff.
    assert len(attempts) == 3 and all("lock_wait_seconds" not in attempt for attempt in attempts)
    with pytest.raises(ValueError, match="RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS"):
        service(121)


def test_the_history_exclusions_are_one_store_call_when_the_store_offers_it() -> None:
    """Capacity review 2026-11-09 (D1): one session for the three exclusion lookups."""

    import asyncio
    from types import SimpleNamespace

    import scr.integrations.raven_job_service as jobs

    calls: list[dict] = []

    def separate(**_kwargs):
        raise AssertionError("the separate lookups are not used when the combined one exists")

    handler = object.__new__(jobs.NativeRavenJobGenerationHandler)
    handler._native_store_factory = lambda: SimpleNamespace(
        history_excluded_reply_message_ids=lambda **kwargs: calls.append(kwargs) or frozenset({"r1", "r2"}),
        failure_notice_reply_message_ids=separate, assistant_turn_message_ids=separate,
        incomplete_answer_reply_message_ids=separate,
    )
    handler._chat = SimpleNamespace(_settings=SimpleNamespace(history_limit=12))
    job = SimpleNamespace(site="s.test", channel_id="c1")
    assert asyncio.run(handler._history_excluded_message_ids(access="a", job=job)) == frozenset({"r1", "r2"})
    assert calls == [{"access": "a", "site": "s.test", "channel_id": "c1", "incomplete_limit": 12}]

    handler._native_store_factory = lambda: SimpleNamespace(
        failure_notice_reply_message_ids=lambda **_kwargs: frozenset({"f"}),
        assistant_turn_message_ids=lambda **_kwargs: frozenset({"t"}),
        incomplete_answer_reply_message_ids=lambda **_kwargs: frozenset({"i"}),
    )
    assert asyncio.run(handler._history_excluded_message_ids(access="a", job=job)) == frozenset({"f", "t", "i"})


def test_while_the_model_starts_the_loop_probes_instead_of_claiming_then_resumes() -> None:
    """Plan 2026-11-11 wave 2.4: one readiness probe per step, no claim/requeue churn."""

    repository = _BurstRepository(answers=0)   # resuming is proven by the claim call itself
    dispatcher = _burst_dispatcher(
        repository, capacity=_capacity(gpu_gate_retry_seconds=0.1, cold_start_pause_margin_seconds=10),
    )
    states = ["starting", "starting", "ready"]
    probes: list[bool] = []

    class _Readiness:
        async def state(self, *, require_verified: bool):
            probes.append(require_verified)
            return states.pop(0) if states else "ready"

    dispatcher._model_readiness = _Readiness()
    dispatcher._cold_pause.note_wait(seconds_to_deadline=300)

    async def scenario() -> None:
        loop = asyncio.create_task(dispatcher._generation_loop())
        await asyncio.sleep(0.15)
        claimed_while_starting = repository.calls.get("claim_next_generation", 0)
        await asyncio.sleep(0.4)
        dispatcher.stop()
        await asyncio.wait_for(loop, timeout=1)
        assert claimed_while_starting == 0

    asyncio.run(scenario())
    assert probes[:3] == [True, True, True]
    assert repository.calls.get("claim_next_generation", 0) >= 1 and not dispatcher._cold_pause.active()


def test_the_pause_ends_at_the_margin_before_the_earliest_deadline() -> None:
    from scr.integrations.raven_job_capacity import ColdStartClaimPause

    now = [100.0]
    pause = ColdStartClaimPause(margin_seconds=15, clock=lambda: now[0])
    assert not pause.active()
    pause.note_wait(seconds_to_deadline=300)
    pause.note_wait(seconds_to_deadline=60)   # the earliest deadline governs
    assert pause.active()
    now[0] = 100 + 60 - 15
    assert not pause.active() and not pause.active()   # claims resume and stay resumed
    off = ColdStartClaimPause(margin_seconds=0, clock=lambda: now[0])
    off.note_wait(seconds_to_deadline=300)
    assert not off.enabled and not off.active()


def test_attribution_is_off_by_default_and_never_loses_the_answer() -> None:
    """Plan 2026-11-19 (4.5): the dispatcher's wrapper around ``attribute_citations``."""
    from types import SimpleNamespace

    import anyio

    from scr.integrations.raven_job_service import NativeRavenJobGenerationHandler
    from scr.shared.citation_support import CitationAttributionSettings

    calls: list[dict] = []

    class Assembler:
        def __init__(self, result):
            self.result = result

        def attribute_citations(self, **kwargs):
            calls.append(kwargs)
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    def handler(settings, result):
        item = object.__new__(NativeRavenJobGenerationHandler)
        item._citation_attribution = settings
        item._library_context_assembler = Assembler(result)
        item._thread_limiters = None
        return item

    job = SimpleNamespace(id=uuid4(), accepted_at=None)
    context = SimpleNamespace(prompt=SimpleNamespace(sources=(SimpleNamespace(label="S1", text="x"),)))
    answer = "A sentence without a label."

    async def run(item):
        return await item._attributed_answer(job=job, answer=answer, library_context=context)

    assert anyio.run(run, handler(CitationAttributionSettings(), (answer + "!", 1))) == answer
    assert calls == []
    on = CitationAttributionSettings(enabled=True, min_score=0.5, max_sentences=3)
    assert anyio.run(run, handler(on, ("A sentence without a label [S1].", 1))) == "A sentence without a label [S1]."
    assert calls[-1]["min_score"] == 0.5 and calls[-1]["max_sentences"] == 3
    assert anyio.run(run, handler(on, RuntimeError("reranker down"))) == answer



def test_a_chosen_material_with_no_match_opens_with_the_fixed_line_in_the_question_language(monkeypatch) -> None:
    """Owner decision 2026-11-19: a fixed line, the model's answer after it, and it is off by a setting."""
    from scr.DB.schemas.native_library import MATERIAL_NO_MATCH_LEADS, strip_outside_sources_declarations
    from scr.shared.prompts.settings import PromptSystemSettings

    for lead in MATERIAL_NO_MATCH_LEADS.values():
        # The line never re-enters a prompt as history.
        assert strip_outside_sources_declarations(lead + "\n\nAnswer.") == "Answer."
    assert PromptSystemSettings().no_match_lead_line is True
    assert PromptSystemSettings.from_environment({"RAVEN_ANSWER_NO_MATCH_LEAD_LINE_ENABLED": "false"}).no_match_lead_line is False
    from scr.stores.library.retrieval_context import _outside_sources_instructions
    # With the service's line, the model is no longer asked for its own notice.
    assert "Open with one" in _outside_sources_instructions("en")
    assert "Open with one" not in _outside_sources_instructions("en", service_lead=True)


def test_a_search_that_ran_out_of_time_retries_instead_of_failing(monkeypatch) -> None:
    """Plan 2026-11-23, E16: a slow Qdrant or embedding is transient, not a broken invariant."""
    from scr.stores.library.contracts import LibrarySearchDeadlineExceeded

    world = _cold_upstream_world(
        monkeypatch, failures=1, readiness=_Readiness(),
        error=lambda: LibrarySearchDeadlineExceeded("library search deadline exceeded"),
    )
    _claims(world, 2)

    reschedules = [kwargs for method, kwargs in world.calls if method == "reschedule_pre_dispatch"]
    assert [(kwargs["failure_kind"], kwargs["counts_as_provider_rejection"]) for kwargs in reschedules] == [
        ("library_context_transient", True),
    ]
    assert not any(method == "fail_pre_dispatch" for method, _ in world.calls)
    assert len(world.generated) == 1, "the second attempt answered"


def test_a_lease_store_outage_requeues_the_job_and_never_ends_the_dispatcher(monkeypatch) -> None:
    """Plan 2026-11-23, E14: a Redis error at the channel lease used to escape to the claim loop."""
    world = _cold_upstream_world(monkeypatch, failures=0, readiness=_Readiness())
    handler = world.dispatcher._native_generation_handler
    handler = getattr(handler, "__self__", handler)

    async def down(**_kwargs):
        raise ConnectionError("redis down")

    handler._chat._leases.acquire = down
    asyncio.run(world.dispatcher._run_claimed_generation_in_span(world.job))

    reschedules = [kwargs for method, kwargs in world.calls if method == "reschedule_pre_dispatch"]
    assert [kwargs["failure_kind"] for kwargs in reschedules] == ["channel_lease_unavailable"]
    assert world.generated == [] and not any(method == "fail_pre_dispatch" for method, _ in world.calls)


def test_bounded_worker_failure_does_not_cancel_other_work():
    import scr.integrations.raven_job_service as jobs

    async def scenario():
        dispatcher = object.__new__(jobs.RavenJobDispatcher)
        dispatcher._stop = asyncio.Event()
        dispatcher._settings = SimpleNamespace(polling_seconds=0.001)
        completed = asyncio.Event()
        count = 0

        async def claim():
            nonlocal count
            count += 1
            if count == 1:
                async def fail():
                    raise jobs.RavenNativeSourceUnavailable("synthetic worker failure")
                return fail
            if count == 2:
                async def finish():
                    completed.set()
                    dispatcher.stop()
                return finish
            return None

        await dispatcher._bounded_claim_loop(2, claim)
        assert completed.is_set()

    asyncio.run(scenario())


def test_question_quota_reaches_atomic_coordinator_and_refusal_is_not_retried(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from scr.DB.crud import StudentQuestionQuota, StudentQuestionQuotaExceeded
    from scr.integrations.raven_native_source import RavenNativeJobLifecycle
    seen = []
    quota = StudentQuestionQuota(since=datetime.now(UTC) - timedelta(minutes=5), limit=10)
    class Store:
        def accept_native_answer(self, **kwargs):
            seen.append(kwargs["question_quota"])
            raise StudentQuestionQuotaExceeded("student question limit reached")
    _, service, source, sleeps = _native_acceptance_fixture(monkeypatch, Store)
    lifecycle = RavenNativeJobLifecycle(source_adapter=None, job_service=service)
    with pytest.raises(StudentQuestionQuotaExceeded):
        asyncio.run(lifecycle.accept_verified_source(source, question_quota=quota))
    assert seen == [quota] and sleeps == []


def test_delivery_backoff_bounds_are_typed_and_zero_jitter_is_supported(monkeypatch):
    from dataclasses import replace
    settings = RavenJobRuntimeSettings()
    for changes in ({"delivery_retry_max_seconds": float("nan")},
                    {"delivery_retry_max_seconds": 0}, {"delivery_retry_jitter_fraction": 1.1}):
        with pytest.raises(ValueError):
            replace(settings, **changes)
    monkeypatch.setenv("RAVEN_JOB_DELIVERY_RETRY_JITTER_FRACTION", "0")
    assert RavenJobRuntimeSettings.from_environment().delivery_retry_jitter_fraction == 0


def test_failure_notice_errors_and_invalid_receipts_share_bounded_backoff(monkeypatch):
    import scr.integrations.raven_job_service as jobs
    monkeypatch.setattr(jobs.random, "uniform", lambda low, high: high)
    job = _failed_job("library_context_unavailable")
    job.attempts = 3
    for outcome, expected in (
        (RavenDeliveryError("upstream limit", retry_after_seconds=60), 60),
        (lambda payload: RavenDeliveryReceipt(payload.job_id, None), 48),
    ):
        dispatcher, calls = _notice_dispatcher(_NoticeDelivery(outcome))
        asyncio.run(dispatcher._run_claimed_failure_notice(job))
        assert calls[0][1]["delay_seconds"] == pytest.approx(expected)


def test_a_qdrant_transport_error_wrapped_without_from_is_transient() -> None:
    """qdrant-client raises ``ResponseHandlingException(e)`` with no ``from``.

    The 2026-11-29 burst failed a question on a keep-alive race this way: the
    transport error sat in ``source``, so the question was failed outright
    instead of waiting for its next attempt.  A parse error stays terminal.
    """
    import httpx
    import scr.integrations.raven_job_service as jobs
    from qdrant_client.http.exceptions import ResponseHandlingException
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable

    def raised(source: Exception) -> LibraryRetrievalUnavailable:
        try:
            try:
                raise ResponseHandlingException(source)
            except ResponseHandlingException as error:
                raise LibraryRetrievalUnavailable("library retrieval is unavailable") from error
        except LibraryRetrievalUnavailable as error:
            return error

    assert jobs._is_transient_library_transport_failure(
        raised(httpx.RemoteProtocolError("Server disconnected without sending a response."))
    ) is True
    assert jobs._is_transient_library_transport_failure(raised(httpx.ReadError("reset"))) is True
    assert jobs._is_transient_library_transport_failure(raised(ValueError("bad payload"))) is False


def _deadline_handler(calls, *, result=True, reserve=0.0):
    import scr.integrations.raven_job_service as jobs

    handler = object.__new__(jobs.NativeRavenJobGenerationHandler)
    handler._generation_min_remaining_seconds = reserve

    async def native_call(method, **kwargs):
        calls.append((method, kwargs))
        return result

    handler._native_call = native_call
    return handler


def _deadline_job(seconds_since_acceptance: float):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    accepted = datetime.now(UTC) - timedelta(seconds=seconds_since_acceptance)
    return accepted, SimpleNamespace(id=uuid4(), lease_fence=3, rag_library_selection_json="{}", accepted_at=accepted)


def test_no_generation_starts_inside_the_reserve_before_the_deadline() -> None:
    """2026-11-29: 63 generations began 0-3 s before 600 s and were left ``uncertain``."""

    import asyncio
    from datetime import timedelta

    import scr.integrations.raven_job_service as jobs

    calls: list = []
    handler = _deadline_handler(calls, reserve=30.0)
    accepted, job = _deadline_job(580)  # 20 s left, under the 30 s reserve
    with pytest.raises(jobs.NativeLibraryDeadlineExceeded):
        asyncio.run(handler._native_library_remaining_or_fail(job, minimum_seconds=30.0))
    assert calls == [("fail_native_library_pre_dispatch_if_deadline_exhausted",
                      {"job_id": job.id, "lease_fence": 3,
                       "accepted_deadline": accepted + timedelta(seconds=600) - timedelta(seconds=30)})]
    calls.clear()
    _, roomy = _deadline_job(500)  # 100 s left
    remaining = asyncio.run(handler._native_library_remaining_or_fail(roomy, minimum_seconds=30.0))
    assert remaining is not None and 95 < remaining <= 100 and calls == []


def test_a_retrieval_error_after_the_deadline_is_labelled_a_deadline_expiry() -> None:
    import asyncio

    calls: list = []
    handler = _deadline_handler(calls)
    _, late = _deadline_job(601)
    assert asyncio.run(handler._failed_at_native_deadline(late)) is True
    assert [c[0] for c in calls] == ["fail_native_library_pre_dispatch_if_deadline_exhausted"]
    calls.clear()
    _, early = _deadline_job(100)
    assert asyncio.run(handler._failed_at_native_deadline(early)) is False and calls == []


def test_the_generation_reserve_setting_is_bounded(monkeypatch) -> None:
    import scr.integrations.raven_job_service as jobs

    assert jobs.RavenJobRuntimeSettings().generation_min_remaining_seconds == 30.0
    monkeypatch.setenv("RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS", "45")
    assert jobs.RavenJobRuntimeSettings.from_environment().generation_min_remaining_seconds == 45.0
    for bad in ("-1", "301", "nan", "soon"):
        monkeypatch.setenv("RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS", bad)
        with pytest.raises(ValueError):
            jobs.RavenJobRuntimeSettings.from_environment()
