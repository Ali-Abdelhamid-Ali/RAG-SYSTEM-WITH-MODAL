"""Worker-side library ingestion primitives.

The durable worker owns extraction and model calls.  HTTP adapters only stage a
source version and enqueue its fenced job through the library core.

The writer owns the index: this module builds and writes the points, and it
publishes the point-format facts a reader must check (``HYBRID_EMBEDDING_MODEL``).
The library writes one index profile, ``hybrid-v1`` (dense-v1 removed, D1).
Query-time search lives in ``search_pipeline.py``
(the ``retrieval`` slice), which imports from here and is never imported back.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import tempfile
from typing import Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile

from langchain_core.documents import Document

from scr.helper import MAX_UPLOAD_BYTES
from scr.stores.documents.extraction import LMS_PAGE_SKIP_REASONS, note_extraction
from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
from scr.stores.embeddings.batching import hybrid_gateway_ceilings
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import (
    ModalBGEHybridEmbeddingProvider,
)
from scr.gpu_modal.bge_m3_hybrid_inference.model_provenance import MODEL_REVISION as HYBRID_MODEL_REVISION

from .contracts import LMS_EXTRACTION_POLICY_VERSION, ClaimedIndexContext, LibraryConflict, VersionDraft
from .hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
    HybridLibraryVectorPoint,
    LibraryHybridQdrantStore,
)
from .embedding_text import (
    EMBEDDING_TEXT_VERSIONS, EmbeddingTextContext, EmbeddingTextSettings, embedding_text, embedding_text_version,
)
from .page_kind import PAGE_KIND_CLASSIFIER_VERSION, PageKindSettings, chunk_page_kind, classify_page, page_kinds_from_manifest
from .semantic_checkpoint import checkpoint_scope
from .storage import LibraryOriginalStore
from .source_spans import (
    SourceSpan,
    normalize_chunk_page_metadata,
    read_chunk_page_metadata,
    read_manifest_chunk_page_metadata,
    validate_spans_against_documents,
)
from .chunk_provenance import read_chunk_semantic_metadata


HYBRID_EMBEDDING_MODEL = "bge-m3-hybrid-v1"
# 2 (M13, T8): every point also carries the LMS placement (``lesson_ref``,
# ``component``) and three display titles (``resource_title``,
# ``lesson_title``, ``course_title``); each is ``None`` when it does not
# apply.  Version-1 points lack the five keys and stay readable: every reader
# uses ``payload.get``, and no filter or authorization check reads them.
PAYLOAD_VERSION = 2
LMS_PAYLOAD_FIELDS = ("lesson_ref", "component", "resource_title", "lesson_title", "course_title")


def lms_payload_fields(context: ClaimedIndexContext) -> dict[str, str | None]:
    """The version-2 LMS placement and display fields of one claimed version."""

    return {
        "lesson_ref": context.lesson_ref,
        "component": context.component,
        "resource_title": context.resource_title,
        "lesson_title": context.lesson_title,
        "course_title": context.course_title,
    }
_POINT_NAMESPACE = NAMESPACE_URL
_MAX_DOCX_MEMBERS = 2_000
_MAX_DOCX_UNCOMPRESSED_BYTES = 64 * 1024 * 1024
_MAX_DOCX_COMPRESSION_RATIO = 100
@dataclass(frozen=True, slots=True)
class LibraryExtractedChunk:
    """Exact persisted order/text/page boundaries for a library version."""

    index: int
    text: str
    page: int | None
    # ``page`` remains the legacy single-page projection.  Cross-page chunks
    # use ``page=None`` and retain every actual page and source-global span.
    pages: tuple[int, ...] | None = None
    source_spans: tuple[SourceSpan, ...] | None = None
    token_count: int | None = None
    boundary_reason: str | None = None
    chunking: dict[str, object] | None = None
    chunking_fingerprint: str | None = None

    def __post_init__(self) -> None:
        metadata = normalize_chunk_page_metadata(
            page=self.page, pages=self.pages, source_spans=self.source_spans,
        )
        object.__setattr__(self, "page", metadata.page)
        object.__setattr__(self, "pages", metadata.pages)
        object.__setattr__(self, "source_spans", metadata.source_spans)
        semantic = read_chunk_semantic_metadata({
            "token_count": self.token_count, "boundary_reason": self.boundary_reason,
            "chunking": self.chunking, "chunking_fingerprint": self.chunking_fingerprint,
        })
        object.__setattr__(self, "token_count", semantic.token_count)
        object.__setattr__(self, "boundary_reason", semantic.boundary_reason)
        object.__setattr__(self, "chunking", semantic.chunking)
        object.__setattr__(self, "chunking_fingerprint", semantic.chunking_fingerprint)


def deterministic_point_id(*, collection_name: str, version_id: UUID, chunk_index: int) -> UUID:
    """Return a stable ID that never collides across collections or versions."""

    if chunk_index < 0:
        raise LibraryConflict("library chunk index is invalid")
    return uuid5(_POINT_NAMESPACE, f"raven-library:{collection_name}:{version_id}:{chunk_index}")


def _safe_suffix(source_name: str) -> str:
    suffix = Path(source_name).suffix.lower()
    return suffix if suffix and len(suffix) <= 16 and suffix.replace(".", "").isalnum() else ".bin"


def extract_staged_file(
    *,
    context: ClaimedIndexContext,
    originals: LibraryOriginalStore,
    graph=None,
    classify_pages: bool = False,
) -> tuple[VersionDraft, list[LibraryExtractedChunk]]:
    workflow = graph or build_document_ingestion_graph()
    # Decision ق-K: an LMS-mirrored version is extracted tolerantly (an
    # unreadable page is left out, not the file).  The key is sent only then,
    # so an upload's graph input -- and its manifest -- is unchanged.
    tolerant = context.extraction_policy == "lms_tolerant"
    policy_state = {"extraction_policy": "lms_tolerant"} if tolerant else {}
    if context.source_kind == "file":
        if not isinstance(context.original_relative_path, str) or not isinstance(context.original_digest, str):
            raise LibraryConflict("library file source metadata is invalid", code="source_metadata_invalid")
        content = originals.read_original(
            relative_path=context.original_relative_path,
            max_bytes=MAX_UPLOAD_BYTES,
        )
        if sha256(content).hexdigest() != context.original_digest:
            raise LibraryConflict("staged original digest no longer matches the version", code="source_digest_mismatch")
        # Tracing coverage: the byte size, for an open trace observation only.
        note_extraction(source_byte_size=len(content))
        if Path(context.source_name).suffix.lower() == ".docx":
            validate_docx_archive(content)
        with tempfile.TemporaryDirectory(prefix="raven-library-") as temporary:
            source = Path(temporary) / f"source{_safe_suffix(context.source_name)}"
            source.write_bytes(content)
            source.chmod(0o600)
            state = workflow.invoke(
                {"source": str(source), "content_type": context.source_media_type, "requested_kind": "auto", **policy_state}
            )
    elif context.source_kind == "url" and isinstance(context.source_url, str) and context.source_url:
        # The router performs pinned, public-only URL retrieval.  The first
        # successful response becomes this version's retained extraction; a
        # retry/reindex uses that snapshot and never fetches the URL again.
        state = workflow.invoke(
            {"source": context.source_url, "content_type": context.source_media_type, "requested_kind": "auto", **policy_state}
        )
    else:
        raise LibraryConflict("library source metadata is invalid", code="source_metadata_invalid")
    normalized = state.get("normalized_documents")
    chunks = state.get("chunks")
    if not isinstance(normalized, list) or not isinstance(chunks, list):
        raise LibraryConflict("library extraction did not return normalized chunks", code="manifest_invalid")
    normalized_texts = [_document_text(document) for document in normalized]
    extracted = "\n\n".join(normalized_texts)
    extracted_chunks = _numbered_chunks(chunks)
    if not extracted.strip() or not extracted_chunks:
        raise LibraryConflict("library extraction produced no indexable text", code="no_indexable_text")
    document_boundaries = _document_boundaries(normalized_texts, normalized)
    _validate_chunk_spans(
        chunks=extracted_chunks,
        documents=document_boundaries,
        extracted_length=len(extracted),
    )
    tolerant_facts: dict[str, object] = {}
    if tolerant:
        # Which pages the tolerant extraction left out, and why (closed
        # reasons, never text): the record ``tools/lms_sync report`` and the
        # ingestion trace read.  Only an LMS version's manifest carries it,
        # with the policy version it was extracted under (M13 F3).
        tolerant_facts = {
            "extraction_policy": "lms_tolerant",
            "extraction_policy_version": LMS_EXTRACTION_POLICY_VERSION,
            "skipped_pages": _skipped_pages(state.get("skipped_pages")),
            "source_page_count": _page_count(state.get("source_page_count")),
        }
    page_facts = _page_kind_facts(normalized_texts, document_boundaries) if classify_pages else {}
    manifest = json.dumps(
        {
            "format": "library-extraction-v3",
            "source_kind": context.source_kind,
            "source_media_type": context.source_media_type,
            "normalized_document_count": len(normalized),
            # Offsets into ``extracted_text`` retain page boundaries without
            # duplicating every page's text in the durable manifest.  A future
            # chunking policy can reconstruct page Documents from this snapshot
            # after the original has been deleted; current reindex intentionally
            # reuses the exact persisted chunk list below.
            "documents": document_boundaries,
            "chunks": [_manifest_chunk(item) for item in extracted_chunks],
            **tolerant_facts,
            **page_facts,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return VersionDraft(
        extracted_text=extracted,
        text_digest=sha256(extracted.encode("utf-8")).hexdigest(),
        extraction_manifest=manifest,
    ), extracted_chunks


def _page_kind_facts(texts: list[str], documents: list[dict[str, int | None]]) -> dict[str, object]:
    """B14: the classifier version and every non-body page's kind; nothing for an unpaged file."""

    paged = [(text, boundary["page"]) for text, boundary in zip(texts, documents, strict=True)
             if isinstance(boundary.get("page"), int)]
    if not paged:
        return {}
    kinds = []
    for position, (text, page) in enumerate(paged):
        kind = classify_page(text, position=position, page_count=len(paged))
        if kind != "body":
            kinds.append({"page": page, "kind": kind})
    return {"page_kind_classifier": PAGE_KIND_CLASSIFIER_VERSION, "page_kinds": kinds}


