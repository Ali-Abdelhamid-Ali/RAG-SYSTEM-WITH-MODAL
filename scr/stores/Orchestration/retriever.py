"""Scoped Qdrant retrieval for private, material, and exam knowledge."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from scr.helper import (
    QDRANT_EXAMS_COLLECTION,
    QDRANT_MATERIALS_COLLECTION,
    QDRANT_PRIVATE_COLLECTION,
    RAG_EXAM_FINAL_TOP_K,
    RAG_MATERIAL_FINAL_TOP_K,
    RAG_MAX_CHUNK_CHARACTERS,
    RAG_PRIVATE_FINAL_TOP_K,
    RAG_RETRIEVAL_TOP_K,
)
from scr.observability import log_metric
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.embeddings.EmbeddingInterface import EmbeddingInterface
from scr.stores.embeddings.embeddingprovidorfactory import create_embedding_provider
from scr.stores.rerankers.reranker_factory import create_reranker
from scr.stores.rerankers.reranker_interface import RerankerInterface
from scr.stores.vectordb.vectordbinterface import VectorDatabaseInterface, VectorMatch
from scr.stores.vectordb.vectordbprovidorefactory import create_vector_database


@dataclass(frozen=True)
class RetrievedContext:
    text: str
    source: dict[str, Any]


@dataclass(frozen=True)
class RetrievedContextGroups:
    private_uploads: list[RetrievedContext]
    course_materials: list[RetrievedContext]
    exams: list[RetrievedContext]


class QdrantRetriever:
    """Retrieve only the sources an authenticated student is allowed to read."""

    def __init__(
        self,
        vector_database: VectorDatabaseInterface | None = None,
        embedder: EmbeddingInterface | None = None,
        reranker: RerankerInterface | None = None,
        max_chunk_characters: int = RAG_MAX_CHUNK_CHARACTERS,
    ):
        if max_chunk_characters <= 0:
            raise ValueError("max_chunk_characters must be positive")
        self._vector_database = vector_database
        self._embedder = embedder
        self._reranker = reranker
        self.max_chunk_characters = max_chunk_characters

    @property
    def vector_database(self) -> VectorDatabaseInterface:
        if self._vector_database is None:
            self._vector_database = create_vector_database()
        return self._vector_database

    @property
    def embedder(self) -> EmbeddingInterface:
        if self._embedder is None:
            self._embedder = create_embedding_provider()
        return self._embedder

    @property
    def reranker(self) -> RerankerInterface:
        if self._reranker is None:
            self._reranker = create_reranker()
        return self._reranker

    def retrieve_student_context(
        self,
        *,
        query: str,
        access: StudentAccessContext,
        include_private_uploads: bool,
        private_file_ids: list[str] | None,
    ) -> RetrievedContextGroups:
        """Embed the question once, then search the three isolated collections."""
        searches: dict[str, tuple[str, dict[str, str | bool | list[str]], int]] = {}
        if include_private_uploads:
            private_filters: dict[str, str | bool | list[str]] = {
                "resource_type": "private_upload",
                "owner_user_id": access.user_id,
            }
            if private_file_ids:
                private_filters["file_id"] = private_file_ids
            searches["private_uploads"] = (
                QDRANT_PRIVATE_COLLECTION,
                private_filters,
                RAG_PRIVATE_FINAL_TOP_K,
            )
        if access.course_offering_ids:
            offering_filters: dict[str, str | bool | list[str]] = {
                "course_offering_id": list(access.course_offering_ids),
                "published": True,
            }
            searches["course_materials"] = (
                QDRANT_MATERIALS_COLLECTION,
                {"resource_type": "course_material", **offering_filters},
                RAG_MATERIAL_FINAL_TOP_K,
            )
            searches["exams"] = (
                QDRANT_EXAMS_COLLECTION,
                {"resource_type": "exam_question", **offering_filters},
                RAG_EXAM_FINAL_TOP_K,
            )

        if not searches:
            return RetrievedContextGroups(private_uploads=[], course_materials=[], exams=[])

        # Resolve shared dependencies before the worker threads start. Apart
        # from avoiding duplicate clients, this validates configuration before
        # paying for an embedding that cannot be searched.
        database = self.vector_database
        query_vector = self.embedder.embed_query(query)

        def search_one(
            collection: str, filters: dict[str, str | bool | list[str]]
        ) -> list[VectorMatch]:
            started = perf_counter()
            matches = database.search(
                collection_name=collection,
                query_vector=query_vector,
                limit=RAG_RETRIEVAL_TOP_K,
                filters=filters,
            )
            log_metric(
                "qdrant_search",
                source_collection=collection,
                duration_ms=int((perf_counter() - started) * 1000),
                retrieved_candidates=len(matches),
            )
            return matches

        with ThreadPoolExecutor(max_workers=len(searches)) as executor:
            futures = {
                name: executor.submit(
                    search_one,
                    collection,
                    filters,
                )
                for name, (collection, filters, _) in searches.items()
            }
            matches = {name: future.result() for name, future in futures.items()}

        ranked = {}
        for name, (_, _, final_top_k) in searches.items():
            started = perf_counter()
            ranked[name] = self._rerank(query, matches[name], final_top_k, source_group=name)
            log_metric(
                "reranker",
                source_group=name,
                duration_ms=int((perf_counter() - started) * 1000),
                input_candidates=len(matches[name]),
                selected=len(ranked[name]),
            )
        return RetrievedContextGroups(
            private_uploads=ranked.get("private_uploads", []),
            course_materials=ranked.get("course_materials", []),
            exams=ranked.get("exams", []),
        )

    def _rerank(
        self,
        query: str,
        matches: list[VectorMatch],
        final_top_k: int,
        *,
        source_group: str,
    ) -> list[RetrievedContext]:
        contexts: list[RetrievedContext] = []
        for match in matches:
            text = match.payload.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            contexts.append(
                RetrievedContext(
                    text=text.strip()[: self.max_chunk_characters],
                    source={
                        "id": match.id,
                        "source_group": source_group,
                        "vector_score": round(match.score, 5),
                        "file_id": match.payload.get("file_id"),
                        "resource_id": match.payload.get("resource_id"),
                        "course_offering_id": match.payload.get("course_offering_id"),
                        "source": match.payload.get("source", {}),
                    },
                )
            )
        if not contexts:
            return []
        # Qdrant payloads already contain plain text. They go directly to the
        # cross-encoder; embedding them again would be both wrong and wasteful.
        scores = self.reranker.score(query, [context.text for context in contexts])
        ranked = sorted(zip(contexts, scores, strict=True), key=lambda item: item[1], reverse=True)
        return [
            RetrievedContext(
                text=context.text,
                source={**context.source, "reranker_score": round(float(score), 5)},
            )
            for context, score in ranked[:final_top_k]
        ]
