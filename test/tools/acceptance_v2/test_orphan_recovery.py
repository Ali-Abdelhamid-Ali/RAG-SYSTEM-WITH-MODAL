# ruff: noqa: F811 -- shared fixtures remain read-only
"""Adopted delivered jobs use the existing two-authority DELETE completion."""
import asyncio
import copy
import json
import secrets
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from bridge.tests.test_acceptance_collectors import RUN
from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.test_orphan_adoption import OLD, ORIGINAL, SOURCE, TEMP
from bridge.tests.test_orphan_adoption import orphan as orphan
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.models import Binding, ScopeSnapshot
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.clock import db_now
from scr.DB.crud.jobs import RagChatJobRepository
from scr.DB.models.assistant_v2 import Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange.collector_store import CollectorStore
from scr.gpu_modal.gateway.acceptance import AdapterRefused
from scr.shared.service_auth import ServiceAuthRequest, ServiceKey, ServicePurpose, verify_http_request
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger
from test.scr.integrations.test_evidence import get
from test.scr.stores.library.v2_support import index
from test.scr.v2_support import Replay, World, envelope
from tools.acceptance_v2.deploy.kwargs_contract import PYTHON_LITERAL
from tools.acceptance_v2.deploy.native_approval_relay import bench_tail
from tools.acceptance_v2.deploy.orphans import OrphanBench, OrphanRecovery
from tools.acceptance_v2.operator_collectors import OperatorRun, delete_writer_payload
from tools.acceptance_v2.transport import Reply


@pytest.fixture
def recovery(site, orphan, tmp_path, monkeypatch):
    p = orphan
    adopted = p.native.adopt_orphans(RUN, OLD, p.approve())
    p.clock[0] = None  # Subsequent native/SQL/HTTP observations share the real clock.
    world = World()
    binding = Binding.model_validate(p.result.binding.model_dump(mode='json'))
    with world.sessions.begin() as session:
        resource = next(d.resource for d in p.result.manifest.dependencies if d.resource is not None)
        RagChatJobRepository(session).accept(envelope(binding=binding, course_id=resource.course_id,
            scope=ScopeSnapshot(contract='lms-access-v1', policy_version='policy-a', checked_at_ms=site.storage.now_ms(),
                allowed=[resource.model_dump(mode='json')])) )
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == binding.job_id))
        job.state = 'delivered'; job.generation_started_at = job.accepted_at
        now = db_now(session)
        session.add(Result(site=binding.site, job_id=binding.job_id, source_revision=binding.source_revision,
            owner_pseudonym=binding.owner_pseudonym, channel_id=binding.channel_id,
            result_id='old-encrypted-result', event_id='old-result-event', dependency_hash='a' * 64,
            manifest_json={'canary': 'encrypted-result-metadata'}, algorithm='aes-256-gcm', key_id='result-aes-v2',
            nonce=secrets.token_bytes(12), ciphertext=b'encrypted-canary-only', ciphertext_digest='b' * 64,
            aad_digest='c' * 64, state='receipted', stream_sequence=1, created_at=now,
            expires_at=now + timedelta(hours=1), receipted_at=now, next_attempt_at=now))
    root = tmp_path / 'observers'; root.mkdir(mode=0o700)
    native_key = secrets.token_bytes(32)
    writer_key = p.signer.private_bytes_raw()
    all_keys = CollectorStore.for_operator(root, {'native': native_key, 'writer': writer_key}, release_commit='a' * 40)
    stores = {role: CollectorStore.for_operator(root, {role: key}, public_keys=all_keys.keys, release_commit='a' * 40)
        for role, key in [('native', native_key), ('writer', writer_key)]}
    principal = SimpleNamespace(site=binding.site, owner_user_id=binding.owner_pseudonym, channel_id=binding.channel_id)
    operators = {role: OperatorRun(run_id=RUN, approved_bindings=[binding.model_dump(mode='json')], store=store,
        principal=principal, expires_at_ms=p.current['expires_at_ms']) for role, store in stores.items()}
    def tick():
        return operators['native'].delete_native(read=lambda _path, params: p.native.acceptance_chain(**params).get_json(),
            cleanup=p.native.purge_delete_vaults)
    boundary, vectors = index()
    writer = MediatedWriter(boundary=boundary, ledger=SQLWriterLedger(world.sessions), derivatives=SQLDerivativePurger(world.sessions))
    key = ServiceKey('TEST-orphan-evidence', ServicePurpose.EVIDENCE, principal.site, secrets.token_bytes(32))
    world.keys[ServicePurpose.EVIDENCE] = key
    world.app.state.raven_service_auth_settings = replace(world.auth, keys=(*world.auth.keys, key))
    response_key = replace(world.keys[ServicePurpose.RESULT_WRITE], site=principal.site)
    world.app.state.assistant_response_settings = replace(world.response_auth, keys=(response_key,))
    monkeypatch.setattr(CollectorStore, 'configured', lambda: stores['writer'])
    selectors = {'run_id': RUN, 'doctype': 'File', 'name': TEMP}
    def read():
        return get(world, path='/v2/acceptance/native_delete', query=urlencode(selectors),
            owner=principal.owner_user_id, channel=principal.channel_id)
    try:
        yield SimpleNamespace(p=p, world=world, adopted=adopted, operators=operators, tick=tick,
            writer=writer, selectors=selectors, principal=principal, read=read)
    finally:
        world.client.close(); world.engine.dispose(); vectors.close()