def _manifest_page_kinds(extraction_manifest: str) -> dict[int, str]:
    try:
        return page_kinds_from_manifest(json.loads(extraction_manifest))
    except (TypeError, ValueError):
        return {}


def _skipped_pages(value: object) -> list[dict[str, object]]:
    """Validate the tolerant loader's skipped-page record before it is persisted."""

    if value is None:
        return []
    if not isinstance(value, list):
        raise LibraryConflict("library skipped-page record is invalid")
    pages: list[dict[str, object]] = []
    for item in value:
        page = item.get("page") if isinstance(item, dict) else None
        reason = item.get("reason") if isinstance(item, dict) else None
        if (
            not isinstance(page, int) or isinstance(page, bool) or page < 0
            or reason not in LMS_PAGE_SKIP_REASONS or set(item) != {"page", "reason"}
        ):
            raise LibraryConflict("library skipped-page record is invalid")
        pages.append({"page": page, "reason": reason})
    return pages


def _page_count(value: object) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise LibraryConflict("library source page count is invalid")
    return value


def manifest_skipped_pages(extraction_manifest: str | None) -> tuple[tuple[int, str], ...]:
    """``(page, reason)`` of every page a tolerant extraction left out, from a manifest.

    Empty for a strict (upload) manifest.  Never raises on a well-formed
    manifest; a malformed record is reported as nothing skipped.
    """

    try:
        manifest = json.loads(extraction_manifest or "")
        records = manifest.get("skipped_pages", []) if isinstance(manifest, dict) else []
        return tuple((item["page"], item["reason"]) for item in _skipped_pages(records))
    except (TypeError, ValueError, LibraryConflict, KeyError):
        return ()


