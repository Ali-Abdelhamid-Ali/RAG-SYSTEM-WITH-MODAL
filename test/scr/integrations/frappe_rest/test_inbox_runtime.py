"""The inbox's composition root: acceptance through ``accept_native_job``, jobs through the repository (WS2)."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import anyio
import pytest
from fastapi import HTTPException

import scr.integrations.frappe_rest.inbox_runtime as runtime
from scr.integrations.frappe_rest.composition import RavenIntegration
from scr.integrations.frappe_rest.inbox import InboxQuestion, InboxQuestionAcceptor
from scr.integrations.raven_job_contract import RavenJobAccepted, deterministic_reply_id
from test.scr.integrations.frappe_rest._fake_frappe import CHANNEL, STUDENT, FakeFrappe

QUESTION = InboxQuestion(owner_user_id=STUDENT, channel_id=CHANNEL, message_id="q1", source_revision=0,
                         question="ما هو القلب؟", image_attachment_ids=("img1", "img2"))


def _accept(monkeypatch, outcome):
    seen: list = []

    async def fake_accept(payload, request):
        seen.append((payload, request))
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(runtime, "accept_native_job", fake_accept)
    return seen


def test_the_acceptor_calls_the_existing_use_case_with_the_app_and_the_contract_payload(monkeypatch) -> None:
    reply = uuid4()
    seen = _accept(monkeypatch, RavenJobAccepted(job_id=uuid4(), reply_message_id=reply, status="pending"))
    app = SimpleNamespace(state=SimpleNamespace(marker="the-app"))
    acceptor = runtime.NativeJobInboxAcceptor(app)
    assert isinstance(acceptor, InboxQuestionAcceptor)
    result = anyio.run(acceptor.accept, QUESTION)
    assert (result.outcome, result.reply_key, result.job_state) == ("accepted", str(reply), "pending")
    payload, request = seen[0]
    assert (payload.owner_user_id, payload.channel_id, payload.question_message_id, payload.source_revision,
            payload.question, payload.attachment_ids, payload.library_selection) == (
        STUDENT, CHANNEL, "q1", 0, "ما هو القلب؟", ("img1", "img2"), None)
    # Only the application crosses: no header, client or body of any caller.
    assert request.app is app and len(request.headers) == 0 and request.client is None


@pytest.mark.parametrize(("error", "outcome", "retry"), [
    (HTTPException(404, "not_found"), "skipped", 1),
    (HTTPException(409, "native_source_conflict"), "skipped", 1),
    (HTTPException(422, "invalid_job"), "skipped", 1),
    (HTTPException(503, "job_queue_full", headers={"Retry-After": "4"}), "retry", 4),
    (HTTPException(503, "native_source_unavailable", headers={"Retry-After": "x"}), "retry", 1),
])
def test_the_use_cases_refusals_map_to_skip_or_retry(monkeypatch, error, outcome, retry) -> None:
    _accept(monkeypatch, error)
    result = anyio.run(runtime.NativeJobInboxAcceptor(SimpleNamespace()).accept, QUESTION)
    assert (result.outcome, result.retry_after_seconds) == (outcome, retry)
    assert result.reason == error.detail


def test_a_question_the_contract_refuses_is_skipped_without_calling_the_use_case(monkeypatch) -> None:
    seen = _accept(monkeypatch, AssertionError("not called"))
    long = InboxQuestion(owner_user_id=STUDENT, channel_id=CHANNEL, message_id="q1", source_revision=-1, question="x")
    result = anyio.run(runtime.NativeJobInboxAcceptor(SimpleNamespace()).accept, long)
    assert result.outcome == "skipped" and seen == []


class _Repository:
    calls: list = []

    def __init__(self, session) -> None:
        self.session = session

    def list_open_native_answers(self, **kwargs):
        _Repository.calls.append(("list", kwargs))
        return [SimpleNamespace(job_id=UUID(int=7), owner_user_id=STUDENT, site="raven.localhost", channel_id=CHANNEL,
                                question_message_id="q1", source_revision=3, state="pending")]

    def list_silent_native_failures(self, **kwargs):
        _Repository.calls.append(("silent", kwargs))
        return [SimpleNamespace(job_id=UUID(int=8), owner_user_id=STUDENT, site="raven.localhost", channel_id=CHANNEL,
                                question_message_id="q2", source_revision=0, state="failed")]

    def cancel_native_answer_for_deleted_source(self, **kwargs):
        _Repository.calls.append(("cancel", kwargs))
        return True


def test_the_jobs_adapter_reads_open_answers_with_their_reply_key_and_cancels_in_a_transaction(monkeypatch) -> None:
    monkeypatch.setattr(runtime, "RagChatJobRepository", _Repository)
    _Repository.calls = []
    began: list[bool] = []

    class _Session:
        @contextmanager
        def begin(self):
            began.append(True)
            yield

    @contextmanager
    def factory():
        yield _Session()

    adapter = runtime.NativeAnswerJobsAdapter(factory, site="raven.localhost")
    before = datetime(2026, 10, 29, tzinfo=UTC)
    [job] = adapter.list_open(accepted_before=before, limit=5)
    assert job.reply_key == str(deterministic_reply_id("raven.localhost", CHANNEL, "q1", 3))
    assert (job.job_id, job.source_revision, job.state) == (str(UUID(int=7)), 3, "pending")
    assert adapter.cancel_for_deleted_question(job_id=job.job_id) is True
    [silent] = adapter.list_silent_failures(completed_after=before, limit=3)
    assert (silent.state, silent.reply_key) == ("failed", str(deterministic_reply_id("raven.localhost", CHANNEL, "q2", 0)))
    assert _Repository.calls == [
        ("list", {"site": "raven.localhost", "accepted_before": before, "limit": 5}),
        ("cancel", {"job_id": UUID(int=7)}),
        ("silent", {"site": "raven.localhost", "completed_after": before, "limit": 3}),
    ]
    assert began == [True]


def test_the_inbox_is_wired_only_in_rest_mode_and_only_on_a_started_app() -> None:
    with pytest.raises(RuntimeError, match="rest"):
        runtime.build_raven_inbox(SimpleNamespace(state=SimpleNamespace()), integration=RavenIntegration(mode="legacy_bridge"))
    integration = RavenIntegration(mode="rest", rest_client=FakeFrappe().client())
    with pytest.raises(RuntimeError, match="native chat runtime"):
        runtime.build_raven_inbox(SimpleNamespace(state=SimpleNamespace()), integration=integration)
    app = SimpleNamespace(state=SimpleNamespace(
        raven_chat_settings=SimpleNamespace(site="raven.localhost"), raven_chat_session_factory=lambda: None,
    ))
    built = runtime.build_raven_inbox(app, integration=integration, owner="inbox-test")
    assert built.poller.publisher is not None and built.service is not None
