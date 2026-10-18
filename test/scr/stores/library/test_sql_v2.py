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
