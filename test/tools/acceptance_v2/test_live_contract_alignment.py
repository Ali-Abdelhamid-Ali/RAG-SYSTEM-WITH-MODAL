# ruff: noqa: F811 -- shared native/operator fixtures are read-only
"""Live hooks consume production-issued permits and two-authority completion."""
import asyncio
import copy
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.models import OPERATION_PERMIT_TTL_MS, RUNNER_PERMIT_TTL_MS, Decision, StagePermit, TupleFilter
from scr.DB.clock import db_now
from scr.DB.models.assistant_v2 import Checkpoint, Permit
from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange.evidence import EvidenceReader
from scr.permits.service import PermitService
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import World, now_ms
from test.tools.acceptance_v2.test_delete_preflight import live_harness, proof
from test.tools.acceptance_v2.test_delete_producers import producer as producer
from test.tools.acceptance_v2.test_delete_runtime import adapter
from test.tools.acceptance_v2.test_deployment_adapters import setup as setup
from test.tools.acceptance_v2.test_retired_catalog_delete import retired as retired
from test.tools.acceptance_v2.test_terminal_delete import pending
from tools.acceptance_v2.checkpoints import CONSUMERS
from tools.acceptance_v2.deploy import runtime
from tools.acceptance_v2.deploy.kwargs_contract import PYTHON_LITERAL, decode
from tools.acceptance_v2.harness import Journal, Stop
from tools.acceptance_v2.transport import Refused, Reply


@pytest.fixture
def checkpoints(tmp_path):
    world = World()
    started = now_ms() - 1000
    def allow(cp):
        issued = now_ms()
        ttl = RUNNER_PERMIT_TTL_MS if cp.stage in {'scope', 'text-rerank'} else OPERATION_PERMIT_TTL_MS
        permit = StagePermit(contract='assistant-v2', permit_id=cp.checkpoint_id, checkpoint_id=cp.checkpoint_id,
            binding=cp.binding, stage=cp.stage, dependency_hash=cp.dependency_hash, policy_version='policy-a',
            issued_at_ms=issued, start_before_ms=issued + ttl, consumer='gateway' if cp.stage == 'generation' else 'runner')
        with world.sessions.begin() as session:
            PermitService.decide(session, Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding, stage=cp.stage,
                dependency_hash=cp.dependency_hash, outcome='allow', permit=permit))
        return permit
    world.allow = allow
    try:
        asyncio.run(run_world(world, expired_admission=True, provenance=True))
        # A cancelled earlier generation attempt is historical expiry evidence.
        with world.sessions.begin() as session:
            old = session.scalar(select(Checkpoint).where(Checkpoint.state == 'cancelled'))
            permit = session.scalar(select(Permit).where(Permit.checkpoint_id == old.checkpoint_id))
            permit.start_before = db_now(session) - timedelta(milliseconds=1)
            permit.issued_at = permit.start_before - timedelta(milliseconds=OPERATION_PERMIT_TTL_MS)
        principal = SimpleNamespace(site='university.test', owner_user_id='owner-a', channel_id='channel-a')
        chain = EvidenceReader(world.sessions).job(principal, job_id='job-a')
        harness = live_harness([])
        harness.started_ms = started
        harness.context['deployment'] = {'policy_version': 'policy-a'}
        harness.journal = Journal(tmp_path / 'run', mode='live', run_id='a' * 32, site=principal.site,
            commit='a' * 40, manifest_sha256='b' * 64, plan_sha256='c' * 64)
        yield harness, chain, world, principal
    finally:
        world.client.close()
        world.engine.dispose()


@pytest.mark.parametrize('has_permit', [False, True])
def test_live_hooks_accept_contract_windows_expired_retry_and_explicit_void(checkpoints, has_permit):
    harness, chain, world, principal = checkpoints
    points = chain['checkpoints']
    assert [p['start_before_ms'] - p['issued_at_ms'] for p in points] == [30000, 30000, 1000, 1000]
    consumed = harness.verify_checkpoints(points, chain['binding'], ('scope', 'text-rerank', 'generation'))
    assert consumed[-1]['permit_id'] == chain['gateway']['permit_id']
    assert [p['outcome'] for p in harness.journal.report['checkpoint_audit']] == ['consumed', 'consumed', 'expired', 'consumed']
    # The existing production void operation supplies the reason through the
    # actual EvidenceReader, rather than a hand-written permissive fixture.
    with world.sessions.begin() as session:
        if not has_permit:
            session.delete(session.scalar(select(Permit).where(Permit.checkpoint_id == points[2]['checkpoint_id'])))
        job = session.scalar(select(RagChatJob).where(RagChatJob.record_kind == 'job'))
        job.state = 'failed'
        PermitService.void_terminal(session, job)
    refreshed = EvidenceReader(world.sessions).job(principal, job_id='job-a')
    old = next(p for p in refreshed['checkpoints'] if p['consumed_at_ms'] is None)
    assert old['state'] == 'voided' and old['refusal_code'] == 'job_terminal'
    assert harness.checkpoint_outcome(old, chain['binding']) == ('voided', 'job_terminal')
    harness.observed_permits.clear()
    harness.verify_checkpoints(refreshed['checkpoints'], chain['binding'], ('scope', 'text-rerank', 'generation'))
    harness.journal.finish()


