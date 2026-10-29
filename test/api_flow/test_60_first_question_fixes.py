"""First-question fixes (2026-10-11), through the real app and the real dispatcher.

api-flow-marker: p15-test-first-question-fixes-v1

The first real question on the new Modal account
(``.cache/first-question-20261011/receipt.json``) was delivered, and exposed
four behaviours these tests now pin end to end, with the model gateway and
Raven played by the in-process fakes (no network, no paid call):

* each question reserved three full-price ``answer`` units (answer, summary,
  title); it now reserves one ``answer`` plus, once per conversation, one
  ``auxiliary`` title, and a summary only when history needs compacting;
* a terminally failed job left the Raven thread ``accepted`` forever; it now
  delivers a short, closed Arabic notice through the same signed callback;
* a question arriving while the model is cold failed at the 90-second
  embedding timeout; the dispatcher now waits a bounded cold start out;
* opening a chat now wakes the model with one ledger-free ``/readyz``.
"""
from __future__ import annotations

import os
from pathlib import Path
import time

from sqlalchemy import text

from scr.integrations.raven_job_contract import (
    FAILURE_NOTICE_GENERAL,
    FAILURE_NOTICE_LIBRARY,
    FAILURE_NOTICE_TEXTS,
)
from scr.model_cost_ledger import LEDGER_PATH_ENV, ledger_state
from scr.shared.lms_access import LMS_ACCESS_CONTRACT
from uuid import uuid4

from . import _harness as h
from . import _journey as j

#: What the first real question reserved (receipt ``ledger_reservations``):
#: the answer, then the summary and the title, all priced as ``answer``.
BEFORE_FIRST_QUESTION = {"answer": 3, "auxiliary": 0, "embedding": 0, "rerank": 0}


def _units() -> dict[str, int]:
    return dict(ledger_state(Path(os.environ[LEDGER_PATH_ENV])).units_by_category)


def _ask(ctx: j.JourneyContext, question: str, *, channel: str = j.CHANNEL_A, owner: str = h.STUDENT_A,
         selection: bool = False) -> tuple[str, dict]:
    message = ctx.bridge.post(channel, question)
    payload = j.job_body(ctx, owner=owner, channel=channel, message_id=message.message_id, question=question,
                         selection=selection)
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=owner, channel=channel), 202)
    ctx.api.settle()
    status = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(owner, channel, message.message_id),
                         owner=owner, channel=channel))
    return message.message_id, status


def _jobs(api, kind: str) -> list[tuple]:
    with api.app.state.raven_chat_session_factory() as session:
        return list(session.execute(text(
            "SELECT state, failure_kind FROM rag_chat_jobs WHERE kind = :kind ORDER BY accepted_at"
        ), {"kind": kind}))


