"""Durable drain/purge coordination; SQL and Qdrant are NOT one transaction."""

from __future__ import annotations

from typing import Protocol

from contracts.assistant_v2.models import TupleFilter

from .qdrant_boundary import IndexPoint, QdrantBoundary
from .tuple_schema import RetrievalRefused, checked_scope


class WriterLedger(Protocol):
    """WP3 SQL adapter. Every method commits/releases connections before return.

    begin_write atomically checks generation/tombstone and reserves an in-flight
    slot, serializing against pause. check_write checks the CURRENT tombstone.
    pause commits a monotonic tombstone before checking drain. No lease expiry
    alone proves drain. Uncertain network writes keep a durable unknown slot
    until reconciliation proves remote completion. Resume never removes a
    tombstone or admits the deleted generation (including after restart).
    """

    def begin_write(self, *, scope: TupleFilter, generation: int) -> str: ...
    def check_write(self, token: str) -> None: ...
    def end_write(self, token: str, *, uncertain: bool) -> None: ...
    def pause(self, *, scope: TupleFilter, generation: int) -> str: ...
    def drained(self, fence: str) -> bool: ...
    def check_fence(self, fence: str) -> None: ...
    def mark_purged(self, fence: str) -> None: ...
    def resume(self, fence: str) -> None: ...
    def evidence(self, *, scope: TupleFilter) -> list[dict]: ...


class DerivativePurger(Protocol):
    def purge(self, *, scope: TupleFilter) -> None:
        """Idempotently erase SQL chunks and dependent caches; tombstones survive."""
        ...


class MediatedWriter:
    def __init__(self, *, boundary: QdrantBoundary, ledger: WriterLedger, derivatives: DerivativePurger, purge_boundaries: tuple[QdrantBoundary, ...] | None = None):
        self._boundary, self._ledger, self._derivatives = boundary, ledger, derivatives
        # Composition supplies every registered schema, including old versions.
        self._purge_boundaries = purge_boundaries or (boundary,)
        if boundary not in self._purge_boundaries:
            raise RetrievalRefused("purge_schema_registry_incomplete")

    def publish(self, *, collection: str, scope: TupleFilter, generation: int, points: list[IndexPoint] | None = None, prepare=None, hybrid=False, heartbeat=None):
        scope = checked_scope(scope)
        if (points is None) == (prepare is None) or type(generation) is not int or generation < 1:
            raise RetrievalRefused("write_batch_invalid")
        token = self._ledger.begin_write(scope=scope, generation=generation)
        uncertain = False
        try:
            if prepare is not None:
                # Track the producer BEFORE encrypted chunks can be inserted.
                # A concurrent purge waits for this slot and then erases them;
                # a producer arriving after purge cannot recreate ciphertext.
                self._ledger.check_write(token)
                points = prepare()
            if not points or len({p.id for p in points}) != len(points):
                raise RetrievalRefused("write_batch_invalid")
            for offset in range(0, len(points), 64):
                if heartbeat:
                    heartbeat()  # SQL fencing retained, never a distributed transaction.
                self._ledger.check_write(token)  # Immediately before EVERY upsert.
                uncertain = True
                self._boundary.upsert_readback(collection=collection, scope=scope, points=points[offset : offset + 64], hybrid=hybrid)
                uncertain = False  # wait=true and exact readback completed.
                self._ledger.check_write(token)  # No ready publication after revoke.
            return tuple(points)
        finally:
            self._ledger.end_write(token, uncertain=uncertain)

    def purge(self, *, scope: TupleFilter, generation: int):
        scope = checked_scope(scope)
        fence = self._ledger.pause(scope=scope, generation=generation)
        if not self._ledger.drained(fence):
            raise RetrievalRefused("writer_not_drained")
        # Pause covers all physical profiles of this schema, not just the
        # profile the last successful indexing attempt happened to select.
        for boundary in self._purge_boundaries:
            for hybrid in (False, True):
                for kind in ("academic", "private"):
                    resources = [t for t in scope.any_of if t.kind == kind]
                    if not resources:
                        continue
                    subset = TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=resources)
                    collection = boundary.schema.collection(kind, hybrid=hybrid)
                    self._ledger.check_fence(fence)
                    boundary.delete(collection=collection, scope=subset, hybrid=hybrid)
                    if boundary.count(collection=collection, scope=subset, hybrid=hybrid) != 0:
                        raise RetrievalRefused("purge_readback_failed")
        self._derivatives.purge(scope=scope)
        self._ledger.check_fence(fence)
        self._ledger.mark_purged(fence)
        self._ledger.resume(fence)  # Deleted generation stays tombstoned.

    def evidence(self, *, scope: TupleFilter):
        """Observe every registered vector schema and SQL fence without writes."""
        scope = checked_scope(scope)
        before = self._ledger.evidence(scope=scope)
        if not before:
            raise RetrievalRefused('catalog_binding_unavailable')
        resources = [version['resource'] for item in before for version in item['versions']]
        complete_scope = TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=resources) if resources else None
        count = 0
        absences = {}
        for item in before:
            if item.get('binding_absent') is not True:
                continue
            requested = next(resource for resource in scope.any_of if resource.resource_id == item['resource_id'])
            subset = TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=[requested])
            collections = {}
            for boundary in self._purge_boundaries:
                for hybrid in (False, True):
                    for kind in ('academic', 'private'):
                        collection = boundary.schema.collection(kind, hybrid=hybrid)
                        collections[collection] = boundary.absence_count(collection=collection, scope=subset, hybrid=hybrid)
            if any(value != 0 for value in collections.values()):
                raise RetrievalRefused('catalog_absence_not_verified')
            absences[item['resource_id']] = {**item['absence_counts'], 'vector_counts': collections}
        for boundary in self._purge_boundaries:
            for hybrid in (False, True):
                for kind in ('academic', 'private'):
                    subset = [resource for resource in complete_scope.any_of if resource.kind == kind] if complete_scope else []
                    if subset:
                        count += boundary.count(collection=boundary.schema.collection(kind, hybrid=hybrid),
                            scope=TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=subset), hybrid=hybrid)
        after = self._ledger.evidence(scope=scope)
        if before != after:
            raise RetrievalRefused('evidence_snapshot_changed')
        after = [{**item, 'absence_verified': True, 'absence_evidence': absences[item['resource_id']]}
                 if item.get('binding_absent') is True else item for item in after]
        return {'resources': after, 'vector_count': count,
                'readback_verified': count == 0 and all(item.get('absence_verified') is True
                    or item['writer_fenced'] and item['producers_drained'] for item in after)}
