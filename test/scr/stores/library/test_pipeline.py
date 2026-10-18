"""Bounded batching contracts for signed BGE library ingestion.

Query-time search tests live in ``test_search_pipeline.py`` since search moved
to ``scr/stores/library/search_pipeline.py`` (2026-10-06).
"""

from __future__ import annotations

import json
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.stores.embeddings.batching import (
    MAX_EMBEDDING_TOKENS_PER_TEXT,
)
from scr.stores.library.contracts import ClaimedIndexContext, LibraryConflict
from scr.stores.library.pipeline import (
    LibraryExtractedChunk,
    LibraryIndexPipeline,
    build_hybrid_vector_points,
    build_vector_points,
    extract_retained_snapshot,
    extract_staged_file,
    validate_docx_archive,
)
from scr.stores.library.qdrant import (
    VECTOR_SIZE,
)
from scr.stores.library.storage import LibraryOriginalStore


def _one_page_pdf(text: str) -> bytes:
    """Build a minimal local PDF whose loader reports page zero."""

    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /Resources << /Font << /F1 4 0 R >> >> /MediaBox [0 0 612 792] /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    content = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, item in enumerate(objects, start=1):
        offsets.append(len(content))
        content.extend(f"{number} 0 obj\n".encode())
        content.extend(item)
        content.extend(b"\nendobj\n")
    xref = len(content)
    content.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    content.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        content.extend(f"{offset:010d} 00000 n \n".encode())
    content.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(content)


def _context(*, scope: str = "private", source_kind: str = "file") -> ClaimedIndexContext:
    return ClaimedIndexContext(
        job_id=uuid4(), lease_fence=1, resource_id=uuid4(), version_id=uuid4(),
        scope=scope, owner_user_id="student@example.invalid" if scope == "private" else None,
        course_ref="program:medicine|level:2|semester:1|course:anatomy", chapter_ref="chapter:1",
        version_number=1, original_relative_path="private/a/b/source.txt",
        original_digest="", source_name="source.txt", source_media_type="text/plain",
        source_kind=source_kind, source_url="https://example.invalid/document" if source_kind == "url" else None,
        extracted_text=None, text_digest=None, extraction_manifest=None,
    )


class _Graph:
    def __init__(self, *, extracted: list[str], chunks: list[str]) -> None:
        self.extracted = extracted
        self.chunks = chunks
        self.calls: list[dict] = []

    def invoke(self, state):
        self.calls.append(state)
        return {
            "normalized_documents": [SimpleNamespace(page_content=text) for text in self.extracted],
            "chunks": [SimpleNamespace(page_content=text) for text in self.chunks],
        }


class _Qdrant:
    def __init__(self) -> None:
        self.provisioned = 0
        self.calls: list[tuple[str, list]] = []

    def provision(self) -> None:
        self.provisioned += 1

    def upsert_verified(self, *, collection_name, points, heartbeat=None) -> None:
        if heartbeat is not None:
            heartbeat()
        self.calls.append((collection_name, list(points)))


class _Embedder:
    def __init__(self) -> None:
        self.batches: list[list[str]] = []

    def embed_texts(self, texts):
        self.batches.append(list(texts))
        return [[0.25] * VECTOR_SIZE for _ in texts]


def test_extract_staged_file_verifies_immutable_bytes_and_records_safe_manifest(tmp_path: Path) -> None:
    originals = LibraryOriginalStore(tmp_path)
    context = _context()
    relative, digest = originals.write_private_original(
        resource_id=context.resource_id, version_id=context.version_id, filename="source.txt", content="نص ثابت".encode()
    )
    context = replace(context, original_relative_path=relative, original_digest=digest)
    graph = _Graph(extracted=["نص ثابت"], chunks=["نص", "ثابت"])

    draft, chunks = extract_staged_file(context=context, originals=originals, graph=graph)

    assert chunks == [
        LibraryExtractedChunk(index=0, text="نص", page=None),
        LibraryExtractedChunk(index=1, text="ثابت", page=None),
    ]
    assert draft.text_digest == sha256("نص ثابت".encode()).hexdigest()
    assert '"format":"library-extraction-v3"' in (draft.extraction_manifest or "")
    assert '"text":"نص"' in (draft.extraction_manifest or "")
    assert Path(graph.calls[0]["source"]).suffix == ".txt"