def extract_retained_snapshot(context: ClaimedIndexContext) -> tuple[VersionDraft, list[LibraryExtractedChunk]]:
    """Reuse the immutable extracted snapshot for reindex/retry after deletion."""

    if not isinstance(context.extracted_text, str) or not isinstance(context.text_digest, str):
        raise LibraryConflict("library retained extraction is unavailable", code="manifest_invalid")
    if sha256(context.extracted_text.encode("utf-8")).hexdigest() != context.text_digest:
        raise LibraryConflict("library retained extraction digest is invalid", code="manifest_invalid")
    try:
        manifest = json.loads(context.extraction_manifest or "")
        records = manifest["chunks"]
    except (TypeError, ValueError, KeyError) as error:
        raise LibraryConflict("library retained chunk manifest is invalid", code="manifest_invalid") from error
    if not isinstance(manifest, dict) or manifest.get("format") not in {"library-extraction-v2", "library-extraction-v3"}:
        raise LibraryConflict("library retained chunk manifest is invalid", code="manifest_invalid")
    if not isinstance(records, list) or not records:
        raise LibraryConflict("library retained chunk manifest is invalid", code="manifest_invalid")
    chunks: list[LibraryExtractedChunk] = []
    for expected_index, record in enumerate(records):
        if not isinstance(record, dict) or record.get("index") != expected_index:
            raise LibraryConflict("library retained chunk manifest is invalid", code="manifest_invalid")
        text = record.get("text")
        if not isinstance(text, str) or not text.strip():
            raise LibraryConflict("library retained chunk manifest is invalid", code="manifest_invalid")
        metadata = read_manifest_chunk_page_metadata(record)
        semantic = read_chunk_semantic_metadata(record)
        chunks.append(LibraryExtractedChunk(
            index=expected_index, text=text, page=metadata.page,
            pages=metadata.pages, source_spans=metadata.source_spans,
            token_count=semantic.token_count, boundary_reason=semantic.boundary_reason,
            chunking=semantic.chunking, chunking_fingerprint=semantic.chunking_fingerprint,
        ))
    documents = manifest.get("documents")
    if documents is not None:
        if not isinstance(documents, list):
            raise LibraryConflict("library retained document manifest is invalid", code="manifest_invalid")
        _validate_chunk_spans(chunks=chunks, documents=documents, extracted_length=len(context.extracted_text))
    elif manifest.get("format") == "library-extraction-v3" and any(chunk.source_spans for chunk in chunks):
        raise LibraryConflict("library retained document manifest is invalid", code="manifest_invalid")
    return VersionDraft(
        extracted_text=context.extracted_text,
        text_digest=context.text_digest,
        extraction_manifest=context.extraction_manifest,
    ), chunks


