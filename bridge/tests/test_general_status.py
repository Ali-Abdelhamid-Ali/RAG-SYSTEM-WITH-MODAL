# ruff: noqa: ARG001, ARG002, ARG005, F811
"""Fresh native general authorization, warning, card status and owner isolation."""
import base64
import importlib
import json
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.tests.test_v2_lms_policy import mark_demo
from bridge.tests.test_v2_lms_policy import native as native
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site


def general_result(site, tmp_path, *, no_resources=False):
    vault, control, models, rules, original, job = sealed(site, tmp_path)
    site.f.conf['assistant_general_answer_enabled'] = True
    if no_resources: site.rows['File'].clear()
    submitted = control.submit(job)
    manifest = models.PromptManifest.model_validate({**original.manifest.model_dump(mode='json'),
        'answer_mode': 'general', 'no_evidence_reason': 'course_no_resources' if no_resources else 'search_no_evidence',
        'decision_policy_version': 'general-v1', 'course_id': submitted.job.course_id,
        'pins': {**original.manifest.pins.model_dump(mode='json'), 'template_version': models.GENERAL_TEMPLATE_VERSION,
                 'template_digest': models.GENERAL_TEMPLATE_DIGEST},
        'dependencies': [original.manifest.dependencies[0].model_dump(mode='json')]})
    site.f.conf['assistant_manifest_pins'] = {'pins': manifest.pins.model_dump(mode='json'), 'deployment': manifest.deployment.model_dump(mode='json')}
    result = original.model_copy(update={'manifest': manifest, 'dependency_hash': rules.dependency_hash(manifest)})
    now = site.storage.now_ms()
    cp = models.CheckpointRequest(event_id='general-event', checkpoint_id='general-generation', binding=result.binding,
        stage='generation', dependencies=manifest.dependencies, dependency_hash=result.dependency_hash,
        manifest=manifest, requested_at_ms=now, deadline_ms=now+10000)
    assert control.decision(cp).outcome == 'allow'
    ring = json.loads(open(site.f.conf['assistant_vault_keyring_file']).read())
    key = base64.b64decode(ring['keys'][result.key_id])
    aad = rules.result_aad(result)
    encrypted = AESGCM(key).encrypt(base64.b64decode(result.nonce_b64), b'TEST general answer', aad)
    result = result.model_copy(update={'aad_digest': rules.sha256(aad), 'ciphertext_b64': base64.b64encode(encrypted).decode(),
                                      'ciphertext_digest': rules.sha256(encrypted)})
    return vault, control, result, job


@pytest.mark.parametrize('no_resources', [False, True])
def test_general_warning_in_same_card_and_fresh_view_with_no_source_dependency(site, tmp_path, no_resources):
    vault, _, result, job = general_result(site, tmp_path, no_resources=no_resources)
    before = len(site.rows['Raven Message'])
    vault.store_result(result, job)
    assert len(site.rows['Raven Message']) == before
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    card = json.loads(site.rows['Raven Message'][stored['card_id']]['text'])
    assert card['warning'] == 'إجابة عامة غير مستندة إلى مواد الجامعة'
    assert card['answer_mode'] == 'general' and card['status'] == 'ready'
    assert 'TEST general answer' not in json.dumps(site.rows, default=str)
    assert 'warning' not in site.realtime[-1][1] and 'answer' not in site.realtime[-1][1]
    site.f.db.commit()
    response = vault.view_answer(stored['vault_id'])
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.get_json()['message']['warning'] == card['warning']
    assert response.get_json()['message']['answer'] == 'TEST general answer'


@pytest.mark.parametrize('mutation', ['enrollment', 'publication', 'selection', 'question', 'flag'])
def test_general_delivery_and_every_view_recheck_native_course_and_question(site, tmp_path, mutation):
    vault, _, result, job = general_result(site, tmp_path, no_resources=True)
    vault.store_result(result, job)
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    if mutation == 'enrollment': site.state['enrolled'] = False
    if mutation == 'publication': site.rows['LMS Course']['C']['published'] = 0
    if mutation == 'selection': site.rows['Raven Channel']['dm-a']['assistant_course'] = 'other'
    if mutation == 'question': site.rows['Raven Message']['q-a']['modified'] += timedelta(microseconds=1)
    if mutation == 'flag': site.f.conf['assistant_general_answer_enabled'] = False
    site.f.db.commit()
    with pytest.raises(PermissionError): vault.view_answer(stored['vault_id'])


def test_general_revoked_between_generation_and_delivery_is_refused(site, tmp_path):
    vault, _, result, job = general_result(site, tmp_path, no_resources=True)
    site.state['enrolled'] = False
    vault.store_result(result, job)
    assert not site.rows.get(site.storage.VAULT)
    assert not any(e[1]['status'] == 'ready' for e in site.realtime)


