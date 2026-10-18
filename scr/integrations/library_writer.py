"""Durable v2 push ingestion coordinator; only this process owns Qdrant writes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import time
from datetime import timedelta
from functools import partial
from pathlib import Path

from sqlalchemy import delete, or_, select

from contracts.assistant_v2.models import AcademicTuple, PrivateTuple, Tombstone, TombstoneEvent, TupleFilter, VersionPins
from scr.DB.clock import db_now, millis
from scr.DB.database import create_session_factory
from scr.DB.models.assistant_v2 import Dependency, Result
from scr.DB.models.library_v2 import DerivativeText, TombstoneRow, TupleCatalogRow, WriterSlotRow
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob
from scr.exchange.library import LibraryPush
from scr.permits.service import PermitService
from scr.shared.secret_keys import load_keys
from scr.stores.library.indexing_v2 import TupleIndexPipeline
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger, register_texts
from scr.stores.library.tuple_schema import EmbeddingSchema, RetrievalRefused
from scr.stores.library.v2_runtime import build_ports

INPUT = Path('/var/lib/rag-sandbox/input')
OUTPUT = Path('/var/lib/rag-sandbox/output')


class Coordinator:
    def __init__(self, sessions, *, library, pipeline, ledger, input_root=INPUT, output_root=OUTPUT):
        self.sessions, self.library, self.pipeline, self.ledger = sessions, library, pipeline, ledger
        self.input, self.output = input_root, output_root

    def run_once(self):
        # Claim or observe ONE durable intent, with no SQL connection across
        # file parsing, embedding or remote index publication.
        with self.sessions.begin() as session:
            job = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == 'v2-catalog',
                RagLibraryJob.state.in_(['pending', 'extracting'])).order_by(RagLibraryJob.created_at).with_for_update(skip_locked=True).limit(1))
            if job is None:
                return False
            _, catalog = self.library._catalog(session, job.v2_site, job.v2_upload_id)
            identity, fence = job.id, job.lease_fence
            source = self.input / (str(identity) + '.pdf')
            output = self.output / (str(identity) + '.json')
            if job.state == 'pending':
                parts = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == 'v2-part',
                    RagLibraryJob.v2_site == job.v2_site, RagLibraryJob.v2_upload_id == job.v2_upload_id).order_by(RagLibraryJob.v2_part_no)).all()
                if [row.v2_part_no for row in parts] != list(range(catalog.part_count)):
                    raise RetrievalRefused('staged_parts_incomplete')
                session.expunge_all()
                staging = True
            elif output.is_file() and not output.is_symlink():
                job.state, job.lease_fence = 'indexing', fence + 1
                fence += 1
                expiry = millis(job.v2_expires_at)
                staging = False
            else:
                return False
        if staging:
            content = b''.join(self.library.plaintext(part) for part in parts)
            if len(content) != catalog.byte_length or hashlib.sha256(content).hexdigest() != catalog.source_digest:
                raise RetrievalRefused('source_digest_invalid')
            # A deterministic file name and digest make a lost staging response
            # safe to retry. Neither a student nor the parser chooses a path.
            if source.exists():
                if source.is_symlink() or hashlib.sha256(source.read_bytes()).hexdigest() != catalog.source_digest:
                    raise RetrievalRefused('sandbox_input_conflict')
            else:
                with source.open('xb') as stream:
                    os.chmod(source, 0o600)
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
            with self.sessions.begin() as session:
                job = session.get(RagLibraryJob, identity, with_for_update=True)
                self.library._catalog(session, job.v2_site, job.v2_upload_id)
                if job.lease_fence != fence or job.state != 'pending':
                    raise RetrievalRefused('stale_writer_fence')
                job.state = 'extracting'
            return True
        resource = catalog.resource
        scope = TupleFilter(site=resource.site, owner_pseudonym=resource.owner_pseudonym if resource.kind == 'private' else 'service-indexer', any_of=[resource])
        try:
            if output.stat().st_size > 4_194_304:
                raise RetrievalRefused('sandbox_output_limit')
            parsed = json.loads(output.read_bytes())
            if set(parsed) != {'source_digest', 'chunks'} or parsed['source_digest'] != catalog.source_digest or not isinstance(parsed['chunks'], list) or not 1 <= len(parsed['chunks']) <= 1000:
                raise RetrievalRefused('sandbox_manifest_invalid')
            chunks = {index: value.encode('utf-8') for index, value in enumerate(parsed['chunks']) if isinstance(value, str) and 0 < len(value.encode('utf-8')) <= 500}
            if len(chunks) != len(parsed['chunks']):
                raise RetrievalRefused('sandbox_manifest_invalid')
            ttl = expiry - int(time.time() * 1000)
            if ttl <= 0:
                raise RetrievalRefused('source_expired')
            self.pipeline.index(scope=scope, resource=resource, chunks=chunks, generation=catalog.generation, ttl_ms=ttl, expires_at_ms=expiry)
            with self.sessions.begin() as session:
                job = session.get(RagLibraryJob, identity, with_for_update=True)
                self.library._catalog(session, job.v2_site, job.v2_upload_id)
                self.ledger._active(session, scope, catalog.generation)
                if job.lease_fence != fence or job.state != 'indexing':
                    raise RetrievalRefused('stale_writer_fence')
                job.state = 'complete'
        except Exception:  # noqa: BLE001 -- unknown sends are durably fenced by the ledger; never auto-retry
            with self.sessions.begin() as session:
                job = session.get(RagLibraryJob, identity, with_for_update=True)
                if job.lease_fence == fence and job.state == 'indexing':
                    job.state = 'failed'
            raise RetrievalRefused('indexing_refused') from None
        finally:
            source.unlink(missing_ok=True)
            output.unlink(missing_ok=True)
        return True


def reconcile(*, journal, sessions, library, writer):
    """Replay exact append-only native fences before any reader may start."""
    if journal.is_symlink() or journal.stat().st_size > 67_108_864:
        raise RetrievalRefused('journal_unavailable')
    raw = journal.read_bytes()
    for sequence, line in enumerate(raw.splitlines(), 1):
        record = json.loads(line)
        event = TombstoneEvent(event_id='restore-' + str(sequence), idempotency_key='0' * 64,
                              tombstone=Tombstone.model_validate(record['tombstone']))
        if record['sequence'] != sequence or record['resource_ref'] != event.tombstone.resource_id:
            raise RetrievalRefused('journal_sequence_invalid')
        site, deletion = record['site'], event.tombstone
        with sessions.begin() as session:
            existing = session.get(TombstoneRow, (site, deletion.resource_id), with_for_update=True)
            if existing is None or existing.generation < deletion.generation:
                library.event(session, site=site, event=event)
            tuples = [row.resource_json for row in session.scalars(select(TupleCatalogRow).where(TupleCatalogRow.site == site))
                      if row.resource_json.get('resource_id') == deletion.resource_id]
            # Results are derived from ALL dependencies, never citations alone.
            jobs = set(session.scalars(select(Dependency.job_id).where(Dependency.site == site, Dependency.resource_id == deletion.resource_id)))
            for result in session.scalars(select(Result).where(Result.site == site, Result.job_id.in_(jobs))):
                result.ciphertext, result.state = b'', 'refused'
            for job in session.scalars(select(RagChatJob).where(RagChatJob.v2_site == site, RagChatJob.wire_job_id.in_(jobs))):
                job.question, job.envelope_json, job.state = None, None, 'cancelled'
                job.lease_fence += 1
            for part in session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_site == site, RagLibraryJob.v2_resource_id == deletion.resource_id)):
                part.v2_bytes, part.state = None, 'cancelled'
                part.lease_fence += 1
                (INPUT / (str(part.id) + '.pdf')).unlink(missing_ok=True)
                (OUTPUT / (str(part.id) + '.json')).unlink(missing_ok=True)
        if not tuples:
            raise RetrievalRefused('restore_catalog_binding_unavailable')
        for data in tuples:
            resource = (AcademicTuple if data['kind'] == 'academic' else PrivateTuple).model_validate(data)
            scope = TupleFilter(site=site, owner_pseudonym=resource.owner_pseudonym if resource.kind == 'private' else 'service-indexer', any_of=[resource])
            writer.purge(scope=scope, generation=deletion.generation)
    if journal.read_bytes() != raw:
        raise RetrievalRefused('journal_changed_during_replay')
    return {'journal_sha256': hashlib.sha256(raw).hexdigest(), 'sequence': len(raw.splitlines()),
            'reconciled': True, 'writers_drained': True, 'readback_verified': True}


def sweep_library(sessions, writer):
    with sessions() as session:
        now = db_now(session)
        expired = {row.resource_json.get('resource_id') for row in session.scalars(select(DerivativeText).where(DerivativeText.expires_at <= now).limit(100))}
        targets = [(row.resource_json, row.generation if row.state == 'deleting' else row.generation + 1)
                   for row in session.scalars(select(TupleCatalogRow))
                   if row.state == 'deleting' or (row.state == 'active' and row.resource_json.get('resource_id') in expired)]
        files = [str(row.id) for row in session.scalars(select(RagLibraryJob).where(or_(RagLibraryJob.v2_expires_at <= now, RagLibraryJob.state.in_(['cancelled', 'failed']))).limit(100))]
    for data, generation in targets:
        resource = (AcademicTuple if data['kind'] == 'academic' else PrivateTuple).model_validate(data)
        scope = TupleFilter(site=resource.site, owner_pseudonym=resource.owner_pseudonym if resource.kind == 'private' else 'service-indexer', any_of=[resource])
        writer.purge(scope=scope, generation=generation)
    with sessions.begin() as session:
        session.execute(delete(WriterSlotRow).where(WriterSlotRow.state == "completed", WriterSlotRow.created_at <= db_now(session) - timedelta(days=30)))
    for identity in files:
        (INPUT / (identity + '.pdf')).unlink(missing_ok=True)
        (OUTPUT / (identity + '.json')).unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--restore-reconcile', action='store_true')
    parser.add_argument('--journal', type=Path)
    arguments = parser.parse_args()
    sessions = create_session_factory()
    try:
        manifest = json.loads(Path(os.environ['ASSISTANT_PIN_MANIFEST_FILE']).read_bytes())
        pins = VersionPins.model_validate(manifest['pins'])
        ledger = SQLWriterLedger(sessions)
        ports = build_ports(session_factory=sessions, permit_consumer=PermitService(sessions), pins=pins,
            writable=True, register=partial(register_texts, sessions))
        configuration = json.loads(Path(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']).read_bytes())
        schemas = [EmbeddingSchema(**value) for value in configuration['index_schemas']]
        if ports['boundary'].schema not in schemas:
            raise RetrievalRefused('purge_schema_registry_incomplete')
        registered = {schema.collection(kind, hybrid=hybrid) for schema in schemas for kind in ('academic', 'private') for hybrid in (False, True)}
        actual = {name for name in ports['boundary'].collection_names() if name.startswith('assistant_')}
        if not actual.issubset(registered):
            raise RetrievalRefused('purge_schema_registry_incomplete')
        boundaries = [ports['boundary'] if schema == ports['boundary'].schema else ports['boundary'].schema_boundary(schema) for schema in schemas]
        for boundary in boundaries:
            boundary.provision()
            boundary.provision(hybrid=True)
        writer = MediatedWriter(boundary=ports['boundary'], ledger=ledger, derivatives=SQLDerivativePurger(sessions), purge_boundaries=tuple(boundaries))
        library = LibraryPush(sessions, load_keys(os.environ['ASSISTANT_FILES_KEY_FILE']))
        if arguments.restore_reconcile:
            if arguments.journal is None:
                raise RetrievalRefused('journal_required')
            print(json.dumps(reconcile(journal=arguments.journal, sessions=sessions, library=library, writer=writer), sort_keys=True))
            return
        if arguments.journal is not None:
            raise RetrievalRefused('restore_mode_required')
        pipeline = TupleIndexPipeline(schema=ports['boundary'].schema, embeddings=ports['embeddings'], text_store=ports['text_store'], writer=writer)
        coordinator = Coordinator(sessions, library=LibraryPush(sessions, load_keys(os.environ['ASSISTANT_FILES_KEY_FILE'])), pipeline=pipeline, ledger=ledger)
        last_sweep = 0.0
        while True:
            if time.monotonic() - last_sweep >= 60:
                sweep_library(sessions, writer)
                last_sweep = time.monotonic()
            coordinator.run_once()
            time.sleep(.25)
    except Exception:  # noqa: BLE001 -- provider errors never include plaintext or credentials
        raise SystemExit('library_writer_unavailable') from None
    finally:
        sessions.kw['bind'].dispose()


if __name__ == '__main__':
    main()
