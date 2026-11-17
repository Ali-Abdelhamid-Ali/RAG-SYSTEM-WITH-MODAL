"""Real native handler/delivery/sink ordering, with in-memory persistence only.

The store can expose a committed answer before its worker thread returns. This
models the visibility window without SQL, network, extracted AST or sleeps.
Receipt completeness is not remote persistence or successful delivery proof.
"""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
import hashlib
import threading
from types import SimpleNamespace
from uuid import UUID

import pytest

import scr.integrations.raven_job_service as jobs
from scr.DB.crud.jobs import PreDispatchRescheduleResult
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.integrations.model_telemetry import (
    ModelInvocationFinish, PromptMessageSnapshot, TraceModelRunRecorder,
)
from scr.integrations.raven_chat_service import ModelAnswer
from scr.integrations.raven_job_contract import RavenDeliveryReceipt
from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator
from scr.stores.library.retrieval_context import (
    LibrarySelection, PreparedNativeLibraryContext, RetrievalDecision,
)
from scr.trace_export import BoundedJobTraceSink, JobTraceFactBuffer, JobTraceRecord
from scr.trace_langsmith import build_langsmith_runs, build_verification_receipt
from scr.trace_redaction import TraceRedactor
from tools.langsmith_verification import langsmith_linkage as verifier


BRANCHES = {
    "model": "persist_native_answer_if_fenced",
    "clarification": "persist_native_no_context_answer_if_fenced",
    "course_choice": "persist_native_assistant_answer_if_fenced",
}
NOW = datetime(2026, 10, 14, tzinfo=UTC)


class RetirementBarrier:
    def acquire_worker(self, **kwargs):
        return SimpleNamespace(close=lambda: None)


class Lease:
    async def assert_held(self):
        return None

    async def release(self):
        return None


class Leases:
    async def acquire(self, **kwargs):
        return Lease()


def _readback(payloads, receipt):
    """Represent the exact outbound payloads as an offline SDK readback graph."""
    runs = {str(row["id"]): deepcopy(row) for row in payloads}
    for run in runs.values():
        run["child_runs"] = []
    for run in runs.values():
        if run["parent_run_id"] is not None:
            runs[str(run["parent_run_id"])]["child_runs"].append(run)
    root = runs[receipt["root_run_id"]]
    root["url"] = f"https://smith.langchain.com/o/{UUID(int=11)}/projects/p/{UUID(int=12)}/r/{receipt['root_run_id']}"
    return root


