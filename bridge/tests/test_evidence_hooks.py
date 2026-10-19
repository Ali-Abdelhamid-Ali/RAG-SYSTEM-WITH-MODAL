# ruff: noqa: F811 -- imported pytest fixture
import base64
import importlib
import json

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from bridge.tests.test_v2_runtime import sealed
from bridge.tests.v2_double import site as site


def commissioning():
    return importlib.import_module('raven_chat_bridge.commissioning')


@pytest.mark.parametrize('user', ['Guest', 'student-a@example.invalid', 'Administrator'])
def test_only_system_manager_can_observe_native_evidence(site, user):
    site.f.session.user = user
    with pytest.raises(PermissionError, match='not authorized'):
        commissioning().acceptance_chain('q-a', '1')
    assert not site.trace


def test_native_projection_joins_real_outbox_receipt_card_and_current_gate(site, tmp_path, caplog):
    vault, control, models, rules, result, job = sealed(site, tmp_path)
    # Exercise the real AES-GCM path with provenance in the authenticated AAD.
    provenance = models.GenerationProvenance(gateway_request_id='gateway-http-1', permit_id='generation-permit-1',
        model_id=result.manifest.pins.model_id, model_digest=result.manifest.pins.model_digest,
        deployment=result.manifest.deployment, upstream_status=200, execution_id='fc-synthetic')
    result = result.model_copy(update={'provenance': provenance})
    aad = rules.result_aad(result)
    cipher = AESGCM(vault._key(result.key_id)).encrypt(base64.b64decode(result.nonce_b64), b'ANSWER CANARY', aad)
    result = result.model_copy(update={'ciphertext_b64': base64.b64encode(cipher).decode(), 'ciphertext_digest': rules.sha256(cipher), 'aad_digest': rules.sha256(aad)})
    vault.store_result(result, job)
    site.f.db.commit()
    stored = next(iter(site.rows[site.storage.VAULT].values()))
    assert vault._from_vault(stored).provenance == provenance
    assert vault.view_answer(stored['vault_id']).get_json()['message']['answer'] == 'ANSWER CANARY'
    site.f.db.commit()
    site.f.session.user = 'operator'
    site.trace.clear()
    response = commissioning().acceptance_chain('q-a', str(result.binding.source_revision))
    data = response.get_json()['message']
    assert data['binding'] == result.binding.model_dump(mode='json')
    assert data['outbox']['event_id'] == job['event_id']
    assert data['receipt']['vault_id'] == stored['vault_id'] and data['receipt']['card_id'] == stored['card_id']
    assert data['receipt']['card_count'] == data['receipt']['receipt_count'] == 1
    assert data['receipt']['reference_only'] is True and data['receipt']['current_gate'] == 'allow'
    assert data['delivery_gate']['dependency_hash'] == result.dependency_hash
    assert data['revocation_barrier'] == {'held': False, 'supported': False}
    assert response.headers['Cache-Control'] == 'no-store'
    assert not any(row[0] in ('insert', 'enqueue') for row in site.trace)
    assert all(secret not in json.dumps(data) + caplog.text for secret in ['ANSWER CANARY', 'question a', 'ciphertext_b64', 'nonce_b64', 'key_id'])
    site.state['enrolled'] = False
    revoked = commissioning().acceptance_revocation_state('q-a', str(result.binding.source_revision)).get_json()['message']
    assert revoked['next_release'] == 'refused' and revoked['barrier']['held'] is False


def test_native_projection_rejects_ambiguous_revision_without_text(site):
    site.f.session.user = 'operator'
    with pytest.raises(PermissionError):
        commissioning().acceptance_chain('q-a', '01')
