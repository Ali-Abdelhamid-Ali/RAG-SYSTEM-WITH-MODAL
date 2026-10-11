"""Library job status/retry routes use a verified library actor; there is no other path.

The legacy parent job-queue branches (and ``ProcessController``) were retired
on 2026-10-06.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from scr.integrations.library_api import ResolvedLibraryActor
from scr.routes import process
from scr.stores.library.contracts import LibraryActor


@pytest.mark.parametrize(("method", "suffix"), [("GET", ""), ("POST", "/retry")], ids=["status", "retry"])
def test_without_a_library_runtime_job_routes_answer_503_library_not_configured(
    monkeypatch: pytest.MonkeyPatch, method: str, suffix: str
) -> None:
    class _NoService:
        def __init__(self, _runtime):  # pragma: no cover - the refusal must come first
            raise AssertionError("the library service was built without a runtime")

    monkeypatch.setattr(process, "LibraryApiService", _NoService)
    app = FastAPI()
    app.include_router(process.router, prefix="/v1")
    with TestClient(app) as client:
        response = client.request(method, f"/v1/processes/{uuid4()}{suffix}")

    assert response.status_code == 503
    assert response.json() == {"detail": "library_not_configured"}


def test_library_job_status_uses_library_actor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job_id = uuid4()
    resource_id = uuid4()
    runtime = object()
    app = FastAPI()
    app.state.rag_library_runtime = runtime
    actor = LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"}))

    async def resolve(_request: Request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(actor=actor, runtime=runtime)

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def job_status(self, **kwargs):
            assert kwargs == {"actor": actor, "job_id": job_id}
            return SimpleNamespace(id=job_id, state="processing", resource_id=resource_id, failure_code=None)

    monkeypatch.setattr(process, "resolve_library_actor", resolve)
    monkeypatch.setattr(process, "LibraryApiService", _LibraryService)
    app.include_router(process.router, prefix="/v1")

    with TestClient(app) as client:
        response = client.get(f"/v1/processes/{job_id}")

    assert response.status_code == 200
    assert response.json() == {
        "job_id": str(job_id),
        "status": "processing",
        "subject_id": str(resource_id),
        "subject_type": "library_resource",
        "error_code": None,
    }


def test_library_mode_retry_uses_fenced_library_job_port(monkeypatch) -> None:
    runtime = object()
    app = FastAPI()
    app.state.rag_library_runtime = runtime
    app.include_router(process.router, prefix="/v1")
    job_id, resource_id, version_id = uuid4(), uuid4(), uuid4()

    async def resolve(_request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(
            actor=LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"})), runtime=runtime
        )

    class _LibraryService:
        def __init__(self, actual_runtime): assert actual_runtime is runtime
        def retry_job(self, **kwargs):
            assert kwargs["job_id"] == job_id
            return SimpleNamespace(job_id=job_id, resource_id=resource_id, version_id=version_id, status="pending")

    monkeypatch.setattr(process, "resolve_library_actor", resolve)
    monkeypatch.setattr(process, "LibraryApiService", _LibraryService)
    with TestClient(app) as client:
        response = client.post(f"/v1/processes/{job_id}/retry")

    assert response.status_code == 200
    assert response.json()["status"] == "pending"


@pytest.mark.parametrize("code", ["extraction_unsupported_content", "extraction_quality_uncertain"])
def test_library_status_projects_only_the_finite_extraction_failure_code(monkeypatch, code) -> None:
    """The status route never needs a parser exception or original filename."""

    job_id, resource_id = uuid4(), uuid4()
    runtime = object()
    app = FastAPI()
    app.state.rag_library_runtime = runtime

    async def resolve(_request, *, purpose):
        assert purpose.value == "library"
        return ResolvedLibraryActor(
            actor=LibraryActor("student@example.invalid", frozenset(), frozenset({"course/hash"})), runtime=runtime
        )

    class _LibraryService:
        def __init__(self, actual_runtime):
            assert actual_runtime is runtime

        def job_status(self, **kwargs):
            assert kwargs["job_id"] == job_id
            return SimpleNamespace(
                id=job_id,
                state="failed",
                resource_id=resource_id,
                failure_code=code,
            )

    monkeypatch.setattr(process, "resolve_library_actor", resolve)
    monkeypatch.setattr(process, "LibraryApiService", _LibraryService)
    app.include_router(process.router, prefix="/v1")

    with TestClient(app) as client:
        response = client.get(f"/v1/processes/{job_id}")

    assert response.status_code == 200
    assert response.json()["error_code"] == code
    assert "exception" not in response.text.lower()
