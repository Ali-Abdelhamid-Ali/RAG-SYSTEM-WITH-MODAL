"""Input detection, LangChain loading, normalization and chunking for RAG."""

# The application uses PyTorch/Modal, not TensorFlow.  Recent Transformers
# imports can otherwise try to load a locally installed Keras 3 package while
# LangChain imports its optional sentence-transformer splitter integration.
import os

os.environ.setdefault("USE_TF", "0")
os.environ.setdefault("USER_AGENT", "MedMo-RAG-Document-Loader/1.0")

from .ingestion_graph import build_document_ingestion_graph
from .loader_router import DocumentLoaderRouter, InputKind

__all__ = ["DocumentLoaderRouter", "InputKind", "build_document_ingestion_graph"]
