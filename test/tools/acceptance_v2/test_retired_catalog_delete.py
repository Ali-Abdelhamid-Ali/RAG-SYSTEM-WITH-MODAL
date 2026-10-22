# ruff: noqa: F811 -- shared native/operator fixtures
"""Regression for native retired catalogs that never reached the writer host."""
import asyncio
import copy
import importlib
import json
import secrets
from dataclasses import replace
from urllib.parse import urlencode

import pytest
from sqlalchemy import select

from bridge.tests.test_delete_completion import cleanup as cleanup
from bridge.tests.v2_double import site as site
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.clock import db_now
from scr.DB.models.library_v2 import TombstoneRow, TupleCatalogRow
from scr.exchange.collector_store import CollectorStore
from scr.exchange.observations import delete_absence
from scr.shared.service_auth import ServiceAuthError, ServiceAuthRequest, ServiceKey, ServicePurpose, verify_http_request
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger
from scr.stores.library.tuple_schema import RetrievalRefused, tuple_tag
from test.scr.integrations.test_evidence import get
from test.scr.stores.library.v2_support import index, point
from test.scr.v2_support import Replay, academic, now_ms
from test.tools.acceptance_v2.test_delete_producers import producer as producer
from test.tools.acceptance_v2.test_delete_producers import remove


@pytest.fixture
def retired(site, producer, monkeypatch):
    p = producer
    native = p.native
    native.cleanup_created(site.f.get_doc('File', 'temporary'))
    models = importlib.import_module('raven_chat_bridge.v2_models')
    resource = academic(site=p.principal.site)
    event = models.CatalogEvent(event_id='never-sent', idempotency_key='a' * 64,
        catalog=models.CatalogVersion(catalog_id='never-sent', catalog_version=1,
            resource=models.AcademicTuple.model_validate(resource.model_dump(mode='json')),
            source_digest='a' * 64, byte_length=1, page_count=1, upload_id='never-sent', part_count=1, generation=1))
    site.put(site.storage.OUTBOX, 'never-sent', site=p.principal.site, event_type='catalog', source_id='temporary',
        state='retired', attempt_count=0, payload_json=event.model_dump_json())
    site.put(site.storage.TOMBSTONE, resource.resource_id, site=p.principal.site, scope_id=resource.resource_id)
    remove(site, p, 'File', 'temporary')
    p.tick()
    selectors = {'run_id': p.selectors['run_id'], 'doctype': 'File', 'name': 'temporary'}
    boundary, client = index()
    writer = MediatedWriter(boundary=boundary, ledger=SQLWriterLedger(p.world.sessions), derivatives=SQLDerivativePurger(p.world.sessions))
    key = ServiceKey('TEST-retired-evidence', ServicePurpose.EVIDENCE, p.principal.site, secrets.token_bytes(32))
    p.world.keys[ServicePurpose.EVIDENCE] = key
    p.world.app.state.raven_service_auth_settings = replace(p.world.auth, keys=(*p.world.auth.keys, key))
    response_key = replace(p.world.keys[ServicePurpose.RESULT_WRITE], site=p.principal.site)
    p.world.app.state.assistant_response_settings = replace(p.world.response_auth, keys=(response_key,))
    monkeypatch.setattr(CollectorStore, 'configured', lambda: p.operators['writer'].store)
    def read():
        return get(p.world, path='/v2/acceptance/native_delete', query=urlencode(selectors),
            owner=p.principal.owner_user_id, channel=p.principal.channel_id)
    yield p, resource, selectors, writer, boundary, read
    client.close()


def test_retired_unbound_catalog_resumes_existing_intent_and_returns_signed_200(site, retired):
    p, resource, selectors, writer, _, read = retired
    before = copy.deepcopy(site.rows[site.storage.INBOX])
    assert read().status_code == 202
    # This is the same consumed intent, not a new File, run, or fabricated binding.
    intent = p.native.bind_cleanup(**selectors)
    assert site.rows[site.storage.INBOX] == before and 'temporary' not in site.rows['File']
    value = p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: writer.evidence(scope=scope))
    assert value['absence_verified'] is True and value['resources'] == [resource.model_dump(mode='json')]
    assert value['intent_id'] == intent['intent_id']
    digest_fields = {k: value[k] for k in ('run_id', 'resource', 'intent_id', 'intent_sha256', 'tombstone_id',
        'deleted_at_ms', 'expires_at_ms', 'resources', 'job_ids', 'absence_verified', 'absence_evidence')}
    assert value['writer_receipt_id'] == sha256(canonical_json(digest_fields))
    del digest_fields['absence_evidence']
    assert value['writer_receipt_id'] != sha256(canonical_json(digest_fields))
    assert p.tick()['completed'] == 1
    reply = read()
    assert reply.status_code == 200 and 'signature' in reply.headers
    assert reply.json()['absence_verified'] is True and reply.json()['absence_evidence'] == value['absence_evidence']
    assert reply.json()['writer_receipt_id'] == value['writer_receipt_id']
    facts = ServiceAuthRequest('GET', 'https', 'rag.test', '/v2/acceptance/native_delete', urlencode(selectors),
        dict(reply.headers), reply.content)
    settings = p.world.app.state.assistant_response_settings
    claims = asyncio.run(verify_http_request(facts, settings=settings, purpose=ServicePurpose.RESULT_WRITE,
        expected_site=p.principal.site, replay_store=Replay(), require_owner_channel=True))
    assert claims.owner_user_id == p.principal.owner_user_id
    with pytest.raises(ServiceAuthError):
        asyncio.run(verify_http_request(replace(facts, body=canonical_json({**reply.json(), 'absence_verified': False})),
            settings=settings, purpose=ServicePurpose.RESULT_WRITE, expected_site=p.principal.site,
            replay_store=Replay(), require_owner_channel=True))
    with p.world.sessions() as session:
        assert session.scalar(select(TupleCatalogRow)) is None
    assert site.rows[site.storage.OUTBOX]['never-sent']['state'] == 'retired'
    assert p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: writer.evidence(scope=scope)) == value
    assert p.tick()['completed'] == 1 and read().json() == reply.json()


