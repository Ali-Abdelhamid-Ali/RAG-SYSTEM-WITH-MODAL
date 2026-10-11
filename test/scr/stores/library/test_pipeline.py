"""Bounded batching contracts for signed BGE library ingestion.

Query-time search tests live in ``test_search_pipeline.py`` since search moved
to ``scr/stores/library/search_pipeline.py`` (2026-10-06).
"""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scr.stores.library.contracts import ClaimedIndexContext, LibraryConflict
from scr.stores.embeddings.batching import (
    HYBRID_SERVICE_MAX_INPUTS,
    MAX_EMBEDDING_BATCH_TEXTS,
    MAX_EMBEDDING_TOKENS_PER_TEXT,
    hybrid_gateway_ceilings,
)
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import BGEProviderUnavailable
from scr.stores.library.pipeline import (
    LibraryExtractedChunk,
    LibraryIndexPipeline,
    build_vector_points,
    build_hybrid_vector_points,
    deterministic_point_id,
    embedding_request_bytes,
    extract_retained_snapshot,
    extract_staged_file,
    pack_embedding_batches,
    validate_docx_archive,
)
from scr.stores.library.qdrant import (
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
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


def test_embedding_batches_measure_exact_utf8_json_bytes_not_character_count() -> None:
    # Arabic letters occupy multiple UTF-8 bytes; two values fit separately but
    # exceed this deliberately small body budget when serialized together.
    arabic = "أ" * 50
    single_size = len(embedding_request_bytes([arabic]))
    double_size = len(embedding_request_bytes([arabic, arabic]))

    assert single_size < double_size
    assert pack_embedding_batches([arabic, arabic], max_items=64, max_body_bytes=single_size) == [[arabic], [arabic]]


def test_embedding_batches_reject_one_chunk_that_cannot_fit_without_dispatch() -> None:
    with pytest.raises(LibraryConflict, match="one extracted chunk"):
        pack_embedding_batches(["أ" * 100], max_body_bytes=32)


def test_embedding_batches_preserve_order_and_count_cap() -> None:
    assert pack_embedding_batches(["one", "two", "three"], max_items=2) == [["one", "two"], ["three"]]


@pytest.mark.parametrize("value", ["", "   ", 7])
def test_embedding_batches_reject_invalid_chunk_text(value) -> None:
    with pytest.raises(LibraryConflict, match="chunk text"):
        pack_embedding_batches([value])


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
    _, points = build_vector_points(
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
    assert points[0].payload["page"] == 0
    assert points[0].payload["pages"] == [0]
    assert points[0].payload["source_spans"] == []


def test_cross_page_spans_survive_staging_retention_and_both_vector_payloads(tmp_path: Path) -> None:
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

    _dense_collection, dense_points = build_vector_points(
        context=context, chunks=chunks, vectors=[[0.5] * VECTOR_SIZE], extraction_manifest=draft.extraction_manifest or "",
    )
    _hybrid_collection, hybrid_points = build_hybrid_vector_points(
        context=context, chunks=chunks,
        embeddings=[SimpleNamespace(dense=(0.5,) * VECTOR_SIZE, sparse_indices=(1,), sparse_values=(0.25,))],
        extraction_manifest=draft.extraction_manifest or "",
    )
    for payload in (dense_points[0].payload, hybrid_points[0].payload):
        assert payload["page"] is None
        assert payload["pages"] == [0, 1]
        assert payload["source_spans"] == [
            {"page": 0, "start": 0, "end": 5}, {"page": 1, "start": 7, "end": 13},
        ]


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


def test_pipeline_binds_private_payload_and_batches_before_qdrant() -> None:
    context = _context()
    qdrant, embedder = _Qdrant(), _Embedder()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=embedder, graph=None)

    heartbeats: list[str] = []
    manifest = '{"format":"library-extraction-v2","chunks":[{"index":0,"page":1,"text":"first"},{"index":1,"page":2,"text":"second"}]}'
    collection, points = pipeline.index(
        context=context,
        chunks=[
            LibraryExtractedChunk(index=0, text="first", page=1),
            LibraryExtractedChunk(index=1, text="second", page=2),
        ],
        extraction_manifest=manifest,
        heartbeat=lambda: heartbeats.append("renew"),
    )

    assert collection == STUDENT_COLLECTION
    assert embedder.batches == [["first", "second"]]
    assert qdrant.provisioned == 1
    assert qdrant.calls[0][0] == STUDENT_COLLECTION
    assert points[0].payload["owner_user_id"] == context.owner_user_id
    assert points[0].id == deterministic_point_id(collection_name=STUDENT_COLLECTION, version_id=context.version_id, chunk_index=0)
    assert points[0].payload["text"] == "first"
    assert points[0].payload["extraction_manifest_digest"] == sha256(manifest.encode("utf-8")).hexdigest()
    # One renewal before embedding, one before provisioning, and one at the
    # vector-store batch boundary.
    assert heartbeats == ["renew", "renew", "renew"]


def test_vector_points_reject_missing_private_owner_and_mismatched_outputs() -> None:
    context = _context()
    without_owner = replace(context, owner_user_id=None)
    with pytest.raises(LibraryConflict, match="no owner"):
        build_vector_points(
            context=without_owner,
            chunks=[LibraryExtractedChunk(index=0, text="one", page=None)],
            vectors=[[0.2] * VECTOR_SIZE],
            extraction_manifest='{"format":"library-extraction-v2","chunks":[]}',
        )
    with pytest.raises(LibraryConflict, match="count"):
        build_vector_points(
            context=context,
            chunks=[LibraryExtractedChunk(index=0, text="one", page=None)],
            vectors=[],
            extraction_manifest='{"format":"library-extraction-v2","chunks":[]}',
        )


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


@pytest.mark.parametrize("count", [1, 17])
def test_profile_aware_pipeline_routes_hybrid_only_to_new_store_with_pinned_payload(count):
    class _HybridEmbedder:
        def __init__(self): self.calls = []
        def embed_texts(self, texts, *, timeout_seconds):
            self.calls.append((list(texts), timeout_seconds))
            return [SimpleNamespace(dense=(0.2,) * VECTOR_SIZE, sparse_indices=(5,), sparse_values=(0.4,)) for _ in texts]

    class _HybridQdrant:
        def __init__(self): self.provisioned = 0; self.calls = []
        def provision(self): self.provisioned += 1
        def upsert_verified(self, **kwargs): self.calls.append(kwargs)

    context = replace(_context(), index_profile="hybrid-v1")
    dense_qdrant, dense_embedder = _Qdrant(), _Embedder()
    hybrid_qdrant, hybrid_embedder = _HybridQdrant(), _HybridEmbedder()
    pipeline = LibraryIndexPipeline(
        originals=SimpleNamespace(), qdrant=dense_qdrant, embedder=dense_embedder,
        hybrid_qdrant=hybrid_qdrant, hybrid_embedder=hybrid_embedder,
    )
    chunks = [LibraryExtractedChunk(index=i, text=f"chunk {i}", page=2) for i in range(count)]
    manifest = json.dumps({"format": "library-extraction-v2", "chunks": [{"index":c.index,"page":c.page,"text":c.text} for c in chunks]})
    collection, points = pipeline.index(
        context=context, chunks=chunks, extraction_manifest=manifest,
    )

    assert collection == "student_materials_hybrid_v1"
    assert dense_embedder.batches == [] and dense_qdrant.provisioned == 0
    # The batch width is the one declared ceiling, never a number written here.
    # It used to be a literal 8 in the pipeline while the deployed hybrid
    # service accepts HYBRID_SERVICE_MAX_INPUTS, so half of every paid hybrid
    # call was overhead.
    width = hybrid_gateway_ceilings().max_texts
    assert width == min(MAX_EMBEDDING_BATCH_TEXTS, HYBRID_SERVICE_MAX_INPUTS)
    assert hybrid_embedder.calls == [
        ([c.text for c in chunks[i:i + width]], 660) for i in range(0, count, width)
    ]
    assert len(points) == count
    assert hybrid_qdrant.provisioned == 1
    assert hybrid_qdrant.calls[0]["collection_name"] == collection
    assert points[0].payload["index_profile"] == "hybrid-v1"
    assert points[0].payload["embedding_model_revision"] == "5617a9f61b028005a4858fdac845db406aefb181"


def test_real_docx_table_survives_manifest_and_vector_payload_without_fake_page(tmp_path: Path) -> None:
    import io
    from docx import Document as WordDocument
    word = WordDocument(); word.add_paragraph('Check dose before treatment', style='List Number'); word.add_paragraph('Do not exceed 12.5 mg', style='List Number'); table = word.add_table(rows=2, cols=3)
    for row, values in zip(table.rows, [('Drug', 'Dose', 'Note'), ('A', '', 'not 125 mg')]):
        for cell, value in zip(row.cells, values): cell.text = value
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
    _, points = build_vector_points(context=context, chunks=chunks,
        vectors=[[0.5] * VECTOR_SIZE for _ in chunks], extraction_manifest=draft.extraction_manifest or '')
    assert 'A\t\tnot 125 mg' in draft.extracted_text
    assert any('A\t\tnot 125 mg' in p.payload['text'] for p in points)
    assert all(c.page is None for c in chunks)
    assert all(p.payload.get('page') is None for p in points)

    manifest = json.loads(draft.extraction_manifest or "")
    assert manifest["chunks"][0]["chunking"]["algorithm"] == "langchain-experimental-semantic-v1"
    assert manifest["chunks"][0]["source_spans"]
    assert points[0].payload["source_spans"] == manifest["chunks"][0]["source_spans"]

    assert '1. Check dose before treatment\n2. Do not exceed 12.5 mg' in draft.extracted_text
    assert '1. Check dose before treatment' in points[0].payload['text']


def test_hybrid_index_batches_enforce_signed_bytes_as_well_as_eight_inputs(monkeypatch):
    import scr.stores.library.pipeline as module
    texts = ["نص " * 20] * 9
    monkeypatch.setattr(module, "MAX_SIGNED_BODY_BYTES", len(module.hybrid_embedding_request_bytes(texts[:2])))
    batches = module.pack_hybrid_embedding_batches(texts)
    assert list(map(len, batches)) == [2, 2, 2, 2, 1]
    assert [text for batch in batches for text in batch] == texts
    assert all(len(module.hybrid_embedding_request_bytes(batch)) <= module.MAX_SIGNED_BODY_BYTES for batch in batches)
    with pytest.raises(LibraryConflict, match="one extracted chunk"):
        module.pack_hybrid_embedding_batches(["نص " * 1000])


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


def test_index_matches_each_vector_to_its_own_chunk_by_identifier_not_position() -> None:
    """Batched ingestion must never pair a vector with a different chunk's text.

    Each vector encodes the exact text it was produced from, so any shift
    between batches shows up as a point whose vector belongs to a different
    chunk.  ``index`` used to concatenate every batch's list and then zip it
    against the chunks, which was correct only while nothing reordered or
    resplit a batch.  The reordering case itself is proved against the shared
    planner in ``test/scr/stores/embeddings/test_batching.py``; this covers the
    real worker path.  A mispairing corrupts the index persistently and
    silently, and no throughput or latency test would ever see it.
    """

    class _OrderSensitiveEmbedder:
        """Returns a vector that encodes the exact text it was given."""

        def __init__(self) -> None:
            self.batches: list[list[str]] = []

        def embed_texts(self, texts):
            self.batches.append(list(texts))
            return [[float(int(text.split()[1]))] * VECTOR_SIZE for text in texts]

    count = 37
    chunks = [LibraryExtractedChunk(index=i, text=f"chunk {i}", page=1) for i in range(count)]
    manifest = json.dumps({
        "format": "library-extraction-v2",
        "chunks": [{"index": c.index, "page": c.page, "text": c.text} for c in chunks],
    })
    qdrant, embedder = _Qdrant(), _OrderSensitiveEmbedder()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=embedder, graph=None)

    _, points = pipeline.index(context=_context(), chunks=chunks, extraction_manifest=manifest)

    assert len(embedder.batches) >= 1
    # Every point carries the vector built from its own text.
    for index, point in enumerate(points):
        assert point.payload["text"] == f"chunk {index}"
        assert point.vector == tuple([float(index)] * VECTOR_SIZE)