def build_hybrid_vector_points(
    *,
    context: ClaimedIndexContext,
    chunks: list[LibraryExtractedChunk],
    embeddings: Sequence[object],
    extraction_manifest: str,
    embedding_text_version: str = "chunk-only-v1",
    indexes: Sequence[int] | None = None,
    page_kinds: Mapping[int, str] | None = None,
) -> tuple[str, list[HybridLibraryVectorPoint]]:
    """Bind dense+sparse BGE outputs to an immutable hybrid-version payload."""

    if context.index_profile != HYBRID_INDEX_PROFILE:
        raise LibraryConflict("hybrid index profile is required", code="index_profile_unsupported")
    # B12: ``indexes`` names the chunks (by position) a batch embedded; all by default.
    positions = list(range(len(chunks))) if indexes is None else list(indexes)
    if len(positions) != len(embeddings) or not positions or not extraction_manifest:
        raise LibraryConflict("hybrid embedding count does not match extracted chunks", code="embedding_mismatch")
    if embedding_text_version not in EMBEDDING_TEXT_VERSIONS:
        raise LibraryConflict("embedding text version is invalid", code="embedding_mismatch")
    if context.scope == "private":
        if not context.owner_user_id:
            raise LibraryConflict("private library version has no owner", code="private_owner_missing")
        collection_name = HYBRID_STUDENT_COLLECTION
    elif context.scope == "public":
        collection_name = HYBRID_UNIVERSITY_COLLECTION
    else:
        raise LibraryConflict("library version scope is invalid")
    manifest_digest = sha256(extraction_manifest.encode("utf-8")).hexdigest()
    page_kinds = _manifest_page_kinds(extraction_manifest) if page_kinds is None else page_kinds
    points: list[HybridLibraryVectorPoint] = []
    for expected_index, embedding in zip(positions, embeddings, strict=True):
        chunk = chunks[expected_index]
        dense = getattr(embedding, "dense", None)
        sparse_indices = getattr(embedding, "sparse_indices", None)
        sparse_values = getattr(embedding, "sparse_values", None)
        if chunk.index != expected_index or not isinstance(dense, tuple) or not isinstance(sparse_indices, tuple) or not isinstance(sparse_values, tuple):
            raise LibraryConflict("hybrid embedding output is invalid", code="embedding_mismatch")
        payload: dict[str, object] = {
            "payload_version": PAYLOAD_VERSION,
            "index_profile": HYBRID_INDEX_PROFILE,
            "embedding_model": HYBRID_EMBEDDING_MODEL,
            "embedding_model_revision": HYBRID_MODEL_REVISION,
            "source": context.source_kind,
            "source_name": context.source_name,
            "scope": context.scope,
            "resource_id": str(context.resource_id),
            "version_id": str(context.version_id),
            "text_digest": sha256(chunk.text.encode("utf-8")).hexdigest(),
            "extraction_manifest_digest": manifest_digest,
            "course_ref": context.course_ref,
            "chapter_ref": context.chapter_ref,
            "chunk_index": chunk.index,
            "page": chunk.page,
            "pages": list(chunk.pages),
            "source_spans": [span.as_dict() for span in chunk.source_spans],
            "text": chunk.text,
            "embedding_text_version": embedding_text_version,
            # B14: what page the chunk comes from (``body`` unless classified).
            "page_kind": chunk_page_kind(chunk.pages, chunk.page, page_kinds),
            **lms_payload_fields(context),
        }
        if context.scope == "private":
            payload["owner_user_id"] = context.owner_user_id
        points.append(HybridLibraryVectorPoint(
            id=deterministic_point_id(collection_name=collection_name, version_id=context.version_id, chunk_index=chunk.index),
            dense=dense, sparse_indices=sparse_indices, sparse_values=sparse_values, payload=payload,
        ))
    return collection_name, points


