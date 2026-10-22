# ruff: noqa: F811 -- imported pytest fixture
"""Real native gates and metadata observers; no network, grant shortcuts or content."""
import hashlib
import importlib
import json
import types

import pytest

from bridge.tests.file_byte_fixtures import disk_content
from bridge.tests.file_byte_fixtures import file_payload as file_payload
from bridge.tests.test_v2_runtime import sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site

RUN = 'b' * 32


def arm(site):
    module = importlib.import_module('raven_chat_bridge.commissioning')
    start = site.storage.milliseconds(site.rows['Raven Message']['q-a']['modified']) - 1
    site.f.conf['assistant_acceptance_runs'] = {RUN: {'site': 'university.invalid', 'started_at_ms': start,
        'expires_at_ms': site.storage.now_ms() + 3600000, 'owner_approval_sha256': 'a' * 64,
        'student_a': A, 'student_b': B, 'channel_a': 'dm-a', 'channel_b': 'dm-b',
        'course': 'C', 'chapter': 'CH', 'lesson': 'L1'}}
    return module


def callbacks(site):
    pending = []
    site.f.db.after_commit = types.SimpleNamespace(add=pending.append)
    original = site.f.db.commit
    def commit():
        original()
        current = list(pending); pending.clear()
        for callback in current: callback()
    site.f.db.commit = commit


@pytest.mark.parametrize('ordinal,mode,stage', [(index + 3, mode, stage) for index, (mode, stage) in enumerate([
    ('grounded', 'scope'), ('grounded', 'text-rerank'), ('grounded', 'generation'), ('grounded', 'delivery'), ('grounded', 'view'),
    ('general', 'scope'), ('general', 'generation'), ('general', 'delivery'), ('general', 'view')])])
def test_every_canary_release_is_held_then_observes_a_later_native_revocation(site, tmp_path, ordinal, mode, stage):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site)
    callbacks(site)
    # Earlier approved sources are metadata only; exact binding remains native.
    for index in range(ordinal - 1):
        name = 'prior-' + str(index)
        site.storage.insert(site.storage.INBOX, name, site='university.invalid', record_kind='acceptance-source',
            event_id=name, cursor=RUN, stream_owner=result.binding.owner_pseudonym, fence=index + 1)
    observer.bind(result.binding)
    permits_before = len([r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'permit'])
    assert observer.hold(result.binding, stage, 'held-checkpoint') is True
    site.f.db.commit()
    held = observer.barrier(result.binding, stage, mode)
    assert held['decision'] == 'pending' and held['held_before_release'] and held['held_before_view']
    assert held['hold_released'] is False
    # A failed early view may not release the barrier while enrollment exists.
    observer.decided(result.binding, stage, 'deny')
    assert observer.barrier(result.binding, stage, mode)['decision'] == 'pending'
    doc = site.f.get_doc('LMS Enrollment', 'enrollment-a')
    observer.mutation(doc, 'on_trash')
    del site.rows['LMS Enrollment']['enrollment-a']
    site.state['enrolled'] = False
    site.f.db.commit()
    assert observer.hold(result.binding, stage, 'held-checkpoint') is False
    observer.decided(result.binding, stage, 'deny')
    site.f.db.commit()
    site.f.session.user = 'operator'
    evidence = importlib.import_module('raven_chat_bridge.commissioning').acceptance_revocation_state(
        result.binding.source_id, str(result.binding.source_revision), stage=stage, answer_mode=mode, run_id=RUN).get_json()['message']
    assert evidence['enrolled'] is False and evidence['next_release'] == 'refused'
    assert evidence['decided_at_ms'] >= evidence['revoked_at_ms'] >= evidence['issued_at_ms']
    assert evidence['hold_released'] is True and evidence['released_bytes_after_revoke'] == evidence['general_fallback_requests'] == 0
    assert len([r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'permit']) == permits_before
    assert all(text not in json.dumps(evidence) for text in [A, B, 'ANSWER CANARY', 'question a'])


