"""Fail-closed behaviour: no budget, no dependency, no retired-schema serving.

api-flow-marker: p15-test-fail-closed-v1

The paid-call ledger is never given a global allocation.  Tests that need a
model call start the API with a throwaway ``approved_test_envelope``; these
tests start it with none and prove that nothing reached the (fake) model
gateway -- which, behind the network guard, is the only thing that could.
"""
from __future__ import annotations

import anyio
import pytest
from sqlalchemy import text

from scr.integrations.raven_job_contract import FAILURE_NOTICE_LIBRARY
from scr.model_cost_ledger import LEDGER_PATH_ENV
from scr.shared.service_auth import ServicePurpose

from . import _harness as h
from . import _journey as j


def _gateway_calls(api) -> int:
    """Calls that could reach a model.  ``GET /readyz`` is excluded: it is the
    gateway's unauthenticated readiness route (the dispatcher's cold-start
    check), carries no body and is not a model call."""
    return len([call for call in api.world.router.calls_to(h.GATEWAY_HOST) if not _is_readiness(call)])


def _is_readiness(call) -> bool:
    return call.method == "GET" and call.path == "/readyz"


def test_without_a_ledger_a_question_is_accepted_but_never_reaches_the_model(db, start_api):
    api = start_api("native", ledger=False, workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    accepted = j.jobs(ctx, "/v1/raven/jobs", j.job_body(ctx, owner=h.STUDENT_A, channel=j.CHANNEL_A,
                                                        message_id=ctx.ids["q_a"], question=j.QUESTION_A, selection=False),
                      owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert accepted.status_code == 202, accepted.text
    api.settle()
    with api.app.state.raven_chat_session_factory() as session:
        state, failure = session.execute(text(
            "SELECT state, failure_kind FROM rag_chat_jobs WHERE kind = 'answer' AND question_message_id = :m"
        ), {"m": ctx.ids["q_a"]}).one()
    assert (state, failure) == ("pending", "paid_budget_unavailable")
    status = j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, j.CHANNEL_A, ctx.ids["q_a"]),
                    owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert status.status_code == 200 and status.json()["status"] == "queued" and status.json()["terminal"] is None
    assert _gateway_calls(api) == 0 and api.world.gateway.chat_requests == []
    assert api.world.bridge.deliveries == []


def test_without_a_ledger_ingestion_spends_nothing_and_stays_retryable(db, start_api):
    api = start_api("native+library", ledger=False, workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.submit_document(ctx)
    api.settle()
    with api.app.state.raven_chat_session_factory() as session:
        state, failure = session.execute(text(
            "SELECT state, failure_code FROM rag_library_jobs WHERE id = :id"
        ), {"id": ctx.ids["a_job"]}).one()
    assert failure == "paid_budget_unavailable" and state in {"pending", "failed"}
    assert api.world.gateway.embedding_inputs == [] and _gateway_calls(api) == 0
    process = api.call("GET", f"/v1/processes/{ctx.ids['a_job']}", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A)
    assert process.status_code == 200
    assert process.json()["error_code"] in {None, "paid_budget_unavailable"}


def test_retrieval_fails_the_job_closed_when_the_ledger_is_withdrawn(db, start_api, monkeypatch):
    """A library question asked after the ledger is withdrawn never reaches a model.

    Moved on 2026-10-11 from the retrieval-only ``POST /v1/nlp/search`` (no
    caller; it answered 503 ``library_unavailable``) to the answer path, the
    only live retrieval caller.  The ingestion ran under a ledger; the ledger
    is then withdrawn, and a question with a library selection is accepted,
    its retrieval embedding is refused before dispatch, and the job fails
    closed as ``library_context_unavailable``: no embedding and no answer
    request reach the gateway, and the thread gets only the closed library
    failure notice, never an answer.
    """

    api = start_api("native+library", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    monkeypatch.delenv(LEDGER_PATH_ENV)
    before = _gateway_calls(api)
    chat_before = len(api.world.gateway.chat_requests)
    embeddings_before = len(api.world.gateway.embedding_inputs)
    accepted = j.jobs(ctx, "/v1/raven/jobs", j.job_body(ctx, owner=h.STUDENT_A, channel=j.CHANNEL_A,
                                                        message_id=ctx.ids["q_a"], question=j.QUESTION_A, selection=True),
                      owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert accepted.status_code == 202, accepted.text
    api.settle()
    with api.app.state.raven_chat_session_factory() as session:
        state, failure = session.execute(text(
            "SELECT state, failure_kind FROM rag_chat_jobs WHERE kind = 'answer' AND question_message_id = :m"
        ), {"m": ctx.ids["q_a"]}).one()
    assert (state, failure) == ("failed", "library_context_unavailable")
    status = j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, j.CHANNEL_A, ctx.ids["q_a"]),
                    owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert status.status_code == 200 and status.json()["status"] == "failed"
    assert _gateway_calls(api) == before, "a refused paid call still reached the gateway"
    assert len(api.world.gateway.chat_requests) == chat_before
    assert len(api.world.gateway.embedding_inputs) == embeddings_before
    replies = [d["reply"] for d in api.world.bridge.deliveries if d["question_message_id"] == ctx.ids["q_a"]]
    assert replies == [FAILURE_NOTICE_LIBRARY]


def test_a_dispatcher_told_to_run_the_retired_legacy_mode_refuses_to_start(start_api, monkeypatch):
    """The legacy dispatcher is retired; asking for it is a startup refusal.

    This replaces the check that the legacy dispatcher refused the migrated
    head.  ``RAVEN_NATIVE_PERSISTENCE_ENABLED=false`` used to select that
    dispatcher; now the production entry point refuses before it builds a
    session factory, a model client or a bridge reader -- so nothing is
    polled and the gateway is never reached.
    """

    from scr.integrations.raven_job_service import run_dispatcher_from_environment
    from scr.integrations.raven_persistence import LegacyPersistenceModeRetired

    api = start_api("native", workers=False, ledger=False)
    monkeypatch.setenv("RAVEN_NATIVE_PERSISTENCE_ENABLED", "false")

    async def bounded() -> None:
        # The deadline lives inside the event loop.  The test this replaces
        # entered ``anyio.fail_after`` outside one, so it raised
        # ``NoEventLoopError`` before the dispatcher ran at all -- and its
        # ``pytest.raises(Exception)`` accepted that as the refusal.
        with anyio.fail_after(10):
            await run_dispatcher_from_environment()

    with pytest.raises(LegacyPersistenceModeRetired, match="retired"):
        anyio.run(bounded)
    assert _gateway_calls(api) == 0


def test_a_library_identity_outage_denies_instead_of_defaulting(start_api):
    api = start_api("native+library", ledger=False)
    api.world.bridge.unavailable = True
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    response = api.call("GET", "/v1/data/library/tree", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A)
    assert j.refused(ctx, response, 503) == j.envelope_of(
        response, error="service_unavailable", detail="library_identity_unavailable")


def test_a_disabled_raven_identity_is_forbidden(start_api):
    api = start_api("native+library", ledger=False)
    api.world.bridge.users[h.STUDENT_A].enabled = False
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    response = api.call("GET", "/v1/data/library/tree", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A)
    assert j.refused(ctx, response, 403) == j.envelope_of(response, error="forbidden", detail="forbidden")


def test_chat_readiness_reports_a_missing_database_as_503(start_api):
    api = start_api("native", ledger=False)  # no database fixture: the DSN points nowhere
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    response = api.call("GET", "/v1/health/chat/ready")
    assert j.refused(ctx, response, 503) == j.envelope_of(response, error="service_unavailable", detail="not_ready")


def test_outbound_signing_is_verified_by_every_fake_receiver(db, start_api):
    """The fakes refuse unsigned traffic, so a passing flow proves real signing."""

    api = start_api("native+library", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    j.ask_question(ctx)
    purposes = {call.purpose for call in api.world.router.calls}
    assert {"gateway", "native-read", "result-write"} <= purposes
    assert api.world.gateway.signature_failures == 0 and api.world.bridge.signature_failures == 0
    assert api.world.router.refused == [] and api.dns_refused == []
