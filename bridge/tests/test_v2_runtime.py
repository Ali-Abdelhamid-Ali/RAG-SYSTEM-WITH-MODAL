# ruff: noqa: ARG001, ARG002, ARG005, F811
"""A0 end-to-end native fixture, crash/retry, revoke and no-plaintext proofs."""
import base64
import hashlib
import importlib
import json
import secrets
import types
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.tests.v2_double import A, B  # noqa: F401 - pytest fixture
from bridge.tests.v2_double import site as site


def question_outbox(site):
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'q-a'))
    return next(iter(site.rows[site.storage.OUTBOX].values()))


def sealed(site, tmp_path, *, capacity=None, job=None, result_id='result-1', checkpoint_id='generation-1'):
    control = importlib.import_module('raven_chat_bridge.control')
    models = importlib.import_module('raven_chat_bridge.v2_models')
    rules = importlib.import_module('raven_chat_bridge.v2_rules')
    vault = importlib.import_module('raven_chat_bridge.vault')
    job = job or question_outbox(site)
    binding = control.binding_for(job)
    resource = site.policy.resources(A, 'C')[0][0]
    pins = dict(model_id='medmo-8b-fp8', **{k: 'a' * 64 for k in ['model_digest', 'tokenizer_digest', 'image_digest',
        'template_digest', 'policy_digest', 'embedding_digest', 'reranker_digest']}, template_version='1', policy_version='1')
    deployment = dict(workspace_id='university', app_id='medmo', deployment_id='medmo-prod', compute_region='approved',
        routing_region='approved', data_class='approved', approval_version='1')
    if capacity is not None:
        deployment.update(min_containers=capacity[0], max_containers=capacity[1],
            cold_start_policy='min0-snapshot-wake', cold_start_approval_version='TEST-capacity-1')
    manifest = models.PromptManifest(contract='assistant-v2', binding=binding, dependencies=[
        models.PromptDependency(dependency_id='q-a', kind='question', digest=job['payload_digest'], version=binding.source_revision),
        models.PromptDependency(dependency_id='chunk-1', kind='chunk', digest='b' * 64, version=1, resource=resource)], pins=pins, deployment=deployment, assembled_prompt_digest='c' * 64)
    site.f.conf['assistant_manifest_pins'] = {'pins': manifest.pins.model_dump(mode='json'), 'deployment': manifest.deployment.model_dump(mode='json')}
    now = site.storage.now_ms()
    result = models.EncryptedResult(contract='assistant-v2', event_id='result-event', result_id=result_id, binding=binding,
        manifest=manifest, dependency_hash=rules.dependency_hash(manifest), key_id='vault-key', nonce_b64=base64.b64encode(secrets.token_bytes(12)).decode(),
        ciphertext_b64=base64.b64encode(b'0' * 16).decode(), ciphertext_digest='d' * 64, aad_digest='e' * 64, created_at_ms=now, expires_at_ms=now + 3600000)
    key = secrets.token_bytes(32)
    keyfile = tmp_path / 'vault.json'; keyfile.write_text(json.dumps({'keys': {'vault-key': base64.b64encode(key).decode()}})); keyfile.chmod(0o600)
    site.f.conf['assistant_vault_keyring_file'] = str(keyfile)
    aad = rules.result_aad(result)
    cipher = AESGCM(key).encrypt(base64.b64decode(result.nonce_b64), b'ANSWER CANARY <script>private</script>', aad)
    result = result.model_copy(update={'ciphertext_b64': base64.b64encode(cipher).decode(), 'ciphertext_digest': rules.sha256(cipher), 'aad_digest': rules.sha256(aad)})
    checkpoint = models.CheckpointRequest(event_id='checkpoint-event', checkpoint_id=checkpoint_id, binding=binding,
        stage='generation', dependency_hash=result.dependency_hash, dependencies=manifest.dependencies, requested_at_ms=now, deadline_ms=now + 10000)
    permit = control.decision(checkpoint)
    assert permit.outcome == 'allow'
    return vault, control, models, rules, result, job