def test_semantic_chunker_provenance_survives_staging_and_retained_snapshot(tmp_path: Path) -> None:
    from langchain_core.documents import Document

    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker

    context = _context()
    originals = LibraryOriginalStore(tmp_path)
    content = "One two. Three four."
    relative, digest = originals.write_private_original(
        resource_id=context.resource_id, version_id=context.version_id, filename="source.txt", content=content.encode(),
    )
    context = replace(context, original_relative_path=relative, original_digest=digest)
    chunker = SemanticDocumentChunker(
        embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()), embedding_revision="embed-r1", tokenizer_revision="tokenizer-r1",
        policy=SemanticChunkPolicy(min_tokens=1, max_tokens=10),
    )
    document = Document(page_content=content, metadata={
        "source": "fixture", "resource_id": "resource", "version_id": "version", "owner_user_id": "student",
        "course_ref": context.course_ref, "chapter_ref": context.chapter_ref, "page": 0,
    })

    class Graph:
        def invoke(self, _state):
            return {"normalized_documents": [document], "chunks": chunker.split([document])}

    draft, chunks = extract_staged_file(context=context, originals=originals, graph=Graph())
    manifest = json.loads(draft.extraction_manifest or "")
    record = manifest["chunks"][0]
    assert record["token_count"] == chunks[0].token_count
    assert record["boundary_reason"] == "langchain_semantic"
    assert record["chunking"]["algorithm"] == "langchain-experimental-semantic-v1"
    assert record["chunking_fingerprint"] == chunks[0].chunking_fingerprint

    _draft, retained = extract_retained_snapshot(replace(
        context, extracted_text=draft.extracted_text, text_digest=draft.text_digest, extraction_manifest=draft.extraction_manifest,
    ))
    assert retained[0].chunking == chunks[0].chunking
    assert retained[0].boundary_reason == "langchain_semantic"


@pytest.mark.parametrize("kwargs", ({"token_count": 8_191}, {"boundary_reason": "unreviewed"}))
def test_library_chunk_rejects_invalid_semantic_provenance(kwargs) -> None:
    with pytest.raises(LibraryConflict, match="chunk (token count|boundary reason)"):
        LibraryExtractedChunk(index=0, text="safe", page=None, **kwargs)


def _semantic_provenance() -> dict[str, object]:
    return {
        "algorithm": "sentence-window-semantic-v2",
        "policy": {
            "min_tokens": 1, "max_tokens": 10, "distance_threshold": 0.22,
            "window_sentences": 2, "batch_size": 8, "max_units": 10_000,
            "max_characters": 4_000_000, "semantic": False, "timeout_seconds": 600.0,
        },
        "embedding_revision": "test-pin", "tokenizer_revision": "test-tokenizer-pin",
    }


@pytest.mark.parametrize(
    "mutate",
    (
        lambda value: value.__setitem__("max_tokens", 8_191),
        lambda value: value.__setitem__("min_tokens", 11),
        lambda value: value.__setitem__("window_sentences", 5),
        lambda value: value.__setitem__("batch_size", 17),
        lambda value: value.__setitem__("distance_threshold", 2.1),
        lambda value: value.__setitem__("timeout_seconds", 0),
    ),
)
def test_library_chunk_rejects_unsafe_semantic_policy_relationships(mutate) -> None:
    provenance = _semantic_provenance()
    mutate(provenance["policy"])
    fingerprint = sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
    with pytest.raises(LibraryConflict, match="chunking provenance"):
        LibraryExtractedChunk(index=0, text="safe", page=None, token_count=1,
                              chunking=provenance, chunking_fingerprint=fingerprint)


def test_library_chunk_rejects_forged_fingerprint_and_token_count_over_declared_policy() -> None:
    provenance = _semantic_provenance()
    with pytest.raises(LibraryConflict, match="chunking provenance"):
        LibraryExtractedChunk(index=0, text="safe", page=None, token_count=1,
                              chunking=provenance, chunking_fingerprint="0" * 64)
    fingerprint = sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
    with pytest.raises(LibraryConflict, match="token count"):
        LibraryExtractedChunk(index=0, text="safe", page=None, token_count=11,
                              chunking=provenance, chunking_fingerprint=fingerprint)


def test_library_chunk_converts_non_string_boundary_reason_to_library_conflict() -> None:
    with pytest.raises(LibraryConflict, match="boundary reason"):
        LibraryExtractedChunk(index=0, text="safe", page=None, boundary_reason=[])


