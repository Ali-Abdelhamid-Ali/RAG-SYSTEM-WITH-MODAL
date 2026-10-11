"""Private student-file routes over the isolated library runtime.

The legacy parent catalog/queue branches (and the ``DataController`` they
called) were retired on 2026-10-06.  These tests pin the only remaining path:
a signed library actor, then the library service -- and, with no library
runtime mounted, a 503 ``library_not_configured`` before any body is read.
"""
from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from scr.controllers.basecontroller import DomainError
from scr.routes import data
from scr.integrations.library_api import LibraryJobAcceptance, ResolvedLibraryActor
from scr.stores.library.contracts import (
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    LibraryPrivateResourceItem,
    LibraryPrivateResourcePage,
)


def _app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError) -> JSONResponse:
        return JSONResponse(status_code=error.status_code, content={"error": error.error_code})

    app.include_router(data.router, prefix="/v1")
    return app


# ---------------------------------------------------------------------------
# No library runtime mounted: one clear 503, before any request body is read.
# ---------------------------------------------------------------------------

_NO_RUNTIME_REQUESTS = [
    ("POST", "/v1/data/documents", {"data": {"course_ref": "course/hash", "idempotency_key": "k" * 16},
                                    "files": {"file": ("notes.txt", b"synthetic", "text/plain")}}),
    ("POST", "/v1/data/web", {"json": {"url": "https://example.invalid/page", "course_ref": "course/hash",
                                       "idempotency_key": "k" * 16}}),
    ("GET", "/v1/data/my-files", {"params": {"course_ref": "course/hash"}}),
    ("DELETE", f"/v1/data/my-files/{uuid4()}", {}),
    ("POST", f"/v1/data/my-files/{uuid4()}/reindex", {}),
    ("GET", "/v1/data/library/tree", {}),
]


@pytest.mark.parametrize(("method", "path", "kwargs"), _NO_RUNTIME_REQUESTS,
                         ids=[f"{m} {p.split('/v1/data/')[1].split('/')[0]}" for m, p, _ in _NO_RUNTIME_REQUESTS])
def test_without_a_library_runtime_every_formerly_legacy_route_answers_503_library_not_configured(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, kwargs: dict
) -> None:
    """The real ``resolve_library_actor`` refuses; no legacy port is consulted."""

    def no_read(_file):  # pragma: no cover - the refusal must come first
        raise AssertionError("the upload was read before the runtime refusal")

    class _NoService:
        def __init__(self, _runtime):  # pragma: no cover - the refusal must come first
            raise AssertionError("the library service was built without a runtime")

    monkeypatch.setattr(data, "read_upload_limited", no_read)
    monkeypatch.setattr(data, "LibraryApiService", _NoService)
    app = _app()
    assert getattr(app.state, "rag_library_runtime", None) is None
    with TestClient(app) as client:
        response = client.request(method, path, **kwargs)

    assert response.status_code == 503
    assert response.json() == {"detail": "library_not_configured"}


# ``test_web_ingest_request_no_longer_accepts_the_retired_chat_id_field`` moved
# to its scheme's mirror, ``test/scr/routes/schemes/test_data.py`` (2026-10-06).


def test_web_route_rejects_invalid_url_before_resolving_an_actor(monkeypatch: pytest.MonkeyPatch) -> None:
    async def resolve(_request: Request, *, purpose):  # pragma: no cover - validation stops first
        raise AssertionError("an invalid body reached actor resolution")

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    with TestClient(_app()) as client:
        response = client.post("/v1/data/web", json={"url": "not-a-url", "course_ref": "course/hash"})

    assert response.status_code == 422


# ---------------------------------------------------------------------------
# Library runtime mounted.
# ---------------------------------------------------------------------------


def test_document_route_uses_explicit_library_runtime_without_touching_legacy_parent_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def stage_file(self, **kwargs):
            assert kwargs["actor"] == actor
            assert (kwargs["scope"], kwargs["course_ref"], kwargs["chapter_ref"]) == (
                "private", "course/hash", "chapter/a"
            )
            assert kwargs["content"] == b"isolated library notes"
            assert kwargs["idempotency_key"] == "library-upload-key-0010"
            return LibraryJobAcceptance(uuid4(), uuid4(), uuid4(), "pending")

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post(
            "/v1/data/documents",
            data={"course_ref": "course/hash", "chapter_ref": "chapter/a", "title": "Notes", "idempotency_key": "library-upload-key-0010"},
            files={"file": ("notes.txt", b"isolated library notes", "text/plain")},
        )

    assert response.status_code == 202
    payload = response.json()
    assert payload["status"] == "pending"
    assert set(payload) >= {"job_id", "resource_id", "version_id"}


