"""Modal GPU service for original (non-quantized) BGE-M3 embeddings."""

import os

import modal

from ....gpu_modal.GPU import gpu_function
from ..EmbeddingInterface import EmbeddingInterface

app = modal.App("bge-m3-embedding")

image = modal.Image.debian_slim(python_version="3.11").pip_install(
    "FlagEmbedding>=1.3",
    "torch>=2.5,<2.15",
)

rag_volume = modal.Volume.from_name("rag-models", create_if_missing=True)
MODEL_PATH = "/models/source/bge-m3"


@gpu_function(
    app,
    preset="dev",
    cls=True,
    image=image,
    volumes={"/models": rag_volume},
)
class BGEM3ModalProvider(EmbeddingInterface):
    """Runs BAAI/bge-m3 on Modal and returns dense 1024-dimension vectors."""

    @modal.enter()
    def load(self):
        from FlagEmbedding import BGEM3FlagModel

        if not os.path.exists(MODEL_PATH):
            raise RuntimeError(
                f"BGE-M3 is missing at {MODEL_PATH}. "
                "Run scr.gpu_modal.bge_m3_embedding_inference.prepare first."
            )
        self.model = BGEM3FlagModel(MODEL_PATH, use_fp16=True)
        self.max_length = int(os.getenv("BGE_MAX_LENGTH", "8192"))

    def _encode(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        result = self.model.encode(
            texts,
            batch_size=min(len(texts), 12),
            max_length=self.max_length,
        )
        return result["dense_vecs"].tolist()

    @modal.method()
    def embed_query(self, text: str) -> list[float]:
        if not text.strip():
            raise ValueError("Cannot embed an empty query")
        return self._encode([text])[0]

    @modal.method()
    def embed_texts(self, texts: list[str]) -> list[list[float]]:
        """Batch method for future document/chunk ingestion."""
        return self._encode(texts)


@app.local_entrypoint()
def main(text: str = "What are the symptoms of influenza?") -> None:
    """Smoke test the original BGE-M3 model running in Modal."""
    vector = BGEM3ModalProvider().embed_query.remote(text)
    print(f"Embedding dimensions: {len(vector)}")
    print(f"First five values: {vector[:5]}")
