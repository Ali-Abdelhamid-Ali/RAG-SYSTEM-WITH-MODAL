"""First-question fixes (2026-10-11), through the real app and the real dispatcher.

api-flow-marker: p15-test-first-question-fixes-v1

The first real question on the new Modal account
(``.cache/first-question-20261011/receipt.json``) was delivered, and exposed
four behaviours these tests now pin end to end, with the model gateway and
Raven played by the in-process fakes (no network, no paid call):

* each question made three model completions (answer, summary, title); it
  now makes one answer, and a summary only when history needs compacting
  (no title job since 2026-11-02: no REST consumer shows a title);
* a terminally failed job left the Raven thread ``accepted`` forever; it now
  delivers a short, closed Arabic notice through the same signed callback;
* a question arriving while the model is cold failed at the 90-second
  embedding timeout; the dispatcher now waits a cold start out in its durable
  queue, up to one deadline from acceptance (2026-11-01: 480 s by default,
  with no count cap);
* opening a chat now wakes the model with one ``/readyz``.
"""
from __future__ import annotations

import time

from sqlalchemy import text

from scr.integrations.raven_job_contract import (
    FAILURE_NOTICE_GENERAL,
    FAILURE_NOTICE_LIBRARY,
    FAILURE_NOTICE_TEXTS,
)
from scr.shared.lms_access import LMS_ACCESS_CONTRACT
from uuid import uuid4

from . import _harness as h
from . import _journey as j

#: What the first real question made: the answer, then the summary and the
#: title, three model completions in all.
BEFORE_FIRST_QUESTION = {"chat": 3, "embedding": 0}


def _calls(api) -> dict[str, int]:
    """Model calls the fake gateway received, by kind (no cost ledger exists)."""
    gateway = api.world.gateway
    return {"chat": len(gateway.chat_requests), "embedding": len(gateway.embedding_inputs)}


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
# Issue 4: model calls per question, before and after
# ---------------------------------------------------------------------------


