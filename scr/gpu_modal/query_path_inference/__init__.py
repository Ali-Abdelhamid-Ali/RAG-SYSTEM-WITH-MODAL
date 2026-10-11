"""Query-only local model interfaces for the co-resident Modal serving path."""

from .config import LoadedEmbeddingContract, QueryPathSettings
from .providers import (
    FlagEmbeddingQueryEmbedder,
    FlagEmbeddingQueryReranker,
    EmbeddingParityReport,
    HybridContractObservation,
    HybridParityReceipt,
    HYBRID_PARITY_PROBE_TEXTS,
    LocalQueryEmbedder,
    LocalQueryReranker,
    QueryEmbedding,
    QueryAdmissionRejected,
    QueryGpuExecutor,
    RerankResult,
    SparseEmbedding,
    build_local_query_providers,
    compare_embedding_vectors,
)

__all__ = [
    "FlagEmbeddingQueryEmbedder",
    "FlagEmbeddingQueryReranker",
    "EmbeddingParityReport",
    "HybridContractObservation",
    "HybridParityReceipt",
    "HYBRID_PARITY_PROBE_TEXTS",
    "LoadedEmbeddingContract",
    "LocalQueryEmbedder",
    "LocalQueryReranker",
    "QueryEmbedding",
    "QueryAdmissionRejected",
    "QueryGpuExecutor",
    "QueryPathSettings",
    "RerankResult",
    "SparseEmbedding",
    "build_local_query_providers",
    "compare_embedding_vectors",
]
