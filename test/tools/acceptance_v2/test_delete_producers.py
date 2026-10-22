# ruff: noqa: F811 -- imported native fixtures
"""Real native intent + independent signatures + SQL cleanup; no network/inference."""
import copy
import importlib
import json
import secrets
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from bridge.tests.test_acceptance_collectors import RUN
from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.models import Binding, CheckpointRequest, ControlRequest, DecisionEvent, PromptDependency, ScopeSnapshot
from contracts.assistant_v2.rules import ContractRefusal, canonical_json
from scr.DB.clock import db_now
from scr.DB.crud.jobs import JobLeaseLost, RagChatJobRepository, binding_fields
from scr.DB.models.assistant_v2 import Checkpoint, Dependency, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.exchange.collector_store import CollectorStore
from scr.exchange.observations import read_delete_completion
from scr.permits.service import PermitService
from scr.shared.service_auth import ServicePurpose
from test.scr.v2_support import World, academic, envelope, now_ms
from tools.acceptance_v2.operator_collectors import OperatorRun, delete_writer_payload


@pytest.fixture
def producer(site, cleanup, tmp_path, monkeypatch):
    native, signer = cleanup
    root = tmp_path / 'delete-observations'; root.mkdir(mode=0o700)
    writer_key = signer.private_bytes_raw()
    native_key = secrets.token_bytes(32)
    all_keys = CollectorStore.for_operator(root, {'native': native_key, 'writer': writer_key}, release_commit='a' * 40)
    stores = {role: CollectorStore.for_operator(root, {role: key}, public_keys=all_keys.keys, release_commit='a' * 40)
        for role, key in (('native', native_key), ('writer', writer_key))}
    principal = SimpleNamespace(site='university.invalid', owner_user_id=site.policy.opaque('owner', A), channel_id='dm-a')
    run = native.run(RUN)
    binding = dict(site=principal.site, owner_pseudonym=principal.owner_user_id, channel_id=principal.channel_id,
        source_id='q-a', source_revision=1, job_id='job-a')
    operators = {role: OperatorRun(run_id=RUN, approved_bindings=[binding], store=store, principal=principal,
        expires_at_ms=run['expires_at_ms']) for role, store in stores.items()}
    for operator in operators.values():
        operator.delete_approval_sha256 = run['owner_approval_sha256']
        operator.delete_principals = {site.policy.opaque('owner', A): 'dm-a', site.policy.opaque('owner', B): 'dm-b'}
    world = World()
    job = envelope(binding=Binding.model_validate(binding), course_id=site.policy.opaque('course', 'C'),
        scope=ScopeSnapshot(contract='lms-access-v1', policy_version='policy-a', checked_at_ms=now_ms(),
            allowed=[academic(site=principal.site, course_id=site.policy.opaque('course', 'C'))]))
    with world.sessions.begin() as session:
        RagChatJobRepository(session).accept(job)
    site.put(site.storage.INBOX, 'hold-a', site=principal.site, record_kind='acceptance-hold', cursor=RUN,
        job_id='job-a', stream_owner=principal.owner_user_id, stream_channel=principal.channel_id)
    native.bind_cleanup(RUN, 'LMS Enrollment', 'enrollment-a')
    site.f.db.commit()
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    def read(_path, params):
        return native.acceptance_chain(**params).get_json()
    def tick():
        return operators['native'].delete_native(read=read, cleanup=native.purge_delete_vaults)
    try:
        yield SimpleNamespace(native=native, world=world, operators=operators, tick=tick, principal=principal,
            selectors={'run_id': RUN, 'doctype': 'LMS Enrollment', 'name': 'enrollment-a'}, binding=binding)
    finally:
        world.client.close(); world.engine.dispose()


def remove(site, producer, doctype='LMS Enrollment', name='enrollment-a'):
    producer.native.cleanup_deleting(site.f.get_doc(doctype, name))
    del site.rows[doctype][name]
    site.f.db.commit()