def test_general_vault_is_bound_to_current_student_and_channel(site, tmp_path):
    vault, _, result, job = general_result(site, tmp_path, no_resources=True)
    vault.store_result(result, job)
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    site.f.db.commit()
    site.f.session.user = B
    with pytest.raises(PermissionError): vault.view_answer(vault_id)
    site.f.session.user = A
    site.rows['Raven Channel Member'].pop('member-a')
    site.f.db.commit()
    with pytest.raises(PermissionError): vault.view_answer(vault_id)


@pytest.mark.parametrize('empty', ['files', 'lessons'])
def test_explicit_empty_course_variant_has_live_authorization_and_never_weakens_scope(site, empty):
    control = importlib.import_module('raven_chat_bridge.control')
    row = question_outbox(site)
    site.rows['File'].clear()
    if empty == 'lessons': site.rows['Course Lesson'].clear()
    with pytest.raises(PermissionError): control.submit(row)
    site.f.conf['assistant_general_answer_enabled'] = True
    event = control.submit(row)
    assert event.job.scope.contract == 'course-question-v1' and event.job.scope.catalog_complete
    assert event.job.general_answer_policy == 'general-v1'


@pytest.mark.parametrize('denial', ['locked', 'unpublished', 'not_enrolled', 'broken_placement'])
def test_denied_source_or_course_never_becomes_empty_course_general(site, denial):
    site.f.conf['assistant_general_answer_enabled'] = True
    if denial == 'locked': site.state['locked'].add('L1')
    if denial == 'unpublished': site.rows['LMS Course']['C']['published'] = 0
    if denial == 'not_enrolled': site.state['enrolled'] = False
    if denial == 'broken_placement': site.rows['Lesson Reference'].clear()
    with pytest.raises(PermissionError): importlib.import_module('raven_chat_bridge.control').submit(question_outbox(site))


def test_native_policy_service_error_does_not_become_general(site, monkeypatch):
    site.f.conf['assistant_general_answer_enabled'] = True
    helper = importlib.import_module('lms.lms.utils')
    def unavailable(course): raise RuntimeError('TEST policy unavailable')
    monkeypatch.setattr(helper, 'get_membership', unavailable)
    with pytest.raises(RuntimeError): importlib.import_module('raven_chat_bridge.control').submit(question_outbox(site))
    assert not site.rows.get(site.storage.VAULT)


@pytest.mark.parametrize('mode', ['fresh_reads', 'policy_locks'])
@pytest.mark.parametrize('no_lessons', [False, True])
@pytest.mark.parametrize('marker', ['course', 'linked_education'])
def test_general_empty_catalog_never_overrides_native_course_or_parent_denial(site, native, mode, no_lessons, marker):
    site.f.conf.update(assistant_general_answer_enabled=True, assistant_authorization_mode=mode)
    site.rows['File'].clear()
    if no_lessons:
        site.rows['Course Lesson'].clear()
    mark_demo(site, marker)
    control = importlib.import_module('raven_chat_bridge.control')
    with pytest.raises(PermissionError):
        control.submit(question_outbox(site))
    assert not site.rows.get(site.storage.VAULT)
    assert not any(event[1]['status'] in ('received', 'ready') for event in site.realtime)


def test_general_course_with_no_lessons_denies_when_native_policy_is_unavailable(site, native, monkeypatch):
    site.f.conf['assistant_general_answer_enabled'] = True
    site.rows['File'].clear()
    site.rows['Course Lesson'].clear()
    monkeypatch.delattr(native, 'record_is_demo')
    with pytest.raises(PermissionError):
        importlib.import_module('raven_chat_bridge.library_selection').course_resources(A, 'C')


@pytest.mark.parametrize('phase', ['delivery', 'view'])
def test_general_empty_course_parent_revoke_blocks_delivery_and_view_before_decrypt(site, native, tmp_path, monkeypatch, phase):
    vault, _, result, job = general_result(site, tmp_path, no_resources=True)
    site.rows['Course Lesson'].clear()
    if phase == 'view':
        vault.store_result(result, job)
        vault_id = next(iter(site.rows[site.storage.VAULT]))
    mark_demo(site, 'linked_education')
    if phase == 'delivery':
        vault.store_result(result, job)
        assert not site.rows.get(site.storage.VAULT)
        assert not any(event[1]['status'] == 'ready' for event in site.realtime)
    else:
        site.f.db.commit()
        monkeypatch.setattr(vault, 'AESGCM', lambda *_: pytest.fail('denied general answer decrypted'))
        with pytest.raises(PermissionError):
            vault.view_answer(vault_id)