def test_bound_catalog_keeps_existing_purged_completion_without_absence_fields(site, retired):
    p, resource, selectors, writer, _, read = retired
    with p.world.sessions.begin() as session:
        session.add(TupleCatalogRow(site=resource.site, tuple_tag=tuple_tag(resource), resource_json=resource.model_dump(mode='json'),
            generation=2, catalog_version=2, state='purged', fence='purge-fence'))
        session.add(TombstoneRow(site=resource.site, resource_id=resource.resource_id, resource_version=1, generation=2,
            catalog_version=2, state='purged', reason='deleted', occurred_at=db_now(session), journal_digest='a' * 64))
    value = p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
        evidence=lambda scope: writer.evidence(scope=scope))
    assert 'absence_verified' not in value and 'absence_evidence' not in value
    assert p.tick()['completed'] == 1
    reply = read()
    assert reply.status_code == 200 and reply.json()['state'] == 'purged'
    assert 'absence_verified' not in reply.json() and 'absence_evidence' not in reply.json()


def test_retired_catalog_with_orphan_vector_stays_pending(site, retired):
    p, resource, selectors, writer, boundary, read = retired
    from contracts.assistant_v2.models import TupleFilter
    orphan = resource.model_copy(update={'resource_version': 9})
    scope = TupleFilter(site=resource.site, owner_pseudonym=p.principal.owner_user_id, any_of=[orphan])
    boundary.upsert_readback(collection=boundary.schema.collection('academic', hybrid=True), scope=scope,
        points=[point(orphan)], hybrid=True)
    with pytest.raises(RetrievalRefused, match='catalog_absence_not_verified'):
        p.operators['writer'].delete_writer(selectors=selectors, sessions=p.world.sessions,
            evidence=lambda scope: writer.evidence(scope=scope))
    with pytest.raises(ContractRefusal):
        p.operators['writer'].store.read('delete_writer', p.principal, selectors)
    assert p.tick()['completed'] == 0 and read().status_code == 202
    assert not p.native.rows('acceptance-cleaned')


def test_writer_signature_authenticates_the_entire_absence_block(site, retired):
    p, _, selectors, writer, _, read = retired
    operator = p.operators['writer']
    operator.delete_writer(selectors=selectors, sessions=p.world.sessions, evidence=lambda scope: writer.evidence(scope=scope))
    p.tick()
    assert read().status_code == 200
    path = operator.store.path('delete_writer', p.principal, selectors)
    saved = json.loads(path.read_bytes())
    changed = copy.deepcopy(saved)
    changed['observation']['payload']['absence_evidence'][0]['counts']['catalog_count'] = 1
    path.write_text(json.dumps(changed))
    with pytest.raises(ContractRefusal):
        operator.store.read('delete_writer', p.principal, selectors)
    with pytest.raises(PermissionError):
        p.native.purge_delete_vaults(**selectors, writer_evidence=changed)
    assert read().status_code == 202
    # Re-signing a nonzero count is also refused at native cleanup and the API.
    operator.store.publish('delete_writer', p.principal, selectors, changed['observation']['payload'],
        observed_at_ms=now_ms(), expires_at_ms=saved['observation']['expires_at_ms'])
    frame = json.loads(path.read_bytes())
    with pytest.raises(PermissionError):
        p.native.purge_delete_vaults(**selectors, writer_evidence=frame)
    assert read().status_code == 202


@pytest.mark.parametrize('field,value', [('catalog_count', 1), ('job_count', 1), ('text_count', 1),
    ('encrypted_chunk_count', 1), ('in_flight_writers', 1), ('unknown_writers', 1), ('job_count', False),
    ('vector_counts', {}), ('vector_counts', {'collection': False}), ('vector_counts', {'collection': 1})])
def test_incomplete_absence_evidence_never_proves_completion(field, value):
    raw = academic().model_dump(mode='json')
    counts = {k: 0 for k in ('catalog_count', 'job_count', 'text_count', 'encrypted_chunk_count', 'in_flight_writers', 'unknown_writers')}
    counts['vector_counts'] = {'collection': 0}
    counts[field] = value
    with pytest.raises(ContractRefusal):
        delete_absence({'absence_verified': True, 'resources': [raw], 'absence_evidence': [{'resource': raw, 'counts': counts}]})


@pytest.mark.parametrize('value', [{'prompt': 0}, {'assistant_academic_dense_v2_' + 'a' * 64: 'content'},
    {'assistant_private_hybrid_v2_' + 'a' * 64: False}, {}, []])
def test_collection_counter_metadata_cannot_become_a_content_tunnel(value):
    from scr.exchange.collector_store import metadata
    with pytest.raises(ContractRefusal):
        metadata({'vector_counts': value})