@pytest.mark.parametrize('change', ['long-scope', 'long-generation', 'wrong-consumer', 'late-consume', 'pending',
    'duplicate-consumed', 'wrong-binding', 'wrong-policy', 'replay', 'no-generation'])
def test_live_hook_refuses_invalid_release_evidence(checkpoints, change):
    harness, chain, _, _ = checkpoints
    points = copy.deepcopy(chain['checkpoints'])
    if change == 'long-scope': points[0]['start_before_ms'] = points[0]['issued_at_ms'] + 30001
    elif change == 'long-generation': points[-1]['start_before_ms'] = points[-1]['issued_at_ms'] + 1001
    elif change == 'wrong-consumer': points[0]['consumer'] = 'gateway'
    elif change == 'late-consume': points[-1]['consumed_at_ms'] = points[-1]['start_before_ms']
    elif change == 'pending': points[2].update(state='pending', decision='pending')
    elif change == 'duplicate-consumed': points.insert(3, copy.deepcopy(points[-1]))
    elif change == 'wrong-binding': points[2]['owner_pseudonym'] = 'owner-b'
    elif change == 'wrong-policy': points[2]['policy_version'] = 'old'
    elif change == 'replay': harness.observed_permits.add(points[2]['permit_id'])
    else: points.pop()
    with pytest.raises(Stop):
        harness.verify_checkpoints(points, chain['binding'], ('scope', 'text-rerank', 'generation'))
    harness.journal.finish()


@pytest.mark.parametrize('stage', list(CONSUMERS))
def test_every_stage_uses_the_production_permit_window(checkpoints, stage):
    harness, chain, _, _ = checkpoints
    point = {**chain['checkpoints'][0], 'stage': stage, 'consumer': CONSUMERS[stage]}
    ttl = RUNNER_PERMIT_TTL_MS if stage in {'scope', 'text-rerank'} else OPERATION_PERMIT_TTL_MS
    point['start_before_ms'] = point['issued_at_ms'] + ttl
    assert harness.valid_checkpoint(point, chain['binding'])
    point['start_before_ms'] += 1
    assert not harness.valid_checkpoint(point, chain['binding'])
    harness.journal.finish()


@pytest.mark.parametrize('change', ['no-reason', 'wrong-reason', 'consumed', 'future', 'invalid-window'])
def test_void_needs_terminal_reason_and_cannot_hide_invalid_permit(checkpoints, change):
    harness, chain, _, _ = checkpoints
    point = {**chain['checkpoints'][2], 'state': 'voided', 'refusal_code': 'job_terminal', 'decided_at_ms': now_ms()}
    if change == 'no-reason': point.pop('refusal_code')
    elif change == 'wrong-reason': point['refusal_code'] = 'cancelled'
    elif change == 'consumed': point['consumed_at_ms'] = point['issued_at_ms']
    elif change == 'future': point['decided_at_ms'] = now_ms() + 60000
    else: point['start_before_ms'] = point['issued_at_ms'] + 1001
    assert harness.checkpoint_outcome(point, chain['binding']) is None
    harness.journal.finish()