def test_hook_is_one_tiny_row_no_network_enqueue_provisioning(site, monkeypatch):
    provisioning = importlib.import_module('raven_chat_bridge.provisioning')
    monkeypatch.setattr(provisioning, 'ensure_assistant', lambda: pytest.fail('provisioned in hook'))
    site.f.enqueue = lambda *a, **kw: pytest.fail('enqueued in hook')
    row = question_outbox(site)
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'q-a'))
    assert len(site.rows[site.storage.OUTBOX]) == 1
    assert len(json.dumps(row, default=str).encode()) <= 2048
    assert 'question a' not in row['payload_json']
    assert not any(item[0] in ('enqueue', 'commit', 'close') for item in site.trace[2:] if item[0] != 'read')


def test_crash_before_commit_rolls_back_message_and_outbox(site):
    site.f.db.commit()
    site.put('Raven Message', 'new', **{k: v for k, v in site.rows['Raven Message']['q-a'].items() if k not in ('name', 'doctype')})
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'new'))
    site.f.db.rollback()
    assert 'new' not in site.rows['Raven Message']
    assert not site.rows.get(site.storage.OUTBOX)


def test_crash_after_commit_preserves_outbox_for_watchdog(site):
    question_outbox(site)
    site.f.db.commit()
    site.f.db.rollback()
    assert len(site.rows[site.storage.OUTBOX]) == 1
    control = importlib.import_module('raven_chat_bridge.control')
    control.tick()
    assert site.trace[-1][0] == 'enqueue' and site.trace[-1][2]['queue'] == 'ai_chat'


def test_edits_create_monotonic_revision_without_question_in_outbox(site):
    first = question_outbox(site)
    source = site.f.get_doc('Raven Message', 'q-a')
    source._before = site.f.get_doc('Raven Message', 'q-a')
    source.text = '<p>new question</p>'; source.modified += timedelta(microseconds=1)
    site.events.enqueue_edited_student_message(source)
    second = list(site.rows[site.storage.OUTBOX].values())[1]
    assert second['source_revision'] > first['source_revision'] and second['job_id'] != first['job_id']
    assert 'new question' not in second['payload_json']


def test_verified_envelope_uses_pseudonym_exact_native_scope_no_images_history(site):
    control = importlib.import_module('raven_chat_bridge.control')
    event = control.submit(question_outbox(site))
    raw = event.model_dump_json()
    assert A not in raw and B not in raw
    assert event.job.question == 'question a'
    assert event.job.scope.allowed[0] == site.policy.resources(A, 'C')[0][0]
    assert 'image' not in type(event.job).model_fields and 'history' not in type(event.job).model_fields


