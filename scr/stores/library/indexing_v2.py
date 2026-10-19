"""Permit-independent service indexing under durable producer/writer fences.

Administrative indexing never grants student text access.
"""

from .qdrant_boundary import IndexPoint
from .tuple_schema import RetrievalRefused, check_embedding_pins, chunk_id, chunk_payload, single_scope


class TupleIndexPipeline:
    """Trusted publisher: encrypted text first, then one mediated vector writer."""

    def __init__(self, *, schema, embeddings, text_store, writer):
        self._schema, self._embeddings = schema, embeddings
        self._text, self._writer = text_store, writer
        check_embedding_pins(embeddings, schema)

    def index(self, *, scope, resource, chunks, generation, hybrid=False, heartbeat=None, ttl_ms=None, expires_at_ms=None):
        check_embedding_pins(self._embeddings, self._schema)
        scope = single_scope(scope, resource)
        if sorted(chunks) != list(range(len(chunks))) or not chunks:
            raise RetrievalRefused("chunk_sequence_invalid")
        collection = self._schema.collection(resource.kind, hybrid=hybrid)

        def prepare():
            rows = self._text.seal_batch(resource=resource, chunks=chunks, **({"ttl_ms": ttl_ms} if ttl_ms is not None else {}), **({"expires_at_ms": expires_at_ms} if expires_at_ms is not None else {}))
            texts = {str(index): value.decode("utf-8") for index, value in chunks.items()}
            # Client owns token-sized planning and immutable model/tokenizer pins.
            embeddings = self._embeddings.embed_documents(texts, priority="batch", hybrid=hybrid)
            if set(embeddings) != set(texts):
                raise RetrievalRefused("embedding_count_invalid")
            points = []
            for row in rows:
                embedding = embeddings[str(row.chunk_index)]
                points.append(
                    IndexPoint(
                        id=chunk_id(resource, row.chunk_index),
                        payload=chunk_payload(resource, chunk_index=row.chunk_index, chunk_digest=row.chunk_digest),
                        dense=tuple(embedding.dense) if hybrid else tuple(embedding),
                        sparse_indices=tuple(embedding.sparse_indices) if hybrid else (),
                        sparse_values=tuple(embedding.sparse_values) if hybrid else (),
                    )
                )
            return points

        return self._writer.publish(collection=collection, scope=scope, generation=generation, prepare=prepare, hybrid=hybrid, heartbeat=heartbeat)