def test_index_retries_only_the_failed_portion_of_a_batch() -> None:
    """A wider batch must not make one bad chunk cost the whole batch again.

    The cost ledger accounts per HTTP call, so re-sending a whole batch would
    make a wider batch consume *more* paid units per document than a narrow
    one -- the opposite of why batching exists.  The failing batch is bisected
    and only the failing halves are re-sent.
    """

    class _FlakyEmbedder:
        def __init__(self) -> None:
            self.batches: list[list[str]] = []
            self.failed_once = False

        def embed_texts(self, texts):
            self.batches.append(list(texts))
            if not self.failed_once and len(texts) > 1:
                self.failed_once = True
                raise BGEProviderUnavailable("BGE gateway is unreachable")
            return [[0.5] * VECTOR_SIZE for _ in texts]

    chunks = [LibraryExtractedChunk(index=i, text=f"chunk {i}", page=1) for i in range(8)]
    manifest = json.dumps({
        "format": "library-extraction-v2",
        "chunks": [{"index": c.index, "page": c.page, "text": c.text} for c in chunks],
    })
    qdrant, embedder = _Qdrant(), _FlakyEmbedder()
    pipeline = LibraryIndexPipeline(originals=SimpleNamespace(), qdrant=qdrant, embedder=embedder, graph=None)

    _, points = pipeline.index(context=_context(), chunks=chunks, extraction_manifest=manifest)

    assert len(points) == 8
    # The whole batch once, then its two halves -- and the first attempt is
    # never repeated, which is what "only the failed portion" means.
    assert embedder.batches[0] == [chunk.text for chunk in chunks]
    assert embedder.batches[1:] == [
        [chunk.text for chunk in chunks[:4]],
        [chunk.text for chunk in chunks[4:]],
    ]
    assert embedder.batches.count([chunk.text for chunk in chunks]) == 1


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