def test_uncommissioned_users_and_expired_approval_are_never_held(site, tmp_path):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site)
    site.f.conf['assistant_acceptance_runs'][RUN]['channel_a'] = 'foreign'
    assert observer.bind(result.binding) is None and observer.hold(result.binding, 'scope', 'checkpoint') is False
    site.f.conf['assistant_acceptance_runs'][RUN]['expires_at_ms'] = site.storage.now_ms() - 1
    assert observer.runs() == {}


def test_status_uses_actual_publication_after_commit_and_authorized_reconnect(site, tmp_path):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site); callbacks(site)
    observer.bind(result.binding)
    ui = importlib.import_module('raven_chat_bridge.ui_actions')
    for state in ('received', 'searching', 'generating'):
        ui.publish(result.binding, A, state)
        assert not observer.rows('acceptance-status')[-1]['permit_consumed_at']
        site.f.db.commit()
    vault.store_result(result, job)
    site.f.db.commit()
    status = observer.status(result.binding)
    assert [r['payload']['status'] for r in status['events']] == ['received', 'searching', 'generating', 'ready']
    assert status['reconnect'] == status['events'][-1]['payload']
    assert status['events'][-1]['committed_at_ms'] >= status['vault_committed_at_ms']
    assert all(not record[2]['after_commit'] for record in site.realtime)
    assert 'ANSWER CANARY' not in json.dumps(status) and A not in json.dumps(status)
    site.f.session.user = 'operator'
    data = importlib.import_module('raven_chat_bridge.commissioning').acceptance_chain(
        'q-a', str(result.binding.source_revision)).get_json()['message']
    assert data['status_evidence'] == status


def test_canary_approval_hashes_the_actual_private_pdf_and_error_logs_are_classified_locally(site, monkeypatch, tmp_path, file_payload):
    observer = arm(site)
    content = file_payload
    path = tmp_path / 'canary.pdf'
    path.write_bytes(content)
    site.rows['File']['PDF']['file_name'] = 'acceptance-' + RUN + '.pdf'
    site.rows['File']['PDF']['is_private'] = 1
    original = site.f.get_doc
    def get_doc(*args, **kwargs):
        obj = original(*args, **kwargs)
        if args[:2] == ('File', 'PDF'):
            obj.get_content = lambda **kw: disk_content(path, **kw)
        return obj
    monkeypatch.setattr(site.f, 'get_doc', get_doc)
    site.f.session.user = 'operator'
    del site.rows['LMS Enrollment']['enrollment-b']
    site.f.db.commit()
    monkeypatch.setattr(site.f.db, 'count', lambda dt: len(site.rows.get(dt, {})), raising=False)
    observer.begin_run(RUN)
    monkeypatch.setattr(site.f.utils, 'get_system_timezone', lambda: 'UTC', raising=False)
    monkeypatch.setattr(site.f, 'get_system_settings', lambda _key: 'UTC', raising=False)
    commissioning = importlib.import_module('raven_chat_bridge.commissioning')
    data = commissioning.acceptance_chain(run_id=RUN, kind='canary').get_json()['message']
    assert data['approved'] and data['student_a_enrolled'] and not data['student_b_enrolled']
    assert data['pdf_sha256'] == hashlib.sha256(content).hexdigest()
    site.put('Error Log', 'error-1', method='PRIVATE-STUDENT-ERROR', creation=site.storage.utc(site.storage.now_ms()))
    site.f.db.commit()
    error = commissioning.acceptance_chain(run_id=RUN, kind='error_log').get_json()['message']
    assert error['error_groups'] == [{'method': 'other', 'n': 1}]
    assert 'PRIVATE-STUDENT-ERROR' not in json.dumps(error)
    assert A not in json.dumps(data) and B not in json.dumps(data)
    site.f.session.user = A
    with pytest.raises(PermissionError): commissioning.acceptance_chain(run_id=RUN, kind='error_log')


