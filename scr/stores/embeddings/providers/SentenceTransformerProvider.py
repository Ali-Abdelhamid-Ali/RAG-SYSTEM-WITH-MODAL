import os
import threading

from ..EmbeddingInterface import EmbeddingInterface


class SentenceTransformerProvider(EmbeddingInterface):
    """Lazy CPU embedder for Qdrant queries.

    Use the exact model/dimension used while inserting document chunks into the
    Qdrant collection. It is imported lazily so direct MedMo requests do not
    load an embedding model at all.
    """

    def __init__(self, model_name: str | None = None):
        self.model_name = model_name or os.getenv(
            "EMBEDDING_MODEL", "BAAI/bge-m3"
        )
        self._model = None
        self._model_lock = threading.Lock()

    @property
    def model(self):
        with self._model_lock:
            if self._model is None:
                from sentence_transformers import SentenceTransformer

                self._model = SentenceTransformer(self.model_name)
        return self._model

    def embed_query(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("Cannot embed an empty query")
        vector = self.model.encode(text, normalize_embeddings=True)
        return vector.tolist()

    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        from scr.helper import MAX_EMBEDDING_BATCH_SIZE

        return self.model.encode(
            texts, normalize_embeddings=True, batch_size=MAX_EMBEDDING_BATCH_SIZE,
        ).tolist()
