"""Read-only views of a library version's chunks: Qdrant points and the DB manifest.

Chunks live in two places.  The worker writes one Qdrant point per chunk
(``scr/stores/library/pipeline.py`` ``build_vector_points`` /
``build_hybrid_vector_points``: ``chunk_index``, ``page``, ``pages``,
``source_spans``, ``text`` ...), and it persists the same ordered chunk list in
``rag_library_versions.extraction_manifest`` (``"chunks"``), which a reindex
reuses.  This module reads both and writes neither:

* Qdrant is reached only through ``collection_exists`` and ``scroll``
  (``READ_ONLY_QDRANT_METHODS``), never ``upsert``/``delete``/``create``;
* the database engine marks every connection read-only at the server
  (``SET SESSION TRANSACTION READ ONLY`` on MariaDB, ``PRAGMA query_only`` on
  SQLite) and issues ``SELECT`` statements only.

Errors are fixed codes: a driver message could quote a URL or a row.
"""
from __future__ import annotations

import json
from typing import Any, Iterable
from uuid import UUID

from qdrant_client.models import FieldCondition, Filter, MatchValue
from sqlalchemy import create_engine, event, select
from sqlalchemy.engine import Engine

from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from scr.stores.library.hybrid_qdrant import (
    HYBRID_INDEX_PROFILE,
    HYBRID_STUDENT_COLLECTION,
    HYBRID_UNIVERSITY_COLLECTION,
)
from scr.stores.library.qdrant import STUDENT_COLLECTION, UNIVERSITY_COLLECTION

#: Every physical library collection and the index profile it serves.
COLLECTIONS: tuple[tuple[str, str], ...] = (
    (UNIVERSITY_COLLECTION, "dense-v1"),
    (STUDENT_COLLECTION, "dense-v1"),
    (HYBRID_UNIVERSITY_COLLECTION, HYBRID_INDEX_PROFILE),
    (HYBRID_STUDENT_COLLECTION, HYBRID_INDEX_PROFILE),
)
READ_ONLY_QDRANT_METHODS = frozenset({"collection_exists", "scroll"})
SCROLL_PAGE = 256
MAX_CHUNKS_PER_COLLECTION = 4_000
MAX_RECENT_VERSIONS = 100


def _chunk_entry(*, text: Any, payload: dict[str, Any], point_id: str | None = None) -> dict[str, Any]:
    body = text if isinstance(text, str) else ""
    entry: dict[str, Any] = {
        "chunk_index": payload.get("chunk_index", payload.get("index")),
        "page": payload.get("page"),
        "pages": payload.get("pages"),
        "length": len(body),
        "text": body,
        "payload": {key: value for key, value in payload.items() if key != "text"},
    }
    if point_id is not None:
        entry["point_id"] = point_id
        entry["version_id"] = payload.get("version_id")
    return entry


class QdrantChunkReader:
    """Scroll one version's (or one resource's) points out of every library collection."""

    def __init__(self, client: Any) -> None:
        self._client = client

    def chunks(self, *, version_id: UUID | None = None, resource_id: UUID | None = None) -> list[dict[str, Any]]:
        if (version_id is None) == (resource_id is None):
            raise ValueError("exactly one of version_id or resource_id is required")
        key, value = ("version_id", version_id) if version_id is not None else ("resource_id", resource_id)
        flt = Filter(must=[FieldCondition(key=key, match=MatchValue(value=str(value)))])
        collections: list[dict[str, Any]] = []
        for name, profile in COLLECTIONS:
            if not self._client.collection_exists(collection_name=name):
                collections.append({"collection": name, "index_profile": profile, "exists": False, "chunks": []})
                continue
            entries: list[dict[str, Any]] = []
            offset = None
            truncated = False
            while True:
                points, offset = self._client.scroll(
                    collection_name=name,
                    scroll_filter=flt,
                    limit=SCROLL_PAGE,
                    offset=offset,
                    with_payload=True,
                    with_vectors=False,
                )
                for point in points:
                    payload = dict(point.payload or {})
                    entries.append(_chunk_entry(text=payload.get("text"), payload=payload, point_id=str(point.id)))
                if offset is None:
                    break
                if len(entries) >= MAX_CHUNKS_PER_COLLECTION:
                    truncated = True
                    break
            entries.sort(key=lambda item: (str(item.get("version_id")), _sortable(item.get("chunk_index"))))
            collections.append({
                "collection": name,
                "index_profile": profile,
                "exists": True,
                "count": len(entries),
                "truncated": truncated,
                "versions": sorted({str(item.get("version_id")) for item in entries}),
                "chunks": entries,
            })
        return collections


