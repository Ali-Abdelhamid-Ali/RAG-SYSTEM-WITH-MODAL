"""Host3 runner composition. Native checkpoints remain the authorization authority."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from urllib.parse import urlsplit

from qdrant_client import QdrantClient

from contracts.assistant_v2.rules import parse_json
from scr.shared.assistant_v2 import stage_hash
from scr.shared.secret_keys import load_keys
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose
from scr.stores.embeddings.gateway_retrieval import GatewayRetrievalClient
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
    def client(role, model_pins):
        backend = os.getenv('RETRIEVAL_RERANK_BACKEND' if role == 'reranker' else 'RETRIEVAL_EMBEDDING_BACKEND', 'local')
        if backend == 'local':
            return LocalRetrievalClient(base_url=endpoint, approved_origin=configuration['approved_origin'], credential=credential, pins=model_pins)
        if backend != 'gateway':
            raise RetrievalRefused('retrieval_backend_invalid')
        if hashlib.sha256(configuration_bytes).hexdigest() != os.getenv('ASSISTANT_RETRIEVAL_MANIFEST_SHA256'):
            raise RetrievalRefused('retrieval_manifest_pin_required')
        gateway = configuration['gateway']
        auth = ServiceAuthSettings.from_keyring_file(
            environment=os.getenv('RAVEN_SERVICE_AUTH_ENVIRONMENT', 'production'),
            authority=urlsplit(gateway['base_url']).netloc,
            keyring_file=os.environ['RETRIEVAL_GATEWAY_KEYRING_FILE'],
            replay_redis_url=os.environ['RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL'])
        if any(key.purpose != ServicePurpose.GATEWAY for key in auth.keys):
            raise RetrievalRefused('retrieval_gateway_keyring_scope_invalid')
        return GatewayRetrievalClient(base_url=gateway['base_url'], approved_origin=gateway['approved_origin'],
            credential=credential, pins=model_pins, auth_settings=auth,
            site=os.environ['RAVEN_CHAT_SITE'], cloud_approval=configuration['cloud'])
    embeddings = client('embedding', embedding)
    reranker = client('reranker', reranking)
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
    relevance = configuration.get('relevance', {})
    if not isinstance(relevance, dict) or not set(relevance).issubset({'min_dense_score', 'min_rerank_score'}):
        raise RetrievalRefused('relevance_threshold_invalid')
    # The canonical manifest parser forbids JSON fractional numbers. Decimal
    # strings keep configuration compatible without loosening wire contracts.
    try:
        relevance = {key: float(value) if isinstance(value, str) else value for key, value in relevance.items()}
    except ValueError:
        raise RetrievalRefused('relevance_threshold_invalid') from None
    retrieval = RunnerRetrieval(boundary=boundary, embeddings=embeddings, reranker=reranker, **relevance)
    retrieval.manifest_sha256 = hashlib.sha256(configuration_bytes).hexdigest()
    return {"retrieval": retrieval, "text_store": store, "boundary": boundary, "embeddings": embeddings}