class LibraryIndexPipeline:
    """One claimed index job; the caller owns fenced DB transaction boundaries."""

    def __init__(
        self,
        *,
        originals: LibraryOriginalStore,
        hybrid_qdrant: LibraryHybridQdrantStore,
        hybrid_embedder: ModalBGEHybridEmbeddingProvider,
        graph=None,
        hybrid_embedding_timeout_seconds: float = 660,
        embedding_text_settings: EmbeddingTextSettings | None = None,
        page_kind_settings: PageKindSettings | None = None,
    ) -> None:
        if hybrid_embedding_timeout_seconds < 1 or hybrid_embedding_timeout_seconds > 660:
            raise ValueError("hybrid worker embedding timeout must be 1..660")
        if hybrid_qdrant is None or hybrid_embedder is None:
            raise ValueError("hybrid Qdrant and embedder must be configured together")
        self._originals = originals
        self._graph = graph
        self._hybrid_qdrant = hybrid_qdrant
        self._hybrid_embedder = hybrid_embedder
        self._hybrid_embedding_timeout_seconds = hybrid_embedding_timeout_seconds
        # B6: whether chunks are embedded with their course/chapter/lesson
        # header (``RAVEN_LIBRARY_EMBED_CONTEXT_HEADER``).  A composition root
        # passes the settings it read; otherwise they are read here, once.
        self._embedding_text = (
            embedding_text_settings if embedding_text_settings is not None
            else EmbeddingTextSettings.from_environment()
        )
        # B14: classify each page while extracting (structural, CPU only).
        self._page_kinds = page_kind_settings if page_kind_settings is not None else PageKindSettings.from_environment()

    def embedding_texts(self, context: ClaimedIndexContext, chunks: list[LibraryExtractedChunk]) -> list[str]:
        """The exact text each chunk is embedded as (B6); the payload keeps ``chunk.text``."""

        header_context = EmbeddingTextContext.for_index(context)
        enabled = self._embedding_text.embed_context_header
        return [embedding_text(chunk.text, header_context, enabled=enabled) for chunk in chunks]

    @property
    def embedding_text_version(self) -> str:
        return embedding_text_version(self._embedding_text.embed_context_header)

    def prepare(self, context: ClaimedIndexContext) -> tuple[VersionDraft, list[LibraryExtractedChunk]]:
        if context.extracted_text is not None or context.text_digest is not None:
            if context.extraction_manifest:
                return extract_retained_snapshot(context)
            # Core clones the immutable v2 manifest for a fenced reindex.  Do
            # not reconstruct chunks from joined text: that would lose PDF
            # page provenance and silently change versioned point boundaries.
            raise LibraryConflict("library retained extraction is missing its immutable manifest", code="manifest_invalid")
        with checkpoint_scope(context.version_id, context.original_digest):
            return extract_staged_file(context=context, originals=self._originals, graph=self._graph,
                                       classify_pages=self._page_kinds.classifier_enabled)

    @staticmethod
    def _chunk_identifiers(chunks: list[LibraryExtractedChunk]) -> list[str]:
        """Give every chunk the identifier its vector must come back on.

        The chunk's position in this immutable list is read exactly once, here,
        and from then on the pairing travels as an explicit identifier.  Batch
        results are never merged back by list position: with batching, a
        reordered plan or a bisected retry, position would put one chunk's
        vector on another chunk's text and corrupt the index permanently --
        silently, and in a way no throughput or latency test could see.
        """

        return [f"chunk-{index}" for index in range(len(chunks))]

    def _embed_chunks(
        self,
        *,
        chunks: list[LibraryExtractedChunk],
        route,
        provider,
        send_kwargs: dict[str, object],
        heartbeat,
        texts: list[str] | None = None,
    ) -> list[object]:
        """Embed every chunk in maximal batches, retrying only what failed.

        ``route`` is the provider *class*, which publishes the batch contract:
        the ceilings, the exact signed body size, which failures are worth
        retrying a portion of a batch for, and the refusal type.  Nothing about
        batching is declared here, so this worker cannot drift from the client
        it calls.

        A wider batch loses more when one item fails, so a failure bisects the
        batch and re-sends only the half that failed.  Re-sending the whole
        batch would make a wider batch cost *more* per document -- and, because
        the ledger accounts per HTTP call, cost more paid units too -- which
        inverts the reason for batching at all.

        ``provider`` is the live object, which the durable worker wraps in a
        pacing proxy, so the send is interposed here: the proxy, its minimum
        interval and its lease heartbeat stay in the call path on every batch,
        including every retried half.
        """

        identifiers = self._chunk_identifiers(chunks)
        guarded = getattr(provider, "embed_texts_with_dispatch_guard", None)

        def send(texts: list[str]):
            if callable(guarded):
                return guarded(texts, before_dispatch=heartbeat, **send_kwargs)
            return provider.embed_texts(texts, **send_kwargs)

        try:
            results = route.batched_by_identifier(
                dict(zip(identifiers, texts if texts is not None else [chunk.text for chunk in chunks], strict=True)),
                dispatch=send,
                on_dispatch=heartbeat,
                **send_kwargs,
            )
        except route.BatchRefused as error:
            raise LibraryConflict(str(error)) from error
        # Read back by identifier, never by position.
        return [results[identifier] for identifier in identifiers]

    def index(
        self,
        *,
        context: ClaimedIndexContext,
        chunks: list[LibraryExtractedChunk],
        extraction_manifest: str,
        heartbeat=None,
        stage_observer: Callable[[str, datetime, datetime], None] | None = None,
    ) -> tuple[str, list[HybridLibraryVectorPoint]]:
        """Embed and upsert one ``hybrid-v1`` version.

        ``stage_observer`` (M8.1, ingestion tracing) receives the wall-clock
        interval of ``embeddings`` and ``qdrant_upsert``.  It is passed only
        while tracing is enabled and must never raise.
        """

        embed_started = datetime.now(UTC)
        if context.index_profile != HYBRID_INDEX_PROFILE:
            raise LibraryConflict("library index profile is unsupported", code="index_profile_unsupported")
        # B12 (release 2026-11-08): a retried job resumes.  Point ids are
        # deterministic per version and chunk, so the points an earlier
        # attempt already wrote are read back and every chunk whose point
        # matches (text, manifest, model revision, embedding text) is skipped;
        # the rest is embedded and upserted one batch at a time, so a crash
        # loses at most one batch of GPU work.
        texts = self.embedding_texts(context, chunks)
        collection_name = HYBRID_STUDENT_COLLECTION if context.scope == "private" else HYBRID_UNIVERSITY_COLLECTION
        self._hybrid_qdrant.provision()
        todo = self._chunks_to_embed(context=context, chunks=chunks, extraction_manifest=extraction_manifest,
                                     collection_name=collection_name)
        width = max(1, hybrid_gateway_ceilings().max_texts)
        written: list[HybridLibraryVectorPoint] = []
        embed_seconds = 0.0
        upsert_started = datetime.now(UTC)
        for start in range(0, len(todo), width):
            batch = todo[start:start + width]
            batch_started = datetime.now(UTC)
            embeddings: list[object] = self._embed_chunks(
                chunks=[chunks[index] for index in batch],
                route=ModalBGEHybridEmbeddingProvider,
                provider=self._hybrid_embedder,
                send_kwargs={"timeout_seconds": self._hybrid_embedding_timeout_seconds},
                heartbeat=heartbeat,
                texts=[texts[index] for index in batch],
            )
            embed_seconds += (datetime.now(UTC) - batch_started).total_seconds()
            collection_name, points = build_hybrid_vector_points(
                context=context, chunks=chunks, embeddings=embeddings, extraction_manifest=extraction_manifest,
                embedding_text_version=self.embedding_text_version, indexes=batch,
            )
            if heartbeat is not None:
                heartbeat()
            self._hybrid_qdrant.upsert_verified(collection_name=collection_name, points=points, heartbeat=heartbeat)
            written.extend(points)
        _observe_stage(stage_observer, "embeddings", embed_started)
        _observe_stage(stage_observer, "qdrant_upsert", upsert_started)
        return collection_name, written

    def _chunks_to_embed(
        self, *, context: ClaimedIndexContext, chunks: list[LibraryExtractedChunk], extraction_manifest: str,
        collection_name: str,
    ) -> list[int]:
        """The chunk indexes whose point is missing or stale (B12); all of them on a first attempt."""

        retrieve = getattr(self._hybrid_qdrant, "retrieve_payloads", None)
        if not callable(retrieve) or not chunks:
            return list(range(len(chunks)))
        ids = [deterministic_point_id(collection_name=collection_name, version_id=context.version_id,
                                      chunk_index=chunk.index) for chunk in chunks]
        existing = retrieve(collection_name=collection_name, point_ids=ids)
        if not existing:
            return list(range(len(chunks)))
        manifest_digest = sha256(extraction_manifest.encode("utf-8")).hexdigest()
        todo = []
        for position, (chunk, point_id) in enumerate(zip(chunks, ids, strict=True)):
            payload = existing.get(point_id)
            if payload is None or (
                payload.get("version_id"), payload.get("chunk_index"), payload.get("text_digest"),
                payload.get("extraction_manifest_digest"), payload.get("embedding_model_revision"),
                payload.get("embedding_text_version"),
            ) != (
                str(context.version_id), chunk.index, sha256(chunk.text.encode("utf-8")).hexdigest(),
                manifest_digest, HYBRID_MODEL_REVISION, self.embedding_text_version,
            ):
                todo.append(position)
        return todo


