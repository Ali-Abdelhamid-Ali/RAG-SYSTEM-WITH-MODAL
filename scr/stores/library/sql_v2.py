"""Short SQL transactions for tuple publication, durable drain and text metadata."""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import delete, select

from contracts.assistant_v2.models import AcademicTuple, PrivateTuple, TupleFilter
from scr.DB.clock import at, db_now
from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow, TombstoneRow, TupleCatalogRow, WriterSlotRow
from scr.DB.models.rag_library import RagLibraryJob

from .tuple_schema import RetrievalRefused, checked_scope, tuple_tag


class SQLWriterLedger:
    def __init__(self, sessions):
        self.sessions = sessions

    def evidence(self, *, scope):
        scope = checked_scope(scope)
        return [resource_evidence(self.sessions, site=scope.site, resource_id=resource_id,
                    absent_resources=[resource for resource in scope.any_of if resource.resource_id == resource_id])
                for resource_id in sorted({resource.resource_id for resource in scope.any_of})]

    @staticmethod
    def _rows(session, scope):
        result = []
        for resource in sorted(scope.any_of, key=tuple_tag):
            row = session.get(TupleCatalogRow, (scope.site, tuple_tag(resource)), with_for_update=True)
            if row is None or row.resource_json != resource.model_dump(mode='json'):
                raise RetrievalRefused('catalog_binding_unavailable')
            result.append(row)
        return result

    def _active(self, session, scope, generation):
        rows = self._rows(session, scope)
        for resource, row in zip(sorted(scope.any_of, key=tuple_tag), rows, strict=True):
            tombstone = session.get(TombstoneRow, (scope.site, resource.resource_id), with_for_update=True)
            if row.state != 'active' or row.generation != generation or (tombstone and tombstone.generation >= generation):
                raise RetrievalRefused('writer_tombstoned')
        return rows

    def begin_write(self, *, scope, generation):
        scope = checked_scope(scope)
        token = secrets.token_hex(32)
        with self.sessions.begin() as session:
            self._active(session, scope, generation)
            session.add(WriterSlotRow(token=token, site=scope.site, scope_json=scope.model_dump(mode='json'),
                generation=generation, state='in-flight', created_at=db_now(session)))
        return token

    def check_write(self, token):
        with self.sessions.begin() as session:
            slot = session.get(WriterSlotRow, token, with_for_update=True)
            if slot is None or slot.state != 'in-flight':
                raise RetrievalRefused('writer_slot_unavailable')
            self._active(session, TupleFilter.model_validate(slot.scope_json), slot.generation)

    def end_write(self, token, *, uncertain):
        with self.sessions.begin() as session:
            slot = session.get(WriterSlotRow, token, with_for_update=True)
            if slot is None:
                raise RetrievalRefused('writer_slot_unavailable')
            slot.state = 'unknown' if uncertain else 'completed'

    def pause(self, *, scope, generation):
        scope = checked_scope(scope)
        fence = secrets.token_hex(32)
        with self.sessions.begin() as session:
            for row in self._rows(session, scope):
                if row.generation > generation:
                    raise RetrievalRefused('stale_deletion_generation')
                row.state, row.fence = 'deleting', fence
                row.generation = generation
        return fence

    @staticmethod
    def _fenced(session, fence):
        rows = session.scalars(select(TupleCatalogRow).where(TupleCatalogRow.fence == fence).with_for_update()).all()
        if not rows or any(row.state not in {'deleting', 'purged'} for row in rows):
            raise RetrievalRefused('writer_fence_unavailable')
        return rows

    def drained(self, fence):
        with self.sessions.begin() as session:
            rows = self._fenced(session, fence)
            tags = {(row.site, row.tuple_tag) for row in rows}
            slots = session.scalars(select(WriterSlotRow).where(WriterSlotRow.state.in_(['in-flight', 'unknown']))).all()
            # Unknown sends never become drained merely because a lease expired.
            return not any((slot.site, tuple_tag(resource)) in tags for slot in slots
                           for resource in TupleFilter.model_validate(slot.scope_json).any_of)

    def check_fence(self, fence):
        with self.sessions.begin() as session:
            self._fenced(session, fence)
        if not self.drained(fence):
            raise RetrievalRefused('writer_not_drained')

    def mark_purged(self, fence):
        self.check_fence(fence)
        with self.sessions.begin() as session:
            for row in self._fenced(session, fence):
                row.state = 'purged'
                session.flush()
                resource_id = row.resource_json['resource_id']
                tombstone = session.get(TombstoneRow, (row.site, resource_id), with_for_update=True)
                siblings = [entry for entry in session.scalars(select(TupleCatalogRow).where(TupleCatalogRow.site == row.site))
                            if entry.resource_json.get('resource_id') == resource_id]
                if tombstone and all(entry.state == 'purged' for entry in siblings):
                    tombstone.state = 'purged'
                    tombstone.drained_at = tombstone.purged_at = db_now(session)

    def resume(self, fence):
        with self.sessions.begin() as session:
            if any(row.state != 'purged' for row in self._fenced(session, fence)):
                raise RetrievalRefused('purge_incomplete')
            # Preserve the purged generation and fence indefinitely.


