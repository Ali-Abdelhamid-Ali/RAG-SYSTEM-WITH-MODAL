# ruff: noqa: F811 -- imported pytest fixture
"""Signed native DELETE joins use exact resource, independent authorities and TTL."""
import base64
import copy
import json
import time
from urllib.parse import urlencode

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from contracts.assistant_v2.rules import ContractRefusal, canonical_json
from scr.exchange import observations as obs
from scr.exchange.collector_store import CollectorStore
from test.scr.integrations.test_acceptance_collectors import RUN
from test.scr.integrations.test_acceptance_collectors import principal as principal
from test.scr.integrations.test_acceptance_collectors import store as store
from test.scr.integrations.test_evidence import evidence_world as evidence_world
from test.scr.integrations.test_evidence import get


@pytest.fixture(params=['File', 'LMS Enrollment'])
def deletion(request, principal):
    now = time.time_ns() // 1_000_000
    resource = {'site': principal.site, 'run_id': RUN, 'doctype': request.param, 'name': 'temporary'}
    if request.param == 'LMS Enrollment':
        resource.update(owner_pseudonym=principal.owner_user_id, course_id='course-a')
    common = {'run_id': RUN, 'resource': resource, 'intent_id': 'intent-a', 'intent_sha256': 'c' * 64,
        'tombstone_id': 'tombstone-a', 'deleted_at_ms': now - 1000, 'expires_at_ms': now + 60000, 'resources': [], 'job_ids': ['job-a'] if request.param == 'LMS Enrollment' else []}
    native = {**common, 'native_absent': True, 'vault_count': 0, 'observed_at_ms': now,
        'writer_receipt_id': 'writer-a', 'native_cleanup_at_ms': now - 50}
    writer = {**common, 'writer_receipt_id': 'writer-a', 'writer_fenced': True, 'producers_drained': True,
        'readback_verified': True, 'vector_count': 0, 'text_count': 0, 'writer_cleanup_at_ms': now - 100}
    return {'run_id': RUN, 'doctype': request.param, 'name': 'temporary'}, native, writer


def publish(store, principal, kind, selectors, payload):
    now = time.time_ns() // 1_000_000
    store.publish(kind, principal, selectors, payload, observed_at_ms=now, expires_at_ms=payload['expires_at_ms'])


def test_route_requires_both_signed_authorities_and_response_is_signed(evidence_world, store, principal, deletion, monkeypatch):
    selectors, native, writer = deletion
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    path = '/v2/acceptance/native_delete'
    query = urlencode(selectors)
    assert get(evidence_world, path=path, query=query).status_code == 202
    # Even a native-signed self-declaration of completion cannot replace writer proof.
    publish(store, principal, 'native_delete', selectors, {**native, 'state': 'purged'})
    publish(store, principal, 'delete_native', selectors, native)
    assert get(evidence_world, path=path, query=query).status_code == 202
    publish(store, principal, 'delete_writer', selectors, writer)
    reply = get(evidence_world, path=path, query=query)
    assert reply.status_code == 200 and reply.json()['resource'] == native['resource']
    assert reply.json()['state'] == 'purged' and 'signature' in reply.headers and reply.headers['cache-control'] == 'no-store'
    repeated = get(evidence_world, path=path, query=query)
    assert repeated.json() == reply.json()
    assert get(evidence_world, path=path, query=query, owner='owner-b').status_code == 202
    assert get(evidence_world, path=path, query=query + '&name=other').status_code == 400
    assert get(evidence_world, path=path, query=urlencode({**selectors, 'doctype': 'User'})).status_code == 400
    assert evidence_world.client.get(path + '?' + query).status_code == 401
    assert evidence_world.client.post(path + '?' + query).status_code == 405


@pytest.mark.parametrize('changes', [
    {'run_id': 'b' * 31}, {'doctype': 'LMS Enrollment\n'}, {'name': 'a' * 129},
    {'name': '../temporary'}, {'name': '2026-10-21T14:30:00+00:00'},
    {'site_timezone': 'UTC'}, {'started_at_utc': '2026-10-21T14:30:00Z'}, {'unknown': 'value'},
])
def test_native_delete_selectors_remain_closed_and_bounded(evidence_world, deletion, changes):
    selectors, _, _ = deletion
    reply = get(evidence_world, path='/v2/acceptance/native_delete', query=urlencode({**selectors, **changes}))
    assert reply.status_code == 400 and 'signature' in reply.headers