def test_real_two_authority_handshake_publishes_intent_before_delete_and_erases_sql(site, producer):
    p = producer
    assert p.tick()['completed'] == 0
    writer = p.operators['writer']; store = writer.store
    assert store.read('cleanup_intent', p.principal, p.selectors)['resource']['name'] == 'enrollment-a'
    remove(site, p)
    assert p.tick()['completed'] == 0
    with pytest.raises(ContractRefusal):
        read_delete_completion(store=store, principal=p.principal, selectors=p.selectors, now_ms=now_ms())
    value = writer.delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: pytest.fail('enrollment purged shared vectors'))
    with p.world.sessions() as session:
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        assert job.state == 'cancelled' and job.envelope_json is None and job.question is None
        fence = job.lease_fence
        with pytest.raises(JobLeaseLost): RagChatJobRepository(session).fenced(Binding.model_validate(p.binding), 0)
    assert p.tick()['completed'] == 1
    proof = read_delete_completion(store=store, principal=p.principal, selectors=p.selectors, now_ms=now_ms())
    assert proof['state'] == 'purged' and proof['writer_receipt_id'] == value['writer_receipt_id']
    repeated = writer.delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    assert repeated == value and p.tick()['completed'] == 1
    with p.world.sessions() as session:
        assert session.scalar(select(RagChatJob.lease_fence).where(RagChatJob.wire_job_id == 'job-a')) == fence


def test_early_file_failed_setup_completes_without_catalog_binding(site, producer):
    p = producer
    p.native.cleanup_created(site.f.get_doc('File', 'temporary'))
    site.f.db.commit()
    p.tick()
    selectors = {**p.selectors, 'doctype': 'File', 'name': 'temporary'}
    assert p.operators['writer'].store.read('cleanup_intent', p.principal, selectors)['resource']['doctype'] == 'File'
    remove(site, p, 'File', 'temporary')
    p.tick()
    p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: pytest.fail('never catalogued File has no vector scope'))
    assert p.tick()['completed'] == 1
    proof = read_delete_completion(store=p.operators['writer'].store, principal=p.principal, selectors=selectors, now_ms=now_ms())
    assert proof['resource']['name'] == 'temporary' and proof['vector_count'] == 0
    with p.world.sessions() as session:
        assert session.scalar(select(RagChatJob.state).where(RagChatJob.wire_job_id == 'job-a')) == 'pending'


@pytest.mark.parametrize('state', ['uncertain', 'cancelled'])
def test_uncertain_generation_never_receives_cleanup_receipt_without_terminal_source(site, producer, state):
    p = producer
    remove(site, p); p.tick()
    with p.world.sessions.begin() as session:
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        job.state = state; job.generation_started_at = job.accepted_at
    with pytest.raises(ContractRefusal):
        p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    with pytest.raises(ContractRefusal): p.operators['writer'].store.read('delete_writer', p.principal, p.selectors)
    calls = []
    receipt = p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None,
        generation_ended=lambda binding: calls.append(binding) or True)
    assert calls == [p.binding] and p.tick()['completed'] == 1
    # A verified, committed cleanup marker survives journal rotation. A bare
    # cancelled state without this marker was refused above, even with no rows.
    assert p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions,
        evidence=lambda scope: None) == receipt


def test_foreign_owner_refuses_before_any_job_mutation(site, producer):
    p = producer
    remove(site, p); p.tick()
    snapshot = p.operators['writer'].store.read('delete_native', p.principal, p.selectors)
    with p.world.sessions.begin() as session:
        session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a')).v2_owner = 'foreign'
    with pytest.raises(ContractRefusal):
        delete_writer_payload(snapshot=snapshot, principal=p.principal, sessions=p.world.sessions, evidence=lambda scope: None)
    with p.world.sessions() as session:
        assert session.scalar(select(RagChatJob.state).where(RagChatJob.wire_job_id == 'job-a')) == 'pending'