def _delta(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    return {name: after[name] - before[name] for name in after}


# ---------------------------------------------------------------------------
# Issue 4: reservations per question, before and after
# ---------------------------------------------------------------------------


def test_a_question_reserves_one_answer_and_the_title_once_per_conversation(db, start_api):
    api = start_api("native", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    start = _units()

    _, first = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert first["status"] == "delivered", first
    after_first = _units()
    _, second = _ask(ctx, "And what electrolyte disturbances should I monitor?")
    assert second["status"] == "delivered", second
    after_second = _units()

    first_question = _delta(after_first, start)
    second_question = _delta(after_second, after_first)
    # After: one answer, plus the conversation's single title under auxiliary.
    assert first_question == {"answer": 1, "auxiliary": 1, "embedding": 0, "rerank": 0}
    # A follow-up pays for its answer only: no second title, no summary yet.
    assert second_question == {"answer": 1, "auxiliary": 0, "embedding": 0, "rerank": 0}
    assert first_question["answer"] < BEFORE_FIRST_QUESTION["answer"]
    # Every reservation matches one gateway completion, and nothing else ran.
    assert len(api.world.gateway.chat_requests) == sum(after_second.values()) - sum(start.values()) == 3
    assert [state for state, _ in _jobs(api, "title")] == ["delivered"]
    # Summary intents were resolved without a model call.
    assert [state for state, _ in _jobs(api, "summary")] == ["delivered", "delivered"]


def test_a_summary_runs_once_history_needs_compacting_and_is_auxiliary(db, start_api):
    # A tiny memory budget makes the very first turn exceed half of it, so
    # this run proves the other branch: compaction due -> one auxiliary call.
    api = start_api("native", workers=True, env={"RAVEN_CHAT_MEMORY_TOKEN_BUDGET": "40"})
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    start = _units()
    _, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert outcome["status"] == "delivered", outcome
    assert _delta(_units(), start) == {"answer": 1, "auxiliary": 2, "embedding": 0, "rerank": 0}
    with api.app.state.raven_chat_session_factory() as session:
        summaries = session.execute(text(
            "SELECT COUNT(*) FROM user_memory_facts WHERE record_type = 'conversation_state' AND summary IS NOT NULL"
        )).scalar_one()
    assert summaries == 1


# ---------------------------------------------------------------------------
# Issue 2: a failed job tells the student, in Arabic, through the callback
# ---------------------------------------------------------------------------


def test_a_failed_library_job_delivers_the_closed_arabic_notice_and_never_feeds_it_back(db, start_api, monkeypatch):
    from scr.stores.library.retrieval_context import LibraryRetrievalUnavailable, NativeLibraryContextAssembler

    api = start_api("native+library", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()

    def unavailable(self, **_kwargs):
        # A deterministic (non-transport) retrieval refusal: the first
        # question's attempt-1 failure class, ``library_context_unavailable``.
        raise LibraryRetrievalUnavailable("hybrid library retrieval is unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(NativeLibraryContextAssembler, "prepare", unavailable)
        message_id, status = _ask(ctx, "What does my note say about diuretics?", selection=True)
    assert status["status"] == "failed", status
    notices = [d for d in api.world.bridge.deliveries if d["question_message_id"] == message_id]
    assert [d["reply"] for d in notices] == [FAILURE_NOTICE_LIBRARY]
    notice = notices[0]
    # Same signed callback and wire shape as an answer; nothing internal.
    # ``lms_access_contract``/``lms_source_lessons`` joined the callback with
    # the native lesson authorization (6ff4e8e); a notice cites no lesson.
    assert set(notice) == {"job_id", "owner_user_id", "channel_id", "question_message_id", "source_revision",
                           "reply_message_id", "question_digest", "reply",
                           "lms_access_contract", "lms_source_lessons"}
    assert notice["lms_access_contract"] == LMS_ACCESS_CONTRACT and notice["lms_source_lessons"] == []
    assert "library_context" not in notice["reply"] and "diuretics" not in notice["reply"]
    with api.app.state.raven_chat_session_factory() as session:
        state, failure, reply = session.execute(text(
            "SELECT state, failure_kind, raven_reply_message_id FROM rag_chat_jobs WHERE question_message_id = :m"
        ), {"m": message_id}).one()
    # The job stays failed (the status API keeps telling the truth); the
    # callback-confirmed Raven name is bound so the notice is sent once.
    assert (state, failure, reply) == ("failed", "library_context_unavailable", notice["reply_message_id"])

    # The notice is a bot message in the thread but never conversation input.
    before = len(api.world.gateway.chat_requests)
    _, follow = _ask(ctx, "Then summarise the role of diuretics in congestion.", selection=True)
    assert follow["status"] == "delivered", follow
    prompts = " ".join(str(request["messages"]) for request in api.world.gateway.chat_requests[before:])
    assert FAILURE_NOTICE_LIBRARY not in prompts
    assert len([d for d in api.world.bridge.deliveries if d["question_message_id"] == message_id]) == 1


def test_a_stale_source_failure_sends_no_notice(db, start_api):
    """A student who edited the question gets the new revision's answer, not a notice."""

    api = start_api("native", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    message = ctx.bridge.post(j.CHANNEL_A, "Original question about beta blockers?")
    payload = j.job_body(ctx, owner=h.STUDENT_A, channel=j.CHANNEL_A, message_id=message.message_id,
                         question=message.content, selection=False)
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=j.CHANNEL_A), 202)
    # The source changes before the dispatcher runs, so the job fails stale.
    message.content = "Edited question about ACE inhibitors?"
    api.settle()
    with api.app.state.raven_chat_session_factory() as session:
        state, failure = session.execute(text(
            "SELECT state, failure_kind FROM rag_chat_jobs WHERE question_message_id = :m"
        ), {"m": message.message_id}).one()
    assert state == "failed" and failure in {"native_source_stale", "stale_source"}
    assert [d for d in api.world.bridge.deliveries if d["question_message_id"] == message.message_id] == []


# ---------------------------------------------------------------------------
# Issue 1b: a cold model is waited out, within a hard bound
# ---------------------------------------------------------------------------


def test_a_question_arriving_cold_waits_for_the_model_instead_of_failing(db, start_api):
    api = start_api("native", workers=True, env={
        "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "60", "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS": "0.5",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    gateway = api.world.gateway
    gateway.readiness_script = ["starting", "starting"]
    _, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert outcome["status"] == "delivered", outcome
    assert gateway.readiness_requests >= 3, "the dispatcher must ask again until the model is ready"
    # No model request was sent while the gateway reported a cold start.
    assert len(gateway.chat_requests) == 2  # the answer, then the title
    assert outcome.get("terminal") is not None


def test_a_ready_gateway_whose_upstream_still_refuses_defers_the_first_retrieval_and_delivers(db, start_api):
    """M13 T4: /readyz said ready, the first two query embeddings met a gateway 502.

    Measured on 2026-10-12: the first question after idle failed
    ``library_context_unavailable``.  Within the cold-start budget it now
    waits, with no provider rejection counted and no answer call made, and is
    delivered once the upstream serves.
    """

    api = start_api("native+library", workers=True, env={
        "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "60", "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS": "0.5",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    gateway = api.world.gateway
    start = _units()
    embeddings_before = len(gateway.embedding_inputs)
    gateway.embedding_failure_script = [502, 502]

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "delivered", outcome
    assert gateway.embedding_failure_script == []
    with api.app.state.raven_chat_session_factory() as session:
        state, failure, rejections = session.execute(text(
            "SELECT state, failure_kind, pre_dispatch_retry_count FROM rag_chat_jobs"
            " WHERE question_message_id = :m AND kind = 'answer'"
        ), {"m": message_id}).one()
    assert (state, failure, rejections) == ("delivered", None, 0)
    # No extra paid call: the two refused query embeddings and the one that
    # was served, then one answer (and the conversation's title).
    assert len(gateway.embedding_inputs) - embeddings_before == 3
    spent = _delta(_units(), start)
    assert spent["answer"] == 1 and spent["embedding"] == 3, spent
    assert FAILURE_NOTICE_LIBRARY not in [d["reply"] for d in api.world.bridge.deliveries]


def _library_world(start_api, env: dict[str, str]):
    api = start_api("native+library", workers=True, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    return api, ctx


def _answer_job(api, message_id: str) -> tuple[str, str | None]:
    with api.app.state.raven_chat_session_factory() as session:
        return tuple(session.execute(text(
            "SELECT state, failure_kind FROM rag_chat_jobs WHERE question_message_id = :m AND kind = 'answer'"
        ), {"m": message_id}).one())


def test_an_upstream_that_keeps_refusing_is_retried_only_up_to_the_cap(db, start_api):
    """Readiness says verified ready, the gateway keeps answering 502 (or a static 503).

    The job is requeued twice, then fails as before: three paid query
    embeddings and no answer call, not one embedding per poll for 360 s.
    """

    api, ctx = _library_world(start_api, {
        "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "60", "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS": "0.5",
    })
    gateway = api.world.gateway
    gateway.embedding_failure_script = [502, 503, 502, 502, 502]
    start = _units()
    embeddings_before = len(gateway.embedding_inputs)
    started = time.monotonic()

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "failed", outcome
    assert _answer_job(api, message_id) == ("failed", "library_context_unavailable")
    assert len(gateway.embedding_inputs) - embeddings_before == 3
    spent = _delta(_units(), start)
    assert spent["embedding"] == 3 and spent["answer"] == 0, spent
    assert time.monotonic() - started < 20


def test_a_cold_upstream_beyond_the_budget_still_fails_as_before(db, start_api):
    """The budget ends the wait: readiness stays cold past it, the retrieval is refused again, it fails."""

    api, ctx = _library_world(start_api, {
        "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "2", "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS": "0.5",
    })
    gateway = api.world.gateway
    gateway.embedding_failure_script = [502] * 10
    # Ready for the first claim, then cold for longer than the 2 s budget.
    gateway.readiness_script = ["ready"] + ["starting"] * 50
    readiness_before = gateway.readiness_requests
    start = _units()
    embeddings_before = len(gateway.embedding_inputs)
    started = time.monotonic()

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "failed", outcome
    assert _answer_job(api, message_id) == ("failed", "library_context_unavailable")
    # One refused retrieval before the wait, one after the budget ran out
    # (only the first, on a machine slow enough to spend the budget inside
    # it): fewer than the cap allows (3), so only the budget can have ended it.
    refused = len(gateway.embedding_inputs) - embeddings_before
    assert 1 <= refused <= 2
    if refused == 2:  # it waited: at least the first claim, one cold answer, the last claim
        assert gateway.readiness_requests - readiness_before >= 3
    assert _delta(_units(), start)["answer"] == 0
    assert time.monotonic() - started < 20


def test_a_cold_upstream_with_the_wait_disabled_fails_at_once(db, start_api):
    api, ctx = _library_world(start_api, {"RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "0"})
    api.world.gateway.embedding_failure_script = [502]
    start = _units()

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "failed", outcome
    assert _answer_job(api, message_id) == ("failed", "library_context_unavailable")
    assert _delta(_units(), start)["answer"] == 0


def test_a_cold_start_longer_than_the_budget_proceeds_rather_than_waiting_forever(db, start_api):
    api = start_api("native", workers=True, env={
        "RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS": "1", "RAVEN_JOB_MODEL_COLD_START_POLL_SECONDS": "0.5",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    api.world.gateway.readiness_script = ["starting"] * 50
    started = time.monotonic()
    _, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    # The (fake) model answers once asked: the bound ended the wait.
    assert outcome["status"] == "delivered", outcome
    assert time.monotonic() - started < 20


# ---------------------------------------------------------------------------
# Issue 1a: opening a chat wakes the model once, without student text
# ---------------------------------------------------------------------------


def _open(ctx: j.JourneyContext, channel: str = j.CHANNEL_A, owner: str = h.STUDENT_A) -> dict:
    event = {"ui_session_id": str(uuid4()), "event_id": str(uuid4()), "event_type": "open"}
    return j.ok(j.meta(ctx, "POST", j.chat_path(ctx, channel, "/events"), owner=owner, channel=channel, json_body=event))


def _wait_for(predicate, *, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def test_opening_a_chat_sends_one_deduplicated_readiness_wake(db, start_api):
    api = start_api("native", ledger=False)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    gateway = api.world.gateway
    assert _open(ctx) == {"status": "recorded"}
    assert _wait_for(lambda: gateway.readiness_requests == 1)
    # Re-opening the same conversation within the cooldown does not wake again.
    assert _open(ctx) == {"status": "recorded"}
    time.sleep(0.3)
    assert gateway.readiness_requests == 1
    # The wake is not a model call and needs no ledger.
    assert gateway.chat_requests == [] and gateway.embedding_inputs == []
    calls = [call for call in api.world.router.calls_to(h.GATEWAY_HOST)]
    assert [(call.method, call.path, call.body) for call in calls] == [("GET", "/readyz", b"")]


def test_wake_on_open_can_be_switched_off(db, start_api):
    api = start_api("native", ledger=False, env={"RAVEN_CHAT_WAKE_ON_OPEN": "false"})
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    assert _open(ctx) == {"status": "recorded"}
    time.sleep(0.3)
    assert api.world.gateway.readiness_requests == 0


def test_every_notice_text_is_closed_short_and_arabic():
    for notice in FAILURE_NOTICE_TEXTS:
        assert len(notice.encode("utf-8")) < 300
        assert sum("؀" <= char <= "ۿ" for char in notice) > len(notice) // 2
    assert FAILURE_NOTICE_GENERAL != FAILURE_NOTICE_LIBRARY
