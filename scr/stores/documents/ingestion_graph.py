"""LangGraph workflow turning arbitrary supported input into text chunks."""

from math import isfinite
from time import monotonic
from typing import Any, TypedDict

from langchain_core.documents import Document
from langgraph.graph import END, START, StateGraph

from scr.helper import (
    INGESTION_TIMEOUT_SECONDS,
    MAX_DOCUMENT_CHUNKS,
    MAX_EXTRACTED_CHARACTERS,
    MAX_PDF_PAGES,
    RAG_CHUNK_OVERLAP_TOKENS,
    RAG_CHUNK_TOKENS,
)

from .chunker import LangChainDocumentChunker
from .loader_router import DocumentLoaderRouter, InputKind


class IngestionState(TypedDict, total=False):
    source: str
    content_type: str | None
    requested_kind: str
    input_kind: str
    documents: list[Document]
    normalized_documents: list[Document]
    chunks: list[Document]
    started_at: float
    # M13 T12 (decision ق-K): ``lms_tolerant`` only for LMS content.  The
    # tolerant load records the pages it left out (``{"page", "reason"}``,
    # never text) and the file's page count.
    extraction_policy: str
    skipped_pages: list[dict[str, object]]
    source_page_count: int


def _normalize_documents(documents: list[Document], *, source: str, kind: str) -> list[Document]:
    normalized: list[Document] = []
    for index, document in enumerate(documents):
        text = document.page_content.replace("\x00", "").strip()
        if not text:
            continue
        # Preserve JSON scalar types from trusted loaders.  In particular,
        # PyPDFLoader's integer ``page`` field is provenance used by library
        # chunks; converting it to text discards that boundary downstream.
        metadata = {
            **{str(key): _normalized_metadata_value(value) for key, value in document.metadata.items()},
            "source": str(document.metadata.get("source", source)),
            "loader": kind,
            "document_index": index,
        }
        normalized.append(Document(page_content=text, metadata=metadata))
    if not normalized:
        raise ValueError("The selected loader did not extract any indexable text")
    if sum(len(document.page_content) for document in normalized) > MAX_EXTRACTED_CHARACTERS:
        raise ValueError("Extracted document exceeds MAX_EXTRACTED_CHARACTERS")
    return normalized


def _normalized_metadata_value(value: object) -> str | int | float | bool | None:
    """Keep safe scalar loader metadata typed; stringify unsupported values."""

    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def build_document_ingestion_graph(
    *,
    loader_router: DocumentLoaderRouter | None = None,
    chunker: LangChainDocumentChunker | None = None,
    processing_timeout_seconds: float | None = None,
):
    """Build a stateless ingest graph: detect → load → normalize → chunk."""
    router = loader_router or DocumentLoaderRouter()
    splitter = chunker or LangChainDocumentChunker(
        chunk_size=RAG_CHUNK_TOKENS,
        chunk_overlap=RAG_CHUNK_OVERLAP_TOKENS,
    )
    if isinstance(processing_timeout_seconds, bool):
        raise ValueError("document processing timeout must be positive and at most 7200 seconds")
    timeout_seconds = float(INGESTION_TIMEOUT_SECONDS if processing_timeout_seconds is None else processing_timeout_seconds)
    if not isfinite(timeout_seconds) or not 0 < timeout_seconds <= 7_200:
        raise ValueError("document processing timeout must be positive and at most 7200 seconds")

    def enforce_timeout(state: IngestionState) -> None:
        started_at = state.get("started_at", monotonic())
        if monotonic() - started_at > timeout_seconds:
            raise ValueError("Document processing exceeded INGESTION_TIMEOUT_SECONDS")

    def detect_input(state: IngestionState) -> dict[str, Any]:
        enforce_timeout(state)
        kind = router.detect(
            source=state["source"],
            content_type=state.get("content_type"),
            requested_kind=state.get("requested_kind", "auto"),
        )
        return {"input_kind": kind.value, "started_at": state.get("started_at", monotonic())}

    def load_documents(state: IngestionState) -> dict[str, Any]:
        enforce_timeout(state)
        kind = InputKind(state["input_kind"])
        policy = state.get("extraction_policy", "strict")
        if policy == "lms_tolerant":
            remaining = timeout_seconds - (monotonic() - state["started_at"])
            options = {"timeout_seconds": remaining} if type(router) is DocumentLoaderRouter and kind is InputKind.PDF else {}
            loaded = router.load_tolerant(kind=kind, source=state["source"], **options)
            enforce_timeout(state)
            # A paginated file comes back as the router's ``TolerantExtraction``
            # (documents + skipped pages); any other kind as a plain list.
            if not isinstance(loaded, list):
                return {
                    "documents": loaded.documents,
                    "skipped_pages": [{"page": item.page, "reason": item.reason} for item in loaded.skipped],
                    "source_page_count": loaded.page_count,
                }
            return {"documents": loaded, "skipped_pages": []}
        if policy != "strict":
            raise ValueError("document extraction policy is invalid")
        remaining = timeout_seconds - (monotonic() - state["started_at"])
        options = {"timeout_seconds": remaining} if type(router) is DocumentLoaderRouter and kind is InputKind.PDF else {}
        documents = router.load(kind=kind, source=state["source"], **options)
        if kind is InputKind.PDF and len(documents) > MAX_PDF_PAGES:
            raise ValueError("PDF exceeds MAX_PDF_PAGES")
        enforce_timeout(state)
        return {"documents": documents}

    def normalize_documents(state: IngestionState) -> dict[str, Any]:
        enforce_timeout(state)
        return {
            "normalized_documents": _normalize_documents(
                state["documents"],
                source=state["source"],
                kind=state["input_kind"],
            )
        }

    def chunk_documents(state: IngestionState) -> dict[str, Any]:
        enforce_timeout(state)
        chunks = splitter.split(state["normalized_documents"])
        if not chunks:
            raise ValueError("No chunks were generated from the extracted text")
        if len(chunks) > MAX_DOCUMENT_CHUNKS:
            raise ValueError("Extracted document exceeds MAX_DOCUMENT_CHUNKS")
        enforce_timeout(state)
        return {"chunks": chunks}

    workflow = StateGraph(IngestionState)
    workflow.add_node("detect_input", detect_input)
    workflow.add_node("load_documents", load_documents)
    workflow.add_node("normalize_documents", normalize_documents)
    workflow.add_node("chunk_documents", chunk_documents)
    workflow.add_edge(START, "detect_input")
    workflow.add_edge("detect_input", "load_documents")
    workflow.add_edge("load_documents", "normalize_documents")
    workflow.add_edge("normalize_documents", "chunk_documents")
    workflow.add_edge("chunk_documents", END)
    return workflow.compile()
