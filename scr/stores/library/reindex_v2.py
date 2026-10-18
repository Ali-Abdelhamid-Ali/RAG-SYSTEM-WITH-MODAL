"""Offline old-export -> v2 projection/equivalence tool. Never reads Qdrant.

Export must be handled inside the trusted university migration environment.
Unknown old model/tokenizer provenance requires re-embedding, even at 1024 dims.
No export text is written to disk or printed by this module.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from contracts.assistant_v2.models import ResourceTuple

from .qdrant_boundary import IndexPoint
from .tuple_schema import RetrievalRefused, chunk_id, chunk_payload


@dataclass(frozen=True)
class ReindexBinding:
    old_resource_id: str
    old_version_id: str
    resource: ResourceTuple  # SQL-authoritative binding, never inferred from Qdrant.


def project_export(*, old_payload, vector, binding: ReindexBinding, old_schema, new_schema, chunk_index):
    if old_schema != new_schema:
        raise RetrievalRefused("reembedding_required")
    if old_payload.get("resource_id") != binding.old_resource_id or old_payload.get("version_id") != binding.old_version_id or old_payload.get("chunk_index") != chunk_index:
        raise RetrievalRefused("reindex_binding_mismatch")
    text = old_payload.get("text")
    if not isinstance(text, str) or not text.strip():
        raise RetrievalRefused("reindex_text_invalid")
    raw = text.encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != old_payload.get("text_digest"):
        raise RetrievalRefused("reindex_digest_mismatch")
    point = IndexPoint(chunk_id(binding.resource, chunk_index), chunk_payload(binding.resource, chunk_index=chunk_index, chunk_digest=digest), tuple(new_schema.vector(vector)))
    # Caller seals this transient plaintext through EncryptedTextStore before
    # publishing point through MediatedWriter. Never upsert this export itself.
    return point, raw


def verify_equivalence(*, projected, actual):
    """IDs, complete tuple tags, chunk digests AND vector bytes must match."""
    expected = {p.id: p for p in projected}
    observed = {p.id: p for p in actual}
    if len(expected) != len(projected) or len(observed) != len(actual) or expected != observed:
        raise RetrievalRefused("reindex_equivalence_failed")
    return len(expected)