@pytest.mark.parametrize('side,key,value', [('writer', 'resource', {}), ('writer', 'intent_sha256', 'd' * 64),
    ('writer', 'tombstone_id', 'foreign'), ('writer', 'job_ids', ['foreign-job']), ('writer', 'writer_fenced', False), ('writer', 'producers_drained', False),
    ('writer', 'readback_verified', False), ('writer', 'text_count', False), ('writer', 'vector_count', 1),
    ('native', 'vault_count', 1), ('native', 'vault_count', False), ('native', 'native_absent', False),
    ('native', 'writer_receipt_id', None), ('native', 'native_cleanup_at_ms', 0)])
def test_exact_join_refuses_missing_wrong_or_unfinished_cleanup(deletion, side, key, value):
    _, native, writer = copy.deepcopy(deletion)
    (native if side == 'native' else writer)[key] = value
    with pytest.raises(ContractRefusal): obs.delete_completion(native=native, writer=writer, now_ms=time.time_ns() // 1_000_000)


def test_expired_intent_and_wrong_authority_never_complete(store, principal, deletion, monkeypatch):
    selectors, native, writer = deletion
    publish(store, principal, 'delete_native', selectors, native)
    publish(store, principal, 'delete_writer', selectors, writer)
    path = store.path('delete_writer', principal, selectors)
    item = json.loads(path.read_bytes())
    native_key = store.signing_keys['native']
    assert isinstance(native_key, Ed25519PrivateKey)
    item['signature'] = base64.b64encode(native_key.sign(b'acceptance-observation-v2\0' + canonical_json(item['observation']))).decode()
    path.write_text(json.dumps(item))
    with pytest.raises(ContractRefusal): obs.read_delete_completion(store=store, principal=principal, selectors=selectors, now_ms=time.time_ns() // 1_000_000)
    publish(store, principal, 'delete_writer', selectors, writer)
    with pytest.raises(ContractRefusal): obs.read_delete_completion(store=store, principal=principal, selectors=selectors, now_ms=native['expires_at_ms'])
    monkeypatch.setattr(time, 'time_ns', lambda: native['expires_at_ms'] * 1_000_000)
    with pytest.raises(ContractRefusal): store.read('delete_native', principal, selectors)


def test_cleanup_intent_observer_is_exact_signed_and_read_only(evidence_world, store, principal, deletion, monkeypatch):
    selectors, native, _ = deletion
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    payload = {k: native[k] for k in ('resource', 'intent_id', 'intent_sha256', 'expires_at_ms')}
    publish(store, principal, 'cleanup_intent', selectors, payload)
    reply = get(evidence_world, path='/v2/acceptance/cleanup_intent', query=urlencode(selectors))
    assert reply.status_code == 200 and reply.json() == payload and 'signature' in reply.headers
    # Re-routing valid bytes to another document never acknowledges that document.
    other = {**selectors, 'name': 'foreign'}
    target = store.path('cleanup_intent', principal, other)
    target.write_bytes(store.path('cleanup_intent', principal, selectors).read_bytes()); target.chmod(0o600)
    with pytest.raises(ContractRefusal): store.read('cleanup_intent', principal, other)


def test_capabilities_advertise_delete_only_with_explicit_commissioning_and_release(evidence_world, store, monkeypatch):
    monkeypatch.setenv('ASSISTANT_RELEASE_COMMIT', store.release_commit)
    monkeypatch.setattr(CollectorStore, 'configured', lambda: store)
    assert get(evidence_world, path='/v2/bridge/evidence/capabilities').json()['delete_completion'] is None
    store.hooks = (*obs.HOOKS, 'delete')
    body = get(evidence_world, path='/v2/bridge/evidence/capabilities').json()
    assert body['operator_required'] == [] and body['delete_completion']['signed'] is True
    assert body['delete_completion']['route'] == '/v2/acceptance/native_delete'
    monkeypatch.setenv('ASSISTANT_RELEASE_COMMIT', 'd' * 40)
    assert get(evidence_world, path='/v2/bridge/evidence/capabilities').json()['delete_completion'] is None