def _observe_stage(
    observer: Callable[[str, datetime, datetime], None] | None, stage: str, started: datetime,
) -> None:
    """Report one finished stage to a tracing observer; never let it fail indexing."""

    if observer is None:
        return
    try:
        observer(stage, started, datetime.now(UTC))
    except Exception:
        pass


def _document_text(document: object) -> str:
    if isinstance(document, Document):
        value = document.page_content
    else:
        value = getattr(document, "page_content", None)
    if not isinstance(value, str) or not value.strip():
        raise LibraryConflict("library document text is invalid")
    # Semantic chunk spans are offsets into the normalized retained text.  Do
    # not trim a chunk after its spans have been computed: boundary whitespace
    # is part of both the exact chunk payload and the source-global interval.
    return value


def _document_boundaries(texts: list[str], documents: list[object]) -> list[dict[str, int | None]]:
    """Describe normalized-document/page spans inside the immutable text."""

    boundaries: list[dict[str, int | None]] = []
    offset = 0
    for index, (text, document) in enumerate(zip(texts, documents, strict=True)):
        end = offset + len(text)
        metadata = getattr(document, "metadata", {})
        candidate = metadata.get("page") if isinstance(metadata, dict) else None
        page = candidate if isinstance(candidate, int) and not isinstance(candidate, bool) and candidate >= 0 else None
        boundaries.append({"index": index, "start": offset, "end": end, "page": page})
        offset = end + 2  # the ``\n\n`` join separator, absent after the final document
    return boundaries


