"""Host3 runner composition. Native checkpoints remain the authorization authority."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path

from qdrant_client import QdrantClient

from contracts.assistant_v2.rules import parse_json
from scr.shared.assistant_v2 import stage_hash
from scr.shared.secret_keys import load_keys
from scr.stores.embeddings.local_retrieval import LocalPins, LocalRetrievalClient

from .encrypted_text import EncryptedTextStore, SQLChunkRepository
from .qdrant_boundary import QdrantBoundary
from .retrieval_v2 import RunnerRetrieval
from .tuple_schema import EmbeddingSchema, RetrievalRefused


def build_ports(*, session_factory, permit_consumer, pins, writable=False, register=None):
    """Explicit operator pins and isolated credentials; no downloads/fallbacks."""
    configuration_bytes = Path(os.environ["ASSISTANT_RETRIEVAL_MANIFEST_FILE"]).read_bytes()
    configuration = parse_json(configuration_bytes)
    embedding = LocalPins(**configuration["embedding"])
    reranking = LocalPins(**configuration["reranker"])
    if embedding.model_digest != pins.embedding_digest or reranking.model_digest != pins.reranker_digest:
        raise RetrievalRefused("retrieval_pin_mismatch")
    endpoint = os.environ["RETRIEVAL_BASE_URL"]
    credential = Path(os.environ["RETRIEVAL_TOKEN_FILE"]).read_text().strip()
    embeddings = LocalRetrievalClient(base_url=endpoint, approved_origin=configuration["approved_origin"], credential=credential, pins=embedding)
    reranker = LocalRetrievalClient(base_url=endpoint, approved_origin=configuration["approved_origin"], credential=credential, pins=reranking)
    qdrant_key = Path(os.environ["RAVEN_LIBRARY_QDRANT_API_KEY_FILE"]).read_text().strip()
    boundary = QdrantBoundary(client=QdrantClient(url=os.environ["RAVEN_LIBRARY_QDRANT_URL"], api_key=qdrant_key),
                              schema=EmbeddingSchema(embedding.model_digest, embedding.tokenizer_digest, embedding.normalization, embedding.dimension), writable=writable)
    # The key file format is shared, but this mount contains chunk-purpose keys
    # only; vault/result and file-part keys are never accepted as a fallback.
    lookup = load_keys(os.environ["ASSISTANT_TEXT_KEY_FILE"])
    site = os.environ["RAVEN_CHAT_SITE"]
    key_id, _key = lookup(site)
    engine = session_factory.kw["bind"]
    store = EncryptedTextStore(repository=SQLChunkRepository(engine.begin), keys=lookup.decrypt_keys(site), active_key_id=key_id,
        permits=permit_consumer, permit_digest=lambda manifest: stage_hash(manifest.binding, "text-rerank", manifest.pins.policy_version, manifest.dependencies), register=register)
    retrieval = RunnerRetrieval(boundary=boundary, embeddings=embeddings, reranker=reranker)
    retrieval.manifest_sha256 = hashlib.sha256(configuration_bytes).hexdigest()
    return {"retrieval": retrieval, "text_store": store, "boundary": boundary, "embeddings": embeddings}