class SQLDerivativePurger:
    def __init__(self, sessions, *, caches=()):
        self.sessions, self.caches = sessions, caches

    def purge(self, *, scope):
        scope = checked_scope(scope)
        tags = {tuple_tag(resource) for resource in scope.any_of}
        with self.sessions.begin() as session:
            session.execute(delete(EncryptedChunkRow).where(EncryptedChunkRow.tenant == scope.site, EncryptedChunkRow.tuple_tag.in_(tags)))
            for row in session.scalars(select(DerivativeText).where(DerivativeText.site == scope.site).with_for_update()):
                if row.resource_json in [resource.model_dump(mode='json') for resource in scope.any_of]:
                    session.delete(row)
            resource_ids = {resource.resource_id for resource in scope.any_of}
            for part in session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_site == scope.site, RagLibraryJob.v2_resource_id.in_(resource_ids)).with_for_update()):
                part.v2_bytes, part.v2_nonce, part.v2_key_id = None, None, None
                part.state = 'cancelled'
                part.lease_fence += 1
        for cache in self.caches:
            cache.clear()


def register_texts(sessions, *, resource, rows):
    """Register immutable encrypted text metadata under an active writer fence."""
    with sessions.begin() as session:
        catalog = session.get(TupleCatalogRow, (resource.site, tuple_tag(resource)), with_for_update=True)
        tombstone = session.get(TombstoneRow, (resource.site, resource.resource_id), with_for_update=True)
        if catalog is None or catalog.state != 'active' or (tombstone and tombstone.generation >= catalog.generation):
            raise RetrievalRefused('writer_tombstoned')
        for row in rows:
            prior = session.get(DerivativeText, (resource.site, row.chunk_id, resource.resource_version))
            if prior:
                if prior.digest != row.chunk_digest or prior.resource_json != resource.model_dump(mode='json'):
                    raise RetrievalRefused('immutable_chunk_conflict')
                continue
            now = db_now(session)
            if at(row.expires_at_ms) > now + timedelta(days=30):
                raise RetrievalRefused('chunk_retention_invalid')
            session.add(DerivativeText(site=resource.site, dependency_id=row.chunk_id, version=resource.resource_version,
                resource_json=resource.model_dump(mode='json'), digest=row.chunk_digest, generation=catalog.generation,
                key_id=row.key_id, nonce=row.nonce, ciphertext=row.ciphertext, state='active',
                created_at=at(row.created_at_ms), expires_at=at(row.expires_at_ms)))


