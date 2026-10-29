"""The chunk view reads Qdrant and the database and writes neither.

Qdrant is the in-memory client (no socket); the database is a SQLite file with
the real library tables.  Read-only is proved three ways: the client methods
touched are a subset of ``READ_ONLY_QDRANT_METHODS``, every point and row is
unchanged afterwards, and a write through the console's engine is refused by
the database itself.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from qdrant_client import QdrantClient
from qdrant_client.models import Distance, PointStruct, VectorParams
from sqlalchemy import create_engine, insert, select, text
from sqlalchemy.exc import OperationalError

from scr.DB.models.rag_library import RagLibraryJob, RagLibraryResource, RagLibraryVersion
from test.tools.dev_console._support import write_bridge_keyrings
from tools.dev_console.app import create_console_app
from tools.dev_console.chunks import (
    READ_ONLY_QDRANT_METHODS,
    DatabaseChunkReader,
    QdrantChunkReader,
    make_read_only_engine,
    manifest_chunks,
    read_only_statement,
    summarize_lengths,
)
from tools.dev_console.config import ConsoleSettings
from tools.dev_console.signing import ConsoleSigner

RESOURCE = UUID("11111111-1111-4111-8111-111111111111")
VERSION = UUID("22222222-2222-4222-8222-222222222222")
OTHER_VERSION = UUID("33333333-3333-4333-8333-333333333333")


class RecordingClient:
    """Passes every call to the real client and records which methods were used."""

    def __init__(self, client: QdrantClient) -> None:
        self._client = client
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> Any:
        attribute = getattr(self._client, name)
        if callable(attribute):
            def call(*args: Any, **kwargs: Any) -> Any:
                self.calls.append(name)
                return attribute(*args, **kwargs)
            return call
        return attribute


def _payload(version: UUID, index: int, text_value: str, page: int) -> dict[str, Any]:
    return {
        "resource_id": str(RESOURCE), "version_id": str(version), "chunk_index": index,
        "page": page, "pages": [page], "text": text_value, "scope": "public", "course_ref": "c",
    }


def _qdrant() -> QdrantClient:
    client = QdrantClient(":memory:")
    for name in ("university_materials", "student_materials_hybrid_v1"):
        client.create_collection(name, vectors_config=VectorParams(size=4, distance=Distance.COSINE))
    # Inserted out of order on purpose: the view must order by chunk_index.
    points = [
        PointStruct(id=str(uuid4()), vector=[0.1, 0.2, 0.3, 0.4], payload=_payload(VERSION, index, f"chunk {index} " * (index + 1), index + 1))
        for index in (2, 0, 1)
    ]
    points.append(PointStruct(id=str(uuid4()), vector=[0.4, 0.3, 0.2, 0.1], payload=_payload(OTHER_VERSION, 0, "other version", 9)))
    client.upsert("university_materials", points=points)
    client.upsert("student_materials_hybrid_v1", points=[
        PointStruct(id=str(uuid4()), vector=[0.1, 0.1, 0.1, 0.1], payload=_payload(VERSION, 0, "hybrid copy", 1)),
    ])
    return client


def _snapshot(client: QdrantClient) -> dict[str, list]:
    state = {}
    for collection in client.get_collections().collections:
        points, _ = client.scroll(collection.name, limit=1_000, with_payload=True, with_vectors=True)
        state[collection.name] = sorted((str(p.id), json.dumps(p.payload, sort_keys=True), p.vector) for p in points)
    return state


def test_qdrant_chunks_of_one_version_are_ordered_and_reads_only() -> None:
    real = _qdrant()
    before = _snapshot(real)
    client = RecordingClient(real)

    collections = QdrantChunkReader(client).chunks(version_id=VERSION)

    by_name = {item["collection"]: item for item in collections}
    assert set(by_name) == {
        "university_materials", "student_materials", "university_materials_hybrid_v1", "student_materials_hybrid_v1",
    }
    assert by_name["student_materials"]["exists"] is False
    dense = by_name["university_materials"]
    assert [chunk["chunk_index"] for chunk in dense["chunks"]] == [0, 1, 2]
    assert [chunk["page"] for chunk in dense["chunks"]] == [1, 2, 3]
    assert [chunk["length"] for chunk in dense["chunks"]] == [len("chunk 0 "), len("chunk 1 " * 2), len("chunk 2 " * 3)]
    assert dense["versions"] == [str(VERSION)] and dense["count"] == 3 and dense["truncated"] is False
    assert "text" not in dense["chunks"][0]["payload"]
    assert dense["chunks"][0]["payload"]["resource_id"] == str(RESOURCE)
    assert by_name["student_materials_hybrid_v1"]["chunks"][0]["text"] == "hybrid copy"

    assert set(client.calls) <= READ_ONLY_QDRANT_METHODS
    assert _snapshot(real) == before


def test_qdrant_chunks_by_resource_cover_every_version() -> None:
    collections = QdrantChunkReader(_qdrant()).chunks(resource_id=RESOURCE)
    dense = next(item for item in collections if item["collection"] == "university_materials")
    assert dense["versions"] == sorted([str(VERSION), str(OTHER_VERSION)])
    assert dense["count"] == 4


def test_exactly_one_selector_is_required() -> None:
    with pytest.raises(ValueError):
        QdrantChunkReader(_qdrant()).chunks()
    with pytest.raises(ValueError):
        QdrantChunkReader(_qdrant()).chunks(version_id=VERSION, resource_id=RESOURCE)


_MANIFEST = json.dumps({
    "format": "library-extraction-v3",
    "chunks": [
        {"index": 1, "text": "second", "page": 2, "pages": [2], "token_count": 3},
        {"index": 0, "text": "first chunk", "page": 1, "pages": [1], "token_count": 5},
    ],
})


def _database(tmp_path) -> str:
    url = f"sqlite:///{tmp_path / 'library.db'}"
    engine = create_engine(url)
    for table in (RagLibraryResource.__table__, RagLibraryVersion.__table__, RagLibraryJob.__table__):
        table.create(engine)
    with engine.begin() as connection:
        connection.execute(insert(RagLibraryResource).values(
            id=RESOURCE, scope="public", course_ref="course:x", title="Cardiology notes",
            active_version_id=VERSION, publication_state="published", created_by_user_id="mod@example.invalid",
        ))
        connection.execute(insert(RagLibraryVersion).values(
            id=VERSION, resource_id=RESOURCE, version_number=1, state="indexed", extraction_manifest=_MANIFEST,
            source_name="notes.pdf", original_retention="delete", created_by_user_id="mod@example.invalid",
        ))
        connection.execute(insert(RagLibraryJob).values(
            id=uuid4(), job_key="job-1", resource_id=RESOURCE, version_id=VERSION, kind="index", state="succeeded",
        ))
    engine.dispose()
    return url


def test_database_view_returns_the_manifest_chunks_in_order(tmp_path) -> None:
    engine = make_read_only_engine(_database(tmp_path))
    reader = DatabaseChunkReader(engine)

    by_version = reader.version(version_id=VERSION)
    by_resource = reader.version(resource_id=RESOURCE)

    assert by_version == by_resource
    assert by_version["found"] is True
    assert by_version["resource"]["title"] == "Cardiology notes"
    assert by_version["version"]["state"] == "indexed"
    assert by_version["manifest_format"] == "library-extraction-v3"
    assert [(c["chunk_index"], c["text"], c["page"], c["length"]) for c in by_version["chunks"]] == [
        (0, "first chunk", 1, 11), (1, "second", 2, 6),
    ]
    assert by_version["chunks"][0]["payload"]["token_count"] == 5
    assert [job["state"] for job in by_version["jobs"]] == ["succeeded"]
    assert reader.version(version_id=OTHER_VERSION) == {"found": False}
    assert [row["title"] for row in reader.recent_versions(limit=5)] == ["Cardiology notes"]


def test_the_console_engine_cannot_write(tmp_path) -> None:
    engine = make_read_only_engine(_database(tmp_path))
    with pytest.raises(OperationalError):
        with engine.begin() as connection:
            connection.execute(text("DELETE FROM rag_library_versions"))
    with engine.connect() as connection:
        assert connection.execute(select(RagLibraryVersion.id)).scalars().all() == [VERSION]


def test_the_server_side_read_only_statement_per_dialect() -> None:
    assert read_only_statement("sqlite") == "PRAGMA query_only = ON"
    assert read_only_statement("mysql") == "SET SESSION TRANSACTION READ ONLY"
    assert read_only_statement("mariadb") == "SET SESSION TRANSACTION READ ONLY"


def test_manifest_parsing_and_length_summary() -> None:
    assert manifest_chunks(None) == (None, [])
    assert manifest_chunks("not json") == ("manifest_unreadable", [])
    assert manifest_chunks(json.dumps({"chunks": "x"})) == ("manifest_unreadable", [])
    _format, chunks = manifest_chunks(_MANIFEST)
    assert summarize_lengths(chunks) == {"count": 2, "min": 6, "max": 11, "total": 17}
    assert summarize_lengths([]) == {"count": 0, "min": 0, "max": 0, "total": 0}


def test_the_chunks_endpoint_combines_both_sources_read_only(tmp_path) -> None:
    real = _qdrant()
    before = _snapshot(real)
    client = RecordingClient(real)
    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings(keyring_dir=keyrings)
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        upstream=httpx.MockTransport(lambda request: httpx.Response(599)),
        qdrant_client=client,
        database_engine=make_read_only_engine(_database(tmp_path)),
    )

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18090") as http:
            return (
                await http.get("/dev-console/api/chunks", params={"version_id": str(VERSION)}),
                await http.get("/dev-console/api/versions"),
                await http.get("/dev-console/chunks"),
            )

    chunks, versions, page = asyncio.run(go())
    payload = chunks.json()
    dense = next(item for item in payload["qdrant"]["collections"] if item["collection"] == "university_materials")
    assert [chunk["chunk_index"] for chunk in dense["chunks"]] == [0, 1, 2]
    assert dense["lengths"]["count"] == 3
    assert [chunk["text"] for chunk in payload["database"]["chunks"]] == ["first chunk", "second"]
    assert payload["database"]["lengths"] == {"count": 2, "min": 6, "max": 11, "total": 17}
    assert versions.json()["versions"][0]["version_id"] == str(VERSION)
    assert page.status_code == 200 and "/dev-console/api/chunks" in page.text
    assert set(client.calls) <= READ_ONLY_QDRANT_METHODS
    assert _snapshot(real) == before


def test_a_failing_source_is_a_fixed_code_never_its_message(tmp_path) -> None:
    class Broken:
        def collection_exists(self, **_kwargs):
            raise RuntimeError("connection to http://user:hunter2@qdrant failed")

    keyrings = write_bridge_keyrings(tmp_path / "keys")
    settings = ConsoleSettings(keyring_dir=keyrings)
    broken_engine = create_engine("sqlite:///" + str(tmp_path / "missing" / "nope.db"))
    app = create_console_app(
        settings,
        signer=ConsoleSigner.from_keyring_dir(keyrings, api_authority=settings.api_authority),
        qdrant_client=Broken(),
        database_engine=broken_engine,
    )

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18090") as http:
            return await http.get("/dev-console/api/chunks", params={"version_id": str(VERSION)})

    response = asyncio.run(go())
    assert response.json()["qdrant"] == {"available": False, "error": "dev_console_qdrant_unavailable"}
    assert response.json()["database"] == {"available": False, "error": "dev_console_database_unavailable"}
    assert "hunter2" not in response.text
