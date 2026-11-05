"""Explicit semantic ingestion using the signed BGE service and a pinned tokenizer.

Only newly extracted versions use this graph. Retained manifests are replayed
unchanged by LibraryIndexPipeline. No local model weights are loaded here.
"""
from dataclasses import dataclass
from hashlib import sha256
import os
import math
from pathlib import Path
import re

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION
from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
from scr.stores.documents.semantic_chunker import (
    DEFAULT_MIN_TOKENS_MODE,
    MAX_SEMANTIC_EMBEDDING_BATCH_TEXTS,
    MAX_SEMANTIC_EMBEDDING_TOKENS_PER_TEXT,
    SemanticChunkPolicy,
    SemanticDocumentChunker,
)
from scr.stores.embeddings.batching import EmbeddingItem, plan_embedding_batches
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.library.semantic_checkpoint import SemanticCheckpoint


class _SemanticEmbeddingAdapter:
    """Expose the worker pacer's post-wait deadline guard to LangChain batches."""

    def __init__(self, provider, timeout_seconds, token_count=None, checkpoint=None):
        self._provider, self._timeout_seconds = provider, timeout_seconds
        self._token_count = token_count
        self._checkpoint = checkpoint

    def __call__(self, texts):
        return self.embed_with_dispatch_guard(texts, before_dispatch=lambda: None)

    def embed_with_dispatch_guard(self, texts, *, before_dispatch):

        if self._token_count is None:
            batches = ModalBGEHybridEmbeddingProvider.plan_batches(texts, timeout_seconds=self._timeout_seconds)
        else:
            count = self._token_count
            class PinnedCounter:
                def count(self, value):
                    return count(value)
            plan = plan_embedding_batches(
                [EmbeddingItem(str(i), value) for i, value in enumerate(texts)],
                ceilings=ModalBGEHybridEmbeddingProvider.batch_ceilings(timeout_seconds=self._timeout_seconds),
                body_bytes=ModalBGEHybridEmbeddingProvider.request_body_size,
                counter=PinnedCounter(),
            )
            batches = [[item.text for item in batch] for batch in plan]
        guarded = getattr(self._provider, 'embed_texts_with_dispatch_guard', None)
        result = []
        for batch in batches:
            cached = self._checkpoint.read(batch) if self._checkpoint else None
            if cached is not None:
                before_dispatch()
                result.extend(cached)
                continue
            if callable(guarded):
                rows = guarded(batch, timeout_seconds=self._timeout_seconds, before_dispatch=before_dispatch)
            else:
                before_dispatch()
                rows = self._provider.embed_texts(batch, timeout_seconds=self._timeout_seconds)
            if len(rows) != len(batch):
                raise ValueError("semantic embedding count mismatch")
            values = [list(row.dense) for row in rows]
            if self._checkpoint:
                self._checkpoint.write(batch, values)
            result.extend(values)
        return result


@dataclass(frozen=True)
class LibrarySemanticIngestionSettings:
    """The frozen semantic-chunking configuration for one process.

    Reading the environment is confined to :meth:`from_environment`, which a
    process calls once at its entry point.  This module's graph builder then
    only validates and uses the values it was handed, so a domain module no
    longer reaches for ``os.getenv`` mid-ingestion and two chunking graphs in
    the same process cannot silently disagree.  Values are captured raw and
    validated in ``build_library_ingestion_graph`` so that the existing
    failure order and messages are unchanged.
    """

    chunking_mode: str
    tokenizer_revision: str
    tokenizer_sha256: str
    tokenizer_path: str | None
    legacy_distance_configured: bool
    document_timeout_seconds: str
    min_tokens: str
    max_tokens: str
    breakpoint_threshold_type: str
    breakpoint_threshold_amount: str
    buffer_size: str
    max_units: str = "10000"
    max_characters: str = "4000000"
    checkpoint_root: str | None = None
    #: ``RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE``: ``merge`` (default since F9,
    #: 2026-11-05: a short document is one chunk and a group under
    #: ``min_tokens`` joins its neighbour) or ``advisory`` (the old split).
    min_tokens_mode: str = DEFAULT_MIN_TOKENS_MODE

    @classmethod
    def from_environment(cls) -> "LibrarySemanticIngestionSettings":
        return cls(
            chunking_mode=os.getenv("RAVEN_LIBRARY_CHUNKING_MODE", "legacy").strip().lower(),
            tokenizer_revision=os.getenv("RAVEN_LIBRARY_SEMANTIC_TOKENIZER_REVISION", ""),
            tokenizer_sha256=os.getenv("RAVEN_LIBRARY_SEMANTIC_TOKENIZER_SHA256", ""),
            tokenizer_path=os.environ.get("RAVEN_LIBRARY_SEMANTIC_TOKENIZER_PATH"),
            legacy_distance_configured="RAVEN_LIBRARY_SEMANTIC_DISTANCE" in os.environ,
            document_timeout_seconds=os.getenv("RAVEN_LIBRARY_SEMANTIC_DOCUMENT_TIMEOUT_SECONDS", "600"),
            min_tokens=os.getenv("RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS", "64"),
            max_tokens=os.getenv("RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS", "256"),
            breakpoint_threshold_type=os.getenv("RAVEN_LIBRARY_SEMANTIC_BREAKPOINT_TYPE", "percentile"),
            breakpoint_threshold_amount=os.getenv("RAVEN_LIBRARY_SEMANTIC_BREAKPOINT_AMOUNT", "95"),
            buffer_size=os.getenv("RAVEN_LIBRARY_SEMANTIC_BUFFER_SIZE", "1"),
            max_units=os.getenv("RAVEN_LIBRARY_SEMANTIC_MAX_UNITS", "10000"),
            max_characters=os.getenv("RAVEN_LIBRARY_SEMANTIC_MAX_CHARACTERS", "4000000"),
            checkpoint_root=os.getenv("RAVEN_LIBRARY_SEMANTIC_CHECKPOINT_ROOT"),
            min_tokens_mode=os.getenv("RAVEN_LIBRARY_SEMANTIC_MIN_TOKENS_MODE", DEFAULT_MIN_TOKENS_MODE).strip().lower(),
        )