def test_real_pdf_page_survives_loader_manifest_and_qdrant_payload(tmp_path: Path) -> None:
    from scr.stores.library.core import LibraryConflict
    """Page provenance is exercised through PyPDFLoader, not a Document fake."""

    originals = LibraryOriginalStore(tmp_path)
    context = _context()
    pdf = _one_page_pdf("PDF page provenance")
    relative, digest = originals.write_private_original(
        resource_id=context.resource_id,
        version_id=context.version_id,
        filename="chapter.pdf",
        content=pdf,
    )
    context = replace(
        context,
        original_relative_path=relative,
        original_digest=digest,
        source_name="chapter.pdf",
        source_media_type="application/pdf",
    )

    draft, chunks = extract_staged_file(context=context, originals=originals)
    with pytest.raises(LibraryConflict, match="legacy_payload_retired"):
        build_vector_points(
                context=context,
                chunks=chunks,
                vectors=[[0.5] * VECTOR_SIZE for _ in chunks],
                extraction_manifest=draft.extraction_manifest or "",
            )

    assert chunks[0].page == 0
    assert '"format":"library-extraction-v3"' in (draft.extraction_manifest or "")
    assert '"page":0' in (draft.extraction_manifest or "")
    assert '"pages":[0]' in (draft.extraction_manifest or "")
    assert '"documents":[{"end":19,"index":0,"page":0,"start":0}]' in (draft.extraction_manifest or "")


def test_cross_page_spans_survive_staging_retention_and_both_vector_payloads(tmp_path: Path) -> None:
    from scr.stores.library.core import LibraryConflict
    """The semantic preview convention reaches immutable worker artifacts."""

    from langchain_core.documents import Document

    class _CrossPageGraph:
        def invoke(self, _state):
            return {
                "normalized_documents": [
                    Document(page_content="First", metadata={"page": 0}),
                    Document(page_content="Second", metadata={"page": 1}),
                ],
                "chunks": [Document(
                    page_content="First\n\nSecond",
                    metadata={
                        "page": None,
                        "pages": [0, 1],
                        "source_spans": [
                            {"page": 0, "start": 0, "end": 5},
                            {"page": 1, "start": 7, "end": 13},
                        ],
                    },
                )],
            }

    context = replace(_context(), index_profile="hybrid-v1")
    originals = LibraryOriginalStore(tmp_path)
    relative, digest = originals.write_private_original(
        resource_id=context.resource_id, version_id=context.version_id, filename="source.txt", content=b"First\n\nSecond"
    )
    context = replace(context, original_relative_path=relative, original_digest=digest)
    draft, chunks = extract_staged_file(context=context, originals=originals, graph=_CrossPageGraph())

    assert chunks == [LibraryExtractedChunk(
        index=0, text="First\n\nSecond", page=None, pages=(0, 1),
        source_spans=({"page": 0, "start": 0, "end": 5}, {"page": 1, "start": 7, "end": 13}),
    )]
    assert '"format":"library-extraction-v3"' in (draft.extraction_manifest or "")
    assert '"pages":[0,1]' in (draft.extraction_manifest or "")
    assert '"source_spans":[{"end":5,"page":0,"start":0},{"end":13,"page":1,"start":7}]' in (draft.extraction_manifest or "")

    retained = replace(context, extracted_text=draft.extracted_text, text_digest=draft.text_digest, extraction_manifest=draft.extraction_manifest)
    _retained_draft, retained_chunks = extract_retained_snapshot(retained)
    assert retained_chunks == chunks

    with pytest.raises(LibraryConflict, match="legacy_payload_retired"):
        build_vector_points(
                context=context, chunks=chunks, vectors=[[0.5] * VECTOR_SIZE], extraction_manifest=draft.extraction_manifest or "",
            )
    with pytest.raises(LibraryConflict, match="legacy_payload_retired"):
        build_hybrid_vector_points(
                context=context, chunks=chunks,
                embeddings=[SimpleNamespace(dense=(0.5,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.25,))],
                extraction_manifest=draft.extraction_manifest or "",
            )


