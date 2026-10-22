"""Unbound DELETE readback never creates a binding or loosens content reads."""
import secrets
import warnings
from dataclasses import replace

import pytest
from sqlalchemy import event, select

from contracts.assistant_v2.models import PrivateTuple
from scr.DB.clock import db_now
from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow, TupleCatalogRow, WriterSlotRow
from scr.DB.models.rag_library import RagLibraryJob
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger, resource_evidence
from scr.stores.library.tuple_schema import RetrievalRefused, tuple_tag
from test.scr.stores.library.v2_support import SCHEMA, index, point, resource, scope
from test.scr.v2_support import World


@pytest.fixture
def unbound():
    world = World()
    boundary, client = index()
    old = type(boundary)(client=client, schema=replace(SCHEMA, tokenizer_digest='d' * 64), writable=True)
    with warnings.catch_warnings():
        warnings.simplefilter('ignore', UserWarning)
        old.provision()
        old.provision(hybrid=True)
    writer = MediatedWriter(boundary=boundary, ledger=SQLWriterLedger(world.sessions),
        derivatives=SQLDerivativePurger(world.sessions), purge_boundaries=(boundary, old))
    yield world, writer, (boundary, old), client
    client.close()
    world.client.close()
    world.engine.dispose()


def test_absent_catalog_readback_is_read_only_complete_and_cannot_authorize_writes(unbound):
    world, writer, boundaries, _ = unbound
    statements = []
    event.listen(world.engine, 'before_cursor_execute', lambda _c, _cur, sql, _p, _ctx, _many: statements.append(sql))
    proof = writer.evidence(scope=scope())
    row = proof['resources'][0]
    assert proof['readback_verified'] is True and proof['vector_count'] == 0
    assert row['absence_verified'] is True and row['versions'] == []
    counts = row['absence_evidence']
    vectors = counts.pop('vector_counts')
    assert all(type(v) is int and v == 0 for v in counts.values())
    assert vectors == {b.schema.collection(k, hybrid=h): 0 for b in boundaries for k in ('academic', 'private') for h in (False, True)}
    assert all(sql.lstrip().upper().startswith('SELECT') for sql in statements)
    with world.sessions() as session:
        assert session.scalar(select(TupleCatalogRow)) is None
    with pytest.raises(RetrievalRefused, match='catalog_binding_unavailable'):
        resource_evidence(world.sessions, site=scope().site, resource_id=resource().resource_id)
    with pytest.raises(RetrievalRefused, match='catalog_binding_unavailable'):
        SQLWriterLedger(world.sessions).begin_write(scope=scope(), generation=1)


@pytest.mark.parametrize('schema_index', [0, 1])
@pytest.mark.parametrize('kind', ['academic', 'private'])
@pytest.mark.parametrize('hybrid', [False, True])
def test_orphan_vector_in_any_collection_or_version_prevents_absence(unbound, schema_index, kind, hybrid):
    _, writer, boundaries, _ = unbound
    boundary = boundaries[schema_index]
    res = (resource(resource_version=9, lesson_id='older-placement') if kind == 'academic' else
        PrivateTuple(site=scope().site, resource_id=resource().resource_id, resource_version=9, owner_pseudonym='other-owner'))
    collection = boundary.schema.collection(kind, hybrid=hybrid)
    boundary.upsert_readback(collection=collection, scope=scope(res, owner=getattr(res, 'owner_pseudonym', 'owner-test')),
        points=[point(res)], hybrid=hybrid)
    # The normal tuple reader cannot see this leftover. DELETE must find it.
    assert boundaries[0].count(collection=SCHEMA.collection('academic'), scope=scope()) == 0
    with pytest.raises(RetrievalRefused, match='catalog_absence_not_verified'):
        writer.evidence(scope=scope())
    assert boundary.absence_count(collection=collection, scope=scope(), hybrid=hybrid) == 1


@pytest.mark.parametrize('leftover', ['text', 'chunk', 'orphan-chunk', 'catalog-job', 'part-job', 'in-flight', 'unknown'])
def test_any_sql_leftover_prevents_absence_without_deleting_it(unbound, leftover):
    world, writer, _, _ = unbound
    res = resource(resource_version=9)
    with world.sessions.begin() as session:
        now = db_now(session)
        if leftover == 'text':
            from datetime import timedelta
            session.add(DerivativeText(site=res.site, dependency_id='orphan', version=9, resource_json=res.model_dump(mode='json'),
                digest='a' * 64, generation=1, key_id='test', nonce=secrets.token_bytes(12), ciphertext=b'opaque',
                state='active', created_at=now, expires_at=now + timedelta(days=1)))
        elif leftover in ('chunk', 'orphan-chunk'):
            session.add(EncryptedChunkRow(tenant=res.site, chunk_id='orphan', tuple_tag=tuple_tag(resource()) if leftover == 'chunk' else tuple_tag(res),
                chunk_index=0, chunk_digest='a' * 64, key_id='test', nonce=secrets.token_bytes(12), ciphertext=b'opaque', created_at_ms=1, expires_at_ms=2))
        elif leftover.endswith('-job'):
            session.add(RagLibraryJob(job_key='a' * 64, kind='v2-catalog' if leftover == 'catalog-job' else 'v2-part',
                state='cancelled', v2_site=res.site, v2_resource_id=res.resource_id))
        else:
            session.add(WriterSlotRow(token='producer', site=res.site, scope_json=scope(res).model_dump(mode='json'), generation=1, state=leftover, created_at=now))
    with pytest.raises(RetrievalRefused, match='catalog_absence_not_verified'):
        writer.evidence(scope=scope())


@pytest.mark.parametrize('store', ['sql', 'vectors'])
def test_unreachable_store_never_becomes_absence(unbound, monkeypatch, store):
    world, writer, _, client = unbound
    def unavailable(*_a, **_kw):
        raise ConnectionError('unavailable')
    if store == 'sql':
        monkeypatch.setattr(writer._ledger, 'sessions', unavailable)
    else:
        monkeypatch.setattr(client, 'count', unavailable)
    with pytest.raises(ConnectionError):
        writer.evidence(scope=scope())


def test_other_tenant_or_resource_does_not_prevent_verified_absence(unbound):
    _, writer, boundaries, _ = unbound
    boundary = boundaries[0]
    for res in (resource(site='other.invalid'), resource(resource_id='unrelated')):
        boundary.upsert_readback(collection=SCHEMA.collection('academic'), scope=scope(res, site=res.site), points=[point(res)])
    assert writer.evidence(scope=scope())['resources'][0]['absence_verified'] is True


def test_absence_snapshot_change_refuses(unbound, monkeypatch):
    _, writer, _, _ = unbound
    original = writer._ledger.evidence
    calls = []
    def changing(**kwargs):
        result = original(**kwargs)
        if calls:
            result[0]['absence_counts']['job_count'] = 1
        calls.append(True)
        return result
    monkeypatch.setattr(writer._ledger, 'evidence', changing)
    with pytest.raises(RetrievalRefused, match='evidence_snapshot_changed'):
        writer.evidence(scope=scope())