@pytest.mark.parametrize('failure', ['missing', 'vectors', 'drain', 'text', 'version'])
def test_file_receipt_requires_real_complete_scope_readback(site, producer, failure):
    p = producer
    p.native.cleanup_created(site.f.get_doc('File', 'temporary'))
    remove(site, p, 'File', 'temporary')
    snapshot = p.native.native_delete(RUN, 'File', 'temporary')
    raw = academic(site=p.principal.site).model_dump(mode='json')
    snapshot['resources'] = [raw]
    entry = {'state': 'purged', 'writer_fenced': True, 'producers_drained': True, 'text_count': 0,
        'encrypted_chunk_count': 0, 'versions': [{'resource': raw}]}
    proof = {'readback_verified': True, 'vector_count': 0, 'resources': [entry]}
    if failure == 'missing': proof['resources'] = []
    elif failure == 'vectors': proof['vector_count'] = 1
    elif failure == 'drain': entry['producers_drained'] = False
    elif failure == 'text': entry['encrypted_chunk_count'] = 1
    else: entry['versions'] = [{'resource': academic(resource_version=2).model_dump(mode='json')}]
    with pytest.raises(ContractRefusal):
        delete_writer_payload(snapshot=copy.deepcopy(snapshot), principal=p.principal, sessions=p.world.sessions, evidence=lambda scope: proof)


def test_completed_result_and_dependencies_are_erased_before_receipt(site, producer):
    p = producer
    with p.world.sessions.begin() as session:
        now = db_now(session)
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        job.state = 'generated'; job.generation_started_at = now
        session.add(Result(**binding_fields(Binding.model_validate(p.binding)), result_id='result-a', event_id='result-event',
            dependency_hash='a' * 64, manifest_json={'metadata': True}, algorithm='AES-256-GCM', key_id='test-key',
            nonce=secrets.token_bytes(12), ciphertext=b'opaque-test-ciphertext', ciphertext_digest='a' * 64, aad_digest='b' * 64,
            state='pending', stream_sequence=1, created_at=now, expires_at=now + timedelta(days=1), next_attempt_at=now))
        session.add(Dependency(site=p.principal.site, job_id='job-a', source_revision=1, dependency_hash='a' * 64,
            dependency_id='q-a', ordinal=0, kind='question', digest='a' * 64, dependency_version=1,
            derived_from_json=[], expires_at=now + timedelta(days=1)))
        session.add(Checkpoint(**binding_fields(Binding.model_validate(p.binding)), checkpoint_id='checkpoint-a',
            job_fence=0, stage='scope', dependency_hash='a' * 64, dependencies_json=[{'dependency_id': 'q-a'}],
            policy_version='1', state='pending', event_id='checkpoint-event', stream_sequence=1,
            created_at=now, deadline_at=now + timedelta(seconds=10)))
    remove(site, p); p.tick()
    with pytest.raises(ContractRefusal):
        p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    # Delivery refusal, independently recorded by the native consumer, must
    # arrive before erasing the result that prompts its current gate.
    with p.world.sessions.begin() as session:
        result = session.scalar(select(Result))
        result.state, result.receipted_at = 'refused', db_now(session)
        cp = session.scalar(select(Checkpoint))
        cp.state, cp.decided_at, cp.refusal_code = 'denied', db_now(session), 'not_authorized'
    p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    with p.world.sessions() as session:
        result = session.scalar(select(Result))
        assert result.ciphertext == b'' and result.manifest_json == {} and result.state == 'expired'
        assert session.scalar(select(Dependency)) is None
        cp = session.scalar(select(Checkpoint))
        assert cp.dependencies_json == [] and cp.state == 'denied' and cp.decided_at is not None
    assert p.tick()['completed'] == 1


