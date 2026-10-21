# ruff: noqa: F811 -- imported pytest fixture
"""Creation-time provenance, native projections and conservative migration."""
import ast
import copy
import importlib
import json
import runpy
import sys
import types
from pathlib import Path

import pytest

from bridge.tests.test_general_status import general_result
from bridge.tests.test_v2_runtime import question_outbox, sealed
from bridge.tests.v2_double import A, B
from bridge.tests.v2_double import site as site


def ui():
    return importlib.import_module('raven_chat_bridge.ui_actions')


def cards(site):
    return [r for r in site.rows['Raven Message'].values() if r.get('is_bot_message')]


def evidence(site):
    return [r for r in site.rows[site.storage.INBOX].values() if r['record_kind'] == 'card-creation']


@pytest.mark.parametrize('state', ['received', 'searching', 'generating', 'deferred', 'refused'])
@pytest.mark.parametrize('generation', [True, False])
def test_every_status_producer_persists_signed_creation_snapshot(site, state, generation):
    module = ui()
    site.f.conf['assistant_generation_enabled'] = generation
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    module.publish(binding, A, state)
    card = cards(site)[0]
    projection = module.verify_creation_metadata(card)
    assert set(projection) == module.PROJECTION_KEYS
    assert projection['answer_mode'] == ('refusal' if state == 'refused' else 'grounded')
    assert projection['flags'] == {'assistant_generation_enabled': generation, 'assistant_general_answer_enabled': False}
    saved = json.loads(evidence(site)[0]['creation_metadata_json'])
    assert saved['signature'] and saved['algorithm'] == 'hmac-sha256'
    snapshot = saved['snapshot']
    assert snapshot['binding'] == binding.model_dump(mode='json')
    assert snapshot['authorization_mode'] == 'policy_locks'
    assert snapshot['deployment']['deployment_id'] == 'medmo-prod'
    assert snapshot['created_at_ms'] > 0
    assert snapshot['projection'] == projection
    assert not any(value in json.dumps(saved) for value in (A, B, 'question a', 'ANSWER CANARY'))


@pytest.mark.parametrize('general', [False, True])
def test_ready_card_uses_exact_manifest_pins_and_archives_signed_vault_binding(site, tmp_path, general):
    if general:
        vault, _, result, job = general_result(site, tmp_path)
    else:
        vault, _, _, _, result, job = sealed(site, tmp_path)
    assert vault.store_result(result, job) == 'stored'
    card = cards(site)[0]
    projection = ui().verify_creation_metadata(card)
    assert projection['pins'] == result.manifest.pins.model_dump(mode='json')
    assert projection['answer_mode'] == ('general' if general else 'grounded')
    saved = next(iter(site.rows[site.storage.VAULT].values()))
    signed = json.loads(saved['creation_metadata_json'])
    assert signed['snapshot']['projection'] == projection
    site.f.conf.update(assistant_generation_enabled=False, assistant_general_answer_enabled=False,
                       assistant_authorization_mode='fresh_reads', assistant_manifest_pins={})
    assert ui().verify_creation_metadata(card) == projection


