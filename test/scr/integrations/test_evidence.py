"""Evidence is authenticated, binding scoped, content free and read only."""
import asyncio
import json
import secrets
from dataclasses import replace

import pytest
from sqlalchemy import event, select

from contracts.assistant_v2.models import EncryptedResult, Receipt
from scr.DB.models.assistant_v2 import Checkpoint, Result
from scr.DB.models.rag_chat_job import RagChatJob
from scr.shared.service_auth import ServiceAuthRequest, ServiceKey, ServicePurpose, sign_http_request
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import World, event_for, now_ms, request


@pytest.fixture
def evidence_world():
    world = World()
    key = ServiceKey('TEST-evidence', ServicePurpose.EVIDENCE, 'university.test', secrets.token_bytes(32))
    world.keys[ServicePurpose.EVIDENCE] = key
    world.app.state.raven_service_auth_settings = replace(world.auth, keys=(*world.auth.keys, key))
    yield world
    world.client.close()
    world.engine.dispose()


def get(world, path='/v2/bridge/evidence/jobs/job-a', *, owner='owner-a', channel='channel-a', purpose=ServicePurpose.EVIDENCE, query='', body=b''):
    facts = ServiceAuthRequest('GET', 'https', 'rag.test', path, query, {}, body)
    headers = sign_http_request(facts, key=world.keys[purpose], owner_user_id=owner, channel_id=channel, nonce=secrets.token_hex(24))
    return world.client.request('GET', path + ('?' + query if query else ''), headers=headers, content=body)


def test_unsigned_writer_and_response_keys_cannot_read_evidence(evidence_world):
    world = evidence_world
    world.accept()
    assert world.client.get('/v2/bridge/evidence/jobs/job-a').status_code == 401
    for purpose in (ServicePurpose.JOBS, ServicePurpose.CHAT_METADATA, ServicePurpose.RESULT_WRITE):
        assert get(world, purpose=purpose).status_code == 401
    assert get(world, body=b'CANARY-QUESTION').status_code == 401
    assert world.client.post('/v2/bridge/evidence/jobs/job-a').status_code == 405


@pytest.mark.parametrize('owner,channel', [('owner-b', 'channel-a'), ('owner-a', 'channel-b')])
def test_cross_binding_is_indistinguishable_from_missing(evidence_world, owner, channel):
    world = evidence_world
    world.accept()
    response = get(world, owner=owner, channel=channel)
    missing = get(world, path='/v2/bridge/evidence/jobs/missing')
    assert response.status_code == missing.status_code == 403
    assert response.json()['code'] == missing.json()['code'] == 'not_authorized'


