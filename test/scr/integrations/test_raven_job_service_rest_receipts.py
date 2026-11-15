"""WS2: the dispatcher accepts a Raven-assigned reply name only from a client that declares it.

The bridge named the reply after the deterministic reply id, so a legacy
receipt must carry exactly that name.  The Frappe REST delivery cannot choose
a message name; its client declares ``assigns_reply_names`` and echoes the
requested id instead.  Every other guarantee (fences, reschedules, terminal
failures, follow-ups) is the existing dispatcher's.
"""

from __future__ import annotations

import asyncio
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

import scr.integrations.raven_job_service as jobs
from scr.integrations.raven_job_contract import RavenDeliveryReceipt
from scr.integrations.raven_job_service import RavenJobDispatcher, RavenJobRuntimeSettings, _receipt_confirms_reply


class _Delivery:
    def __init__(self, receipt, *, assigns: bool) -> None:
        self._receipt = receipt
        self.payloads: list = []
        if assigns:
            self.assigns_reply_names = True

    async def deliver(self, payload):
        self.payloads.append(payload)
        return self._receipt(payload)


def _job(**overrides):
    question = "What relieves congestion?"
    values = dict(
        id=uuid4(), chat_id=None, kind="answer", question=question, question_digest=sha256(question.encode()).hexdigest(),
        question_message_id="q-1", owner_user_id="student-a", site="raven.localhost", channel_id="dm-a",
        source_revision=0, lease_fence=3, failure_kind="pre_dispatch_retry_exhausted", request_id=None, traceparent=None,
        owner_identity_epoch="a" * 64,
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _dispatcher(delivery):
    dispatcher = RavenJobDispatcher(
        session_factory=lambda: None,
        chat_service=SimpleNamespace(_llm=object()),
        delivery_client=delivery,
        settings=RavenJobRuntimeSettings(delivery_retry_delay_seconds=7),
        native_worker_store_factory=lambda: SimpleNamespace(),
        native_generation_handler=lambda _job: None,
        native_only=True,
        # Direct delivery tests start after the independently tested admission.
        retirement_worker_barrier=SimpleNamespace(
            acquire_worker=lambda **_scope: SimpleNamespace(close=lambda: None)),
    )
    calls: list[tuple[str, dict]] = []

    async def repo_call(method: str, **kwargs):
        calls.append((method, kwargs))

    async def native_call(method: str, **kwargs):
        calls.append((method, kwargs))
        if method == "load_native_answer_for_delivery":
            return "stored answer"
        if method == "load_native_answer_lms_provenance_for_delivery":
            return ()
        return None

    dispatcher._repo_call = repo_call  # type: ignore[method-assign]
    dispatcher._native_worker_call = native_call  # type: ignore[method-assign]
    dispatcher._schedule_job_preview = lambda *_args, **_kwargs: None  # type: ignore[method-assign]
    return dispatcher, calls


def _assigned(payload, name: str = "frappe-msg-0001", echo: str | None = None) -> RavenDeliveryReceipt:
    return RavenDeliveryReceipt(
        job_id=payload.job_id, raven_reply_message_id=name,
        requested_reply_message_id=str(payload.reply_message_id) if echo is None else echo,
    )


def test_an_assigning_client_records_frappes_reply_name_after_the_echoed_key_matches() -> None:
    delivery = _Delivery(_assigned, assigns=True)
    dispatcher, calls = _dispatcher(delivery)
    asyncio.run(dispatcher._run_claimed_delivery(_job()))
    receipt = [kwargs for method, kwargs in calls if method == "record_native_delivery_receipt_and_enqueue_followups"]
    assert len(receipt) == 1 and receipt[0]["actual_raven_reply_message_id"] == "frappe-msg-0001"
    assert not any(method == "reschedule_delivery" for method, _ in calls)


@pytest.mark.parametrize("receipt", [
    lambda payload: _assigned(payload, echo="another-key"),
    lambda payload: _assigned(payload, name=" padded"),
    lambda payload: _assigned(payload, name="bad\nname"),
    lambda payload: RavenDeliveryReceipt(job_id=payload.job_id, raven_reply_message_id="frappe-msg-0001"),
])
def test_an_assigning_client_without_the_matching_echo_or_with_a_bad_name_is_rescheduled(receipt) -> None:
    dispatcher, calls = _dispatcher(_Delivery(receipt, assigns=True))
    asyncio.run(dispatcher._run_claimed_delivery(_job()))
    assert ("reschedule_delivery", {"job_id": calls[0][1]["job_id"], "lease_fence": 3, "delay_seconds": 7,
                                    "failure_kind": "invalid_delivery_receipt"}) in calls
    assert not any(method == "record_native_delivery_receipt_and_enqueue_followups" for method, _ in calls)


def test_a_legacy_client_still_needs_the_requested_name_even_with_an_echo() -> None:
    dispatcher, calls = _dispatcher(_Delivery(_assigned, assigns=False))
    asyncio.run(dispatcher._run_claimed_delivery(_job()))
    assert [method for method, _ in calls][-1] == "reschedule_delivery"


def test_the_failure_notice_records_the_assigned_name_too() -> None:
    dispatcher, calls = _dispatcher(_Delivery(_assigned, assigns=True))
    asyncio.run(dispatcher._run_claimed_failure_notice(_job(state="failed")))
    assert [method for method, _ in calls] == ["record_failure_notice_receipt"]
    assert calls[0][1]["raven_reply_message_id"] == "frappe-msg-0001"


def test_the_receipt_rule_directly() -> None:
    requested = jobs.deterministic_reply_id("raven.localhost", "dm-a", "q-1", 0)
    legacy = SimpleNamespace()
    assigning = SimpleNamespace(assigns_reply_names=True)
    exact = RavenDeliveryReceipt(job_id=uuid4(), raven_reply_message_id=str(requested))
    assert _receipt_confirms_reply(legacy, exact, requested)
    assert not _receipt_confirms_reply(assigning, exact, requested), "an assigning client must echo the key"
    echoed = RavenDeliveryReceipt(job_id=uuid4(), raven_reply_message_id="x1", requested_reply_message_id=str(requested))
    assert _receipt_confirms_reply(assigning, echoed, requested) and not _receipt_confirms_reply(legacy, echoed, requested)
    assert not _receipt_confirms_reply(assigning, RavenDeliveryReceipt(job_id=uuid4(), raven_reply_message_id=None,
                                                                      requested_reply_message_id=str(requested)), requested)
    # ``assigns_reply_names`` must be exactly ``True``; a truthy stand-in does not opt in.
    assert not _receipt_confirms_reply(SimpleNamespace(assigns_reply_names=1), echoed, requested)
