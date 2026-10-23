# ruff: noqa: F811 -- shared native/operator fixtures
"""Existing intents resume only through the original two signed authorities."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.models import Binding
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.clock import db_now
from scr.DB.crud.jobs import binding_fields
from scr.DB.models.assistant_v2 import Checkpoint, Dependency
from scr.DB.models.rag_chat_job import RagChatJob
from test.tools.acceptance_v2.test_delete_producers import producer as producer
from test.tools.acceptance_v2.test_delete_producers import remove
from test.tools.acceptance_v2.test_delete_runtime import adapter
from test.tools.acceptance_v2.test_deployment_adapters import setup as setup
from test.tools.acceptance_v2.test_retired_catalog_delete import retired as retired
from tools.acceptance_v2.deploy import runtime
from tools.acceptance_v2.operator_collectors import DeleteCheckpointPending, complete_delete_intent


def pending(p, *, state='waiting', resource=None, started=False):
    with p.world.sessions.begin() as session:
        now = db_now(session)
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        job.state = state
        if started:
            job.generation_started_at = now
        session.add(Checkpoint(**binding_fields(Binding.model_validate(p.binding)), checkpoint_id='cp-terminal',
            job_fence=job.lease_fence, stage='generation', dependency_hash='a' * 64, dependencies_json=[],
            policy_version='policy-a', state='pending', event_id='cp-event', stream_sequence=1,
            created_at=now, deadline_at=now + timedelta(seconds=30)))
        if resource:
            session.add(Dependency(site=p.principal.site, job_id='job-a', source_revision=1, dependency_hash='a' * 64,
                dependency_id='chunk-a', ordinal=0, kind='chunk', digest='b' * 64, dependency_version=1,
                resource_id=resource.resource_id, resource_version=resource.resource_version,
                derived_from_json=[], expires_at=now + timedelta(days=1)))


def test_live_pending_refuses_with_precise_closed_reason(site, producer):
    p = producer
    pending(p)
    remove(site, p); p.tick()
    with pytest.raises(DeleteCheckpointPending, match='checkpoint_pending_live') as error:
        p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda _: None)
    assert error.value.code.value == 'unavailable'
    with p.world.sessions() as session:
        assert session.scalar(select(Checkpoint)).state == 'pending'
    with pytest.raises(ContractRefusal):
        p.operators['writer'].store.read('delete_writer', p.principal, p.selectors)


def test_failed_file_job_voids_checkpoint_and_completes_same_intent_signed_200(site, retired):
    p, resource, selectors, writer, _, read = retired
    pending(p, state='failed', resource=resource)
    before = p.native.bind_cleanup(**selectors)
    assert read().status_code == 202
    value = p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: writer.evidence(scope=scope), intent_id=before['intent_id'])
    assert value['events'][0]['outcome'] == 'void' and value['events'][0]['cause'] == 'job_terminal'
    signed = p.operators['writer'].store.read('delete_writer', p.principal, selectors)
    assert signed['events'] == value['events']
    with p.world.sessions() as session:
        cp = session.scalar(select(Checkpoint))
        assert cp.state == 'voided' and cp.decided_at is not None
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        assert job.envelope_json is None and job.rag_library_selection_json is None
        assert session.scalar(select(Dependency)) is None
    assert p.tick()['completed'] == 1
    assert read().status_code == 200 and read().json()['intent_id'] == before['intent_id']
    assert p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: writer.evidence(scope=scope), intent_id=before['intent_id']) == value


def test_resume_entrypoint_finishes_preexisting_intent_without_delete(site, producer, setup, monkeypatch):
    p = producer
    remove(site, p); p.tick()
    pending(p, state='failed')
    intent = p.operators['writer'].store.read('cleanup_intent', p.principal, p.selectors)['intent_id']
    # A process restart uses the original native intent and separate existing
    # authorities; neither side can issue another DELETE or fabricate a grant.
    methods = []
    monkeypatch.setattr(runtime, 'create_session_factory', lambda: p.world.sessions)
    monkeypatch.setattr('tools.acceptance_v2.operator_collectors.create_session_factory', lambda: p.world.sessions)
    monkeypatch.setattr(runtime, 'load_token', lambda *_a: 'synthetic')
    monkeypatch.setattr(runtime, 'Client', lambda *_a: type('Native', (), {'request': staticmethod(
        lambda verb, path, params: p.native.acceptance_chain(**params).get_json() if verb == 'GET' else pytest.fail('DELETE reissued'))})())
    import tools.raven_linkage.client as client
    monkeypatch.setattr(client, 'load_token', runtime.load_token)
    monkeypatch.setattr(client, 'Client', runtime.Client)
    monkeypatch.setattr(runtime.DeleteBench, 'call', lambda _self, method, **kwargs:
        methods.append(method) or p.native.purge_delete_vaults(**kwargs))
    for authority in ('writer', 'native', 'native'):
        item = adapter(setup, p.operators[authority], p.binding)
        item.config.update(audit_directory=str(setup.dirs['journal']))
        if authority == 'native':
            item.config.update(native={'origin': 'https://native.invalid', 'token_file': '/synthetic'},
                bench_prefix=['bench'], bench_kwargs_format='python-literal-v1')
        result = complete_delete_intent(operator=p.operators[authority], configuration=item.config,
            action_file=setup.root / 'approval-install.json', intent_id=intent, authority=authority)
        assert result['completed'] == 1
    assert methods == ['purge_delete_vaults']


def test_resume_refuses_foreign_intent_before_sql_access(site, producer, setup, monkeypatch):
    p = producer
    remove(site, p); p.tick()
    item = adapter(setup, p.operators['writer'], p.binding)
    item.config['audit_directory'] = str(setup.dirs['journal'])
    monkeypatch.setattr('tools.acceptance_v2.operator_collectors.create_session_factory', lambda: pytest.fail('SQL for foreign intent'))
    with pytest.raises(ContractRefusal):
        complete_delete_intent(operator=p.operators['writer'], configuration=item.config,
            action_file=setup.root / 'approval-install.json', intent_id='0' * 64, authority='writer')


def test_void_commits_but_started_generation_still_blocks_completion(site, producer):
    p = producer
    pending(p, state='uncertain', started=True)
    remove(site, p); p.tick()
    with pytest.raises(ContractRefusal):
        p.operators['writer'].delete_writer(selectors=p.selectors, sessions=p.world.sessions, evidence=lambda _: None)
    with p.world.sessions() as session:
        cp = session.scalar(select(Checkpoint))
        assert cp.state == 'voided' and cp.decided_at is not None
        job = session.scalar(select(RagChatJob).where(RagChatJob.wire_job_id == 'job-a'))
        assert job.envelope_json is not None and job.state == 'uncertain'
        assert session.scalar(select(RagChatJob).where(RagChatJob.record_kind == 'checkpoint-void')) is not None
    with pytest.raises(ContractRefusal):
        p.operators['writer'].store.read('delete_writer', p.principal, p.selectors)


def test_resume_refuses_expired_approval_and_wrong_authority(site, producer, setup, monkeypatch):
    p = producer
    remove(site, p); p.tick()
    item = adapter(setup, p.operators['writer'], p.binding)
    item.config['audit_directory'] = str(setup.dirs['journal'])
    intent = p.operators['writer'].store.read('cleanup_intent', p.principal, p.selectors)['intent_id']
    monkeypatch.setattr('tools.acceptance_v2.operator_collectors.create_session_factory', lambda: pytest.fail('SQL before authority approval'))
    with pytest.raises(ContractRefusal):
        complete_delete_intent(operator=p.operators['writer'], configuration=item.config,
            action_file=setup.root / 'approval-install.json', intent_id=intent, authority='native')
    p.operators['writer'].expires_at_ms = 1
    from scr.gpu_modal.gateway.acceptance import AdapterRefused
    with pytest.raises(AdapterRefused):
        complete_delete_intent(operator=p.operators['writer'], configuration=item.config,
            action_file=setup.root / 'approval-install.json', intent_id=intent, authority='writer')