def _numbered_chunks(documents: list[object]) -> list[LibraryExtractedChunk]:
    result: list[LibraryExtractedChunk] = []
    for index, document in enumerate(documents):
        text = _document_text(document)
        metadata = getattr(document, "metadata", {})
        provenance = read_chunk_page_metadata(metadata)
        semantic = read_chunk_semantic_metadata(metadata)
        result.append(LibraryExtractedChunk(
            index=index, text=text, page=provenance.page,
            pages=provenance.pages, source_spans=provenance.source_spans,
            token_count=semantic.token_count, boundary_reason=semantic.boundary_reason,
            chunking=semantic.chunking, chunking_fingerprint=semantic.chunking_fingerprint,
        ))
    return result


def _manifest_chunk(chunk: LibraryExtractedChunk) -> dict[str, object]:
    result: dict[str, object] = {
        "index": chunk.index,
        "page": chunk.page,
        "pages": list(chunk.pages),
        "source_spans": [span.as_dict() for span in chunk.source_spans],
        "text": chunk.text,
    }
    for name in ("token_count", "boundary_reason", "chunking", "chunking_fingerprint"):
        value = getattr(chunk, name)
        if value is not None:
            result[name] = value
    return result


def _validate_chunk_spans(
    *, chunks: Sequence[LibraryExtractedChunk], documents: list[object], extracted_length: int
) -> None:
    for chunk in chunks:
        validate_spans_against_documents(
            spans=chunk.source_spans,
            documents=documents,
            extracted_length=extracted_length,
        )