async def _scenario(branch, *, persistence_fails):
    source = VerifiedRavenSource(
        owner_user_id="fixture", assigned_bot_id="bot", site="raven.localhost",
        conversation_channel_id="thread", message_channel_id="thread", source_title=None,
        channel_created_at=NOW, channel_last_activity_at=NOW, last_activity_is_creation_fallback=False,
        message_id="source", content="Fixture question?", message_created_at=NOW,
        role="user", source_key="a" * 64, source_revision=1,
    )
    job = SimpleNamespace(
        id=UUID(int=91), chat_id=None, kind="answer", question=source.content,
        question_digest=source.question_digest, question_message_id=source.message_id,
        owner_user_id=source.owner_user_id, owner_identity_epoch="a" * 64, site=source.site, channel_id="thread",
        source_revision=1, lease_fence=10, reply_message_id=None,
    )
    if branch == "course_choice":
        # Exercise the actual assistant-command branch, including its persistence
        # helper; an unavailable course catalogue returns its fixed reply.
        job.answer_reason = jobs.ASSISTANT_TURN_IMAGE_REASON
    if branch == "clarification":
        selection = NativeLibrarySelection.from_values(course_ref="course/" + "a" * 64)
        job.rag_library_selection_json = selection.canonical_json
        job.rag_library_selection_digest = selection.digest
        job.rag_library_selection_version = 1

    visible, resume = threading.Event(), threading.Event()
    state = {"state": "generating", "answer": None, "persist_returned": False,
             "persist_calls": 0, "delivered": False, "model_calls": 0}
    exports = []

    class Loader:
        def load_job_trace(self, job_id):
            assert job_id == job.id
            return JobTraceRecord(
                job_id=job.id, kind="answer", state=state["state"], owner_user_id=job.owner_user_id,
                site=job.site, channel_id=job.channel_id, question_message_id=job.question_message_id,
                question_text=job.question, answer_text=state["answer"], accepted_at=NOW, completed_at=NOW,
            )

    class Exporter:
        async def export(self, trace):
            payloads = build_langsmith_runs(trace, project_name="fixture")
            exports.append((payloads, build_verification_receipt(payloads, mode="full")))

    sink = BoundedJobTraceSink(
        loader=Loader(), exporter=Exporter(), redactor=TraceRedactor(mode="full", pseudonym_key=b"k" * 32),
        capacity=2, max_age_seconds=60,
    )
    assert sink.record_verification_event(job.id, "claim", attempts=1, lease_fence=10) is not None
    recorder = TraceModelRunRecorder(sink, clock=lambda: NOW)

    class Model:
        async def generate_with_telemetry(self, *, invocation, messages, **kwargs):
            assert branch == "model"
            state["model_calls"] += 1
            # The fake provider snapshots the actual messages and invocation
            # passed by the real handler. Capture internals have separate tests.
            actual = replace(invocation, prompt_snapshot_complete=True,
                             prompt_messages=tuple(PromptMessageSnapshot(m.role, m.content) for m in messages))
            await recorder.start(actual)
            await recorder.finish(actual, ModelInvocationFinish(
                outcome="succeeded", latency_ms=1, raw_completion="Fixture answer"))
            return ModelAnswer(text="Fixture answer", finish_reason="stop")

    def persist(**kwargs):
        assert kwargs["job_id"] == job.id and kwargs["lease_fence"] == 10
        state["persist_calls"] += 1
        if persistence_fails:
            raise RuntimeError("synthetic persistence failure")
        state["answer"] = kwargs["content"]
        state["state"] = "answered"
        visible.set()
        assert resume.wait(5), "synthetic persistence release deadline"
        state["persist_returned"] = True

    store = SimpleNamespace(reconcile_native_persisted_answer=lambda **kwargs: False,
                            **{BRANCHES[branch]: persist})
    context = SimpleNamespace(prepare=lambda **kwargs: PreparedNativeLibraryContext(
        RetrievalDecision(LibrarySelection("course/" + "a" * 64), (), "not_configured", True),
        None, "Which condition are you referring to?", source.content, terminal_outcome="clarification",
    ))
    handler = jobs.NativeRavenJobGenerationHandler(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_leases=Leases(), _memory=SQLChatMemoryOrchestrator(token_budget=6000),
            _llm=Model(), _settings=SimpleNamespace(history_limit=20, request_timeout_seconds=60,
                                                   medmo_model="fixture", max_new_tokens=512)),
        history_provider=SimpleNamespace(history_through_source=lambda **kwargs: (source,)),
        native_store_factory=lambda: store, library_context_assembler=context, trace_sink=sink,
    )
    handler._load_native_memory = lambda **kwargs: SimpleNamespace(
        summary=None, summary_watermark_message_id=None, facts=())

    async def repo_call(method, **kwargs):
        if method == "mark_generation_started":
            return None
        assert persistence_fails
        if method == "mark_ambiguous_failure":
            state["state"] = "uncertain"
            result = None
        else:
            assert method == "reschedule_pre_dispatch"
            state["state"] = "failed"
            result = PreDispatchRescheduleResult.EXHAUSTED
        # Same post-transaction seam as the real repository adapter, with no DB.
        jobs._submit_trace_after_transition(sink, method, kwargs, result)
        return result

    handler._repo_call = repo_call
    # _native_call is deliberately NOT replaced: it runs the fake store in the
    # real worker-thread boundary and retains the actual transition hook.
    task = asyncio.create_task(handler(job))
    if persistence_fails:
        await asyncio.wait_for(task, 5)
        assert state["persist_calls"] == 1 and not visible.is_set()
        assert not state["delivered"] and state["answer"] is None
        assert sink.pending() == 1
        assert await sink.drain_once() == 1
        payloads, receipt = exports[0]
        root = _readback(payloads, receipt)
        assert root["extra"]["metadata"]["job_state"] in {"failed", "uncertain"}
        with pytest.raises(verifier.LinkageRefused, match="root_state_inconsistent"):
            verifier._verify_trace(root, receipt, job.question, {})
    else:
        async def deliver(payload):
            assert visible.is_set() and not state["persist_returned"]
            return RavenDeliveryReceipt(job_id=job.id, raven_reply_message_id=str(payload.reply_message_id))

        dispatcher = jobs.RavenJobDispatcher(
            session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()),
            delivery_client=SimpleNamespace(deliver=deliver), settings=jobs.RavenJobRuntimeSettings(),
            native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=lambda job: None,
            trace_sink=sink, retirement_worker_barrier=RetirementBarrier(),
        )

        async def worker_call(method, **kwargs):
            assert visible.is_set()
            if method == "load_native_answer_lms_provenance_for_delivery":
                return ()
            if method == "load_native_answer_for_delivery":
                return state["answer"]
            assert method == "record_native_delivery_receipt_and_enqueue_followups"
            state["state"], state["delivered"] = "delivered", True

        dispatcher._native_worker_call = worker_call
        dispatcher._schedule_job_preview = lambda *args, **kwargs: None
        try:
            assert await asyncio.to_thread(visible.wait, 5), state["state"]
            assert not task.done() and not state["persist_returned"]
            await dispatcher._run_claimed_delivery(job)
            assert state["delivered"] and sink.pending() == 1
            assert await sink.drain_once() == 1
            assert len(exports) == 1 and sink.counters.exported == 1
            payloads, receipt = exports[0]
            assert receipt["completeness"]["complete"], receipt["completeness"]["reasons"]
            root = _readback(payloads, receipt)
            answer = state["answer"]
            observation = {"reply_text_sha256": hashlib.sha256(answer.encode()).hexdigest(),
                           "reply_text_utf8_bytes": len(answer.encode())}
            _, count = verifier._verify_trace(root, receipt, job.question, observation)
            assert count == len(payloads)
            # The acceptance check above used offline readback only; no remote
            # persistence is claimed. Crucially, persistence has not returned.
            assert not task.done() and not state["persist_returned"]
        finally:
            resume.set()
            await asyncio.wait_for(task, 5)
        assert state["persist_calls"] == 1 and state["persist_returned"]
    assert state["model_calls"] == (1 if branch == "model" else 0)
    assert sink.pending() == 0 and len(exports) == 1


