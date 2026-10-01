"""Modal cross-encoder service using original BAAI/bge-reranker-v2-m3 weights."""

import os

import modal

from ....gpu_modal.GPU import gpu_function
from ..reranker_interface import RerankerInterface

app = modal.App("bge-reranker")
image = modal.Image.debian_slim(python_version="3.11").pip_install(
    "FlagEmbedding>=1.3", "torch>=2.5,<2.15"
)
rag_volume = modal.Volume.from_name("rag-models", create_if_missing=True)
MODEL_PATH = "/models/source/bge-reranker-v2-m3"


@gpu_function(app, preset="dev", cls=True, image=image, volumes={"/models": rag_volume})
class BGERerankerModalProvider(RerankerInterface):
    @modal.enter()
    def load(self):
        from FlagEmbedding import FlagReranker

        if not os.path.exists(MODEL_PATH):
            raise RuntimeError(f"Reranker missing at {MODEL_PATH}; prepare Modal models first")
        self.model = FlagReranker(MODEL_PATH, use_fp16=True)

    @modal.method()
    def score(self, query: str, documents: list[str]) -> list[float]:
        scores = self.model.compute_score([[query, document] for document in documents])
        return [float(scores)] if isinstance(scores, float) else [float(score) for score in scores]