def test_a_question_makes_one_answer_and_no_title(db, start_api):
    api = start_api("native", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    start = _calls(api)

    _, first = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert first["status"] == "delivered", first
    after_first = _calls(api)
    _, second = _ask(ctx, "And what electrolyte disturbances should I monitor?")
    assert second["status"] == "delivered", second
    after_second = _calls(api)

    first_question = _delta(after_first, start)
    second_question = _delta(after_second, after_first)
    # After: one answer; no title job (2026-11-02).
    assert first_question == {"chat": 1, "embedding": 0}
    # A follow-up makes its answer only: no summary yet.
    assert second_question == {"chat": 1, "embedding": 0}
    assert first_question["chat"] < BEFORE_FIRST_QUESTION["chat"]
    assert after_second["chat"] - start["chat"] == 2
    assert _jobs(api, "title") == []
    # Summary intents were resolved without a model call.
    assert [state for state, _ in _jobs(api, "summary")] == ["delivered", "delivered"]


def test_a_summary_runs_once_history_needs_compacting(db, start_api):
    # A tiny memory budget makes the very first turn exceed half of it, so
    # this run proves the other branch: compaction due -> one summary call.
    # The fake model answers in a few tokens; with the incomplete-answer check (A3,
    # release 2026-11-08) such an answer would be kept out of history, so it is
    # switched off here to keep this test about compaction alone.
    api = start_api("native", workers=True, env={"RAVEN_CHAT_MEMORY_TOKEN_BUDGET": "40", "RAVEN_ANSWER_MIN_COMPLETE_TOKENS": "0"})
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    start = _calls(api)
    _, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert outcome["status"] == "delivered", outcome
    # The answer and the summary (no title job since 2026-11-02).
    assert _delta(_calls(api), start) == {"chat": 2, "embedding": 0}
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
# Issue 1b: a cold or busy model is waited out, within one deadline
# ---------------------------------------------------------------------------


def test_a_question_arriving_cold_waits_for_the_model_instead_of_failing(db, start_api):
    api = start_api("native", workers=True, env={
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "60", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    gateway = api.world.gateway
    gateway.readiness_script = ["starting", "starting"]
    _, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    assert outcome["status"] == "delivered", outcome
    assert gateway.readiness_requests >= 3, "the dispatcher must ask again until the model is ready"
    # No model request was sent while the gateway reported a cold start.
    assert len(gateway.chat_requests) == 1  # the answer (no title job since 2026-11-02)
    assert outcome.get("terminal") is not None


def test_a_ready_gateway_whose_upstream_still_refuses_defers_the_first_retrieval_and_delivers(db, start_api):
    """M13 T4: /readyz said ready, the first two query embeddings met a gateway 502.

    Measured on 2026-10-12: the first question after idle failed
    ``library_context_unavailable``.  Within the queue deadline it now
    waits, with no provider rejection counted and no answer call made, and is
    delivered once the upstream serves.
    """

    api = start_api("native+library", workers=True, env={
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "60", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    gateway = api.world.gateway
    start = _calls(api)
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
    # was served, then one answer (no title job since 2026-11-02).
    assert len(gateway.embedding_inputs) - embeddings_before == 3
    spent = _delta(_calls(api), start)
    assert spent == {"chat": 1, "embedding": 3}, spent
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


def test_an_upstream_that_keeps_refusing_waits_until_the_deadline_then_fails_with_the_notice(db, start_api):
    """Readiness says verified ready, the gateway keeps answering 502 (or a static 503).

    No count cap any more (owner, 2026-11-01): the answer keeps waiting in the
    durable queue until its one deadline from acceptance (3 s here), then
    fails with the model wait's kind and the ordinary notice.  No answer call
    is ever made.
    """

    api, ctx = _library_world(start_api, {
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "3", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    gateway = api.world.gateway
    gateway.embedding_failure_script = [502, 503] + [502] * 200
    start = _calls(api)
    embeddings_before = len(gateway.embedding_inputs)
    started = time.monotonic()

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "failed", outcome
    assert _answer_job(api, message_id) == ("failed", "model_cold_start")
    # More than the old cap of three: only the deadline ended it.
    assert len(gateway.embedding_inputs) - embeddings_before > 3
    assert _delta(_calls(api), start)["chat"] == 0
    notices = [d["reply"] for d in api.world.bridge.deliveries if d["question_message_id"] == message_id]
    assert notices == [FAILURE_NOTICE_GENERAL]
    assert time.monotonic() - started < 20


def test_a_busy_gateway_requeues_the_question_instead_of_failing_it(db, start_api):
    """A marked 429 (pool at capacity) is a wait, not a failure: the answer is delivered once a slot frees."""

    api, ctx = _library_world(start_api, {
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "60", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    gateway = api.world.gateway
    gateway.embedding_failure_script = [429, 429]

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "delivered", outcome
    assert gateway.embedding_failure_script == []
    with api.app.state.raven_chat_session_factory() as session:
        failure, rejections = session.execute(text(
            "SELECT failure_kind, pre_dispatch_retry_count FROM rag_chat_jobs"
            " WHERE question_message_id = :m AND kind = 'answer'"
        ), {"m": message_id}).one()
    assert (failure, rejections) == (None, 0)


def test_a_generation_refused_before_dispatch_is_requeued_and_then_answered(db, start_api):
    """A marked 429 (GPU at capacity) and a marked 503 (still warming) on the answer call itself.

    The gateway proved the generation never reached the model, so the answer
    waits in the durable queue -- no provider rejection counted -- and is
    delivered once the model takes it.
    """

    api = start_api("native", workers=True, env={
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "60", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    gateway = api.world.gateway
    chats_before = len(gateway.chat_requests)
    gateway.chat_failure_script = [(429, True), (503, True), (429, True)]

    message_id, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")

    assert outcome["status"] == "delivered", outcome
    assert gateway.chat_failure_script == []
    with api.app.state.raven_chat_session_factory() as session:
        failure, rejections = session.execute(text(
            "SELECT failure_kind, pre_dispatch_retry_count FROM rag_chat_jobs"
            " WHERE question_message_id = :m AND kind = 'answer'"
        ), {"m": message_id}).one()
    assert (failure, rejections) == (None, 0)
    # Three refused answer calls, then the served answer (no title job).
    assert len(gateway.chat_requests) - chats_before == 4


def test_a_generation_failure_that_may_have_reached_the_model_is_never_requeued(db, start_api):
    """An unmarked 503 cannot prove the model did not begin: no second generation, ever."""

    api = start_api("native", workers=True, env={
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "60", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    gateway = api.world.gateway
    chats_before = len(gateway.chat_requests)
    gateway.chat_failure_script = [(503, False)]

    message_id, _outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")

    state, failure = _answer_job(api, message_id)
    assert state == "uncertain", (state, failure)
    assert failure not in {"model_cold_start", "model_capacity"}
    assert len(gateway.chat_requests) - chats_before == 1


def test_a_cold_upstream_with_the_wait_disabled_fails_at_once(db, start_api):
    api, ctx = _library_world(start_api, {"RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "0"})
    api.world.gateway.embedding_failure_script = [502]
    start = _calls(api)

    message_id, outcome = _ask(ctx, "What does my note say about diuretics?", selection=True)

    assert outcome["status"] == "failed", outcome
    assert _answer_job(api, message_id) == ("failed", "library_context_unavailable")
    assert _delta(_calls(api), start)["chat"] == 0


def test_a_cold_start_longer_than_the_deadline_fails_with_the_notice_rather_than_waiting_forever(db, start_api):
    api = start_api("native", workers=True, env={
        "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS": "2", "RAVEN_JOB_QUEUE_WAIT_POLL_SECONDS": "0.5",
        "RAVEN_JOB_QUEUE_WAIT_MAX_DELAY_SECONDS": "1",
    })
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    api.world.gateway.readiness_script = ["starting"] * 50
    chats_before = len(api.world.gateway.chat_requests)
    started = time.monotonic()
    message_id, outcome = _ask(ctx, "Explain the mechanism of loop diuretics in heart failure.")
    # The one deadline ended the wait: the usual notice, and no model call.
    assert outcome["status"] == "failed", outcome
    assert len(api.world.gateway.chat_requests) == chats_before
    notices = [d["reply"] for d in api.world.bridge.deliveries if d["question_message_id"] == message_id]
    assert notices == [FAILURE_NOTICE_GENERAL]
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


def test_opening_a_chat_sends_one_deduplicated_readiness_wake(db, start_api, api_flow_world, tmp_path):
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    (tmp_path / "originals").mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path),
           "RAVEN_LIBRARY_ORIGINAL_ROOT": str(tmp_path / "originals")}
    api = start_api("native", env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    gateway = api.world.gateway
    assert _open(ctx, channel=channel) == {"status": "recorded"}
    assert _wait_for(lambda: gateway.readiness_requests == 1)
    # Re-opening the same conversation within the cooldown does not wake again.
    assert _open(ctx, channel=channel) == {"status": "recorded"}
    time.sleep(0.3)
    assert gateway.readiness_requests == 1
    # The wake is not a model call.
    assert gateway.chat_requests == [] and gateway.embedding_inputs == []
    calls = [call for call in api.world.router.calls_to(h.GATEWAY_HOST)]
    assert [(call.method, call.path, call.body) for call in calls] == [("GET", "/readyz", b"")]


def test_wake_on_open_can_be_switched_off(db, start_api, api_flow_world, tmp_path):
    frappe = api_flow_world.frappe
    frappe.add_user(h.STUDENT_A)
    channel = frappe.dm(h.STUDENT_A)
    (tmp_path / "originals").mkdir()
    env = {**h.rest_mode_environment(api_flow_world, tmp_path),
           "RAVEN_LIBRARY_ORIGINAL_ROOT": str(tmp_path / "originals"),
           "RAVEN_CHAT_WAKE_ON_OPEN": "false"}
    api = start_api("native", env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    assert _open(ctx, channel=channel) == {"status": "recorded"}
    time.sleep(0.3)
    assert api.world.gateway.readiness_requests == 0


def test_every_notice_text_is_closed_short_and_arabic():
    for notice in FAILURE_NOTICE_TEXTS:
        assert len(notice.encode("utf-8")) < 300
        assert sum("؀" <= char <= "ۿ" for char in notice) > len(notice) // 2
    assert FAILURE_NOTICE_GENERAL != FAILURE_NOTICE_LIBRARY
