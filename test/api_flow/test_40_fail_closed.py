"""Fail-closed behaviour: no dependency, no retired-schema serving.

api-flow-marker: p15-test-fail-closed-v1

There is no cost ledger, budget or allocation anywhere (the owner's decision
of 2026-11-01): a question is answered and nothing counts or caps its paid
calls.  The fail-closed tests below cover missing dependencies and retired
modes instead.
"""
from __future__ import annotations

import anyio
import pytest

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


def test_a_question_is_answered_with_no_cost_ledger(db, start_api, tmp_path):
    """No ledger exists: ingestion and the answer both reach the model unguarded."""
    api = start_api("native+library", workers=True)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    api.settle()
    j.ask_question(ctx)  # asserts the answer was delivered to Raven

    assert api.world.gateway.embedding_inputs and api.world.gateway.chat_requests
    assert list(tmp_path.rglob("*.state.json")) == []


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

    api = start_api("native", workers=False)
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
    api = start_api("native+library")
    api.world.bridge.unavailable = True
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    response = api.call("GET", "/v1/data/library/tree", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A)
    assert j.refused(ctx, response, 503) == j.envelope_of(
        response, error="service_unavailable", detail="library_identity_unavailable")


def test_a_disabled_raven_identity_is_forbidden(start_api):
    api = start_api("native+library")
    api.world.bridge.users[h.STUDENT_A].enabled = False
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    response = api.call("GET", "/v1/data/library/tree", purpose=ServicePurpose.LIBRARY, owner=h.STUDENT_A)
    assert j.refused(ctx, response, 403) == j.envelope_of(response, error="forbidden", detail="forbidden")


def test_chat_readiness_reports_a_missing_database_as_503(start_api):
    api = start_api("native")  # no database fixture: the DSN points nowhere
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
