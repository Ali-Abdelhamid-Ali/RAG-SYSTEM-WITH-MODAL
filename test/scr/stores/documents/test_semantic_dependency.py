"""Pinned external splitter smoke; this is not a retrieval-quality test."""
from importlib.metadata import version

from langchain_core.embeddings import Embeddings
from langchain_experimental.text_splitter import SemanticChunker


class _LocalEmbeddings(Embeddings):
    def __init__(self):
        self.calls = []

    def embed_documents(self, texts):
        self.calls.append(tuple(texts))
        return [[1.0, 0.0] for _ in texts]

    def embed_query(self, text):
        raise AssertionError("document splitting must not issue a query embedding")


def test_pinned_external_semantic_chunker_runs_with_local_embedding_protocol():
    assert version("langchain-experimental") == "0.4.2"
    assert SemanticChunker.__module__ == "langchain_experimental.text_splitter"
    embeddings = _LocalEmbeddings()
    splitter = SemanticChunker(embeddings, buffer_size=1)
    assert splitter.split_text("First sentence. Second sentence.") == [
        "First sentence. Second sentence."
    ]
    assert len(embeddings.calls) == 1
    assert len(embeddings.calls[0]) == 2