@pytest.mark.parametrize("branch", tuple(BRANCHES))
def test_delivery_can_drain_complete_trace_before_persistence_returns(branch):
    asyncio.run(_scenario(branch, persistence_fails=False))


@pytest.mark.parametrize("branch", tuple(BRANCHES))
def test_early_generation_marker_does_not_verify_failed_persistence(branch):
    asyncio.run(_scenario(branch, persistence_fails=True))


@pytest.mark.parametrize("tracing", (False, True), ids=("tracing-off", "tracing-full"))
@pytest.mark.parametrize("missing", ("kind", "attempts", "lease_fence"))
def test_missing_capture_metadata_reaches_original_business_boundary(monkeypatch, tracing, missing):
    """Capture must not add an exception before the original job validation.

    A missing fence is still invalid for the business contract. Stop at that
    boundary deliberately, rather than claiming such a job can execute safely.
    Existing dispatcher tests exercise full flows with legacy kind/attempt fakes.
    """
    class BusinessBoundaryReached(Exception):
        pass

    job = SimpleNamespace(id=UUID(int=92), kind="answer", attempts=1, lease_fence=10)
    delattr(job, missing)
    buffer = JobTraceFactBuffer()
    sink = SimpleNamespace(captures_full_text=tracing, record_verification_event=buffer.verification_event)
    dispatcher = jobs.RavenJobDispatcher(
        session_factory=lambda: None, chat_service=SimpleNamespace(_llm=object()),
        delivery_client=SimpleNamespace(), settings=jobs.RavenJobRuntimeSettings(),
        native_worker_store_factory=lambda: SimpleNamespace(), native_generation_handler=lambda job: None,
        trace_sink=sink, retirement_worker_barrier=RetirementBarrier(),
    )

    def original_boundary(actual):
        assert actual is job
        raise BusinessBoundaryReached()

    monkeypatch.setattr(jobs, "_native_library_accepted_deadline", original_boundary)
    with pytest.raises(BusinessBoundaryReached):
        asyncio.run(dispatcher._run_claimed_generation_in_span(job))
    facts = buffer.take(job.id)
    if not tracing or missing == "kind":
        assert facts is None  # No invented claim, token, or first attempt.
    else:
        assert facts.verification.loss_detected is True
        assert facts.verification.lifecycle_started is False
        assert facts.verification.last_attempt is None
        assert facts.verification.lease_fence is None