def test_delete_waits_for_real_native_held_checkpoint_refusal_before_cancellation(site, producer):
    p = producer
    del site.rows[site.storage.INBOX]['hold-a']
    for ordinal in (1, 2):
        name = 'prior-' + str(ordinal)
        site.storage.insert(site.storage.INBOX, name, site=p.principal.site, record_kind='acceptance-source',
            event_id=name, cursor=RUN, stream_owner=p.principal.owner_user_id, fence=ordinal)
    site.rows['Raven Message']['q-a']['modified'] = site.storage.utc(site.storage.now_ms())
    p.binding['source_revision'] = site.storage.microseconds(site.rows['Raven Message']['q-a']['modified'])
    bound = Binding.model_validate(p.binding)
    with p.world.sessions.begin() as session:
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == bound.job_id))
        job.source_revision = bound.source_revision
        job.envelope_json = {**job.envelope_json, 'binding': bound.model_dump(mode='json')}
    assert p.native.bind(bound)['stage'] == 'scope'
    with p.world.sessions.begin() as session:
        claim = RagChatJobRepository(session).claim_next_generation()
    cp = PermitService(p.world.sessions).request(claim, stage='scope', digest='a' * 64,
        dependencies=[PromptDependency(dependency_id='q-a', kind='question', digest='a' * 64, version=1)], policy_version='policy-a')
    control = importlib.import_module('raven_chat_bridge.control')
    native_cp = importlib.import_module('raven_chat_bridge.v2_models').CheckpointRequest.model_validate(cp.model_dump(mode='json'))
    site.storage.insert(site.storage.OUTBOX, 'native-job', site=p.principal.site, event_type='submit',
        job_id=bound.job_id, source_id=bound.source_id, source_revision=bound.source_revision,
        native_owner=A, channel_id=bound.channel_id, payload_json='{}')
    # Seed an already-held row. The independent P0 source/result UNIQUE bug
    # concerns hold creation; this regression exercises deletion of a hold.
    hold_id = site.storage.identity('acceptance-hold', bound.job_id, 'scope')
    site.storage.insert(site.storage.INBOX, hold_id, site=bound.site, record_kind='acceptance-hold', event_id=hold_id,
        job_id=bound.job_id, source_revision=bound.source_revision, stream_owner=bound.owner_pseudonym,
        stream_channel=bound.channel_id, checkpoint_id=cp.checkpoint_id, stage='scope', refusal_code='grounded',
        cursor=RUN, outcome='held', fence=0, committed_at=site.storage.utc(site.storage.now_ms()))
    control.checkpoint_event(native_cp)
    site.f.db.commit()
    assert p.native.barrier(bound, 'scope', 'grounded')['decided_at_ms'] is None
    p.native.mutation(site.f.get_doc('LMS Enrollment', 'enrollment-a'), 'on_trash')
    remove(site, p)
    site.state['enrolled'] = False
    p.tick()
    with pytest.raises(ContractRefusal):
        p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    principal = SimpleNamespace(**vars(p.principal), purpose=ServicePurpose.CHAT_METADATA)
    def poll(events=()):
        query = ControlRequest(contract='assistant-v2', site=principal.site, purpose='chat-metadata',
            poll_nonce=secrets.token_hex(16), events=list(events))
        p.world.clear_rate()
        return p.world.exchange.exchange(query, principal=principal, request_body=canonical_json(query.model_dump(mode='json')))
    assert any(isinstance(event, CheckpointRequest) and event.checkpoint_id == cp.checkpoint_id for event in poll().events)
    # The ordinary native gate observes the missing enrollment. It records the
    # hold's decision and queues the deny in one native transaction.
    control.checkpoint_event(native_cp)
    site.f.db.commit()
    refused = p.native.barrier(bound, 'scope', 'grounded')
    assert refused['next_release'] == 'refused' and refused['decided_at_ms'] >= refused['revoked_at_ms']
    evidence = p.native.acceptance_revocation_state(bound.source_id, str(bound.source_revision),
        stage='scope', answer_mode='grounded', run_id=RUN).get_json()['message']
    assert evidence == refused
    row = next(row for row in site.rows[site.storage.OUTBOX].values() if row.get('event_type') == 'decision')
    decision = DecisionEvent.model_validate(json.loads(row['payload_json']))
    assert poll([decision]).acks[0].outcome == 'accepted'
    p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda scope: None)
    with p.world.sessions() as session:
        checkpoint = session.get(Checkpoint, (principal.site, cp.checkpoint_id))
        assert checkpoint.state == 'denied' and checkpoint.decided_at is not None
        assert session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == bound.job_id)).state == 'cancelled'
    assert p.native.barrier(bound, 'scope', 'grounded') == refused
    assert p.tick()['completed'] == 1
