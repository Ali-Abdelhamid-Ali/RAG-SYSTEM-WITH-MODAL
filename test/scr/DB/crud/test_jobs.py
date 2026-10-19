"""V2 replacements for native acceptance, fencing and callback retry tests."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.crud.jobs import JobLeaseLost, RagChatJobRepository, bound_job, db_now, lock_record
from scr.DB.models.rag_chat_job import RagChatJob
from test.scr.v2_support import binding, envelope, event_for, request


def test_acceptance_is_durable_and_duplicate_preserves_immutable_binding(world):
    event = event_for(envelope())
    first = world.exchange_direct(request([event]))
    second = world.exchange_direct(request([event]))
    assert first.acks[0].outcome == "accepted"
    assert second.acks[0].outcome == "duplicate"
    with world.sessions() as session:
        row = bound_job(session, event.job.binding)
        assert row.envelope_json == event.job.model_dump(mode="json")
        assert row.lease_fence == 0


@pytest.mark.parametrize("change", [{"owner_pseudonym": "owner-b"}, {"channel_id": "channel-b"}, {"source_id": "source-b"}, {"source_revision": 2}])
def test_job_swap_and_binding_mutation_are_refused(world, change):
    world.accept()
    with world.sessions() as session, pytest.raises(ContractRefusal):
        bound_job(session, binding(**change))


def test_changed_question_with_same_key_conflicts(world):
    event = event_for(envelope())
    world.exchange_direct(request([event]))
    changed = event.model_copy(update={"event_id": "changed"})
    assert world.exchange_direct(request([changed])).acks[0].code == ErrorCode.IDEMPOTENCY_CONFLICT


def test_reordered_source_revisions_do_not_reactivate_old_job(world):
    world.accept(envelope(binding=binding(source_revision=2, job_id="job-2")))
    ack = world.exchange_direct(request([event_for(envelope())])).acks[0]
    assert ack.code == ErrorCode.STALE_REVISION


def test_source_revision_cancels_old_fence(world):
    claim = world.accept()
    world.exchange_direct(request([event_for(envelope(binding=binding(source_revision=2, job_id="job-2")))]))
    with world.sessions.begin() as session, pytest.raises(JobLeaseLost):
        RagChatJobRepository(session).fenced(claim.envelope.binding, claim.fence)


def test_expired_prestart_lease_recovers_with_higher_fence(world):
    claim = world.accept()
    with world.sessions.begin() as session:
        row = bound_job(session, claim.envelope.binding)
        row.lease_expires_at = db_now(session) - timedelta(seconds=1)
    with world.sessions.begin() as session:
        recovered = RagChatJobRepository(session).claim_next_generation()
        assert recovered.fence == claim.fence + 1
        with pytest.raises(JobLeaseLost):
            RagChatJobRepository(session).fenced(claim.envelope.binding, claim.fence)


def test_generation_with_lost_lease_is_quarantined_and_never_reclaimed(world):
    claim = world.accept()
    with world.sessions.begin() as session:
        row = bound_job(session, claim.envelope.binding)
        row.state, row.generation_started_at = "generating", db_now(session)
        row.lease_expires_at = db_now(session) - timedelta(seconds=1)
    with world.sessions.begin() as session:
        assert RagChatJobRepository(session).claim_next_generation() is None
        assert bound_job(session, claim.envelope.binding).state == "uncertain"


def test_queue_budget_fails_without_inserting_job(world):
    world.accept()
    with world.sessions.begin() as session, pytest.raises(ContractRefusal) as caught:
        RagChatJobRepository(session).accept(envelope(binding=binding(job_id="job-b", source_id="source-b")), owner_limit=1)
    assert caught.value.code == ErrorCode.BUDGET_EXCEEDED


def test_expiry_erases_question_envelope_and_never_extends_ttl(world):
    claim = world.accept()
    with world.sessions.begin() as session:
        bound_job(session, claim.envelope.binding).expires_at = db_now(session) - timedelta(seconds=1)
    with world.sessions.begin() as session:
        RagChatJobRepository(session).expire()
        row = bound_job(session, claim.envelope.binding)
        assert row.state == "expired" and row.envelope_json is None and row.question is None


def test_retention_sweep_erases_result_manifest_without_resetting_deadline(world):
    import asyncio
    from test.scr.integrations.test_v2_runner import run_world
    from scr.DB.models.assistant_v2 import Result
    asyncio.run(run_world(world))
    with world.sessions.begin() as session:
        result = session.scalar(select(Result))
        result.created_at = db_now(session) - timedelta(seconds=2)
        result.expires_at = db_now(session) - timedelta(seconds=1)
        original_expiry = result.expires_at
    with world.sessions.begin() as session:
        RagChatJobRepository(session).expire()
        result = session.scalar(select(Result))
        assert result.state == 'expired' and result.ciphertext == b'' and result.manifest_json == {}
        assert result.expires_at == original_expiry


def test_permit_millisecond_roundtrip_never_loses_one_ms_to_float_rounding():
    from scr.DB.crud.jobs import at, millis
    for value in range(1_792_400_000_000, 1_792_400_001_000):
        assert millis(at(value)) == value