@pytest.mark.parametrize("record", [
    {"index": 0, "page": None, "pages": [0, 1], "source_spans": [{"page": 0, "start": 0, "end": 5}], "text": "First\n\nSecond"},
    {"index": 0, "page": None, "pages": [0, 1], "source_spans": [{"page": 0, "start": 0, "end": 6}, {"page": 1, "start": 7, "end": 13}], "text": "First\n\nSecond"},
])
def test_retained_v3_snapshot_rejects_inconsistent_or_out_of_boundary_spans(record) -> None:
    import json

    extracted = "First\n\nSecond"
    manifest = json.dumps({
        "format": "library-extraction-v3",
        "documents": [
            {"index": 0, "page": 0, "start": 0, "end": 5},
            {"index": 1, "page": 1, "start": 7, "end": 13},
        ],
        "chunks": [record],
    })
    context = replace(_context(), extracted_text=extracted, text_digest=sha256(extracted.encode()).hexdigest(), extraction_manifest=manifest)
    with pytest.raises(LibraryConflict, match="spans"):
        extract_retained_snapshot(context)


def test_extract_staged_file_fetches_url_once_then_persists_immutable_snapshot_and_rejects_digest_mismatch(tmp_path: Path) -> None:
    originals = LibraryOriginalStore(tmp_path)
    graph = _Graph(extracted=["x"], chunks=["x"])
    draft, chunks = extract_staged_file(context=_context(source_kind="url"), originals=originals, graph=graph)
    assert graph.calls == [{"source": "https://example.invalid/document", "content_type": "text/plain", "requested_kind": "auto"}]
    assert chunks == [LibraryExtractedChunk(index=0, text="x", page=None)]
    assert '"source_kind":"url"' in (draft.extraction_manifest or "")
    context = _context()
    relative, _ = originals.write_private_original(
        resource_id=context.resource_id, version_id=context.version_id, filename="source.txt", content=b"changed"
    )
    mismatched = replace(context, original_relative_path=relative, original_digest="0" * 64)
    with pytest.raises(LibraryConflict, match="digest"):
        extract_staged_file(context=mismatched, originals=originals, graph=_Graph(extracted=["x"], chunks=["x"]))


def test_retained_snapshot_reindexes_without_reading_deleted_original() -> None:
    context = _context()
    retained = "نص محفوظ لإعادة الفهرسة"
    context = replace(
        context,
        original_relative_path="academic/deleted/source.pdf",
        extracted_text=retained,
        text_digest=sha256(retained.encode()).hexdigest(),
        extraction_manifest='{"format":"library-extraction-v2","chunks":[{"index":0,"page":3,"text":"نص محفوظ لإعادة الفهرسة"}]}',
    )

    draft, chunks = extract_retained_snapshot(context)

    assert draft.extracted_text == retained
    assert draft.text_digest == context.text_digest
    assert chunks == [LibraryExtractedChunk(index=0, text=retained, page=3)]


def test_reindex_without_the_exact_retained_manifest_fails_closed() -> None:
    context = replace(
        _context(),
        original_relative_path="academic/deleted/source.pdf",
        extracted_text="نص محفوظ لإعادة الفهرسة",
        text_digest=sha256("نص محفوظ لإعادة الفهرسة".encode()).hexdigest(),
        extraction_manifest=None,
    )
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=_Qdrant(), embedder=_Embedder(), graph=None)

    with pytest.raises(LibraryConflict, match="immutable manifest"):
        pipeline.prepare(context)


def test_docx_validation_rejects_renamed_or_expansion_prone_archives() -> None:
    import zipfile

    renamed = BytesIO()
    with zipfile.ZipFile(renamed, "w") as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr("xl/workbook.xml", "x")
    with pytest.raises(LibraryConflict, match="structure"):
        validate_docx_archive(renamed.getvalue())

    expansion = BytesIO()
    with zipfile.ZipFile(expansion, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("[Content_Types].xml", "x")
        archive.writestr("word/document.xml", "أ" * 100_000)
    with pytest.raises(LibraryConflict, match="ratio"):
        validate_docx_archive(expansion.getvalue())


def test_profile_aware_pipeline_refuses_hybrid_before_dense_provider_or_qdrant_io():
    context = replace(_context(), index_profile="hybrid-v1")
    qdrant, embedder = _Qdrant(), _Embedder()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=embedder, graph=None)

    with pytest.raises(LibraryConflict, match="hybrid library worker is unavailable"):
        pipeline.index(
            context=context,
            chunks=[LibraryExtractedChunk(index=0, text="one", page=None)],
            extraction_manifest='{"format":"library-extraction-v2","chunks":[{"index":0,"page":null,"text":"one"}]}',
        )
    assert embedder.batches == []
    assert qdrant.provisioned == 0


