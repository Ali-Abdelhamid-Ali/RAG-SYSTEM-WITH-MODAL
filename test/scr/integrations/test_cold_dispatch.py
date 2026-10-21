"""Durable cold wait bounds, live gates and at-most-one generation."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.crud.jobs import RagChatJobRepository, bound_job, db_now, millis
from scr.DB.models.assistant_v2 import Permit
from scr.runner.dispatcher import Dispatcher
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import deployment, envelope, pins


def dispatcher(world, gateway, **kwargs):
    return Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=gateway,
        pins=pins(), deployment=deployment(), cold_dispatch_enabled=True, **kwargs)


def accept_claim(world, budget=600_000):
    job = envelope(cold_start_budget_ms=budget, status_protocol='question-card-v1')
    with world.sessions.begin() as session:
        RagChatJobRepository(session).accept(job)
        claim = RagChatJobRepository(session).claim_next_generation()
    return claim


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