@pytest.mark.parametrize('content,reason', [('decoded PDF', 'file_content_not_bytes'), (b'x' * 1_048_577, 'not authorized')],
                         ids=['non_bytes', 'oversized'])
def test_canary_refuses_non_bytes_and_oversized_content(site, monkeypatch, content, reason):
    observer = arm(site)
    site.rows['File']['PDF'].update(file_name='acceptance-' + RUN + '.pdf', is_private=1)
    original = site.f.get_doc
    def get_doc(*args, **kwargs):
        obj = original(*args, **kwargs)
        if args[:2] == ('File', 'PDF'):
            def get_content(*, encodings):
                assert encodings == []
                return content
            obj.get_content = get_content
        return obj
    monkeypatch.setattr(site.f, 'get_doc', get_doc)
    site.f.session.user = 'operator'
    site.f.db.commit()
    with pytest.raises(PermissionError, match=reason):
        observer.acceptance_chain(run_id=RUN, kind='canary')


def test_delivery_hold_prevents_vault_and_view_hold_prevents_decryption(site, tmp_path):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site); callbacks(site)
    # Bind a delivery canary explicitly in its commissioned sequence.
    for index in range(5):
        site.storage.insert(site.storage.INBOX, 'prior-' + str(index), site='university.invalid', record_kind='acceptance-source',
            event_id='prior-' + str(index), cursor=RUN, stream_owner=result.binding.owner_pseudonym, fence=index + 1)
    observer.bind(result.binding)
    vault.store_result(result, job)
    assert not site.rows.get(site.storage.VAULT)
    # Move only this test controller to a view barrier; no user-facing API arms.
    source = observer.source(result.binding)
    site.storage.update(site.storage.INBOX, source['name'], {'stage': 'view'})
    vault.store_result(result, job)
    site.f.db.commit()
    saved = next(iter(site.rows[site.storage.VAULT].values()))
    with pytest.raises(PermissionError): vault.view_answer(saved['vault_id'])
    assert observer.barrier(result.binding, 'view', 'grounded')['decision'] == 'pending'


def test_duplicate_controller_preserves_original_event_and_requires_fresh_native_permission(site, tmp_path):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site); callbacks(site); observer.bind(result.binding)
    vault.store_result(result, job); site.f.db.commit()
    site.storage.update(site.storage.OUTBOX, job['name'], {'state': 'complete'})
    before = dict(site.rows[site.storage.OUTBOX][job['name']])
    site.f.db.commit(); site.f.session.user = 'operator'
    observer.redeliver(RUN, 'q-a', result.binding.source_revision)
    after = site.rows[site.storage.OUTBOX][job['name']]
    assert after['state'] == 'pending'
    assert all(after[k] == before[k] for k in ('event_id', 'job_id', 'payload_json', 'payload_digest', 'source_revision'))
    site.state['enrolled'] = False
    with pytest.raises(PermissionError): observer.redeliver(RUN, 'q-a', result.binding.source_revision)


def test_verified_native_purge_erases_canary_ciphertext_only_after_tombstone(site, tmp_path, monkeypatch):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site); callbacks(site); observer.bind(result.binding)
    resource = result.manifest.dependencies[-1].resource.model_dump(mode='json')
    site.f.conf['assistant_acceptance_runs'][RUN]['resource'] = resource
    vault.store_result(result, job); site.f.db.commit(); site.f.session.user = 'operator'
    assert observer.vault_cleanup(RUN)['vault_count'] == 1
    with pytest.raises(PermissionError): observer.purge_vaults(RUN)
    site.put(site.storage.TOMBSTONE, 'tombstone-a', site='university.invalid', scope_id=resource['resource_id'])
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: site.rows[dt].pop(filters['name']), raising=False)
    site.f.db.commit()
    assert observer.purge_vaults(RUN)['vault_count'] == 0
    assert not site.rows[site.storage.VAULT]
    assert site.rows['Raven Message']['q-a']['text'] == '<p>question a</p>'


