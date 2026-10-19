from abc import ABC, abstractmethod


class EmbeddingInterface(ABC):
    @abstractmethod
    def embed_query(self, text: str) -> list[float]:
        """Create a vector only for a Qdrant query."""
        raise NotImplementedError

    @abstractmethod
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Create vectors for normalized document chunks."""
        raise NotImplementedError