def test_status_is_durable_bound_monotonic_metadata_and_uses_one_card(site):
    control = importlib.import_module('raven_chat_bridge.control')
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    job = question_outbox(site); binding = control.binding_for(job)
    status.publish(binding, A, 'received', backend_sequence=1)
    status.publish(binding, A, 'searching', backend_sequence=12)
    status.publish(binding, A, 'generating', backend_sequence=13)
    count = len(site.realtime)
    status.publish(binding, A, 'searching', backend_sequence=12)
    status.publish(binding, A, 'generating', backend_sequence=13)
    status.publish(binding, A, 'searching', backend_sequence=99)
    assert len(site.realtime) == count
    assert [e[1]['sequence'] for e in site.realtime] == [1, 2, 3]
    assert all(e[2] == {'user': A, 'after_commit': True} for e in site.realtime)
    assert all(set(e[1]) == {'job_id', 'channel_id', 'source_id', 'source_revision', 'sequence', 'status', 'card_id', 'answer_id', 'answer_mode'} for e in site.realtime)
    assert len([r for r in site.rows['Raven Message'].values() if r.get('is_bot_message')]) == 1
    site.f.db.commit(); site.f.db.rollback()
    assert status.snapshot(A, 'dm-a')[0]['status'] == 'generating'
    with pytest.raises(PermissionError): status.snapshot(B, 'dm-a')
    site.rows['Raven Message']['q-a']['modified'] += timedelta(microseconds=1)
    with pytest.raises(PermissionError): status.publish(binding, A, 'refused', backend_sequence=100)
    assert status.snapshot(A, 'dm-a') == []


def test_ready_requires_vault_and_permission_never_a_peer_status(site):
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control = importlib.import_module('raven_chat_bridge.control')
    job = question_outbox(site)
    with pytest.raises(PermissionError): status.publish(control.binding_for(job), A, 'ready', vault_id='forged')


def test_transient_transport_defer_recovers_from_same_proven_backend_phase(site):
    status = importlib.import_module('raven_chat_bridge.ui_actions')
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    status.publish(binding, A, 'generating', backend_sequence=13)
    status.publish(binding, A, 'deferred')
    status.publish(binding, A, 'searching', backend_sequence=12)
    assert site.realtime[-1][1]['status'] == 'deferred'
    status.publish(binding, A, 'generating', backend_sequence=13)
    assert [e[1]['status'] for e in site.realtime] == ['generating', 'deferred', 'generating']
    assert site.realtime[-1][1]['sequence'] == 3


def test_historical_grounded_vault_reads_require_explicit_approved_pin_snapshot(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    historical = site.f.conf['assistant_manifest_pins']
    site.f.conf['assistant_manifest_pins'] = {**historical, 'pins': {**historical['pins'], 'template_digest': 'f'*64}}
    site.f.db.commit()
    with pytest.raises(PermissionError): vault.view_answer(stored['vault_id'])
    site.f.conf['assistant_manifest_legacy_pins'] = [historical]
    assert 'ANSWER CANARY' in vault.view_answer(stored['vault_id']).get_json()['message']['answer']


def test_owner_local_label_and_reconnect_metadata_use_existing_session_endpoint(site):
    actions = importlib.import_module('raven_chat_bridge.library_actions')
    site.rows['User'][A]['full_name'] = 'طالب الاختبار'
    control = importlib.import_module('raven_chat_bridge.control')
    control.submit(question_outbox(site)); site.f.db.commit()
    result = actions.library_tree('dm-a')
    assert result['display_label'] == 'مساعد طالب الاختبار'
    assert result['statuses'][0]['status'] == 'received'
    assert site.rows['Raven Bot']['university-bot'].get('bot_name') is None
    site.f.session.user = B
    with pytest.raises(PermissionError): actions.library_tree('dm-a')
    site.f.session.user = 'Guest'
    with pytest.raises(PermissionError): actions.library_tree('dm-a')


@pytest.mark.parametrize('mutation', [None, 'template_version', 'template_digest', 'model_digest', 'policy_digest', 'image_digest', 'deployment'])
def test_grounded_production_pins_allow_only_the_exact_general_template_variant(site, tmp_path, mutation):
    vault, _, result, job = general_result(site, tmp_path, no_resources=True)
    models = importlib.import_module('raven_chat_bridge.v2_models')
    base = site.f.conf['assistant_manifest_pins']
    site.f.conf['assistant_manifest_pins'] = {**base, 'pins': {**base['pins'],
        'template_version': models.GROUNDED_TEMPLATE_VERSION, 'template_digest': models.GROUNDED_TEMPLATE_DIGEST}}
    if mutation:
        value = result.manifest.model_dump(mode='json')
        if mutation == 'deployment':
            value['deployment']['deployment_id'] = 'foreign'
        else:
            value['pins'][mutation] = 'foreign' if mutation == 'template_version' else '0' * 64
        with pytest.raises(PermissionError):
            vault._pins(models.PromptManifest.model_validate(value))
        return
    vault._pins(result.manifest)
    vault.store_result(result, job)
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    site.f.db.commit()
    assert vault.view_answer(stored['vault_id']).get_json()['message']['answer_mode'] == 'general'