def test_real_docx_table_survives_manifest_and_vector_payload_without_fake_page(tmp_path: Path) -> None:
    import io

    from docx import Document as WordDocument

    from scr.stores.library.core import LibraryConflict
    word = WordDocument(); word.add_paragraph('Check dose before treatment', style='List Number'); word.add_paragraph('Do not exceed 12.5 mg', style='List Number'); table = word.add_table(rows=2, cols=3)
    for row, values in zip(table.rows, [('Drug', 'Dose', 'Note'), ('A', '', 'not 125 mg')], strict=True):
        for cell, value in zip(row.cells, values, strict=True): cell.text = value
    data = io.BytesIO(); word.save(data)
    originals = LibraryOriginalStore(tmp_path); context = _context()
    relative, digest = originals.write_private_original(resource_id=context.resource_id,
        version_id=context.version_id, filename='table.docx', content=data.getvalue())
    context = replace(context, original_relative_path=relative, original_digest=digest,
        source_name='table.docx', source_media_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document')
    from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker
    chunker = SemanticDocumentChunker(
        embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()), embedding_revision="test-only",
        tokenizer_revision="test-only", policy=SemanticChunkPolicy(min_tokens=1, max_tokens=100),
    )
    draft, chunks = extract_staged_file(context=context, originals=originals,
        graph=build_document_ingestion_graph(chunker=chunker))
    with pytest.raises(LibraryConflict, match="legacy_payload_retired"):
        build_vector_points(context=context, chunks=chunks,
                vectors=[[0.5] * VECTOR_SIZE for _ in chunks], extraction_manifest=draft.extraction_manifest or '')
    assert 'A\t\tnot 125 mg' in draft.extracted_text
    assert any('A\t\tnot 125 mg' in chunk.text for chunk in chunks)
    assert all(c.page is None for c in chunks)

    manifest = json.loads(draft.extraction_manifest or "")
    assert manifest["chunks"][0]["chunking"]["algorithm"] == "langchain-experimental-semantic-v1"
    assert manifest["chunks"][0]["source_spans"]

    assert '1. Check dose before treatment\n2. Do not exceed 12.5 mg' in draft.extracted_text


def test_semantic_staging_preserves_boundary_whitespace_and_exact_source_spans(tmp_path: Path) -> None:
    """Semantic offsets are exact only when staging does not trim each chunk."""
    from langchain_core.documents import Document

    from scr.stores.documents.semantic_chunker import SemanticChunkPolicy, SemanticDocumentChunker

    context = _context()
    originals = LibraryOriginalStore(tmp_path)
    content = "First sentence. Second sentence."
    relative, digest = originals.write_private_original(
        resource_id=context.resource_id, version_id=context.version_id,
        filename="source.txt", content=content.encode(),
    )
    context = replace(context, original_relative_path=relative, original_digest=digest)
    document = Document(page_content=content, metadata={
        "source": "fixture", "resource_id": "resource", "version_id": "version", "owner_user_id": "student",
        "course_ref": context.course_ref, "chapter_ref": context.chapter_ref, "page": 0,
    })
    chunker = SemanticDocumentChunker(
        embed=lambda texts: [[1.0, 0.0] for _ in texts],
        token_count=lambda text: len(text.split()), embedding_revision="embed-r1", tokenizer_revision="tokenizer-r1",
        policy=SemanticChunkPolicy(min_tokens=1, max_tokens=2),
    )

    class Graph:
        def invoke(self, _state):
            return {"normalized_documents": [document], "chunks": chunker.split([document])}

    draft, chunks = extract_staged_file(context=context, originals=originals, graph=Graph())
    assert len(chunks) == 2
    assert "".join(chunk.text for chunk in chunks) == draft.extracted_text == content
    for chunk in chunks:
        span_text = "".join(draft.extracted_text[span.start:span.end] for span in chunk.source_spans)
        assert span_text == chunk.text


def test_langchain_semantic_provenance_is_retained_and_old_schema_stays_distinct() -> None:
    provenance = {
        "algorithm": "langchain-experimental-semantic-v1",
        "policy": {
            "min_tokens": 1, "min_tokens_mode": "advisory", "max_tokens": 10, "breakpoint_threshold_type": "percentile",
            "breakpoint_threshold_amount": 95.0, "buffer_size": 1, "batch_size": 8,
            "max_units": 10_000, "embedding_max_tokens": 8_192, "max_characters": 4_000_000,
            "timeout_seconds": 600.0,
        },
        "post_semantic_hard_cap": "exact-token-v1", "langchain_experimental_version": "0.4.2",
        "embedding_revision": "test-pin", "tokenizer_revision": "test-tokenizer-pin",
    }
    fingerprint = sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
    chunk = LibraryExtractedChunk(index=0, text="safe", page=None, token_count=1,
        boundary_reason="langchain_semantic", chunking=provenance, chunking_fingerprint=fingerprint)
    assert chunk.chunking == provenance
    with pytest.raises(LibraryConflict, match="chunking provenance"):
        LibraryExtractedChunk(index=0, text="safe", page=None, token_count=1,
            boundary_reason="langchain_semantic", chunking={**provenance, "langchain_experimental_version": "unavailable"},
            chunking_fingerprint=fingerprint)


