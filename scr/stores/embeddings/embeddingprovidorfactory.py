import os

from .EmbeddingInterface import EmbeddingInterface
from .providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from .providers.SentenceTransformerProvider import SentenceTransformerProvider


def create_embedding_provider() -> EmbeddingInterface:
    """Select Modal BGE-M3 by default; local embedding remains a fallback."""
    provider = os.getenv("EMBEDDING_PROVIDER", "modal").strip().lower()
    if provider == "modal":
        return ModalBGEEmbeddingProvider()
    if provider == "local":
        return SentenceTransformerProvider()
    raise ValueError("EMBEDDING_PROVIDER must be 'modal' or 'local'")