from scr.stores.library.pipeline import (  # noqa: E402
    DENSE_EMBEDDING_MODEL_REVISION,
    EMBEDDING_MODEL,
    count_unstamped_dense_points,
    dense_point_provenance,
)
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as _PINNED_BGE_REVISION  # noqa: E402

_STAMP = {"embedding_model": "bge-m3", "embedding_model_revision": _PINNED_BGE_REVISION}


def test_every_new_dense_point_is_stamped_with_model_and_revision() -> None:
    context = _context()
    _, points = build_vector_points(
        context=context,
        chunks=[LibraryExtractedChunk(index=0, text="one", page=None), LibraryExtractedChunk(index=1, text="two", page=None)],
        vectors=[[0.5] * VECTOR_SIZE, [0.25] * VECTOR_SIZE],
        extraction_manifest="{}",
    )
    assert (EMBEDDING_MODEL, DENSE_EMBEDDING_MODEL_REVISION) == ("bge-m3", _PINNED_BGE_REVISION)
    for point in points:
        assert {key: point.payload[key] for key in _STAMP} == _STAMP
        # A freshly written point always reads back as stamped.
        assert dense_point_provenance(point.payload) == "stamped"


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


def test_unstamped_points_are_counted_per_dense_collection_read_only() -> None:
    from qdrant_client.models import IsEmptyCondition

    calls: list[dict] = []

    class _Client:
        def count(self, **kwargs):
            calls.append(kwargs)
            return SimpleNamespace(count=3 if kwargs["collection_name"] == STUDENT_COLLECTION else 0)

    store = SimpleNamespace(_client=_Client())
    assert count_unstamped_dense_points(store) == {STUDENT_COLLECTION: 3, UNIVERSITY_COLLECTION: 0}
    assert [call["collection_name"] for call in calls] == [STUDENT_COLLECTION, UNIVERSITY_COLLECTION]
    for call in calls:
        assert call["exact"] is True
        (condition,) = call["count_filter"].must
        assert isinstance(condition, IsEmptyCondition) and condition.is_empty.key == "embedding_model"
