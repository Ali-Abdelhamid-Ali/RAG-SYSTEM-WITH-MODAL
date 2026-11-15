"""The dispatcher announces ``job_done:<id>`` only after a final state is committed (2026-11-10, B2/B10)."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest

import scr.integrations.raven_job_service as jobs
from scr.integrations.raven_job_service import RavenJobDispatcher, RavenJobRuntimeSettings
from scr.integrations.raven_job_contract import RavenDeliveryError, RavenDeliveryReceipt


class _Publisher:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def publish(self, job_id) -> None:
        self.log.append(f"publish:{job_id}")


def _job():
    return SimpleNamespace(
        id=uuid4(), chat_id=None, kind="answer", question="Explain anemia causes.", question_digest="a" * 64,
        question_message_id="mobile:" + str(uuid4()), owner_user_id="student-a", site="raven.localhost",
        channel_id="mobile:abc", source_revision=0, lease_fence=4, reply_message_id=None,
        owner_identity_epoch="a" * 64,
    )


def _dispatcher(outcome, log: list[str], publisher=None) -> RavenJobDispatcher:
    class _Delivery:
        async def deliver(self, payload):
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=_Delivery(),
        settings=RavenJobRuntimeSettings(delivery_retry_delay_seconds=9),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
        # These tests call delivery after admission; barrier admission itself is
        # covered by account_erasure/test_retirement_worker_progress.py.
        retirement_worker_barrier=SimpleNamespace(
            acquire_worker=lambda **_scope: SimpleNamespace(close=lambda: None)),
        job_done_publisher=publisher if publisher is not None else _Publisher(log),
    )

    async def repo_call(method: str, **kwargs):
        log.append(f"commit:{method}")

    async def native_call(method: str, **kwargs):
        if method == "load_native_answer_lms_provenance_for_delivery":
            return ()
        if method == "load_native_answer_for_delivery":
            return "durably persisted response"
        log.append(f"commit:{method}")
        return None

    dispatcher._repo_call = repo_call
    dispatcher._native_worker_call = native_call
    return dispatcher


def test_a_delivered_answer_is_announced_after_its_receipt_is_committed() -> None:
    job = _job()
    log: list[str] = []
    receipt = RavenDeliveryReceipt(
        job_id=job.id,
        raven_reply_message_id=str(jobs.deterministic_reply_id(job.site, job.channel_id, job.question_message_id, 0)),
    )

    async def scenario() -> None:
        dispatcher = _dispatcher(receipt, log)
        await dispatcher._run_claimed_delivery(job)
        await dispatcher._drain_preview_tasks()

    asyncio.run(scenario())
    assert log == ["commit:record_native_delivery_receipt_and_enqueue_followups", f"publish:{job.id}"]


def test_a_retried_delivery_is_not_final_and_announces_nothing() -> None:
    job = _job()
    log: list[str] = []

    async def scenario() -> None:
        dispatcher = _dispatcher(RavenDeliveryError("callback timeout"), log)
        await dispatcher._run_claimed_delivery(job)
        await dispatcher._drain_preview_tasks()

    asyncio.run(scenario())
    assert log == ["commit:reschedule_delivery"]


@pytest.mark.parametrize(("state", "announced"), [
    ("delivered", True), ("failed", True), ("uncertain", True), ("stale", True),
    ("generating", False), ("queued", False), (None, False),
])
def test_only_a_final_state_is_announced(state, announced) -> None:
    job = _job()
    log: list[str] = []

    async def scenario() -> None:
        dispatcher = _dispatcher(None, log)
        dispatcher._schedule_job_preview(job, "failed" if state else "delta", state=state)
        await dispatcher._drain_preview_tasks()

    asyncio.run(scenario())
    assert log == ([f"publish:{job.id}"] if announced else [])


def test_a_failing_publisher_never_breaks_the_dispatcher_and_none_means_no_hint() -> None:
    class _Broken:
        async def publish(self, job_id) -> None:
            raise ConnectionError("redis down")

    job = _job()

    async def scenario() -> None:
        for publisher in (_Broken(), None):
            dispatcher = _dispatcher(None, [], publisher=publisher)
            if publisher is None:
                dispatcher._job_done_publisher = None
            dispatcher._schedule_job_preview(job, "failed", state="failed")
            await dispatcher._drain_preview_tasks()

    asyncio.run(scenario())


def test_job_transition_is_logged_with_code_labels_only(monkeypatch) -> None:
    """Plan 2026-11-10 phase 1: every durable state change leaves one line."""

    from scr.integrations import raven_job_service as service

    seen: list[tuple[str, dict]] = []
    monkeypatch.setattr(service, "log_metric", lambda event, **fields: seen.append((event, fields)) or True)
    job_id = "11111111-1111-4111-8111-111111111111"
    service._log_job_transition("fail_pre_dispatch", {"job_id": job_id, "failure_kind": "Model_Cold_Start"}, True)
    service._log_job_transition("get_job", {"job_id": job_id}, None)
    assert seen == [(
        "job_transition",
        {"transition": "fail_pre_dispatch", "job_id": job_id, "transition_failure_kind": "model_cold_start", "transition_result": "applied"},
    )]


def test_stage_timing_reports_an_expired_deadline_as_failure(monkeypatch) -> None:
    from uuid import uuid4
    import time as _time

    from scr.integrations import raven_job_service as service

    seen: list[dict] = []
    monkeypatch.setattr(service, "log_metric", lambda event, **fields: seen.append(fields) or True)
    service._stage_timing(uuid4(), "claim", _time.monotonic(), outcome="native_library_e2e_deadline_exceeded")
    assert seen[0]["outcome"] == "failure"
    assert seen[0]["error_code"] == "native_library_e2e_deadline_exceeded"


def test_an_idle_claim_poll_writes_no_transition_line(monkeypatch) -> None:
    from scr.integrations import raven_job_service as service

    seen: list[str] = []
    monkeypatch.setattr(service, "log_metric", lambda event, **fields: seen.append(event) or True)
    service._log_job_transition("claim_next_generation", {}, None)
    service._log_job_transition("claim_next_delivery", {}, None)
    assert seen == []


def test_a_transient_mariadb_conflict_is_retried_and_a_real_error_is_not(monkeypatch) -> None:
    """Plan 2026-11-10: errno 1020 (snapshot isolation), 1213 and 1205 retry; others raise."""

    import anyio
    import pymysql
    from sqlalchemy.exc import OperationalError

    from scr.integrations import raven_job_service as service

    monkeypatch.setattr(service, "_CONFLICT_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(service, "log_metric", lambda *a, **k: True)
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] < 3:
            raise OperationalError("SELECT", {}, pymysql.err.OperationalError(1020, "Record has changed since last read"))
        return "claimed"

    assert anyio.run(service._with_conflict_retry, "claim_next_generation", flaky) == "claimed"
    assert calls["n"] == 3

    def broken():
        raise OperationalError("SELECT", {}, pymysql.err.OperationalError(1146, "no such table"))

    with pytest.raises(OperationalError):
        anyio.run(service._with_conflict_retry, "claim_next_generation", broken)
    assert service._transient_db_errno(ValueError("x")) is None