def test_no_backend_fallback_or_http_on_web_hook(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    transport = importlib.import_module('raven_chat_bridge.transport')
    question_outbox(site); site.f.db.commit()
    calls = []
    def down(**kw):
        calls.append(kw)
        raise OSError('offline')
    monkeypatch.setattr(transport, 'exchange', down)
    control.pump()
    assert calls and len(site.rows[site.storage.OUTBOX]) == 1
    assert next(iter(site.rows[site.storage.OUTBOX].values()))['state'] == 'pending'
    assert not site.rows.get(site.storage.VAULT)
    card = next(row for row in site.rows['Raven Message'].values() if row.get('is_bot_message'))
    assert json.loads(card['text'])['status'] == 'deferred'
    assert json.loads(card['text'])['answer_id'] is None


def test_result_is_ciphertext_card_and_receipt_in_same_transaction(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    site.f.db.commit()
    vault.store_result(result, job)
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    card = site.rows['Raven Message'][stored['card_id']]
    assert json.loads(card['text']) == {'type': 'assistant_answer_reference', 'answer_id': stored['vault_id'],
        'job_id': result.binding.job_id, 'status': 'ready'}
    assert 'ANSWER CANARY' not in json.dumps(site.rows, default=str)
    assert any(row['record_kind'] == 'receipt' for row in site.rows[site.storage.INBOX].values())
    assert site.realtime[0][1] == {'answer_id': stored['vault_id'], 'job_id': result.binding.job_id,
        'status': 'ready', 'channel_id': result.binding.channel_id, 'source_id': result.binding.source_id,
        'source_revision': result.binding.source_revision, 'card_id': stored['card_id'], 'sequence': 1, 'answer_mode': 'grounded'}
    assert site.realtime[0][2]['after_commit']
    site.f.db.rollback()
    assert not site.rows.get(site.storage.VAULT)
    cards = [json.loads(row['text']) for row in site.rows['Raven Message'].values() if row.get('is_bot_message')]
    assert all(card['status'] == 'refused' and card['answer_id'] is None for card in cards)


@pytest.mark.parametrize('mutation', [None, 'unauthorized', 'question', 'empty', 'label', 'duplicate', 'attribution', 'evidence'])
def test_grounded_vault_projects_only_authorized_sealed_citations(site, tmp_path, mutation):
    vault, _, _, rules, result, job = sealed(site, tmp_path)
    citation = {'label': 'S1', 'dependency_id': 'chunk-1', 'attribution': 'evidence-derived'}
    payload = {'answer': 'ANSWER CANARY', 'citations': [citation], 'evidence': ['chunk-1']}
    if mutation == 'unauthorized': citation['dependency_id'] = 'chunk-other'
    if mutation == 'question': citation['dependency_id'] = 'q-a'; payload['evidence'] = ['q-a']
    if mutation == 'empty': payload['citations'] = []
    if mutation == 'label': citation['label'] = 'S2'
    if mutation == 'duplicate': payload['citations'].append(dict(citation))
    if mutation == 'attribution': citation['attribution'] = 'invented'
    if mutation == 'evidence': payload['evidence'] = []
    ring = json.loads(Path(site.f.conf['assistant_vault_keyring_file']).read_text())
    key = base64.b64decode(ring['keys'][result.key_id])
    clear = b'assistant-answer-v1\n' + json.dumps(payload).encode()
    cipher = AESGCM(key).encrypt(base64.b64decode(result.nonce_b64), clear, rules.result_aad(result))
    result = result.model_copy(update={'ciphertext_b64': base64.b64encode(cipher).decode(), 'ciphertext_digest': rules.sha256(cipher)})
    vault.store_result(result, job)
    site.f.db.commit()
    row = next(iter(site.rows[site.storage.VAULT].values()))
    if mutation:
        with pytest.raises(PermissionError): vault.view_answer(row['vault_id'])
    else:
        response = vault.view_answer(row['vault_id'])
        assert response.get_json()['message'] == {'vault_id': row['vault_id'], 'status': 'ready', 'answer': 'ANSWER CANARY',
            'answer_mode': 'grounded', 'citations': [citation]}
        assert response.headers['Cache-Control'] == 'no-store'
        assert 'ANSWER CANARY' not in json.dumps(site.rows, default=str) + repr(site.realtime)


def test_result_retry_after_lost_receipt_is_one_card_one_vault(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job); site.f.db.commit()
    vault.store_result(result, job)
    assert len(site.rows[site.storage.VAULT]) == 1 and len(site.rows['Raven Message']) == 3
    assert len([r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'receipt']) == 1


def test_view_decrypts_locally_and_revoke_between_checkpoint_delivery_and_view_denies(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job); site.f.db.commit()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    assert vault.view_answer(vault_id).get_json()['message']['answer'].startswith('ANSWER CANARY')
    site.state['locked'] = {'L1'}
    with pytest.raises(PermissionError):
        vault.view_answer(vault_id)


@pytest.mark.parametrize('change', ['foreign', 'expiry', 'revision', 'semester', 'placement', 'tombstone', 'view_off', 'coverage_off', 'ciphertext'])
def test_every_view_rechecks_binding_expiry_dependencies(site, tmp_path, change):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job); site.f.db.commit()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    if change == 'foreign': site.f.session.user = B
    elif change == 'expiry': site.rows[site.storage.VAULT][vault_id]['expires_at'] -= timedelta(days=31)
    elif change == 'revision': site.rows['Raven Message']['q-a']['modified'] += timedelta(seconds=1)
    elif change == 'semester': site.f.conf['assistant_course_semesters']['C'] = 'semester-2'
    elif change == 'placement': site.rows['Lesson Reference']['LR']['idx'] = 2
    elif change == 'tombstone': site.put(site.storage.TOMBSTONE, 'tomb', site=site.f.local.site, scope_id=result.manifest.dependencies[1].resource.resource_id)
    elif change == 'view_off': site.f.conf['assistant_view_enabled'] = False
    elif change == 'coverage_off': site.f.conf['assistant_policy_lock_coverage'] = False
    else: site.rows[site.storage.VAULT][vault_id]['ciphertext_b64'] = base64.b64encode(b'x' * 32).decode()
    site.f.db.commit()  # revocation/corruption is a committed competing transaction
    with pytest.raises(PermissionError, match='Assistant answer is not available'):
        vault.view_answer(vault_id)


def test_revoke_after_generation_permit_prevents_delivery(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    site.state['enrolled'] = False
    vault.store_result(result, job)
    assert not site.rows.get(site.storage.VAULT)
    cards = [json.loads(row['text']) for row in site.rows['Raven Message'].values() if row.get('is_bot_message')]
    assert all(card['status'] == 'refused' and card['answer_id'] is None for card in cards)
    receipt = next(r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'receipt')
    assert receipt['outcome'] == 'refused' and receipt['refusal_code'] == 'not_authorized'


def test_policy_missing_row_denies_even_with_true_coverage_flag(site):
    site.rows[site.storage.POLICY].clear()
    with pytest.raises(PermissionError):
        with site.policy.gate():
            pytest.fail('missing lock granted')


def test_mutation_takes_exclusive_current_lock(site):
    site.policy.mutation(None)
    assert any(item[0] == 'sql' and 'FOR UPDATE' in item[1] for item in site.trace)
    assert next(iter(site.rows[site.storage.POLICY].values()))['mutation_revision'] == 2


def test_lease_fencing_refuses_expired_or_replaced_leader(site):
    control = importlib.import_module('raven_chat_bridge.control')
    stream = control._stream('owner', 'dm-a', 'jobs', 'one')
    assert control._stream('owner', 'dm-a', 'jobs', 'two') is None
    site.rows[site.storage.INBOX][stream[0]]['fence'] += 1
    with pytest.raises(ValueError, match='stale_revision'):
        control._check_fence(stream, 'one')


def test_submission_retry_keeps_identical_wire_bytes_without_persisting_question(site, monkeypatch):
    control = importlib.import_module('raven_chat_bridge.control')
    row = question_outbox(site)
    first = control.submit(row)
    saved = site.storage.row(site.storage.OUTBOX, row['name'])
    original_now = site.storage.now_ms
    monkeypatch.setattr(site.storage, 'now_ms', lambda: original_now() + 5000)
    second = control.submit(saved)
    assert first.model_dump_json() == second.model_dump_json()
    assert 'question a' not in saved['payload_json']


def test_native_string_timestamp_and_db_datetime_have_the_same_revision(site):
    source = site.f.get_doc('Raven Message', 'q-a')
    before = site.events.revision(source)
    source.modified = source.modified.isoformat(sep=' ')
    assert site.events.revision(source) == before


def test_expiry_clears_ciphertext_after_kill_switch(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    row = next(iter(site.rows[site.storage.VAULT].values()))
    row['expires_at'] -= timedelta(days=31)
    site.f.conf['raven_chat_bridge_enabled'] = False
    vault.expire()
    assert row['state'] == 'expired' and row['ciphertext_b64'] == ''


@pytest.mark.parametrize('mode', ['fresh_reads', 'policy_locks'])
def test_full_signed_control_fixture_scope_text_generation_delivery_receipt_view(site, monkeypatch, tmp_path, mode):
    """WP3-compatible wire fixture through real standalone signing/verification."""
    site.f.conf['assistant_authorization_mode'] = mode
    site.f.conf['assistant_policy_lock_coverage'] = mode == 'policy_locks'
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    auth = importlib.import_module('raven_chat_bridge.service_auth')
    transport = importlib.import_module('raven_chat_bridge.transport')
    core = auth._core()
    site.rows[site.storage.INBOX] = {k: r for k, r in site.rows[site.storage.INBOX].items() if r['record_kind'] != 'permit'}
    keys = {purpose: core.ServiceKey(key_id='key-' + purpose, purpose=core.ServicePurpose(purpose), site=site.f.local.site,
        secret=secrets.token_bytes(32), status='active') for purpose in ('jobs', 'chat-metadata', 'result-write')}
    monkeypatch.setattr(auth, 'settings', lambda purpose: core.ServiceAuthSettings(mode='signed', environment='production', authority='rag.invalid',
        keys=(keys[purpose],), replay_redis_url='redis://unused-response-ledger.invalid/0'))
    resource = result.manifest.dependencies[1].resource
    scope_deps = [models.PromptDependency(dependency_id=resource.resource_id, kind='chunk',
        digest=rules.sha256(rules.canonical_json(resource.model_dump(mode='json'))), version=resource.resource_version, resource=resource)]
    text_deps = [result.manifest.dependencies[1]]
    def checkpoint(stage, dependencies):
        digest = result.dependency_hash if stage == 'generation' else rules.sha256(rules.canonical_json({'binding': result.binding.model_dump(mode='json'),
            'stage': stage, 'policy_version': '1', 'dependencies': [d.model_dump(mode='json') for d in sorted(dependencies, key=lambda item: item.dependency_id)]}))
        return models.CheckpointRequest(event_id='event-' + stage, checkpoint_id='check-' + stage, binding=result.binding, stage=stage,
            dependency_hash=digest, dependencies=dependencies, requested_at_ms=site.storage.now_ms(), deadline_ms=site.storage.now_ms() + 10000)
    incoming = [checkpoint('scope', scope_deps), checkpoint('text-rerank', text_deps), checkpoint('generation', result.manifest.dependencies), result, None]
    seen = []
    def http(method, url, **kw):
        assert site.trace[-1] == ('close',)
        request = models.ControlRequest.model_validate_json(kw['data'])
        assert {key.lower(): value for key, value in kw['headers'].items()}['content-digest'] == core.content_digest(kw['data'])
        seen.extend(event.type for event in request.events)
        # The real exchange repeats pending checkpoints/results until a decision
        # or receipt, independently of the poll cursor. A dispatch-only flush
        # can return the next checkpoint before the bridge is ready to gate it.
        for sent in request.events:
            current = incoming[0]
            if (sent.type == 'decision' and current is not None and current.type == 'checkpoint'
                    and sent.decision.checkpoint_id == current.checkpoint_id):
                incoming.pop(0)
            elif sent.type == 'receipt' and current is not None and current.type == 'result':
                incoming.pop(0)
        event = incoming[0]
        response = models.ControlResponse(contract='assistant-v2', site=site.f.local.site, poll_nonce=request.poll_nonce,
            request_digest=rules.sha256(kw['data']), cursor='cursor-' + str(5 - len(incoming)),
            acks=[models.EventAck(event_id=e.event_id, idempotency_key=e.idempotency_key, outcome='accepted') for e in request.events],
            events=[event] if event else [], more=False)
        body = response.model_dump_json().encode()
        headers = core.sign_http_request(core.ServiceAuthRequest(method='POST', scheme='https', authority='rag.invalid', path='/v2/bridge/control',
            query='', headers={}, body=body), key=keys['result-write'], owner_user_id=result.binding.owner_pseudonym, channel_id='dm-a', nonce=secrets.token_urlsafe(24))
        class Response:
            status_code = 200
            def __enter__(self): return self
            def __exit__(self, *a): pass
            def iter_content(self, **kw): yield body
        response_double = Response(); response_double.headers = headers
        return response_double
    monkeypatch.setattr(transport.requests, 'request', http)
    control._send(result.binding.owner_pseudonym, 'dm-a', 'jobs', 'leader')
    for _ in range(5): control._send(result.binding.owner_pseudonym, 'dm-a', 'chat-metadata', 'leader')
    assert seen == ['submit', 'decision', 'decision', 'decision', 'receipt']
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    assert vault.view_answer(vault_id).get_json()['message']['answer'].startswith('ANSWER CANARY')


def test_outbox_bound_includes_native_json_overhead_and_refuses_oversized_ids(site):
    row = question_outbox(site)
    assert site.storage.hook_row_size(row) <= 2048
    source = site.f.get_doc('Raven Message', 'q-a')
    source.name = 'q' * 3000
    with pytest.raises(ValueError, match='outbox size limit'):
        site.events.enqueue_student_message(source)
    assert len(site.rows[site.storage.OUTBOX]) == 1


def test_view_starts_fresh_read_committed_boundary_before_native_gate(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job); site.f.db.commit(); site.trace.clear()
    vault_id = next(iter(site.rows[site.storage.VAULT]))
    vault.view_answer(vault_id)
    assert site.trace[0] == ('rollback',)
    assert site.trace[1] == ('sql', 'SET SESSION TRANSACTION ISOLATION LEVEL READ COMMITTED')
    assert 'LOCK IN SHARE MODE' in site.trace[2][1]


def test_malformed_dispatch_flag_disables_producer_without_breaking_native_save(site):
    site.f.conf['raven_chat_bridge_enabled'] = 'true'
    site.events.enqueue_student_message(site.f.get_doc('Raven Message', 'q-a'))
    assert not site.rows.get(site.storage.OUTBOX)


@pytest.mark.parametrize('field', ['owner', 'owner_user_id', 'owner_pseudonym', 'site', 'source_revision', 'job_id'])
def test_client_identity_claim_is_refused_even_if_it_matches_session(site, field):
    config = importlib.import_module('raven_chat_bridge.config')
    site.f.form_dict = {field: A}
    with pytest.raises(ValueError, match='client_owner_forbidden'):
        config.reject_client_claims()


def test_native_response_is_no_store_and_pinned_frappe_passes_it_through(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job); site.f.db.commit()
    response = vault.view_answer(next(iter(site.rows[site.storage.VAULT])))
    assert response.headers['Cache-Control'] == 'no-store'
    fixture = Path(__file__).with_name('fixtures') / 'pinned_response_handle.py.fixture'
    manifest = json.loads(fixture.with_name('pinned_response_handle.py.manifest.json').read_text())
    assert hashlib.sha256(fixture.read_bytes()).hexdigest() == manifest['fixture_sha256']
    site.f.local.form_dict = types.SimpleNamespace(cmd='viewer')
    native = types.ModuleType('native_handler')
    native.__dict__.update(frappe=site.f, execute_cmd=lambda cmd: response, Response=type(response))
    exec(compile(fixture.read_text(), str(fixture), 'exec'), native.__dict__)
    assert native.handle() is response


@pytest.mark.parametrize('capacity', [(0, 1), (1, 1), (0, 2), (1, 2), (0, 4), (1, 4)])
def test_approved_capacity_delivers_encrypted_vault_and_reference_card(site, tmp_path, capacity):
    vault, _, _, rules, result, job = sealed(site, tmp_path, capacity=capacity)
    site.f.db.commit()
    vault.store_result(result, job)
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    deployment = json.loads(stored['manifest_json'])['deployment']
    assert (deployment['min_containers'], deployment['max_containers']) == capacity
    assert deployment['cold_start_approval_version'] == 'TEST-capacity-1'
    assert stored['dependency_hash'] == rules.dependency_hash(result.manifest)
    card = json.loads(site.rows['Raven Message'][stored['card_id']]['text'])
    assert card['status'] == 'ready'
    assert 'ANSWER CANARY' not in json.dumps(site.rows, default=str)
