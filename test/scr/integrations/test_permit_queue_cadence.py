"""Deterministic SQL-clock regressions for the commissioning 26 queue gap."""
import asyncio

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import (
    OPERATION_PERMIT_TTL_MS,
    PERMIT_CLOCK_SKEW_MS,
    RUNNER_PERMIT_TTL_MS,
    Decision,
    ErrorCode,
    PromptDependency,
    StagePermit,
)
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.crud.jobs import JobLeaseLost, at, bound_job
from scr.DB.models.assistant_v2 import Checkpoint, Permit
from scr.permits import service as permits
from scr.runner import dispatcher as runner
from scr.shared.assistant_v2 import stage_hash
from test.scr.v2_support import deployment, envelope, now_ms, pins


@pytest.fixture
def clock(monkeypatch):
    class Clock:
        ms = now_ms()

        def advance(self, milliseconds):
            self.ms += milliseconds

        def utc(self, _session):
            return at(self.ms)

    value = Clock()
    for module in ('scr.DB.crud.jobs', 'scr.permits.service', 'scr.runner.dispatcher'):
        monkeypatch.setattr(module + '.db_now', value.utc)
    return value


def prepare(world, clock):
    claim = world.accept(envelope(deadline_ms=clock.ms + 120_000))
    deps = [PromptDependency(dependency_id='question', kind='question', digest=claim.envelope.question_digest, version=1)]
    digest = stage_hash(claim.envelope.binding, 'scope', 'policy-a', deps)
    dispatcher = runner.Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=None,
                                   pins=pins(), deployment=deployment())
    return dispatcher, claim, dict(stage='scope', dependencies=deps, digest=digest)


def native_decision(world, cp, clock, *, skew=0, deny=False):
    issued = clock.ms + skew
    ttl = OPERATION_PERMIT_TTL_MS if cp.stage == 'generation' else RUNNER_PERMIT_TTL_MS
    permit = None if deny else StagePermit(contract='assistant-v2', permit_id='permit-' + cp.checkpoint_id,
        checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash,
        policy_version='policy-a', issued_at_ms=issued, start_before_ms=min(issued + ttl, cp.deadline_ms),
        consumer='gateway' if cp.stage == 'generation' else 'runner')
    decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage,
        dependency_hash=cp.dependency_hash, outcome='deny' if deny else 'allow', permit=permit,
        code=ErrorCode.NOT_AUTHORIZED if deny else None)
    with world.sessions.begin() as session:
        permits.PermitService.decide(session, decision)
    return permit


def consume(service, permit):
    service.consume(permit, binding=permit.binding, stage=permit.stage, dependency_hash=permit.dependency_hash,
                    now_ms=0)  # Caller time still cannot authorize an operation.


@pytest.mark.parametrize('delay_ms', [500, 5_000, 25_000])
def test_runner_issue_to_consume_covers_queue_latency_and_stays_single_use(world, clock, delay_ms):
    dispatcher, claim, args = prepare(world, clock)
    cp = dispatcher.permits.request(claim, policy_version='policy-a', **args)
    permit = native_decision(world, cp, clock)
    clock.advance(delay_ms)
    consume(dispatcher.permits, permit)
    with pytest.raises(ContractRefusal) as error:
        consume(dispatcher.permits, permit)
    assert error.value.code == ErrorCode.PERMIT_USED


@pytest.mark.parametrize('delay_ms', [500, 5_000, 2_625, 25_000, 60_500])
def test_same_pending_checkpoint_survives_measured_gap_and_minute_watchdog(world, clock, monkeypatch, delay_ms):
    dispatcher, claim, args = prepare(world, clock)
    requests = []
    original = dispatcher.permits.request
    start = clock.ms

    def request(*a, **kw):
        cp = original(*a, **kw)
        requests.append(cp)
        return cp

    async def schedule(_delay):
        clock.advance(500)
        if clock.ms - start >= delay_ms:
            native_decision(world, requests[0], clock)

    monkeypatch.setattr(dispatcher.permits, 'request', request)
    monkeypatch.setattr(runner.asyncio, 'sleep', schedule)
    permit = asyncio.run(dispatcher.checkpoint(claim, **args))
    consume(dispatcher.permits, permit)
    assert len(requests) == 1
    with world.sessions() as session:
        job = bound_job(session, claim.envelope.binding)
        assert job.deadline_at == at(claim.envelope.deadline_ms)
        assert job.lease_expires_at <= job.deadline_at
        assert session.get(Permit, (permit.binding.site, permit.permit_id)).consumed_at == at(clock.ms)