def test_transitions_append_immutable_snapshots_and_retry_does_not_add_evidence(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    for state in ('received', 'searching', 'generating'):
        ui().publish(result.binding, A, state)
    before = copy.deepcopy(evidence(site))
    vault.store_result(result, job)
    assert len(cards(site)) == 1 and len(evidence(site)) == 4
    assert evidence(site)[:3] == before
    final = copy.deepcopy(evidence(site))
    ui().publish(result.binding, A, 'ready', vault_id=cards(site)[0]['name'])
    assert evidence(site) == final


@pytest.mark.parametrize('change', ['text', 'projection', 'missing_projection', 'flags', 'signature', 'deployment', 'authorization', 'time', 'binding', 'site', 'card', 'channel', 'missing_ledger'])
def test_native_owner_read_detects_tampering(site, tmp_path, change):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    card = cards(site)[0]
    saved = evidence(site)[0]
    value = json.loads(saved['creation_metadata_json'])
    if change == 'text':
        card['text'] += ' '
    elif change == 'projection':
        card['assistant_creation_metadata'] = '{}'
    elif change == 'missing_projection':
        card.pop('assistant_creation_metadata')
    elif change == 'card':
        card['name'] = 'another-card'
    elif change == 'channel':
        card['channel_id'] = 'dm-b'
    elif change == 'missing_ledger':
        del site.rows[site.storage.INBOX][saved['name']]
    else:
        if change == 'flags': value['snapshot']['projection']['flags']['assistant_generation_enabled'] = False
        elif change == 'signature': value['signature'] = '0' * 64
        elif change == 'deployment': value['snapshot']['deployment']['deployment_id'] = 'foreign'
        elif change == 'authorization': value['snapshot']['authorization_mode'] = 'fresh_reads'
        elif change == 'time': value['snapshot']['created_at_ms'] += 1
        elif change == 'binding': value['snapshot']['binding']['job_id'] = 'foreign'
        else: value['snapshot']['site'] = 'foreign.invalid'
        saved['creation_metadata_json'] = json.dumps(value)
    with pytest.raises(PermissionError):
        ui().message_permission(site.Doc(**card), ptype='read', user=A)


def test_projection_preserves_native_acl_and_denies_foreign_student(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    doc = site.Doc(**cards(site)[0])
    assert ui().message_permission(doc, ptype='read', user=A) is True
    with pytest.raises(PermissionError):
        ui().message_permission(doc, ptype='read', user=B)
    # Controller hooks can only deny native permissions, never grant them.
    assert ui().message_permission(doc, ptype='read', user='operator') is True
    site.rows['Raven Channel Member'].pop('member-a')
    with pytest.raises(PermissionError):
        ui().message_permission(doc, ptype='read', user=A)


@pytest.mark.parametrize('change', ['forge', 'clear', 'edit'])
def test_browser_cannot_forge_copy_clear_or_edit_creation_metadata(site, tmp_path, change):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    card = site.Doc(**cards(site)[0])
    card._before = copy.deepcopy(card)
    if change == 'forge': card.assistant_creation_metadata = '{}'
    elif change == 'clear': card.assistant_creation_metadata = ''
    else: card.text += 'changed'
    with pytest.raises(PermissionError):
        ui().validate_creation_metadata(card)
    source = site.f.get_doc('Raven Message', 'q-a')
    source.assistant_creation_metadata = cards(site)[0]['assistant_creation_metadata']
    with pytest.raises(PermissionError):
        ui().validate_creation_metadata(source)


@pytest.mark.parametrize('missing', ['assistant_card_metadata_keyring_file', 'assistant_manifest_pins'])
def test_missing_creation_configuration_prevents_card_creation(site, missing):
    control = importlib.import_module('raven_chat_bridge.control')
    binding = control.binding_for(question_outbox(site))
    site.f.conf.pop(missing)
    with pytest.raises(PermissionError):
        ui().publish(binding, A, 'received')
    assert not cards(site)


@pytest.mark.parametrize('source', ['ledger', 'vault'])
def test_patch_restores_only_preexisting_signed_creation_evidence_and_is_idempotent(site, tmp_path, source):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    card = cards(site)[0]
    expected = card.pop('assistant_creation_metadata')
    saved_vault = next(iter(site.rows[site.storage.VAULT].values()))
    if source == 'vault':
        for row in evidence(site): del site.rows[site.storage.INBOX][row['name']]
    else:
        saved_vault['creation_metadata_json'] = None
    # Neither today's flags nor pins participate in historical derivation.
    site.f.conf.update(assistant_generation_enabled=False, assistant_manifest_pins={}, assistant_authorization_mode='unknown')
    ui().execute()
    assert card['assistant_creation_metadata'] == expected
    before = copy.deepcopy(evidence(site))
    ui().execute()
    assert evidence(site) == before


def test_patch_marks_old_refusals_and_unsigned_vault_manifests_unprovenanced(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    card = cards(site)[0]
    card.pop('assistant_creation_metadata')
    saved_vault = next(iter(site.rows[site.storage.VAULT].values()))
    saved_vault.pop('creation_metadata_json')
    for row in evidence(site): del site.rows[site.storage.INBOX][row['name']]
    site.put('Raven Message', 'old-refusal', channel_id='dm-a', is_bot_message=1, bot='service-user',
        text='المساعد غير متاح حاليًا. يرجى المحاولة لاحقًا.')
    ui().execute()
    for card in cards(site):
        assert ui().verify_creation_metadata(card) == {'legacy_unprovenanced': True}
        assert set(json.loads(card['assistant_creation_metadata'])) != ui().PROJECTION_KEYS
    before = copy.deepcopy(evidence(site))
    site.f.conf.update(assistant_generation_enabled=True, assistant_general_answer_enabled=True)
    ui().execute()
    assert evidence(site) == before
    assert 'assistant_creation_metadata' not in site.rows['Raven Message']['q-a']


@pytest.mark.parametrize('change', ['signature', 'text', 'conflict'])
def test_patch_never_certifies_invalid_or_conflicting_signed_artifacts(site, tmp_path, change):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    card = cards(site)[0]
    card.pop('assistant_creation_metadata')
    saved_vault = next(iter(site.rows[site.storage.VAULT].values()))
    value = json.loads(saved_vault['creation_metadata_json'])
    if change == 'signature': value['signature'] = '0' * 64
    elif change == 'text': card['text'] += 'tampered'
    else:
        value['snapshot']['created_at_ms'] += 1
        value = ui()._seal(value['snapshot'])
    saved_vault['creation_metadata_json'] = json.dumps(value)
    with pytest.raises(PermissionError):
        ui().execute()
    assert 'assistant_creation_metadata' not in card


def test_schema_patch_and_read_guard_are_registered():
    root = Path(__file__).resolve().parents[1] / 'raven_chat_bridge'
    hooks = runpy.run_path(str(root / 'hooks.py'))
    assert hooks['has_permission']['Raven Message'] == 'raven_chat_bridge.ui_actions.message_permission'
    patches = (root / 'patches.txt').read_text()
    assert '[post_model_sync]' in patches
    assert patches.index('provision_lifecycle_schema') < patches.index('\nraven_chat_bridge.ui_actions')
    for name in ('assistant_inbox_receipt', 'assistant_answer_vault'):
        definition = json.loads((root / 'raven_chat_bridge/doctype' / name / (name + '.json')).read_text())
        field = next(field for field in definition['fields'] if field['fieldname'] == 'creation_metadata_json')
        assert field['read_only'] and field['hidden'] and field['no_copy']


def test_actual_pinned_frappe_permission_hook_accepts_valid_owner_projection(site, tmp_path, monkeypatch):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    doc = site.Doc(**cards(site)[0])
    source = Path(__file__).with_name('fixtures') / 'pinned_permissions.py.fixture'
    tree = ast.parse(source.read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == 'has_controller_permissions')
    context = {'frappe': site.f}
    monkeypatch.setattr(site.f, 'get_hooks', lambda _name: {'Raven Message': ['metadata-read']}, raising=False)
    monkeypatch.setattr(site.f, 'call', lambda _method, **kw: ui().message_permission(**kw), raising=False)
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), context)
    assert context['has_controller_permissions'](doc, 'read', user=A) is True
    with pytest.raises(PermissionError):
        context['has_controller_permissions'](doc, 'read', user=B)


@pytest.mark.parametrize('conflict', [None, 'read_only', 'hidden', 'no_copy', 'permlevel'])
def test_lifecycle_installs_owner_readable_field_and_refuses_unsafe_existing_schema(site, monkeypatch, conflict):
    provisioning = importlib.import_module('raven_chat_bridge.provisioning')
    monkeypatch.setattr(provisioning.lms_compatibility, 'assert_native_compatibility', lambda: None)
    original = site.f.get_doc
    def get_doc(value, name=None):
        if isinstance(value, dict) and value['doctype'] == 'Custom Field':
            value = {'name': value['dt'] + '-' + value['fieldname'], **value}
        return original(value, name)
    monkeypatch.setattr(site.f, 'get_doc', get_doc)
    provisioning.provision_lifecycle_schema()
    field = site.rows['Custom Field']['Raven Message-assistant_creation_metadata']
    assert field['fieldtype'] == 'Long Text' and field['permlevel'] == 0
    assert field['read_only'] and field['hidden'] and field['no_copy']
    field['options'] = ''  # Native database may normalize an absent option.
    if conflict:
        field[conflict] = 1 if conflict == 'permlevel' else 0
        with pytest.raises(ValueError, match='Assistant field conflicts'):
            provisioning.provision_lifecycle_schema()
    else:
        provisioning.provision_lifecycle_schema()
        assert len(site.rows['Custom Field']) == 2


def test_even_trusted_orm_writes_cannot_rewrite_a_creation_record(site, monkeypatch):
    monkeypatch.setitem(sys.modules, 'frappe.model', types.ModuleType('frappe.model'))
    document = types.ModuleType('frappe.model.document')
    document.Document = object
    monkeypatch.setitem(sys.modules, 'frappe.model.document', document)
    guard = importlib.import_module('raven_chat_bridge.doctype_guard')
    record = site.Doc(record_kind='card-creation', is_new=lambda: False)
    with site.storage.trusted(), pytest.raises(PermissionError, match='immutable'):
        guard.AssistantDocument.validate(record)


def test_existing_operator_read_exposes_verified_projection_without_dm_membership_or_plaintext(site, tmp_path):
    vault, _, _, _, result, job = sealed(site, tmp_path)
    vault.store_result(result, job)
    site.f.db.commit()
    members = copy.deepcopy(site.rows['Raven Channel Member'])
    observer = importlib.import_module('raven_chat_bridge.commissioning')
    site.f.session.user = 'operator'
    response = observer.acceptance_chain(result.binding.source_id, str(result.binding.source_revision))
    projection = response.get_json()['message']['assistant_creation_metadata']
    assert projection == ui().verify_creation_metadata(cards(site)[0])
    assert response.headers['Cache-Control'] == 'no-store'
    assert site.rows['Raven Channel Member'] == members
    assert not any(value in response.data.decode() for value in ('ANSWER CANARY', 'question a', A, B))
    site.f.session.user = A
    with pytest.raises(PermissionError):
        observer.acceptance_chain(result.binding.source_id, str(result.binding.source_revision))