def resource_evidence(sessions, *, site, resource_id, absent_resources=()):
    """Bounded read-only drain/tombstone counters; SQL never invents vector counts.

    Tuple catalog active != index-ready. A separate writer readback is required
    to claim vector_count=0. Unknown producer slots always prevent drain proof.
    """
    from sqlalchemy import func  # noqa: PLC0415 -- SQL projection only
    with sessions() as session:
        tuples = session.scalars(select(TupleCatalogRow).where(TupleCatalogRow.site == site).limit(1001)).all()
        slots = session.scalars(select(WriterSlotRow).where(WriterSlotRow.site == site,
            WriterSlotRow.state.in_(['in-flight', 'unknown'])).limit(1001)).all()
        jobs = session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_site == site,
            RagLibraryJob.v2_resource_id == resource_id, RagLibraryJob.kind == 'v2-catalog').limit(101)).all()
        texts = session.scalars(select(DerivativeText.resource_json).where(DerivativeText.site == site).limit(10001)).all()
        if len(tuples) > 1000 or len(slots) > 1000 or len(jobs) > 100 or len(texts) > 10000:
            raise RetrievalRefused('evidence_limit')
        relevant = [row for row in tuples if row.resource_json['resource_id'] == resource_id]
        if not relevant:
            if not absent_resources or any(resource.site != site or resource.resource_id != resource_id for resource in absent_resources):
                raise RetrievalRefused('catalog_binding_unavailable')
            # A missing binding is NOT a purge receipt. Count every resource
            # job/version and producer, including orphaned rows, before the
            # mediated writer independently checks all vector collections.
            jobs_count = session.scalar(select(func.count()).select_from(RagLibraryJob).where(
                RagLibraryJob.v2_site == site, RagLibraryJob.v2_resource_id == resource_id))
            active = [slot for slot in slots if any(resource.resource_id == resource_id
                for resource in checked_scope(TupleFilter.model_validate(slot.scope_json)).any_of)]
            tags = {tuple_tag(resource) for resource in absent_resources}
            known_tags = {row.tuple_tag for row in tuples}
            # Chunk rows carry only a tuple hash. An orphan hash cannot be
            # attributed safely, so any orphan for this tenant blocks absence.
            chunk_count = session.scalar(select(func.count()).select_from(EncryptedChunkRow).where(
                EncryptedChunkRow.tenant == site,
                (EncryptedChunkRow.tuple_tag.in_(tags)) | (~EncryptedChunkRow.tuple_tag.in_(known_tags))))
            counts = {'catalog_count': 0, 'job_count': jobs_count,
                'text_count': sum(resource.get('resource_id') == resource_id for resource in texts),
                'encrypted_chunk_count': chunk_count,
                'in_flight_writers': sum(slot.state == 'in-flight' for slot in active),
                'unknown_writers': sum(slot.state == 'unknown' for slot in active)}
            if any(type(count) is not int or count != 0 for count in counts.values()):
                raise RetrievalRefused('catalog_absence_not_verified')
            return {'content_free': True, 'site': site, 'resource_id': resource_id,
                'versions': [], 'index_jobs': [], 'state': 'absent', 'binding_absent': True,
                'absence_counts': counts, 'writer_fenced': False, 'producers_drained': True,
                'text_count': 0, 'encrypted_chunk_count': 0, 'vector_count': None, 'readback_verified': False}
        try:
            resources = [(AcademicTuple if row.resource_json.get('kind') == 'academic' else PrivateTuple)
                         .model_validate(row.resource_json).model_dump(mode='json') for row in relevant]
        except ValueError:
            raise RetrievalRefused('catalog_binding_unavailable') from None
        active = [slot for slot in slots if any(resource in resources for resource in slot.scope_json['any_of'])]
        tombstone = session.get(TombstoneRow, (site, resource_id))
        tags = [row.tuple_tag for row in relevant]
        chunk_count = session.scalar(select(func.count()).select_from(EncryptedChunkRow).where(
            EncryptedChunkRow.tenant == site, EncryptedChunkRow.tuple_tag.in_(tags)))
        return {'content_free': True, 'site': site, 'resource_id': resource_id,
            'versions': [{'resource': resource, 'version_id': row.tuple_tag,
                'generation': row.generation, 'catalog_version': row.catalog_version, 'state': row.state, 'fence': row.fence}
                for row, resource in zip(relevant, resources, strict=True)],
            'index_jobs': [{'job_id': str(row.id), 'upload_id': row.v2_upload_id, 'state': row.state,
                'version_id': next((entry.tuple_tag for entry in relevant if entry.resource_json == (row.v2_catalog_json or {}).get('resource')), None),
                'pdf_sha256': (row.v2_catalog_json or {}).get('source_digest'), 'generation': row.v2_generation} for row in jobs],
            'state': tombstone.state if tombstone else 'active',
            'tombstone': {key: getattr(tombstone, key) for key in ('generation', 'catalog_version', 'journal_digest')} if tombstone else None,
            'writer_fenced': bool(tombstone and all(row.state in {'deleting', 'purged'} and row.generation >= tombstone.generation for row in relevant)),
            'in_flight_writers': sum(slot.state == 'in-flight' for slot in active),
            'unknown_writers': sum(slot.state == 'unknown' for slot in active),
            'producers_drained': not active,
            'text_count': sum(resource in resources for resource in texts), 'encrypted_chunk_count': chunk_count,
            'vector_count': None, 'readback_verified': False}