def test_live_delete_runtime_and_harness_use_same_signed_completion(site, retired, setup, monkeypatch, tmp_path):
    p, resource, selectors, writer, _, read = retired
    pending(p, state='failed', resource=resource)
    writer_adapter = adapter(setup, p.operators['writer'], p.binding)
    for label in ('input', 'output'):
        (tmp_path / label).mkdir()
    writer_adapter.config.update(delete_sandbox_input_root=str(tmp_path / 'input'), delete_sandbox_output_root=str(tmp_path / 'output'))
    monkeypatch.setattr(runtime, 'create_session_factory', lambda: p.world.sessions)
    monkeypatch.setattr(runtime, 'vector_evidence', lambda raw: writer.evidence(scope=TupleFilter.model_validate(raw)))
    assert writer_adapter.writer()['completed'] == 1
    native_adapter = adapter(setup, p.operators['native'], p.binding)
    native_adapter.config.update(native={'origin': 'https://native.invalid', 'token_file': '/synthetic'},
        bench_prefix=['bench'], bench_kwargs_format=PYTHON_LITERAL)
    monkeypatch.setattr(runtime, 'load_token', lambda *_a: 'synthetic')
    monkeypatch.setattr(runtime, 'Client', lambda *_a: SimpleNamespace(request=lambda _verb, _path, params: p.native.acceptance_chain(**params).get_json()))
    # Exercise the actual DeleteBench serializer, including nested boolean/null
    # writer receipts. Commissioning and live use the same literal contract.
    commands = []
    original = runtime.DeleteBench
    def bench(prefix, *, kwargs_format):
        def invoke(argv):
            commands.append(argv)
            assert argv[-3] == 'raven_chat_bridge.commissioning.purge_delete_vaults'
            kwargs = decode(argv[-1], contract=PYTHON_LITERAL)
            return json.dumps(p.native.purge_delete_vaults(**kwargs)).encode()
        return original(prefix, kwargs_format=kwargs_format, invoke=invoke)
    monkeypatch.setattr(runtime, 'DeleteBench', bench)
    assert native_adapter.native()['completed'] == 1 and len(commands) == 1
    reply = read()
    assert reply.status_code == 200 and 'signature' in reply.headers
    complete = reply.json()
    assert complete['absence_verified'] is True
    intent = p.operators['native'].store.read('cleanup_intent', p.principal, selectors)
    harness = live_harness([Reply(200, intent), Reply(202, {}), Reply(202, {'state': 'pending'}), Reply(200, complete)])
    harness.context.update(site=p.principal.site, run_id=p.selectors['run_id'], file_id='temporary', resource=resource.model_dump(mode='json'))
    harness.plan['owner_approval_sha256'] = intent['owner_approval_sha256']
    spec = {'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}, 'delete_evidence': proof()}
    spec['delete_evidence']['resource'].update(site=p.principal.site, run_id=p.selectors['run_id'])
    harness.action(spec)
    assert harness.delete_completions
    # A legacy purge hook is forbidden on the live path. Restore operations
    # may only run after the signed File completion was verified.
    restored = []
    restore = [{'request': {'target': 'admin', 'method': method, 'path': '/api/resource/' + path}}
        for method, path in [('PUT', 'File/original'), ('POST', 'LMS%20Enrollment'), ('POST', 'LMS%20Enrollment')]]
    harness.plan['cleanup'] = [*restore, spec]
    old_action = harness.action
    harness.action = lambda action: restored.append(action) if action in restore else old_action(action)
    harness.call = lambda *_a, **_kw: pytest.fail('legacy purge invoked')
    harness.require = lambda _name, ok: None if ok else pytest.fail('purge predicate failed')
    harness.ids = lambda *_a: None
    harness.cleanup()
    assert restored == restore and harness.cleanup_verified


def test_pending_delete_blocks_original_file_and_both_enrollment_restores(tmp_path):
    harness = live_harness([])
    harness.journal = Journal(tmp_path / 'run', mode='live', run_id='a' * 32, site='university.test',
        commit='a' * 40, manifest_sha256='b' * 64, plan_sha256='c' * 64)
    restore = {'request': {'target': 'admin', 'method': 'POST', 'path': '/api/resource/LMS%20Enrollment'}}
    delete = {'request': {'target': 'admin', 'method': 'DELETE', 'path': '/api/resource/File/temporary'}}
    original = {'request': {'target': 'admin', 'method': 'PUT', 'path': '/api/resource/File/original'}}
    harness.plan['cleanup'] = [original, restore, delete, restore]
    calls = []
    def action(spec):
        calls.append(spec)
        raise Refused('delete_evidence_timeout')
    harness.action = action
    with pytest.raises(Refused, match='cleanup_actions_unverified'):
        harness.cleanup()
    report = harness.journal.finish()
    assert report['probe_details'][0]['assertion'] == 'tombstone_purge'
    assert report['probe_details'][0]['cause'] == {'exception': 'Refused', 'code': 'delete_evidence_timeout'}
    assert calls == [delete] and not harness.cleanup_verified