def test_adopted_job_result_and_vault_erase_before_signed_200_and_original_restore(site, recovery):
    r = recovery; p = r.p
    r.tick()
    assert r.read().status_code == 202
    p.native.cleanup_deleting(site.f.get_doc('File', TEMP))
    del site.rows['File'][TEMP]
    site.f.db.commit()
    r.tick()
    assert r.read().status_code == 202
    with pytest.raises(PermissionError): p.native.finish_orphan_adoption(RUN, OLD, {})
    value = r.operators['writer'].delete_writer(selectors=r.selectors, sessions=r.world.sessions,
        evidence=lambda scope: r.writer.evidence(scope=scope))
    for resource in value['resources']:
        site.put(site.storage.TOMBSTONE, resource['resource_id'], site=r.principal.site, scope_id=resource['resource_id'])
    site.f.db.commit()
    assert r.tick()['completed'] == 1
    reply = r.read()
    assert reply.status_code == 200 and reply.json()['state'] == 'purged' and 'signature' in reply.headers
    facts = ServiceAuthRequest('GET', 'https', 'rag.test', '/v2/acceptance/native_delete', urlencode(r.selectors),
        dict(reply.headers), reply.content)
    asyncio.run(verify_http_request(facts, settings=r.world.app.state.assistant_response_settings,
        purpose=ServicePurpose.RESULT_WRITE, expected_site=r.principal.site, replay_store=Replay(), require_owner_channel=True))
    with r.world.sessions() as session:
        result = session.scalar(select(Result).where(Result.result_id == 'old-encrypted-result'))
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == p.result.binding.job_id))
        assert result.ciphertext == b'' and result.manifest_json == {} and result.state == 'expired'
        assert job.state == 'cancelled' and job.question is None and job.envelope_json is None
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == ''
    frame = json.loads(r.operators['writer'].store.path('delete_writer', r.principal, r.selectors).read_bytes())
    calls = []
    bench = SimpleNamespace(call=lambda method, **kwargs: calls.append(method) or getattr(p.native, method)(**kwargs))
    adapter = OrphanRecovery({'run_id': RUN, 'expired_run_id': OLD, 'context': {'site': r.principal.site}},
        bench=bench, live=SimpleNamespace(send=lambda *_a: Reply(reply.status_code, reply.json())))
    assert adapter.finish(r.adopted, frame)['restored'] and calls == ['finish_orphan_adoption']
    assert SOURCE not in site.rows['Raven Message'] and p.receipt['card_id'] not in site.rows['Raven Message']
    assert site.rows['File'][ORIGINAL]['attached_to_name'] == 'L1'