def _sortable(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 1 << 62


def read_only_statement(dialect_name: str) -> str:
    """The per-connection statement after which the server refuses every write."""

    return "PRAGMA query_only = ON" if dialect_name == "sqlite" else "SET SESSION TRANSACTION READ ONLY"


def make_read_only_engine(url: str) -> Engine:
    """An engine whose every connection the *server* refuses to write through."""

    if url.startswith("sqlite"):
        engine = create_engine(url)
    else:
        engine = create_engine(url, pool_pre_ping=True, pool_size=1, max_overflow=0, pool_recycle=1_800)
    statement = read_only_statement(engine.dialect.name)

    @event.listens_for(engine, "connect")
    def _mark_read_only(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        try:
            cursor.execute(statement)
        finally:
            cursor.close()

    return engine


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _row(mapping: Any) -> dict[str, Any]:
    return {key: (str(value) if isinstance(value, UUID) else _iso(value)) for key, value in dict(mapping).items()}


def manifest_chunks(manifest: str | None) -> tuple[str | None, list[dict[str, Any]]]:
    """The ordered chunk records of a persisted extraction manifest, or none."""

    if not isinstance(manifest, str) or not manifest:
        return None, []
    try:
        decoded = json.loads(manifest)
    except ValueError:
        return "manifest_unreadable", []
    records = decoded.get("chunks") if isinstance(decoded, dict) else None
    if not isinstance(records, list):
        return "manifest_unreadable", []
    chunks = [_chunk_entry(text=record.get("text"), payload=record) for record in records if isinstance(record, dict)]
    chunks.sort(key=lambda item: _sortable(item.get("chunk_index")))
    return decoded.get("format") if isinstance(decoded.get("format"), str) else None, chunks


_VERSION_COLUMNS = (
    RagLibraryVersion.id,
    RagLibraryVersion.resource_id,
    RagLibraryVersion.version_number,
    RagLibraryVersion.state,
    RagLibraryVersion.index_profile,
    RagLibraryVersion.source_kind,
    RagLibraryVersion.source_name,
    RagLibraryVersion.source_media_type,
    RagLibraryVersion.text_digest,
    RagLibraryVersion.index_verified_at,
    RagLibraryVersion.created_by_user_id,
    RagLibraryVersion.created_at,
)
_RESOURCE_COLUMNS = (
    RagLibraryResource.id,
    RagLibraryResource.scope,
    RagLibraryResource.owner_user_id,
    RagLibraryResource.course_ref,
    RagLibraryResource.chapter_ref,
    RagLibraryResource.title,
    RagLibraryResource.active_version_id,
    RagLibraryResource.publication_state,
    RagLibraryResource.created_at,
)
_JOB_COLUMNS = (
    RagLibraryJob.id,
    RagLibraryJob.kind,
    RagLibraryJob.state,
    RagLibraryJob.attempts,
    RagLibraryJob.failure_code,
    RagLibraryJob.created_at,
    RagLibraryJob.completed_at,
)


class DatabaseChunkReader:
    """``SELECT``-only reads of the library tables over a read-only engine."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def recent_versions(self, *, limit: int = 25) -> list[dict[str, Any]]:
        bounded = max(1, min(int(limit), MAX_RECENT_VERSIONS))
        statement = (
            select(
                RagLibraryVersion.id.label("version_id"),
                RagLibraryVersion.resource_id,
                RagLibraryVersion.version_number,
                RagLibraryVersion.state,
                RagLibraryVersion.index_profile,
                RagLibraryVersion.source_name,
                RagLibraryVersion.created_at,
                RagLibraryResource.title,
                RagLibraryResource.scope,
                RagLibraryResource.owner_user_id,
            )
            .join(RagLibraryResource, RagLibraryResource.id == RagLibraryVersion.resource_id)
            .order_by(RagLibraryVersion.created_at.desc())
            .limit(bounded)
        )
        with self._engine.connect() as connection:
            rows = [_row(row) for row in connection.execute(statement).mappings()]
            connection.rollback()
        return rows

    def version(self, *, version_id: UUID | None = None, resource_id: UUID | None = None) -> dict[str, Any]:
        """Resource, versions, jobs and manifest chunks for one version.

        With ``resource_id`` the shown version is the resource's active one,
        else its newest.
        """

        if (version_id is None) == (resource_id is None):
            raise ValueError("exactly one of version_id or resource_id is required")
        with self._engine.connect() as connection:
            if version_id is not None:
                owner = connection.execute(
                    select(RagLibraryVersion.resource_id).where(RagLibraryVersion.id == version_id)
                ).scalar_one_or_none()
                if owner is None:
                    connection.rollback()
                    return {"found": False}
                resource_id = owner
            resource = connection.execute(
                select(*_RESOURCE_COLUMNS).where(RagLibraryResource.id == resource_id)
            ).mappings().one_or_none()
            if resource is None:
                connection.rollback()
                return {"found": False}
            versions = [
                _row(row)
                for row in connection.execute(
                    select(*_VERSION_COLUMNS)
                    .where(RagLibraryVersion.resource_id == resource_id)
                    .order_by(RagLibraryVersion.version_number.desc())
                ).mappings()
            ]
            if version_id is None:
                active = resource["active_version_id"]
                version_id = active if active is not None else (UUID(versions[0]["id"]) if versions else None)
            selected = None
            manifest_format, chunks = None, []
            jobs: list[dict[str, Any]] = []
            if version_id is not None:
                detail = connection.execute(
                    select(*_VERSION_COLUMNS, RagLibraryVersion.extraction_manifest).where(RagLibraryVersion.id == version_id)
                ).mappings().one_or_none()
                if detail is not None:
                    selected = _row({key: value for key, value in dict(detail).items() if key != "extraction_manifest"})
                    manifest_format, chunks = manifest_chunks(detail["extraction_manifest"])
                    jobs = [
                        _row(row)
                        for row in connection.execute(
                            select(*_JOB_COLUMNS)
                            .where(RagLibraryJob.version_id == version_id)
                            .order_by(RagLibraryJob.created_at.desc())
                        ).mappings()
                    ]
            connection.rollback()
        return {
            "found": True,
            "resource": _row(resource),
            "versions": versions,
            "version": selected,
            "jobs": jobs,
            "manifest_format": manifest_format,
            "chunks": chunks,
        }


def summarize_lengths(chunks: Iterable[dict[str, Any]]) -> dict[str, int]:
    lengths = [int(item.get("length") or 0) for item in chunks]
    if not lengths:
        return {"count": 0, "min": 0, "max": 0, "total": 0}
    return {"count": len(lengths), "min": min(lengths), "max": max(lengths), "total": sum(lengths)}
