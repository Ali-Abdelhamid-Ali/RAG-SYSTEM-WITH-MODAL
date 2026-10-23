"""Terminal checkpoint recovery is durable, idempotent and never a grant."""
import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import Decision, ErrorCode
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.crud.jobs import bound_job, db_now
from scr.DB.models.assistant_v2 import Checkpoint, Permit
from scr.DB.models.rag_chat_job import RagChatJob
from scr.runner.dispatcher import Dispatcher
from test.scr.integrations.test_v2_permits import checkpoint
from test.scr.v2_support import deployment, event_for, pins, request


def assert_void(world, cp):
    with world.sessions() as session:
        row = session.get(Checkpoint, (cp.binding.site, cp.checkpoint_id))
        assert (row.state, row.refusal_code) == ('voided', 'job_terminal')
        assert row.decided_at is not None
        ledger = session.scalars(select(RagChatJob).where(RagChatJob.record_kind == 'checkpoint-void')).all()
        assert len(ledger) == 1
        decision = ledger[0].ack_json
        assert decision['checkpoint_id'] == cp.checkpoint_id
        assert decision['outcome'] == 'void' and decision['reason'] == 'job_terminal'
        assert ledger[0].payload_digest == sha256(canonical_json(decision))
        assert not {'question', 'prompt', 'text', 'dependencies'}.intersection(decision)
        return row.decided_at, decision


@pytest.mark.parametrize('terminal', ['failed', 'unavailable', 'cancelled', 'expired', 'uncertain', 'deadline', 'retention'])
def test_exchange_recovers_old_pending_terminal_checkpoint_once(world, terminal):
    service, claim, cp = checkpoint(world)
    with world.sessions.begin() as session:
        job = bound_job(session, cp.binding)
        if terminal in {'deadline', 'retention'}:
            setattr(job, 'deadline_at' if terminal == 'deadline' else 'expires_at', db_now(session) - timedelta(seconds=1))
        else:
            job.state = terminal
    assert not any(getattr(event, 'checkpoint_id', None) == cp.checkpoint_id for event in world.exchange_direct(request()).events)
    original = assert_void(world, cp)
    world.exchange_direct(request())
    assert assert_void(world, cp) == original
    with pytest.raises(ContractRefusal):
        service.lookup(cp)
    with pytest.raises(ContractRefusal):
        world.allow(cp)
    assert assert_void(world, cp) == original


def test_terminal_allowed_checkpoint_cannot_consume_or_be_reopened_by_late_allow(world):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    with world.sessions.begin() as session:
        bound_job(session, cp.binding).state = 'failed'
    decision = Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage,
        dependency_hash=cp.dependency_hash, outcome='allow', permit=permit)
    ack = world.exchange_direct(request([event_for(decision, purpose='chat-metadata')], purpose='chat-metadata')).acks[0]
    assert ack.outcome == 'refused' and ack.code == ErrorCode.STALE_REVISION
    assert_void(world, cp)
    with pytest.raises(ContractRefusal):
        service.consume(permit, binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash)
    with world.sessions() as session:
        assert session.get(Permit, (cp.binding.site, permit.permit_id)).consumed_at is None


def test_consumed_checkpoint_is_historical_evidence_not_voided(world):
    service, claim, cp = checkpoint(world)
    permit = world.allow(cp)
    service.consume(permit, binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash)
    with world.sessions.begin() as session:
        bound_job(session, cp.binding).state = 'failed'
    world.exchange_direct(request())
    with world.sessions() as session:
        assert session.get(Checkpoint, (cp.binding.site, cp.checkpoint_id)).state == 'allowed'
        assert session.scalar(select(RagChatJob).where(RagChatJob.record_kind == 'checkpoint-void')) is None


@pytest.mark.parametrize('cancelled', [False, True])
def test_dispatcher_failure_and_task_cancellation_void_in_same_transaction(world, monkeypatch, cancelled):
    dispatcher = Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=None,
        pins=pins(), deployment=deployment())
    saved = []
    async def interrupted(claim, **kwargs):
        saved.append(dispatcher.permits.request(claim, policy_version='policy-a', **kwargs))
        if cancelled:
            raise asyncio.CancelledError
        raise ContractRefusal(ErrorCode.UNAVAILABLE)
    monkeypatch.setattr(dispatcher, 'checkpoint', interrupted)
    from test.scr.v2_support import envelope
    world.exchange_direct(request([event_for(envelope())]))
    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(dispatcher.run_once())
    else:
        assert asyncio.run(dispatcher.run_once()) is True
    assert_void(world, saved[0])
    assert asyncio.run(dispatcher.run_once()) is False
    assert_void(world, saved[0])