def test_explicit_adopted_file_jobs_cannot_cross_principals(site, recovery):
    r = recovery; p = r.p
    p.native.cleanup_deleting(site.f.get_doc('File', TEMP)); del site.rows['File'][TEMP]
    snapshot = p.native.native_delete(RUN, 'File', TEMP)
    with r.world.sessions.begin() as session:
        session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == p.result.binding.job_id)).v2_owner = 'foreign'
    with pytest.raises(ContractRefusal):
        delete_writer_payload(snapshot=snapshot, principal=r.principal, sessions=r.world.sessions, evidence=lambda scope: r.writer.evidence(scope=scope))
    with r.world.sessions() as session:
        assert session.scalar(select(Result.ciphertext)) == b'encrypted-canary-only'


def test_preview_must_be_read_and_unchanged_before_adopt(site, orphan):
    p = orphan; preview = p.native.orphan_inventory(RUN, OLD); calls = []
    def invoke(method, **kwargs):
        calls.append(method)
        return getattr(p.native, method)(**kwargs)
    adapter = OrphanRecovery({'run_id': RUN, 'expired_run_id': OLD}, bench=SimpleNamespace(call=invoke))
    stale = copy.deepcopy(preview); stale['inventory_sha256'] = 'c' * 64
    with pytest.raises(AdapterRefused): adapter.adopt(stale, p.approve())
    assert calls == ['orphan_inventory']
    adapter.adopt(preview, p.approve())
    assert calls[-2:] == ['orphan_inventory', 'adopt_orphans']


@pytest.mark.parametrize('status,change', [(202, None), (200, 'vault_count'), (200, 'state'), (200, 'resource')])
def test_operator_never_restores_without_signed_completion_shape(status, change):
    proof = {'state': 'purged', 'run_id': RUN, 'native_absent': True, 'expires_at_ms': 9999999999999,
        'readback_verified': True, 'writer_fenced': True, 'producers_drained': True,
        'vector_count': 0, 'text_count': 0, 'vault_count': 0,
        'resource': {'site': 'university.invalid', 'run_id': RUN, 'doctype': 'File', 'name': TEMP}, 'writer_receipt_id': 'writer'}
    if change: proof[change] = {'vault_count': 1, 'state': 'pending', 'resource': {}}[change]
    adapter = OrphanRecovery({'run_id': RUN, 'expired_run_id': OLD, 'context': {'site': 'university.invalid'}},
        bench=SimpleNamespace(call=lambda *_a, **_kw: pytest.fail('restore dispatched')),
        live=SimpleNamespace(send=lambda *_a: Reply(status, proof)))
    with pytest.raises(AdapterRefused):
        adapter.finish({'old_run_id': OLD, 'new_run_id': RUN, 'files': [{'name': TEMP}]},
            {'observation': {'payload': {'writer_receipt_id': 'writer'}}})


@pytest.mark.parametrize('method', sorted(OrphanBench.METHODS))
def test_native_approval_relay_pins_new_run_old_run_and_lesson(method):
    kwargs = {'run_id': RUN, 'expired_run_id': OLD}
    if method == 'adopt_orphans': kwargs['approval'] = {'action': {'new_run_id': RUN}, 'signature': 'TEST'}
    if method == 'finish_orphan_adoption': kwargs['writer_evidence'] = {'observation': {}, 'signature': 'TEST'}
    action = {'operation': 'install', 'parameters': {'orphan_adoption': OLD, 'lesson': 'L1'}}
    tail = ['execute', 'raven_chat_bridge.commissioning.' + method, '--kwargs', json.dumps(kwargs)]
    translated = bench_tail(tail, action=action, config={'run_id': RUN, 'lesson': 'L1'})
    assert translated[-1] != tail[-1]
    action['parameters']['orphan_adoption'] = 'c' * 32
    with pytest.raises(Exception, match='native_approval_refused'): bench_tail(tail, action=action, config={'run_id': RUN, 'lesson': 'L1'})
    bench = OrphanBench(['bench'], kwargs_format=PYTHON_LITERAL, invoke=lambda _args: b'{}')
    with pytest.raises(AdapterRefused): bench.call('execute')
