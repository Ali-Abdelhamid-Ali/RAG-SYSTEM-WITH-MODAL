"""Real reader boundary and SQL ledger; no network or writer capability in readback."""
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, VectorParams
from sqlalchemy import event

from contracts.assistant_v2.models import PrivateTuple, TupleFilter
from contracts.assistant_v2.rules import ContractRefusal
from scr.DB.clock import db_now
from scr.DB.models.library_v2 import TombstoneRow, TupleCatalogRow
from scr.gpu_modal.gateway.acceptance import AdapterRefused
from scr.stores.library.qdrant_boundary import QdrantBoundary
from scr.stores.library.tuple_schema import RetrievalRefused, tuple_tag
from test.scr.stores.library.v2_support import SCHEMA, point, resource
from test.scr.v2_support import World
from test.tools.acceptance_v2.test_deployment_adapters import private
from tools.acceptance_v2.deploy import readback
from tools.acceptance_v2.deploy.runtime import DeleteRuntime
from tools.acceptance_v2.operator_collectors import delete_writer_payload


@pytest.fixture
def inventory(tmp_path, monkeypatch, request):
    world = World()
    client = QdrantClient(':memory:')
    schemas = [SCHEMA, replace(SCHEMA, model_digest='c' * 64)]
    resources = [resource(), resource(resource_version=2), PrivateTuple(site='test.invalid',
        owner_pseudonym='owner-test', resource_id='private-one', resource_version=1)]
    scope = TupleFilter(site='test.invalid', owner_pseudonym='owner-test', any_of=[resources[0], resources[2]])
    for schema in schemas:
        for hybrid in (False, True):
            for kind in ('academic', 'private'):
                client.create_collection(schema.collection(kind, hybrid=hybrid),
                    vectors_config=VectorParams(size=schema.dimension, distance=Distance.COSINE))
    if getattr(request, 'param', None) == 'vectors':
        # A retired version in the second schema must still block completion.
        writer = QdrantBoundary(client=client, schema=schemas[1], writable=True)
        writer.upsert_readback(collection=schemas[1].collection('academic'),
            scope=TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=[resources[1]]),
            points=[point(resources[1])])
    with world.sessions.begin() as session:
        for res in resources:
            session.add(TupleCatalogRow(site=res.site, tuple_tag=tuple_tag(res), resource_json=res.model_dump(mode='json'),
                generation=2, catalog_version=2, state='purged', fence='test-fence'))
        for res in (resources[0], resources[2]):
            session.add(TombstoneRow(site=res.site, resource_id=res.resource_id, resource_version=2,
                catalog_version=2, generation=2, state='purged', reason='deleted', occurred_at=db_now(session),
                journal_digest='d' * 64))
    manifest = private(tmp_path / 'manifest.json', {'index_schemas': [asdict(schema) for schema in schemas]})
    key = private(tmp_path / 'reader-key', b'synthetic-read-only-key')
    monkeypatch.setenv('ASSISTANT_RETRIEVAL_MANIFEST_FILE', manifest)
    monkeypatch.setenv('RAVEN_LIBRARY_QDRANT_URL', 'https://vector.invalid')
    monkeypatch.setenv('RAVEN_LIBRARY_QDRANT_API_KEY_FILE', key)
    def connect(**kwargs):
        assert kwargs == {'url': 'https://vector.invalid', 'api_key': 'synthetic-read-only-key'}
        return client
    monkeypatch.setattr(readback, 'QdrantClient', connect)
    monkeypatch.setattr(readback, 'create_session_factory', lambda: world.sessions)
    counts, statements = [], []
    add_collection = client.create_collection
    count = client.count
    def observe_count(**kwargs):
        assert kwargs['count_filter'].must and kwargs['exact'] is True
        counts.append(kwargs)
        return count(**kwargs)
    monkeypatch.setattr(client, 'count', observe_count)
    def forbidden(*_args, **_kwargs):
        pytest.fail('readback attempted content access or mutation')
    for method in ('query_points', 'scroll', 'retrieve', 'upsert', 'delete', 'create_collection', 'create_payload_index'):
        monkeypatch.setattr(client, method, forbidden)
    event.listen(world.engine, 'before_cursor_execute',
        lambda _connection, _cursor, statement, _parameters, _context, _many: statements.append(statement))
    try:
        yield SimpleNamespace(world=world, client=client, schemas=schemas, resources=resources,
            scope=scope, counts=counts, statements=statements, add_collection=add_collection)
    finally:
        client.close()
        world.client.close()
        world.engine.dispose()