def build_library_ingestion_graph(*, hybrid_embedder, embedding_timeout_seconds=60, settings=None):
    """Build the ingestion graph from one frozen settings object.

    ``settings`` is the process-owned
    :class:`LibrarySemanticIngestionSettings`.  It defaults to a fresh read of
    the environment only so that a caller which has no settings object yet
    keeps working; the worker builds one at its entry point and passes it in.
    """

    if settings is None:
        settings = LibrarySemanticIngestionSettings.from_environment()
    mode = settings.chunking_mode
    if mode == "legacy":
        return build_document_ingestion_graph()
    if mode != "semantic":
        raise ValueError("library chunking mode must be legacy or semantic")
    if hybrid_embedder is None:
        raise ValueError("semantic ingestion requires the signed hybrid embedding provider")
    revision = settings.tokenizer_revision
    expected = settings.tokenizer_sha256
    if revision != MODEL_REVISION or re.fullmatch(r"[0-9a-f]{64}", expected) is None:
        raise ValueError("semantic ingestion requires a pinned matching BGE tokenizer")
    try:
        if settings.tokenizer_path is None:
            raise KeyError("RAVEN_LIBRARY_SEMANTIC_TOKENIZER_PATH")
        path = Path(settings.tokenizer_path)
        if path.stat().st_size > 64 * 1024 * 1024:
            raise ValueError("semantic tokenizer is too large")
        raw = path.read_bytes()
    except (OSError, KeyError):
        raise ValueError("semantic tokenizer is unavailable") from None
    if sha256(raw).hexdigest() != expected:
        raise ValueError("semantic tokenizer hash mismatch")
    from tokenizers import Tokenizer
    tokenizer = Tokenizer.from_str(raw.decode("utf-8"))
    # A saved tokenizer's truncation would make over-budget text look short.
    tokenizer.no_truncation()
    tokenizer.no_padding()
    if settings.legacy_distance_configured:
        raise ValueError("RAVEN_LIBRARY_SEMANTIC_DISTANCE is incompatible with LangChain semantic chunking")
    try:
        document_timeout = float(settings.document_timeout_seconds)
    except (TypeError, ValueError, OverflowError) as error:
        raise ValueError('invalid semantic document timeout') from error
    if not math.isfinite(document_timeout) or not 0 < document_timeout <= 7200:
        raise ValueError('semantic document timeout must be positive and at most 7200 seconds')
    policy = SemanticChunkPolicy(
        min_tokens=int(settings.min_tokens),
        min_tokens_mode=settings.min_tokens_mode,
        max_tokens=int(settings.max_tokens),
        breakpoint_threshold_type=settings.breakpoint_threshold_type,
        breakpoint_threshold_amount=float(settings.breakpoint_threshold_amount),
        buffer_size=int(settings.buffer_size),
        # Both of these are the declared ceilings for the signed hybrid
        # transport this graph actually embeds through, re-exported by the
        # chunker from ``scr.stores.embeddings.batching``.  They were
        # hardcoded here as 8 and 8192 against a service that accepts 16
        # inputs per request, which doubled this profile's gateway calls and
        # its ledger units per document.  No batch number is declared here.
        batch_size=MAX_SEMANTIC_EMBEDDING_BATCH_TEXTS,
        embedding_max_tokens=MAX_SEMANTIC_EMBEDDING_TOKENS_PER_TEXT,
        timeout_seconds=document_timeout,
        max_units=int(settings.max_units),
        max_characters=int(settings.max_characters),
    )
    checkpoint = SemanticCheckpoint(settings.checkpoint_root, f'{MODEL_REVISION}:{expected}:dense-window-v1')
    return build_document_ingestion_graph(
        chunker=SemanticDocumentChunker(
            embed=_SemanticEmbeddingAdapter(hybrid_embedder, embedding_timeout_seconds,
                token_count=lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids), checkpoint=checkpoint),
            token_count=lambda text: len(tokenizer.encode(text, add_special_tokens=False).ids),
            embedding_revision=MODEL_REVISION, tokenizer_revision=revision, policy=policy,
        ),
        # A semantic document's graph deadline must match its validated split
        # deadline. The legacy graph default remains unchanged for nonsemantic
        # ingestion.
        processing_timeout_seconds=document_timeout,
    )
