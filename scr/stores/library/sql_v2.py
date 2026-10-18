"""Short SQL transactions for tuple publication, durable drain and text metadata."""
from __future__ import annotations

import secrets
from datetime import timedelta

from sqlalchemy import delete, select

from contracts.assistant_v2.models import TupleFilter
from scr.DB.clock import at, db_now
from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow, TombstoneRow, TupleCatalogRow, WriterSlotRow
from scr.DB.models.rag_library import RagLibraryJob

from .tuple_schema import RetrievalRefused, checked_scope, tuple_tag


class SQLWriterLedger:
    def __init__(self, sessions):
        self.sessions = sessions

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