def test_worker_restart_snapshot_preserves_real_durable_sequence_and_cursor(site, tmp_path):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    observer = arm(site); callbacks(site); observer.bind(result.binding)
    vault.store_result(result, job); site.f.db.commit()
    stream = site.storage.identity('stream', 'university.invalid', result.binding.owner_pseudonym, result.binding.channel_id, 'chat-metadata')
    site.storage.insert(site.storage.INBOX, stream, site='university.invalid', record_kind='control-state', event_id=stream,
        cursor='a' * 32 + '.10.' + 'b' * 64, fence=1)
    observer.process_tick(); site.f.db.commit()
    before = observer.process_snapshot(RUN, result.binding)
    observer.INSTANCE = 'c' * 64
    observer.process_tick(); site.f.db.commit()
    # Move the durable observation forward even on a same-millisecond test tick.
    row = site.rows[site.storage.INBOX][site.storage.identity('acceptance-process', RUN, observer.INSTANCE)]
    row['committed_at'] = site.storage.utc(site.storage.now_ms() + 1)
    after = observer.process_snapshot(RUN, result.binding)
    assert before['instance'] != after['instance'] and before['sequence'] == after['sequence']
    assert before['cursor'] == after['cursor'] == 10 and before['durable_snapshot'] == after['durable_snapshot']


def test_retention_erases_vault_before_mapping_without_active_configuration(site, monkeypatch):
    observer = importlib.import_module('raven_chat_bridge.commissioning')
    site.f.conf.pop('assistant_acceptance_runs', None)
    deleted, queried = [], []
    def get_all(*_args, **kwargs):
        queried.append(kwargs)
        return [{'name': 'old-source', 'job_id': 'old-job'}] if len(queried) == 1 else [{'name': 'old-evidence'}]
    monkeypatch.setattr(site.f, 'get_all', get_all)
    monkeypatch.setattr(site.f.db, 'delete', lambda dt, filters: deleted.append((dt, filters)), raising=False)
    observer.expire()
    assert deleted[:2] == [(site.storage.VAULT, {'site': 'university.invalid', 'job_id': 'old-job'}),
        (site.storage.INBOX, {'site': 'university.invalid', 'name': 'old-source'})]
    assert 'acceptance-source' not in queried[1]['filters']['record_kind'][1]
    assert queried[1]['limit_page_length'] == 250
    assert deleted[2][1]['name'] == 'old-evidence'
    assert deleted[2][1]['site'] == 'university.invalid'