@pytest.mark.parametrize('revoked,second_expired', [(False, False), (True, False), (False, True)])
def test_expiry_requests_one_new_live_decision_and_preserves_revocation_reason(world, clock, monkeypatch, revoked, second_expired):
    dispatcher, claim, args = prepare(world, clock)
    original = dispatcher.permits.request
    requests = []

    def request(*a, **kw):
        cp = original(*a, **kw)
        requests.append(cp)
        native_decision(world, cp, clock, deny=revoked and len(requests) == 2)
        if len(requests) == 1 or second_expired:
            # Simulate an active waiter renewing before a scheduling pause.
            clock.advance(20_000)
            dispatcher.permits.lookup(cp)
            clock.advance(10_001)
        return cp

    monkeypatch.setattr(dispatcher.permits, 'request', request)
    if revoked or second_expired:
        with pytest.raises(ContractRefusal) as error:
            asyncio.run(dispatcher.checkpoint(claim, **args))
        assert error.value.code == (ErrorCode.NOT_AUTHORIZED if revoked else ErrorCode.PERMIT_EXPIRED)
    else:
        permit = asyncio.run(dispatcher.checkpoint(claim, **args))
        consume(dispatcher.permits, permit)
    assert len(requests) == 2
    assert requests[0].checkpoint_id != requests[1].checkpoint_id
    with world.sessions() as session:
        rows = session.scalars(select(Permit)).all()
        assert len({row.permit_id for row in rows}) == len(rows)
        assert sum(row.consumed_at is not None for row in rows) == int(not revoked and not second_expired)
        old = session.get(Checkpoint, (claim.envelope.binding.site, requests[0].checkpoint_id))
        assert old.state == ('voided' if revoked else 'cancelled')
        if revoked:
            assert old.decided_at is not None and old.refusal_code == 'job_terminal'


@pytest.mark.parametrize('skew', [-PERMIT_CLOCK_SKEW_MS, 0, 500, PERMIT_CLOCK_SKEW_MS])
def test_bounded_clock_skew_waits_for_issue_and_never_extends_expiry(world, clock, monkeypatch, skew):
    dispatcher, claim, args = prepare(world, clock)
    original = dispatcher.permits.request

    def request(*a, **kw):
        cp = original(*a, **kw)
        permit = native_decision(world, cp, clock, skew=skew)
        if skew > 0:
            with pytest.raises(ContractRefusal) as error:
                consume(dispatcher.permits, permit)
            assert error.value.code == ErrorCode.PERMIT_NOT_YET_VALID
        return cp

    async def schedule(_delay):
        clock.advance(250)

    monkeypatch.setattr(dispatcher.permits, 'request', request)
    monkeypatch.setattr(runner.asyncio, 'sleep', schedule)
    permit = asyncio.run(dispatcher.checkpoint(claim, **args))
    assert permit.issued_at_ms <= clock.ms < permit.start_before_ms
    consume(dispatcher.permits, permit)


def test_excess_future_skew_refused_before_ledger_insert(world, clock):
    dispatcher, claim, args = prepare(world, clock)
    cp = dispatcher.permits.request(claim, policy_version='policy-a', **args)
    with pytest.raises(ContractRefusal) as error:
        native_decision(world, cp, clock, skew=PERMIT_CLOCK_SKEW_MS + 1)
    assert error.value.code == ErrorCode.PERMIT_NOT_YET_VALID
    with world.sessions() as session:
        assert session.scalar(select(Permit)) is None


def test_checkpoint_and_permit_are_bounded_by_original_job_deadline(world, clock):
    dispatcher, claim, args = prepare(world, clock)
    with world.sessions.begin() as session:
        job = bound_job(session, claim.envelope.binding)
        job.deadline_at = at(clock.ms + 4_000)
    cp = dispatcher.permits.request(claim, policy_version='policy-a', **args)
    permit = native_decision(world, cp, clock)
    assert cp.deadline_ms == permit.start_before_ms == clock.ms + 4_000
    clock.advance(4_000)
    with pytest.raises(ContractRefusal):
        consume(dispatcher.permits, permit)


def test_waiter_cannot_resurrect_an_expired_lease(world, clock):
    dispatcher, claim, args = prepare(world, clock)
    cp = dispatcher.permits.request(claim, policy_version='policy-a', **args)
    clock.advance(30_001)
    with pytest.raises(JobLeaseLost):
        dispatcher.permits.lookup(cp)
    with world.sessions() as session:
        assert bound_job(session, claim.envelope.binding).lease_expires_at < at(clock.ms)


def test_silent_bridge_exhausts_one_refresh_with_precise_expiry_within_original_deadline(world, clock, monkeypatch):
    dispatcher, claim, args = prepare(world, clock)
    original = dispatcher.permits.request
    requests = []

    def request(*a, **kw):
        cp = original(*a, **kw)
        requests.append(cp)
        return cp

    async def schedule(_delay):
        clock.advance(500)

    monkeypatch.setattr(dispatcher.permits, 'request', request)
    monkeypatch.setattr(runner.asyncio, 'sleep', schedule)
    with pytest.raises(ContractRefusal) as error:
        asyncio.run(dispatcher.checkpoint(claim, **args))
    assert error.value.code == ErrorCode.PERMIT_EXPIRED
    assert len(requests) == 2
    assert clock.ms == claim.envelope.deadline_ms
    with world.sessions() as session:
        assert session.scalar(select(Permit)) is None
        job = bound_job(session, claim.envelope.binding)
        assert job.deadline_at == at(claim.envelope.deadline_ms)
