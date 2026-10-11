"""Library-admin route composition: signed moderator actor first, no other path.

The legacy parent resource-catalog branches (and ``ProjectController``) were
retired on 2026-10-06; with no library runtime mounted every route answers 503
``library_not_configured`` before a body byte is read.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from scr.controllers.basecontroller import DomainError
from scr.integrations.library_api import LibraryJobAcceptance, ResolvedLibraryActor
from scr.routes import project
from scr.stores.library.contracts import LibraryActor


def _bare_app() -> FastAPI:
    app = FastAPI()

    @app.exception_handler(DomainError)
    async def domain_error(_request: Request, error: DomainError) -> JSONResponse:
        return JSONResponse(status_code=error.status_code, content={"error": error.error_code})

    app.include_router(project.router, prefix="/v1")
    return app


def _app() -> FastAPI:
    app = _bare_app()
    app.state.rag_library_runtime = object()
    return app


_NO_RUNTIME_REQUESTS = [
    ("POST", "/v1/admin/academic-resources", {
        "data": {"course_ref": "course/hash", "chapter_ref": "chapter/a", "idempotency_key": "k" * 16},
        "files": {"file": ("lecture.txt", b"synthetic", "text/plain")}}),
    ("PATCH", f"/v1/admin/academic-resources/{uuid4()}/publication", {"json": {"published": False}}),
    ("DELETE", f"/v1/admin/academic-resources/{uuid4()}", {}),
    ("POST", f"/v1/admin/academic-resources/{uuid4()}/reindex", {}),
    ("GET", "/v1/admin/academic-resources/tree", {}),
]


@pytest.mark.parametrize(("method", "path", "kwargs"), _NO_RUNTIME_REQUESTS,
                         ids=["upload", "publication", "delete", "reindex", "tree"])
def test_without_a_library_runtime_every_formerly_legacy_admin_route_answers_503(
    monkeypatch: pytest.MonkeyPatch, method: str, path: str, kwargs: dict
) -> None:
    def no_read(_file):  # pragma: no cover - the refusal must come first
        raise AssertionError("the upload was read before the runtime refusal")

    class _NoService:
        def __init__(self, _runtime):  # pragma: no cover - the refusal must come first
            raise AssertionError("the library service was built without a runtime")

    monkeypatch.setattr(project, "read_upload_limited", no_read)
    monkeypatch.setattr(project, "LibraryApiService", _NoService)
    with TestClient(_bare_app()) as client:
        response = client.request(method, path, **kwargs)

    assert response.status_code == 503
    assert response.json() == {"detail": "library_not_configured"}


def test_library_public_upload_uses_admin_actor_and_signed_body_idempotency(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = app.state.rag_library_runtime
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def stage_file(self, **kwargs):
            assert kwargs["actor"] == actor
            assert (kwargs["scope"], kwargs["course_ref"], kwargs["chapter_ref"]) == (
                "public", "course/hash", "chapter/a"
            )
            assert kwargs["idempotency_key"] == "library-public-key-001"
            assert kwargs["content"] == b"safe course source"
            return LibraryJobAcceptance(uuid4(), uuid4(), uuid4(), "pending")

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)

    with TestClient(app) as client:
        response = client.post(
            "/v1/admin/academic-resources",
            data={
                "course_ref": "course/hash",
                "chapter_ref": "chapter/a",
                "title": "Cell biology",
                "idempotency_key": "library-public-key-001",
            },
            files={"file": ("cells.txt", b"safe course source", "text/plain")},
        )

    assert response.status_code == 202
    assert response.json()["status"] == "pending"


def test_library_public_upload_requires_idempotency_before_it_reads_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))
    read_attempts: list[object] = []

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=app.state.rag_library_runtime)

    async def should_not_read(file):
        read_attempts.append(file)
        return b"unexpected"

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "read_upload_limited", should_not_read)

    with TestClient(app) as client:
        response = client.post(
            "/v1/admin/academic-resources",
            data={"course_ref": "course/hash", "chapter_ref": "chapter/a"},
            files={"file": ("cells.txt", b"safe course source", "text/plain")},
        )

    assert response.status_code == 400
    assert read_attempts == []


def test_library_public_delete_returns_fenced_cleanup_jobs_without_legacy_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = app.state.rag_library_runtime
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))
    resource_id, version_id, cleanup_job_id = uuid4(), uuid4(), uuid4()

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def request_resource_deletion(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            return (LibraryJobAcceptance(cleanup_job_id, resource_id, version_id, "pending"),)

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.delete(f"/v1/admin/academic-resources/{resource_id}")

    assert response.status_code == 202
    assert response.json()["jobs"][0]["job_id"] == str(cleanup_job_id)


def test_library_admin_tree_and_version_routes_use_a_signed_moderator_actor_and_management_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = app.state.rag_library_runtime
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))
    node_id, resource_id, version_id = uuid4(), uuid4(), uuid4()
    created = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    node = SimpleNamespace(
        id=node_id, local_alias="chapter/cells", kind="chapter", title="Cells",
        display_title=None, parent_id=None, course_ref="course/hash",
    )
    resource = SimpleNamespace(
        id=resource_id, scope="public", course_ref="course/hash", chapter_ref="chapter/cells",
        title="Cell biology", publication_state="draft", active_version_id=None, created_at=created,
    )
    version = SimpleNamespace(
        id=version_id, version_number=1, state="ready", source_name="cells.txt",
        source_media_type="text/plain", source_kind="file", indexed_text_digest="digest",
        text_digest="digest", created_at=created,
    )
    preview = SimpleNamespace(
        resource_id=resource_id, version_id=version_id, version_number=1, state="ready",
        indexed=True, preview_text="safe extracted preview", truncated=True,
        chunking={"algorithm": "sentence-window-semantic-v2"}, chunking_fingerprint="a" * 64,
        chunks=(SimpleNamespace(
            index=0, text="safe chunk", page=3, pages=(3,), token_count=4, boundary_reason="document_end",
            source_spans=(SimpleNamespace(page=3, start=0, end=10),),
        ),),
    )
    calls: list[tuple[str, dict]] = []

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def list_tree(self, **kwargs): calls.append(("tree", kwargs)); return [node]
        def create_chapter(self, **kwargs): calls.append(("create", kwargs)); return node
        def rename_node_display(self, **kwargs): calls.append(("rename", kwargs)); return node
        def delete_empty_local_chapter(self, **kwargs): calls.append(("delete", kwargs)); return None
        def list_resources(self, **kwargs): calls.append(("list", kwargs)); return [resource]
        def list_versions(self, **kwargs): calls.append(("versions", kwargs)); return [version]
        def version_preview(self, **kwargs): calls.append(("preview", kwargs)); return preview

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime
            self.management = _Management()

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        tree = client.get("/v1/admin/academic-resources/tree?course_ref=course/hash")
        create = client.post("/v1/admin/academic-resources/chapters", json={
            "course_ref": "course/hash", "parent_alias": "course/cells", "title": "Cells"
        })
        rename = client.patch(f"/v1/admin/academic-resources/nodes/{node_id}", json={"title": "Cells updated"})
        delete = client.delete(f"/v1/admin/academic-resources/nodes/{node_id}")
        listed = client.get("/v1/admin/academic-resources?course_ref=course/hash")
        versions = client.get(f"/v1/admin/academic-resources/{resource_id}/versions")
        preview_response = client.get(f"/v1/admin/academic-resources/{resource_id}/versions/{version_id}/preview")

    assert [response.status_code for response in (tree, create, rename, delete, listed, versions, preview_response)] == [200, 201, 200, 204, 200, 200, 200]
    assert tree.json()["items"][0]["id"] == str(node_id)
    assert listed.json()["items"][0]["id"] == str(resource_id)
    assert versions.json()["items"][0]["indexed"] is True
    assert preview_response.json()["preview_text"] == "safe extracted preview"
    assert preview_response.json()["chunks"] == [{
        "index": 0, "text": "safe chunk", "page": 3, "pages": [3],
        "source_spans": [{"page": 3, "start": 0, "end": 10}], "token_count": 4, "boundary_reason": "document_end",
    }]
    assert preview_response.json()["truncated"] is True
    assert preview_response.json()["chunking"] == {"algorithm": "sentence-window-semantic-v2"}
    assert preview_response.json()["chunking_fingerprint"] == "a" * 64
    assert "source_url" not in preview_response.json() and "original_relative_path" not in preview_response.json()
    assert {name for name, _kwargs in calls} == {"tree", "create", "rename", "delete", "list", "versions", "preview"}
    assert all(kwargs["actor"] == actor for _name, kwargs in calls)


def test_library_admin_tree_invalid_resource_uuid_rejects_before_management_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        return ResolvedLibraryActor(actor=actor, runtime=app.state.rag_library_runtime)

    class _LibraryService:
        def __init__(self, _runtime):
            self.management = SimpleNamespace(list_versions=lambda **_kwargs: (_ for _ in ()).throw(AssertionError("invalid UUID reached service")))

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.get("/v1/admin/academic-resources/not-a-uuid/versions")

    assert response.status_code == 400


def test_library_admin_web_stages_only_metadata_for_the_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _app()
    runtime = app.state.rag_library_runtime
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime): assert actual_runtime is runtime
        def stage_web(self, **kwargs):
            assert kwargs["actor"] == actor
            assert kwargs["source_url"] == "https://example.invalid/material"
            assert kwargs["idempotency_key"] == "library-web-key-0001"
            return LibraryJobAcceptance(uuid4(), uuid4(), uuid4(), "pending")

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post("/v1/admin/academic-resources/web", json={
            "course_ref": "course/hash", "chapter_ref": "chapter/cells",
            "title": "Cells", "url": "https://example.invalid/material",
            "idempotency_key": "library-web-key-0001",
        })

    assert response.status_code == 202
    assert response.json()["status"] == "pending"


def test_library_publication_returns_resource_metadata_after_version_activation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version activation must not be serialized as a resource response."""

    app = _app()
    runtime = app.state.rag_library_runtime
    actor = LibraryActor("moderator@example.invalid", frozenset({"moderator"}), frozenset({"course/hash"}))
    resource_id, version_id = uuid4(), uuid4()
    created = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
    activated_version = SimpleNamespace(id=version_id, state="active")
    resource = SimpleNamespace(
        id=resource_id, title="Cell biology", course_ref="course/hash",
        publication_state="published", created_at=created,
    )
    calls: list[str] = []

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library-admin"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _Management:
        def get_resource_metadata(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id}
            calls.append("metadata")
            return resource

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime
            self.management = _Management()

        def approve_public_version(self, **kwargs):
            assert kwargs == {"actor": actor, "resource_id": resource_id, "version_id": version_id}
            calls.append("activate")
            return activated_version

    monkeypatch.setattr(project, "resolve_library_actor", resolve)
    monkeypatch.setattr(project, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.patch(
            f"/v1/admin/academic-resources/{resource_id}/publication",
            json={"published": True, "version_id": str(version_id)},
        )

    assert response.status_code == 200
    assert response.json()["title"] == "Cell biology"
    assert calls == ["activate", "metadata"]