def test_fresh_resource_binding_is_native_catalog_verified_immutable_and_retained_after_file_delete(site, tmp_path, monkeypatch):
    _vault, _control, models, _rules, result, _job = sealed(site, tmp_path)
    observer = arm(site)
    site.f.session.user = 'operator'
    selected = result.manifest.dependencies[-1].resource
    digest = 'a' * 64
    site.rows['File']['PDF']['creation'] = site.storage.utc(site.storage.now_ms())
    monkeypatch.setattr(observer, 'canary', lambda _run_id: {'file_id': 'PDF', 'pdf_sha256': digest})
    monkeypatch.setattr(observer.policy, 'resources', lambda *_args: [(selected, 'PDF', 'L1')])
    catalog = models.CatalogVersion(catalog_id='fresh-catalog', catalog_version=selected.resource_version,
        resource=selected, source_digest=digest, byte_length=100, page_count=1, upload_id='fresh-upload', part_count=1, generation=1)
    event = models.CatalogEvent(event_id='fresh-event', idempotency_key='b' * 64, catalog=catalog)
    site.storage.insert(site.storage.OUTBOX, 'fresh-catalog-row', site='university.invalid', event_type='catalog',
        source_id='PDF', state='pending', payload_json=event.model_dump_json())
    site.f.db.commit()
    raw = selected.model_dump(mode='json')
    row = site.rows[site.storage.OUTBOX].pop('fresh-catalog-row')
    site.f.db.commit()
    refused = observer.bind_resource(RUN, 'PDF', digest, raw)
    assert refused == {'run_id': RUN, 'file_id': 'PDF', 'resource': raw, 'pdf_sha256': digest,
        'state': 'refused', 'reason': 'catalog_not_ready', 'retryable': True, 'catalog_state': 'missing'}
    assert not any(r.get('record_kind') == 'acceptance-resource' for r in site.rows[site.storage.INBOX].values())
    # A different File's otherwise identical catalog cannot satisfy readiness.
    site.rows[site.storage.OUTBOX]['fresh-catalog-row'] = {**row, 'source_id': 'foreign'}
    site.f.db.commit()
    assert observer.bind_resource(RUN, 'PDF', digest, raw) == refused
    site.rows[site.storage.OUTBOX]['fresh-catalog-row'] = {**row, 'state': 'retired'}
    site.f.db.commit()
    with pytest.raises(PermissionError):
        observer.bind_resource(RUN, 'PDF', digest, raw)
    site.rows[site.storage.OUTBOX]['fresh-catalog-row'] = row
    site.f.db.commit()
    installed = observer.bind_resource(RUN, 'PDF', digest, raw)
    assert installed['resource'] == raw
    site.f.conf['assistant_acceptance_runs'][RUN]['resource'] = {**raw, 'resource_id': 'old-bootstrap'}
    assert observer.installed_resource(RUN) == raw
    assert observer.bind_resource(RUN, 'PDF', digest, raw) == installed
    with pytest.raises(PermissionError): observer.bind_resource(RUN, 'PDF', 'c' * 64, raw)
    del site.rows['File']['PDF']
    assert observer.installed_resource(RUN) == raw
    assert observer.vault_cleanup(RUN)['resource'] == raw


def test_fault_job_waits_before_permit_until_operator_releases_exact_binding(site, tmp_path):
    _vault, _control, _models, _rules, result, _job = sealed(site, tmp_path)
    observer = arm(site)
    site.f.conf['assistant_acceptance_runs'][RUN]['fault_source_ordinal'] = 13
    for ordinal in range(1, 13):
        site.storage.insert(site.storage.INBOX, 'earlier-' + str(ordinal), site='university.invalid', record_kind='acceptance-source',
            event_id='earlier-' + str(ordinal), cursor=RUN, stream_owner=result.binding.owner_pseudonym, fence=ordinal)
    observer.bind(result.binding)
    assert observer.hold(result.binding, 'generation', 'checkpoint-fault') is True
    ordinary = result.binding.model_copy(update={'job_id': 'ordinary'})
    assert observer.hold(ordinary, 'generation', 'checkpoint-ordinary') is False
    with pytest.raises(PermissionError): observer.release_fault(RUN, result.binding.model_dump(mode='json'))
    site.f.session.user = 'operator'
    with pytest.raises(PermissionError): observer.release_fault(RUN, ordinary.model_dump(mode='json'))
    observer.release_fault(RUN, result.binding.model_dump(mode='json'))
    assert observer.hold(result.binding, 'generation', 'checkpoint-fault') is False


def test_recording_job_handshake_is_distinct_from_fault_and_uses_actual_prompt_ordinals(site, tmp_path):
    _vault, _control, _models, _rules, result, _job = sealed(site, tmp_path)
    observer = arm(site)
    configuration = site.f.conf['assistant_acceptance_runs'][RUN]
    configuration.update(record_source_ordinals=[1], release_source_ordinals=list(range(4, 13)), fault_source_ordinal=13)
    observer.bind(result.binding)
    assert observer.hold(result.binding, 'generation', 'checkpoint-record') is True
    site.f.session.user = 'operator'
    with pytest.raises(PermissionError): observer.release_fault(RUN, result.binding.model_dump(mode='json'))
    observer.release_recording(RUN, result.binding.model_dump(mode='json'))
    assert observer.hold(result.binding, 'generation', 'checkpoint-record') is False
