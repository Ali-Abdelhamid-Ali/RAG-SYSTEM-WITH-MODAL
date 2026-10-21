"""Durable cold wait bounds, live gates and at-most-one generation."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import ErrorCode, JobStatus
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, validate_response_binding, validate_response_bytes
from scr.DB.crud.jobs import RagChatJobRepository, bound_job, db_now, millis
from scr.DB.models.assistant_v2 import Permit
from scr.runner.dispatcher import Dispatcher
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import deployment, envelope, pins, request


def dispatcher(world, gateway, **kwargs):
    return Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=gateway,
        pins=pins(), deployment=deployment(), cold_dispatch_enabled=True, **kwargs)


def accept_claim(world, budget=600_000):
    job = envelope(cold_start_budget_ms=budget, status_protocol='question-card-v1')
    with world.sessions.begin() as session:
        RagChatJobRepository(session).accept(job)
        claim = RagChatJobRepository(session).claim_next_generation()
    return claim


def signed_status(world, *, owner='owner-a'):
    """Exercise authenticated HTTP, response signing and the closed wire model."""
    payload = request([], purpose='chat-metadata')
    world.clear_rate()
    response = world.send(payload, owner=owner)
    assert response.status_code == 200
    assert response.headers['cache-control'] == 'no-store' and 'signature' in response.headers
    wire = validate_response_bytes(response.content)
    validate_response_binding(wire, request=payload, request_body=canonical_json(payload.model_dump(mode='json')),
                              owner=owner, channel='channel-a')
    statuses = [event for event in wire.events if isinstance(event, JobStatus)]
    assert 'TEST question canary' not in response.text
    assert all(set(event.model_dump()) == {'type', 'event_id', 'binding', 'status', 'code', 'sequence'} for event in statuses)
    assert all(event.status != 'ready' for event in statuses)
    return statuses[0] if statuses else None


def test_cold_status_wire_sequences_survive_rewarm_recovery_and_terminal_states(world):
    claim = accept_claim(world)
    events = [signed_status(world)]
    for phase, state in [(1, 'warming'), (2, 'ready'), (3, 'warming')]:
        with world.sessions.begin() as session:
            job = bound_job(session, claim.envelope.binding)
            job.ack_json = {'cold_status': state, 'cold_phase': phase}
        event = signed_status(world)
        assert event.status == ('warming' if state == 'warming' else 'accepted')
        assert signed_status(world) == event
        events.append(event)
    assert events[1].event_id != events[3].event_id  # Another warm interval is a new event.
    assert signed_status(world, owner='owner-b') is None
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.lease_expires_at = db_now(session) - timedelta(seconds=1)
        recovered = RagChatJobRepository(session).claim_next_generation()
    assert recovered.fence > claim.fence
    events.append(signed_status(world))
    assert events[-1].status == 'warming'
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.state = 'generating'
        job.generation_started_at = db_now(session)
    events.append(signed_status(world))
    assert events[-1].status == 'generating'  # Stale warming metadata cannot mask dispatch.
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.state, job.failure_kind = 'failed', 'unavailable'
    events.append(signed_status(world))
    assert events[-1].status == 'failed' and events[-1].code == ErrorCode.UNAVAILABLE
    assert all(left.sequence < right.sequence for left, right in zip(events, events[1:], strict=False))


def test_unnegotiated_job_keeps_legacy_sequence_despite_cold_metadata(world):
    claim = world.accept(envelope(status_protocol='question-card-v1'))
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.ack_json = {'cold_status': 'warming', 'cold_phase': 1}
    event = signed_status(world)
    assert event.status == 'accepted' and event.sequence == claim.fence * 10 + 1


@pytest.mark.parametrize('state', ['failed', 'cancelled', 'expired', 'uncertain'])
def test_stale_warming_never_masks_closed_job_states(world, state):
    claim = accept_claim(world)
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.ack_json = {'cold_status': 'warming', 'cold_phase': 1}
        job.state, job.failure_kind = state, 'unavailable'
    event = signed_status(world)
    assert event.status == ('deferred' if state == 'uncertain' else state)
    assert event.code == ErrorCode.UNAVAILABLE


def test_budget_expires_into_signed_refusal_without_generation_permit(world, monkeypatch):
    job = envelope(cold_start_budget_ms=600_000, status_protocol='question-card-v1')
    with world.sessions.begin() as session:
        RagChatJobRepository(session).accept(job)
    class Gateway:
        def readiness(self, *, site): return 'warming'
    real_sleep = asyncio.sleep
    async def expire(_seconds):
        assert signed_status(world).status == 'warming'
        with world.sessions.begin() as session:
            row = bound_job(session, job.binding)
            row.ack_json = {**row.ack_json, 'cold_wait': {**row.ack_json['cold_wait'],
                'until_ms': millis(db_now(session)) - 1}}
        await real_sleep(0)
    monkeypatch.setattr('scr.runner.dispatcher.asyncio.sleep', expire)
    assert asyncio.run(dispatcher(world, Gateway()).run_once())
    event = signed_status(world)
    assert event.status == 'failed' and event.code == ErrorCode.DEADLINE_EXCEEDED
    with world.sessions() as session:
        assert session.scalars(select(Permit)).all() == []


def test_warming_resumes_same_job_with_no_permits_or_reset_deadline(world, monkeypatch):
    claim = accept_claim(world)
    calls = []
    class Gateway:
        def readiness(self, *, site):
            calls.append(site)
            with world.sessions() as session:
                assert session.scalars(select(Permit)).all() == []
            return 'warming' if len(calls) == 1 else 'ready'
    runner = dispatcher(world, Gateway())
    real_sleep = asyncio.sleep
    async def quick_sleep(_seconds):
        with world.sessions() as session:
            job = bound_job(session, claim.envelope.binding)
            assert job.ack_json['cold_status'] == 'warming'
            assert job.ack_json['cold_phase'] == 1
            assert millis(job.deadline_at) == claim.envelope.deadline_ms + 600_000
        warming = signed_status(world)
        assert warming.status == 'warming'
        assert signed_status(world) == warming
        await real_sleep(0)
    monkeypatch.setattr('scr.runner.dispatcher.asyncio.sleep', quick_sleep)
    resumed = asyncio.run(runner.ready_claim(claim))
    assert resumed.fence == claim.fence and resumed.envelope.binding == claim.envelope.binding
    assert len(calls) == 2
    with world.sessions() as session:
        job = bound_job(session, claim.envelope.binding)
        assert job.ack_json['cold_status'] == 'ready'
        assert job.ack_json['cold_phase'] == 2
        assert job.envelope_json['deadline_ms'] == claim.envelope.deadline_ms
        assert resumed.envelope.deadline_ms <= claim.envelope.deadline_ms + 600_000


def test_budget_expiry_is_closed_without_generation_permit(world, monkeypatch):
    claim = accept_claim(world, budget=10)
    class Gateway:
        def readiness(self, *, site):
            return 'warming'
    runner = dispatcher(world, Gateway())
    original_sleep = asyncio.sleep
    async def expire(_seconds):
        with world.sessions.begin() as session:
            job = bound_job(session, claim.envelope.binding)
            saved = job.ack_json['cold_wait']
            job.ack_json = {**job.ack_json, 'cold_wait': {**saved, 'until_ms': millis(db_now(session)) - 1}}
        await original_sleep(0)
    monkeypatch.setattr('scr.runner.dispatcher.asyncio.sleep', expire)
    with pytest.raises(ContractRefusal) as caught:
        asyncio.run(runner.ready_claim(claim))
    assert caught.value.code == ErrorCode.DEADLINE_EXCEEDED
    with world.sessions() as session:
        assert session.scalars(select(Permit)).all() == []


def test_recovered_claim_keeps_original_cold_budget_and_rejects_old_fence(world):
    claim = accept_claim(world)
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        now = db_now(session)
        original = millis(now) - 60_000
        job.ack_json = {'cold_status': 'warming', 'cold_wait': {'started_ms': original, 'until_ms': original + 600_000}}
        job.deadline_at += timedelta(seconds=600)
        job.lease_expires_at = now - timedelta(seconds=1)
        recovered = RagChatJobRepository(session).claim_next_generation()
    class Gateway:
        def readiness(self, *, site): return 'ready'
    runner = dispatcher(world, Gateway())
    with pytest.raises(ContractRefusal): asyncio.run(runner.ready_claim(claim))
    resumed = asyncio.run(runner.ready_claim(recovered))
    assert resumed.envelope.binding == claim.envelope.binding and resumed.fence > claim.fence
    assert resumed.envelope.deadline_ms <= claim.envelope.deadline_ms + 600_000


@pytest.mark.parametrize('status', ['capacity_unavailable', 'unavailable', None])
def test_unavailable_capacity_never_enters_generation_or_general(world, status):
    accept_claim_job = envelope(cold_start_budget_ms=600_000, status_protocol='question-card-v1')
    with world.sessions.begin() as session: RagChatJobRepository(session).accept(accept_claim_job)
    class Gateway:
        def readiness(self, *, site): return status
        def generate(self, request): pytest.fail('generation must not run')
    assert asyncio.run(dispatcher(world, Gateway()).run_once())
    with world.sessions() as session:
        job = bound_job(session, accept_claim_job.binding)
        assert job.state == 'failed' and job.failure_kind == 'unavailable'
        assert session.scalars(select(Permit)).all() == []


def test_cold_dispatch_flag_is_default_off_even_with_native_budget(world, monkeypatch):
    monkeypatch.delenv('ASSISTANT_COLD_DISPATCH_ENABLED', raising=False)
    claim = accept_claim(world)
    runner = Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=None, pins=pins(), deployment=deployment())
    with pytest.raises(ContractRefusal): asyncio.run(runner.ready_claim(claim))


def test_cold_ready_flow_generates_once_and_all_native_gates_still_run(world, monkeypatch):
    monkeypatch.setenv('ASSISTANT_COLD_DISPATCH_ENABLED', 'true')
    readiness = []
    def ready(self, *, site):
        readiness.append(site)
        return 'warming' if len(readiness) == 1 else 'ready'
    # The standard integration helper owns authoritative SQL consumption and
    # live native checkpoints. Add only the metadata readiness port.
    original = Dispatcher.ready_claim
    async def ready_with_port(self, claim):
        self.gateway.readiness = ready.__get__(self.gateway)
        return await original(self, claim)
    monkeypatch.setattr(Dispatcher, 'ready_claim', ready_with_port)
    real_sleep = asyncio.sleep
    async def quick_sleep(seconds):
        await real_sleep(0 if seconds >= 1 else seconds)
    monkeypatch.setattr('scr.runner.dispatcher.asyncio.sleep', quick_sleep)
    requests = []
    calls = asyncio.run(run_world(world, job_envelope=envelope(cold_start_budget_ms=600_000,
        status_protocol='question-card-v1'), generation_requests=requests))
    assert calls == ['search', 'text', 'rerank', 'gateway'] and len(requests) == 1
    assert len(readiness) == 3
    with world.sessions() as session:
        permits = session.scalars(select(Permit).where(Permit.stage == 'generation')).all()
        assert len(permits) == 1 and permits[0].consumed_at is not None


def test_ambiguous_generation_failure_is_never_retried_as_cold(world, monkeypatch):
    monkeypatch.setenv('ASSISTANT_COLD_DISPATCH_ENABLED', 'true')
    original = Dispatcher._bounded_call
    attempts = []
    async def fail_after_dispatch(self, claim, operation, *args, **kwargs):
        if operation.__name__ == 'generate':
            request = args[0]
            attempts.append(request.request_id)
            self.permits.consume(request.permit, binding=request.manifest.binding, stage='generation',
                                 dependency_hash=request.dependency_hash, now_ms=0)
            # A provider 503 may arrive after inference started. Never replay.
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        return await original(self, claim, operation, *args, **kwargs)
    monkeypatch.setattr(Dispatcher, '_bounded_call', fail_after_dispatch)
    asyncio.run(run_world(world))
    assert len(attempts) == 1
    with world.sessions() as session:
        job = bound_job(session, envelope().binding)
        assert job.state == 'uncertain'
        permits = session.scalars(select(Permit).where(Permit.stage == 'generation')).all()
        assert len(permits) == 1 and permits[0].consumed_at is not None
    assert not asyncio.run(dispatcher(world, None).run_once())