def test_langchain_semantic_provenance_accepts_native_buffer_zero() -> None:
    provenance = {
        "algorithm": "langchain-experimental-semantic-v1",
        "policy": {"min_tokens": 1, "min_tokens_mode": "advisory", "max_tokens": 10, "breakpoint_threshold_type": "percentile", "breakpoint_threshold_amount": 95.0, "buffer_size": 0, "batch_size": 8, "max_units": 10_000, "embedding_max_tokens": 8_192, "max_characters": 4_000_000, "timeout_seconds": 600.0},
        "post_semantic_hard_cap": "exact-token-v1", "langchain_experimental_version": "0.4.2", "embedding_revision": "test-pin", "tokenizer_revision": "test-tokenizer-pin",
    }
    fingerprint = sha256(json.dumps(provenance, sort_keys=True).encode()).hexdigest()
    assert LibraryExtractedChunk(index=0, text="safe", page=None, token_count=1, boundary_reason="langchain_semantic", chunking=provenance, chunking_fingerprint=fingerprint).chunking == provenance


def test_index_refuses_a_chunk_over_the_embedding_model_context_before_dispatch() -> None:
    """An over-long chunk is refused, never truncated into a wrong vector."""

    too_long = "a" * (MAX_EMBEDDING_TOKENS_PER_TEXT + 1)
    chunks = [LibraryExtractedChunk(index=0, text=too_long, page=1)]
    manifest = json.dumps({
        "format": "library-extraction-v2",
        "chunks": [{"index": 0, "page": 1, "text": too_long}],
    })
    qdrant, embedder = _Qdrant(), _Embedder()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=embedder, graph=None)

    with pytest.raises(LibraryConflict, match="exceeds the embedding model context"):
        pipeline.index(context=_context(), chunks=chunks, extraction_manifest=manifest)
    assert embedder.batches == [] and qdrant.provisioned == 0


# ---------------------------------------------------------------------------
# Dense embedding provenance: stamped on write, tolerated-when-absent on read.
# ---------------------------------------------------------------------------

from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as _PINNED_BGE_REVISION  # noqa: E402
from scr.stores.library.pipeline import (  # noqa: E402
    count_unstamped_dense_points,
    dense_point_provenance,
)

_STAMP = {"embedding_model": "bge-m3", "embedding_model_revision": _PINNED_BGE_REVISION}


def test_a_point_written_before_stamping_is_tolerated_as_unstamped() -> None:
    assert dense_point_provenance({"version_id": "v", "text": "legacy"}) == "unstamped"


@pytest.mark.parametrize(
    "payload",
    [
        {"embedding_model": "bge-m3", "embedding_model_revision": "0" * 40},
        {"embedding_model": "e5-large", "embedding_model_revision": _PINNED_BGE_REVISION},
        {"embedding_model": "bge-m3"},
        {"embedding_model_revision": _PINNED_BGE_REVISION},
        {"embedding_model": None, "embedding_model_revision": None},
    ],
)
def test_a_point_from_another_model_or_a_partial_stamp_is_refused(payload) -> None:
    with pytest.raises(LibraryConflict, match="provenance"):
        dense_point_provenance(payload)


@pytest.mark.parametrize('builder', [build_vector_points,build_hybrid_vector_points])
def test_retired_plaintext_payload_builders_refuse_all_legacy_contexts(builder):
    kwargs={'vectors':[[0.1]*1024]} if builder is build_vector_points else {'embeddings':[]}
    with pytest.raises(LibraryConflict,match='legacy_payload_retired'):
        builder(context=_context(),chunks=[LibraryExtractedChunk(index=0,text='TEST-CANARY',page=None)],extraction_manifest='{}',**kwargs)


def test_retired_global_vector_scan_requires_complete_tuple_scope():
    with pytest.raises(LibraryConflict,match='complete_tuple_filter_required'):
        count_unstamped_dense_points(SimpleNamespace())
