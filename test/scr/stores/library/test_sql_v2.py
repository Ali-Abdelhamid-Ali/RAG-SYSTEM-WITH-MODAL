import pytest

from contracts.assistant_v2.models import TupleFilter
from scr.DB.models.assistant_v2 import TupleCatalogRow, WriterSlotRow
from scr.stores.library.sql_v2 import SQLWriterLedger
from scr.stores.library.tuple_schema import RetrievalRefused, tuple_tag
from test.scr.v2_support import World, academic


def test_unknown_send_survives_adapter_restart_and_prevents_purge():
    world = World()
    resource = academic()
    scope = TupleFilter(site=resource.site, owner_pseudonym='owner-a', any_of=[resource])
    try:
        with world.sessions.begin() as session:
            session.add(TupleCatalogRow(site=resource.site, tuple_tag=tuple_tag(resource), resource_json=resource.model_dump(mode='json'), generation=1, catalog_version=1, state='active'))
        ledger = SQLWriterLedger(world.sessions)
        token = ledger.begin_write(scope=scope, generation=1)
        ledger.end_write(token, uncertain=True)
        ledger = SQLWriterLedger(world.sessions)
        fence = ledger.pause(scope=scope, generation=2)
        assert not ledger.drained(fence)
        with pytest.raises(RetrievalRefused, match='writer_not_drained'):
            ledger.mark_purged(fence)
        with pytest.raises(RetrievalRefused, match='writer_tombstoned'):
            ledger.begin_write(scope=scope, generation=1)
        # Only a trusted remote-completion reconciliation may settle unknown.
        with world.sessions.begin() as session:
            session.get(WriterSlotRow, token).state = 'completed'
        assert ledger.drained(fence)
        ledger.mark_purged(fence)
        ledger.resume(fence)
        with pytest.raises(RetrievalRefused, match='writer_tombstoned'):
            SQLWriterLedger(world.sessions).begin_write(scope=scope, generation=2)
    finally:
        world.client.close()
        world.engine.dispose()


def test_read_only_evidence_reports_unknown_producers_and_zero_text_without_inventing_vector_readback():
    from sqlalchemy import event

    from scr.stores.library.sql_v2 import resource_evidence
    world = World()
    resource = academic()
    scope = TupleFilter(site=resource.site, owner_pseudonym='owner-a', any_of=[resource])
    try:
        with world.sessions.begin() as session:
            session.add(TupleCatalogRow(site=resource.site, tuple_tag=tuple_tag(resource), resource_json=resource.model_dump(mode='json'), generation=1, catalog_version=1, state='active'))
        ledger = SQLWriterLedger(world.sessions)
        token = ledger.begin_write(scope=scope, generation=1)
        ledger.end_write(token, uncertain=True)
        fence = ledger.pause(scope=scope, generation=2)
        statements = []
        event.listen(world.engine, 'before_cursor_execute', lambda connection, cursor, statement, parameters, context, executemany: statements.append(statement))
        data = resource_evidence(world.sessions, site=resource.site, resource_id=resource.resource_id)
        assert data['unknown_writers'] == 1 and data['in_flight_writers'] == 0
        assert data['producers_drained'] is False and data['readback_verified'] is False
        assert data['text_count'] == data['encrypted_chunk_count'] == 0
        assert data['vector_count'] is None and data['versions'][0]['fence'] == fence
        assert data['versions'][0]['version_id'] == tuple_tag(resource)
        assert ledger.evidence(scope=scope) == [data]
        assert all(not sql.lstrip().upper().startswith(('UPDATE', 'INSERT', 'DELETE')) for sql in statements)
        with pytest.raises(RetrievalRefused):
            resource_evidence(world.sessions, site='other.test', resource_id=resource.resource_id)
    finally:
        world.client.close()
        world.engine.dispose()
