import hashlib
import json
from types import SimpleNamespace

from sqlalchemy import select

from contracts.assistant_v2.models import CatalogVersion, FilePart, UploadComplete
from scr.DB.models.rag_library import RagLibraryJob
from scr.integrations.library_writer import Coordinator
from scr.stores.library.sql_v2 import SQLWriterLedger
from test.scr.v2_support import World, academic, event_for, request


def test_durable_push_stages_only_verified_bytes_and_publishes_after_sandbox(tmp_path):
    world = World()
    try:
        content = b'SYNTHETIC_PDF_INPUT'
        digest = hashlib.sha256(content).hexdigest()
        catalog = CatalogVersion(catalog_id='catalog-a', catalog_version=1, resource=academic(), source_digest=digest,
            byte_length=len(content), page_count=1, upload_id='upload-a', part_count=1, generation=1)
        assert world.exchange_direct(request([event_for(catalog, 'library-admin')], purpose='library-admin')).acks[0].outcome == 'accepted'
        world.library.part(FilePart(site='university.test', upload_id='upload-a', part_no=0, byte_length=len(content),
            digest=digest, catalog_version=1, generation=1), content)
        complete = UploadComplete(catalog_id='catalog-a', catalog_version=1, generation=1, upload_id='upload-a', source_digest=digest)
        assert world.exchange_direct(request([event_for(complete, 'library-admin')], purpose='library-admin')).acks[0].outcome == 'accepted'
        inputs, outputs = tmp_path / 'input', tmp_path / 'output'
        inputs.mkdir(); outputs.mkdir()
        calls = []
        pipeline = SimpleNamespace(index=lambda **kwargs: calls.append(kwargs))
        coordinator = Coordinator(world.sessions, library=world.library, pipeline=pipeline, ledger=SQLWriterLedger(world.sessions),
                                  input_root=inputs, output_root=outputs)
        assert coordinator.run_once()
        source = next(inputs.glob('*.pdf'))
        assert source.read_bytes() == content and calls == []
        assert not coordinator.run_once()
        (outputs / (source.stem + '.json')).write_text(json.dumps({'source_digest': digest, 'chunks': ['synthetic bounded chunk']}))
        assert coordinator.run_once()
        assert calls[0]['scope'].any_of == [academic()] and calls[0]['generation'] == 1
        assert calls[0]['chunks'] == {0: b'synthetic bounded chunk'}
        assert 0 < calls[0]['ttl_ms'] <= 30 * 86400 * 1000
        with world.sessions() as session:
            assert session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == 'v2-catalog')).state == 'complete'
        assert list(inputs.iterdir()) == list(outputs.iterdir()) == []
    finally:
        world.client.close()
        world.engine.dispose()