def test_library_private_delete_returns_only_durable_cleanup_acceptances(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, cleanup_job_id = uuid4(), uuid4(), uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def request_resource_deletion(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            return (LibraryJobAcceptance(cleanup_job_id, resource_id, version_id, "pending"),)

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.delete(f"/v1/data/my-files/{resource_id}")

    assert response.status_code == 202
    assert response.json() == {
        "status": "deletion_pending",
        "jobs": [{
            "job_id": str(cleanup_job_id),
            "status": "pending",
            "file_id": None,
            "resource_id": str(resource_id),
            "version_id": str(version_id),
        }],
    }


def test_library_private_list_uses_owner_scoped_keyset_page_and_returns_truthful_unknown_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))
    first_id, next_id = uuid4(), uuid4()
    created = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def list_private_resources_page(self, **kwargs):
            assert kwargs == {"actor": actor, "course_ref": "course/hash", "cursor": None, "limit": 1}
            return LibraryPrivateResourcePage(
                items=(LibraryPrivateResourceItem(
                    resource_id=first_id, active_version_id=None, course_ref="course/hash",
                    chapter_ref=None, title="Biology notes", state="pending",
                    source_name="notes.txt", source_media_type="text/plain", created_at=created,
                ),),
                next_cursor=(created, next_id),
            )

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.get("/v1/data/my-files?course_ref=course/hash&limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["items"] == [{
        "file_id": str(first_id), "filename": "notes.txt", "token_count": None,
        "storage_mode": "library", "created_at": created.isoformat(), "status": "pending",
        "source_size_bytes": None, "content_type": "text/plain", "origin_chat_id": None,
    }]
    assert payload["total"] is None
    assert data._decode_library_cursor(payload["next_cursor"]) == (created, next_id)


def test_library_private_list_rejects_malformed_cursor_without_catalog_access(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    app.state.rag_library_runtime = object()
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        return ResolvedLibraryActor(actor=actor, runtime=app.state.rag_library_runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is app.state.rag_library_runtime

        def list_private_resources_page(self, **_kwargs):  # pragma: no cover - invalid cursor stops first
            raise AssertionError("malformed cursor reached storage")

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.get("/v1/data/my-files?course_ref=course/hash&cursor=not-a-cursor")

    assert response.status_code == 400


def test_library_tree_uses_library_actor_and_never_reads_the_legacy_file_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))
    node_id = uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime
            self.management = type("Management", (), {
                "list_tree": lambda _self, **kwargs: (
                    [type("Node", (), {
                        "id": node_id, "local_alias": "course/cells", "kind": "course",
                        "title": "Cells", "display_title": None, "parent_id": None,
                        "course_ref": "course/hash",
                    })()],
                    kwargs,
                )[0]
            })()

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.get("/v1/data/library/tree?course_ref=course/hash")

    assert response.status_code == 200
    assert response.json()["items"] == [{
        "id": str(node_id), "local_alias": "course/cells", "kind": "course",
        "title": "Cells", "display_title": None, "parent_id": None, "course_ref": "course/hash",
    }]


def test_library_private_web_stages_url_metadata_without_legacy_web_importer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime): assert actual_runtime is runtime
        def stage_web(self, **kwargs):
            assert kwargs["actor"] == actor
            assert kwargs["scope"] == "private"
            assert kwargs["source_url"] == "https://example.invalid/page"
            assert kwargs["idempotency_key"] == "library-private-web-key"
            return LibraryJobAcceptance(uuid4(), uuid4(), uuid4(), "pending")

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post("/v1/data/web", json={
            "course_ref": "course/hash", "url": "https://example.invalid/page",
            "idempotency_key": "library-private-web-key",
        })

    assert response.status_code == 202
    assert response.json()["status"] == "pending"


def test_library_private_download_uses_authorized_store_bytes_without_exposing_storage_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id = uuid4(), uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime): assert actual_runtime is runtime
        def private_download(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            return (
                type("Download", (), {
                    "resource_id": resource_id, "version_id": version_id,
                    "source_name": "notes.txt", "source_media_type": "text/plain",
                    "relative_path": "private/never-visible",
                })(),
                b"authorized original",
            )

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.get(f"/v1/data/my-files/{resource_id}/download")

    assert response.status_code == 200
    assert response.content == b"authorized original"
    assert response.headers["content-type"].startswith("text/plain")
    assert "notes.txt" in response.headers["content-disposition"]
    assert "never-visible" not in response.headers["content-disposition"]


def test_library_private_reindex_stages_an_owner_scoped_immutable_version_without_legacy_ports(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("synthetic.student@example.invalid", frozenset(), frozenset({"course/hash"}))
    resource_id, version_id, job_id = uuid4(), uuid4(), uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def retry_active_resource(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            return LibraryJobAcceptance(job_id, resource_id, version_id, "pending")

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post(f"/v1/data/my-files/{resource_id}/reindex")

    assert response.status_code == 202
    assert response.json() == {
        "job_id": str(job_id), "file_id": None, "resource_id": str(resource_id),
        "version_id": str(version_id), "status": "pending",
    }


@pytest.mark.parametrize("error, expected_status", [
    (LibraryAccessDenied("foreign private resource"), 403),
    (LibraryConflict("resource has no active indexed version"), 409),
])
def test_library_private_reindex_fails_closed_for_foreign_or_nonready_resource(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected_status: int,
) -> None:
    app = _app()
    runtime = object()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("enrolled.student@example.invalid", frozenset(), frozenset({"course/enrolled"}))
    resource_id = uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def retry_active_resource(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            raise error

    monkeypatch.setattr(data, "resolve_library_actor", resolve)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post(f"/v1/data/my-files/{resource_id}/reindex")

    assert response.status_code == expected_status


def test_library_private_reindex_stops_before_service_when_fresh_enrollment_resolution_denies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    app.state.rag_library_runtime = object()
    service_calls: list[object] = []

    async def denied(_request: Request, *, purpose):
        assert purpose.value == "library"
        raise HTTPException(status_code=403, detail="forbidden")

    class _LibraryService:
        def __init__(self, _runtime):
            service_calls.append(_runtime)

    monkeypatch.setattr(data, "resolve_library_actor", denied)
    monkeypatch.setattr(data, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post(f"/v1/data/my-files/{uuid4()}/reindex")

    assert response.status_code == 403
    assert service_calls == []