def test_chain_contains_exact_stage_ids_and_receipt_without_exposing_content(evidence_world, caplog):
    world = evidence_world
    asyncio.run(run_world(world))
    wire = next(row for row in world.exchange_direct(request(purpose='chat-metadata')).events if isinstance(row, EncryptedResult))
    receipt = Receipt(event_id=wire.event_id, result_id=wire.result_id, binding=wire.binding, dependency_hash=wire.dependency_hash,
        vault_id='vault-a', card_id='card-a', committed_at_ms=now_ms(), outcome='stored')
    world.exchange_direct(request([event_for(receipt, 'chat-metadata')], purpose='chat-metadata'))
    statements = []
    event.listen(world.engine, 'before_cursor_execute', lambda connection, cursor, statement, parameters, context, executemany: statements.append(statement))
    response = get(world)
    assert response.status_code == 200, response.text
    data = response.json()
    assert data['binding'] == wire.binding.model_dump(mode='json')
    assert data['receipt']['vault_id'] == 'vault-a' and data['receipt']['card_id'] == 'card-a'
    with world.sessions() as session:
        accepted_id = session.scalar(select(RagChatJob.event_id).where(RagChatJob.record_kind == 'event', RagChatJob.purpose == 'jobs'))
        assert data['control']['event_id'] == accepted_id
        expected = {row.checkpoint_id for row in session.scalars(select(Checkpoint))}
        assert {row['checkpoint_id'] for row in data['checkpoints']} == expected
        result = session.scalar(select(Result))
        assert data['result']['ciphertext_digest'] == result.ciphertext_digest
    assert len(data['checkpoints']) == 3 and all(row['consumed_at_ms'] for row in data['checkpoints'])
    assert response.headers['cache-control'] == 'no-store' and 'signature' in response.headers
    assert 'TEST question canary' not in response.text + caplog.text
    assert 'TEST chunk canary' not in response.text + caplog.text
    assert 'TEST answer canary' not in response.text + caplog.text
    assert all(not sql.lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE')) for sql in statements)
    forbidden = {'question', 'answer', 'prompt', 'ciphertext', 'ciphertext_b64', 'nonce_b64', 'key_id', 'envelope_json', 'manifest_json'}
    def check(value):
        if isinstance(value, dict):
            assert not forbidden.intersection(value)
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
    check(data)
    assert get(world, path='/v2/bridge/evidence', query='source_id=source-a&source_revision=1').json() == data


@pytest.mark.parametrize('query', ['source_id=source-a', 'source_id=source-a&source_revision=01',
    'source_id=source-a&source_revision=1&source_revision=1', 'source_id=source-a&source_revision=1&run_id=x'])
def test_evidence_rejects_ambiguous_selectors(evidence_world, query):
    assert get(evidence_world, path='/v2/bridge/evidence', query=query).status_code == 400


def test_capabilities_never_claim_uncommissioned_platform_or_barrier(evidence_world, monkeypatch):
    monkeypatch.setenv('ASSISTANT_RELEASE_COMMIT', 'a' * 40)
    body = get(evidence_world, path='/v2/bridge/evidence/capabilities').json()
    assert body['release_commit'] == 'a' * 40 and body['content_free'] is True
    assert 'modal_execution' not in body['hooks'] and 'revocation_barrier' not in body['hooks']
    assert 'modal_execution' in body['operator_required']
    assert 'question' not in json.dumps(body)


def test_provenance_survives_sql_and_is_authenticated_by_actual_ciphertext(evidence_world):
    import base64

    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from contracts.assistant_v2.rules import result_aad
    from scr.exchange.results import result_wire
    world = evidence_world
    asyncio.run(run_world(world, provenance=True))
    result = next(row for row in world.exchange_direct(request(purpose='chat-metadata')).events if isinstance(row, EncryptedResult))
    with world.sessions() as session:
        row = session.scalar(select(Result))
        assert '_generation_provenance' in row.manifest_json
        assert result_wire(row, result.binding) == result
    assert result.provenance.gateway_request_id == 'gateway-http-a'
    decrypt = AESGCM(world.vault_key)
    nonce, cipher = base64.b64decode(result.nonce_b64), base64.b64decode(result.ciphertext_b64)
    from test.scr.integrations.test_v2_runner import decrypted_answer
    assert decrypted_answer(world, result)['answer'] == 'TEST answer canary'
    swapped = result.model_copy(update={'provenance': result.provenance.model_copy(update={'gateway_request_id': 'other-http-id'})})
    with pytest.raises(InvalidTag):
        decrypt.decrypt(nonce, cipher, result_aad(swapped))
    projection = get(world).json()
    assert projection['gateway']['http_request_id'] == result.provenance.gateway_request_id
    assert projection['result']['model_digest'] == result.manifest.pins.model_digest
    assert projection['result']['digests_verified'] is True and projection['result']['seal_verified'] is False
    assert projection['result']['provenance_in_aad'] is True


def test_library_evidence_requires_own_site_and_separate_purpose(evidence_world):
    world = evidence_world
    assert world.client.get('/v2/bridge/evidence/library/resource-a').status_code == 401
    assert get(world, path='/v2/bridge/evidence/library/resource-a', purpose=ServicePurpose.JOBS).status_code == 401
    assert get(world, path='/v2/bridge/evidence/library/resource-a').status_code == 403
