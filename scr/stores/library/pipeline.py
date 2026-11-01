"""Worker-side library ingestion primitives.

The durable worker owns extraction and model calls.  HTTP adapters only stage a
source version and enqueue its fenced job through the library core.

The writer owns the index: this module builds and writes the points, and it
publishes the point-format facts a reader must check (``dense_point_provenance``,
``HYBRID_EMBEDDING_MODEL``).  Query-time search lives in ``search_pipeline.py``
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
from typing import Literal, Mapping, Sequence
from uuid import NAMESPACE_URL, UUID, uuid5
from zipfile import BadZipFile, ZipFile

from langchain_core.documents import Document

from scr.helper import MAX_UPLOAD_BYTES
from scr.stores.documents.extraction import LMS_PAGE_SKIP_REASONS, note_extraction
from scr.stores.documents.ingestion_graph import build_document_ingestion_graph
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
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
from .qdrant import (
    LibraryQdrantStore,
    LibraryVectorPoint,
    STUDENT_COLLECTION,
    UNIVERSITY_COLLECTION,
)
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


EMBEDDING_MODEL = "bge-m3"
#: Dense-vector provenance stamped on every new dense point and checked on read.
#:
#: The dense wire response carries no revision (unlike the hybrid route, whose
#: response asserts ``model_revision`` and is refused on mismatch), so this
#: records the *serving contract* the dense route is pinned to, not a
#: per-response assertion: the co-served query app serves ``/v1/embeddings``
#: from the same immutable BAAI/bge-m3 snapshot it verifies against the mounted
#: weights before serving (``query_path_inference`` ``index_embedding_revision``),
#: which is the revision the hybrid provenance module pins.  Changing the dense
#: model means changing this value -- and every stamped point then refuses to
#: mix with the new query vectors until it is re-indexed.
DENSE_EMBEDDING_MODEL_REVISION = HYBRID_MODEL_REVISION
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
) -> tuple[VersionDraft, list[LibraryExtractedChunk]]:
    workflow = graph or build_document_ingestion_graph()
    # Decision ق-K: an LMS-mirrored version is extracted tolerantly (an
    # unreadable page is left out, not the file).  The key is sent only then,
    # so an upload's graph input -- and its manifest -- is unchanged.
    tolerant = context.extraction_policy == "lms_tolerant"
    policy_state = {"extraction_policy": "lms_tolerant"} if tolerant else {}
    if context.source_kind == "file":
        if not isinstance(context.original_relative_path, str) or not isinstance(context.original_digest, str):
            raise LibraryConflict("library file source metadata is invalid")
        content = originals.read_original(
            relative_path=context.original_relative_path,
            max_bytes=MAX_UPLOAD_BYTES,
        )
        if sha256(content).hexdigest() != context.original_digest:
            raise LibraryConflict("staged original digest no longer matches the version")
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
        raise LibraryConflict("library source metadata is invalid")
    normalized = state.get("normalized_documents")
    chunks = state.get("chunks")
    if not isinstance(normalized, list) or not isinstance(chunks, list):
        raise LibraryConflict("library extraction did not return normalized chunks")
    normalized_texts = [_document_text(document) for document in normalized]
    extracted = "\n\n".join(normalized_texts)
    extracted_chunks = _numbered_chunks(chunks)
    if not extracted.strip() or not extracted_chunks:
        raise LibraryConflict("library extraction produced no indexable text")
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
        raise LibraryConflict("library retained extraction is unavailable")
    if sha256(context.extracted_text.encode("utf-8")).hexdigest() != context.text_digest:
        raise LibraryConflict("library retained extraction digest is invalid")
    try:
        manifest = json.loads(context.extraction_manifest or "")
        records = manifest["chunks"]
    except (TypeError, ValueError, KeyError) as error:
        raise LibraryConflict("library retained chunk manifest is invalid") from error
    if not isinstance(manifest, dict) or manifest.get("format") not in {"library-extraction-v2", "library-extraction-v3"}:
        raise LibraryConflict("library retained chunk manifest is invalid")
    if not isinstance(records, list) or not records:
        raise LibraryConflict("library retained chunk manifest is invalid")
    chunks: list[LibraryExtractedChunk] = []
    for expected_index, record in enumerate(records):
        if not isinstance(record, dict) or record.get("index") != expected_index:
            raise LibraryConflict("library retained chunk manifest is invalid")
        text = record.get("text")
        if not isinstance(text, str) or not text.strip():
            raise LibraryConflict("library retained chunk manifest is invalid")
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
            raise LibraryConflict("library retained document manifest is invalid")
        _validate_chunk_spans(chunks=chunks, documents=documents, extracted_length=len(context.extracted_text))
    elif manifest.get("format") == "library-extraction-v3" and any(chunk.source_spans for chunk in chunks):
        raise LibraryConflict("library retained document manifest is invalid")
    return VersionDraft(
        extracted_text=context.extracted_text,
        text_digest=context.text_digest,
        extraction_manifest=context.extraction_manifest,
    ), chunks


_DENSE_PROVENANCE_KEYS = ("embedding_model", "embedding_model_revision")


def dense_point_provenance(payload: Mapping[str, object]) -> Literal["stamped", "unstamped"]:
    """Classify one dense point's model provenance; refuse a mismatch.

    Policy, and why it is asymmetric:

    * **Both keys present and equal to the current model** -> ``stamped``.
    * **Both keys absent** -> ``unstamped``, and *tolerated*.  Every dense
      point written before stamping began has neither key.  Refusing them would
      refuse every existing dense vector -- every student search over the
      current corpus -- to detect a model change that has not happened.  Their
      count is surfaced instead (``search_pipeline.LibrarySearchExecution.unstamped_points``
      per search, ``count_unstamped_dense_points`` per collection) so a re-index
      can be driven by it; once it reaches zero, absence can become a refusal.
    * **Anything else** -- a different model or revision, or only one of the
      two keys -- is refused.  A vector from another model is not comparable
      with this query vector, and mixing it into a cosine ranking is exactly
      the silent failure the stamp exists to make loud (the hybrid store
      refuses the same way).
    """

    present = [key in payload for key in _DENSE_PROVENANCE_KEYS]
    if not any(present):
        return "unstamped"
    if (
        all(present)
        and payload.get("embedding_model") == EMBEDDING_MODEL
        and payload.get("embedding_model_revision") == DENSE_EMBEDDING_MODEL_REVISION
    ):
        return "stamped"
    raise LibraryConflict("library dense point model provenance is incompatible")


def count_unstamped_dense_points(store: LibraryQdrantStore) -> dict[str, int]:
    """Exact per-collection count of dense points with no model stamp.

    The re-index driver: read-only (Qdrant ``count``), never modifies a point.
    A point counts when ``embedding_model`` is absent, null or empty.
    """

    from qdrant_client.models import Filter, IsEmptyCondition, PayloadField

    unstamped = Filter(must=[IsEmptyCondition(is_empty=PayloadField(key="embedding_model"))])
    return {
        collection_name: int(
            store._client.count(collection_name=collection_name, count_filter=unstamped, exact=True).count
        )
        for collection_name in (STUDENT_COLLECTION, UNIVERSITY_COLLECTION)
    }


def build_vector_points(
    *,
    context: ClaimedIndexContext,
    chunks: list[LibraryExtractedChunk],
    vectors: list[list[float]],
    extraction_manifest: str,
) -> tuple[str, list[LibraryVectorPoint]]:
    """Bind BGE outputs to the exact versioned, access-scoped chunk payload."""

    if len(chunks) != len(vectors) or not chunks:
        raise LibraryConflict("embedding count does not match extracted chunks")
    if not isinstance(extraction_manifest, str) or not extraction_manifest:
        raise LibraryConflict("library immutable extraction manifest is invalid")
    # Neighbor expansion may only join points from this exact immutable
    # extraction snapshot.  Hash the persisted canonical JSON rather than a
    # reconstructed chunk list, so page/document boundaries stay fenced.
    extraction_manifest_digest = sha256(extraction_manifest.encode("utf-8")).hexdigest()
    if context.scope == "private":
        if not context.owner_user_id:
            raise LibraryConflict("private library version has no owner")
        collection_name = STUDENT_COLLECTION
    elif context.scope == "public":
        collection_name = UNIVERSITY_COLLECTION
    else:
        raise LibraryConflict("library version scope is invalid")
    points: list[LibraryVectorPoint] = []
    for expected_index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
        if chunk.index != expected_index or not chunk.text.strip():
            raise LibraryConflict("extracted chunk is invalid")
        payload: dict[str, object] = {
            "payload_version": PAYLOAD_VERSION,
            "source": context.source_kind,
            "source_name": context.source_name,
            "scope": context.scope,
            "resource_id": str(context.resource_id),
            "version_id": str(context.version_id),
            "text_digest": sha256(chunk.text.encode("utf-8")).hexdigest(),
            "extraction_manifest_digest": extraction_manifest_digest,
            "course_ref": context.course_ref,
            "chapter_ref": context.chapter_ref,
            "chunk_index": chunk.index,
            "page": chunk.page,
            "pages": list(chunk.pages),
            "source_spans": [span.as_dict() for span in chunk.source_spans],
            "text": chunk.text,
            # Which model produced this vector.  Read back by
            # ``dense_point_provenance`` on every dense search.
            "embedding_model": EMBEDDING_MODEL,
            "embedding_model_revision": DENSE_EMBEDDING_MODEL_REVISION,
            **lms_payload_fields(context),
        }
        if context.scope == "private":
            payload["owner_user_id"] = context.owner_user_id
        points.append(
            LibraryVectorPoint(
                id=deterministic_point_id(
                    collection_name=collection_name,
                    version_id=context.version_id,
                    chunk_index=chunk.index,
                ),
                vector=tuple(float(value) for value in vector),
                payload=payload,
            )
        )
    return collection_name, points


def build_hybrid_vector_points(
    *,
    context: ClaimedIndexContext,
    chunks: list[LibraryExtractedChunk],
    embeddings: Sequence[object],
    extraction_manifest: str,
) -> tuple[str, list[HybridLibraryVectorPoint]]:
    """Bind dense+sparse BGE outputs to an immutable hybrid-version payload."""

    if context.index_profile != HYBRID_INDEX_PROFILE:
        raise LibraryConflict("hybrid index profile is required")
    if len(chunks) != len(embeddings) or not chunks or not extraction_manifest:
        raise LibraryConflict("hybrid embedding count does not match extracted chunks")
    if context.scope == "private":
        if not context.owner_user_id:
            raise LibraryConflict("private library version has no owner")
        collection_name = HYBRID_STUDENT_COLLECTION
    elif context.scope == "public":
        collection_name = HYBRID_UNIVERSITY_COLLECTION
    else:
        raise LibraryConflict("library version scope is invalid")
    manifest_digest = sha256(extraction_manifest.encode("utf-8")).hexdigest()
    points: list[HybridLibraryVectorPoint] = []
    for expected_index, (chunk, embedding) in enumerate(zip(chunks, embeddings, strict=True)):
        dense = getattr(embedding, "dense", None)
        sparse_indices = getattr(embedding, "sparse_indices", None)
        sparse_values = getattr(embedding, "sparse_values", None)
        if chunk.index != expected_index or not isinstance(dense, tuple) or not isinstance(sparse_indices, tuple) or not isinstance(sparse_values, tuple):
            raise LibraryConflict("hybrid embedding output is invalid")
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
        qdrant: LibraryQdrantStore,
        embedder: ModalBGEEmbeddingProvider,
        graph=None,
        hybrid_qdrant: LibraryHybridQdrantStore | None = None,
        hybrid_embedder: ModalBGEHybridEmbeddingProvider | None = None,
        hybrid_embedding_timeout_seconds: float = 660,
    ) -> None:
        if hybrid_embedding_timeout_seconds < 1 or hybrid_embedding_timeout_seconds > 660:
            raise ValueError("hybrid worker embedding timeout must be 1..660")
        if (hybrid_qdrant is None) != (hybrid_embedder is None):
            raise ValueError("hybrid Qdrant and embedder must be configured together")
        self._originals = originals
        self._qdrant = qdrant
        self._embedder = embedder
        self._graph = graph
        self._hybrid_qdrant = hybrid_qdrant
        self._hybrid_embedder = hybrid_embedder
        self._hybrid_embedding_timeout_seconds = hybrid_embedding_timeout_seconds

    def prepare(self, context: ClaimedIndexContext) -> tuple[VersionDraft, list[LibraryExtractedChunk]]:
        if context.extracted_text is not None or context.text_digest is not None:
            if context.extraction_manifest:
                return extract_retained_snapshot(context)
            # Core clones the immutable v2 manifest for a fenced reindex.  Do
            # not reconstruct chunks from joined text: that would lose PDF
            # page provenance and silently change versioned point boundaries.
            raise LibraryConflict("library retained extraction is missing its immutable manifest")
        with checkpoint_scope(context.version_id, context.original_digest):
            return extract_staged_file(context=context, originals=self._originals, graph=self._graph)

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
                {identifier: chunk.text for identifier, chunk in zip(identifiers, chunks, strict=True)},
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
    ) -> tuple[str, list[LibraryVectorPoint]]:
        """Embed and upsert one version.

        ``stage_observer`` (M8.1, ingestion tracing) receives the wall-clock
        interval of ``embeddings`` and ``qdrant_upsert``.  It is passed only
        while tracing is enabled and must never raise.
        """

        embed_started = datetime.now(UTC)
        if context.index_profile == "dense-v1":
            vectors: list[list[float]] = self._embed_chunks(
                chunks=chunks,
                route=ModalBGEEmbeddingProvider,
                provider=self._embedder,
                send_kwargs={},
                heartbeat=heartbeat,
            )
            _observe_stage(stage_observer, "embeddings", embed_started)
            collection_name, points = build_vector_points(
                context=context,
                chunks=chunks,
                vectors=vectors,
                extraction_manifest=extraction_manifest,
            )
            if heartbeat is not None:
                heartbeat()
            upsert_started = datetime.now(UTC)
            self._qdrant.provision()
            self._qdrant.upsert_verified(collection_name=collection_name, points=points, heartbeat=heartbeat)
            _observe_stage(stage_observer, "qdrant_upsert", upsert_started)
            return collection_name, points
        if context.index_profile != HYBRID_INDEX_PROFILE:
            raise LibraryConflict("library index profile is unsupported")
        if self._hybrid_qdrant is None or self._hybrid_embedder is None:
            # Refuse before model/Qdrant I/O. An old dense-only worker may not
            # claim a hybrid job and then write it into a dense collection.
            raise LibraryConflict("hybrid library worker is unavailable")
        embeddings: list[object] = self._embed_chunks(
            chunks=chunks,
            route=ModalBGEHybridEmbeddingProvider,
            provider=self._hybrid_embedder,
            send_kwargs={"timeout_seconds": self._hybrid_embedding_timeout_seconds},
            heartbeat=heartbeat,
        )
        _observe_stage(stage_observer, "embeddings", embed_started)
        collection_name, points = build_hybrid_vector_points(
            context=context, chunks=chunks, embeddings=embeddings, extraction_manifest=extraction_manifest,
        )
        if heartbeat is not None:
            heartbeat()
        upsert_started = datetime.now(UTC)
        self._hybrid_qdrant.provision()
        self._hybrid_qdrant.upsert_verified(collection_name=collection_name, points=points, heartbeat=heartbeat)
        _observe_stage(stage_observer, "qdrant_upsert", upsert_started)
        return collection_name, points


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
                raise LibraryConflict("DOCX archive member count is invalid")
            names = {member.filename for member in members}
            if "[Content_Types].xml" not in names or "word/document.xml" not in names:
                raise LibraryConflict("DOCX archive structure is invalid")
            uncompressed = 0
            for member in members:
                if member.flag_bits & 0x1:
                    raise LibraryConflict("encrypted DOCX is unsupported")
                if member.is_dir():
                    continue
                uncompressed += member.file_size
                if uncompressed > _MAX_DOCX_UNCOMPRESSED_BYTES:
                    raise LibraryConflict("DOCX archive is too large to extract")
                if member.compress_size == 0:
                    if member.file_size:
                        raise LibraryConflict("DOCX archive compression metadata is invalid")
                    continue
                if member.file_size / member.compress_size > _MAX_DOCX_COMPRESSION_RATIO:
                    raise LibraryConflict("DOCX archive compression ratio is unsafe")
    except BadZipFile as error:
        raise LibraryConflict("DOCX archive is invalid") from error