def test_real_reader_enumerates_metadata_without_acquiring_writer_capabilities(inventory):
    item = inventory
    boundary = QdrantBoundary(client=item.client, schema=SCHEMA, writable=False)
    assert boundary.list_collections() == {schema.collection(kind, hybrid=hybrid)
        for schema in item.schemas for kind in ('academic', 'private') for hybrid in (False, True)}
    operations = [lambda: boundary.collection_names(), lambda: boundary.schema_boundary(SCHEMA),
        lambda: boundary.provision(), lambda: boundary.delete(collection='x', scope=item.scope),
        lambda: boundary.upsert_readback(collection='x', scope=item.scope, points=[])]
    for operation in operations:
        with pytest.raises(RetrievalRefused, match='writer_required'):
            operation()


def test_evidence_counts_all_schemas_profiles_and_retired_versions_without_writes(inventory):
    item = inventory
    proof = readback.evidence(item.scope.model_dump(mode='json'))
    assert proof['readback_verified'] is True and proof['vector_count'] == 0
    assert len(item.counts) == 8
    assert {call['collection_name'] for call in item.counts} == {
        schema.collection(kind, hybrid=hybrid) for schema in item.schemas
        for kind in ('academic', 'private') for hybrid in (False, True)}
    assert {version['resource']['resource_version'] for row in proof['resources'] for version in row['versions']} == {1, 2}
    assert item.statements and all(sql.lstrip().upper().startswith('SELECT') for sql in item.statements)


def test_unregistered_assistant_collection_still_refuses_before_count(inventory):
    # Provisioning belongs solely to test setup, never to the reader.
    inventory.add_collection('assistant_unregistered',
        vectors_config=VectorParams(size=1024, distance=Distance.COSINE))
    with pytest.raises(AdapterRefused):
        readback.evidence(inventory.scope.model_dump(mode='json'))
    assert inventory.counts == []


@pytest.mark.parametrize('inventory', ['empty', 'vectors'], indirect=True)
def test_catalogued_file_writer_uses_real_read_only_vector_evidence(inventory, tmp_path, request):
    item = inventory
    roots = [tmp_path / 'input', tmp_path / 'output']
    for root in roots:
        root.mkdir()
    # Exercise the File callback used by DeleteRuntime.writer, including parser spill checks.
    adapter = object.__new__(DeleteRuntime)
    adapter.config = dict(delete_sandbox_input_root=str(roots[0]), delete_sandbox_output_root=str(roots[1]))
    principal = SimpleNamespace(site=item.scope.site, owner_user_id=item.scope.owner_pseudonym, channel_id='channel-test')
    snapshot = {'run_id': 'a' * 32, 'resource': {'site': item.scope.site, 'doctype': 'File', 'name': 'file-test'},
        'intent_id': 'intent-test', 'intent_sha256': 'b' * 64, 'tombstone_id': 'tombstone-test',
        'deleted_at_ms': 1, 'expires_at_ms': 9999999999999, 'native_absent': True,
        'resources': [item.resources[0].model_dump(mode='json')], 'job_ids': []}
    if request.node.callspec.params['inventory'] == 'vectors':
        with pytest.raises(ContractRefusal):
            delete_writer_payload(snapshot=snapshot, principal=principal, sessions=item.world.sessions, evidence=adapter.vectors)
        assert len(item.counts) == 4
        return
    proof = delete_writer_payload(snapshot=snapshot, principal=principal, sessions=item.world.sessions, evidence=adapter.vectors)
    assert proof['readback_verified'] is True and proof['vector_count'] == proof['text_count'] == 0
    assert proof['writer_fenced'] is True and proof['producers_drained'] is True
    assert len(item.counts) == 4  # Both schema versions and both physical profiles.