def validate_docx_archive(content: bytes) -> None:
    """Reject malformed, renamed, encrypted, or expansion-prone DOCX input.

    `docx2txt` otherwise opens document XML before the extracted-text cap can
    apply.  This worker-only check prevents archive structure from becoming an
    unbounded parsing cost; it does not accept other Office formats renamed to
    `.docx`.
    """

    try:
        with ZipFile(BytesIO(content)) as archive:
            members = archive.infolist()
            if not members or len(members) > _MAX_DOCX_MEMBERS:
                raise LibraryConflict("DOCX archive member count is invalid", code="document_unsupported")
            names = {member.filename for member in members}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise LibraryConflict("DOCX archive structure is invalid", code="document_unsupported")
            uncompressed = 0
            for member in members:
                if member.flag_bits & 0x1:
                    raise LibraryConflict("encrypted DOCX is unsupported", code="document_unsupported")
                if member.is_dir():
                    continue
                uncompressed += member.file_size
                if uncompressed > _MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise LibraryConflict("DOCX archive is too large to extract", code="document_too_large")
                if member.compress_size == 0:
                    if member.file_size:
                        raise LibraryConflict("DOCX archive compression metadata is invalid", code="document_unsupported")
                    continue
                if member.file_size / member.compress_size > _MAX_DOCX_COMPRESSION_RATIO:
                    raise LibraryConflict("DOCX archive compression ratio is unsafe", code="document_unsupported")
    except BadZipFile as error:
        raise LibraryConflict("DOCX archive is invalid", code="document_unsupported") from error
