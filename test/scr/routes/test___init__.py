"""``scr/routes/__init__.py``: ``register_rag_routes`` mounts each live router once under ``/v1``.

Scans the rendered schema, never a shallow ``app.routes`` walk, which sees only
``_IncludedRouter`` placeholders under FastAPI 0.142 (CLAUDE.md section 5.4),
and asserts the scan matched something before trusting the set equality.
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.routing import APIRoute

from scr.routes import base, data, nlp, process, project, register_rag_routes


def _rendered_operations(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, operations in app.openapi()["paths"].items()
        for method in operations
    }


def test_register_rag_routes_mounts_exactly_the_five_routers_once_under_v1() -> None:
    expected = {
        (method, "/v1" + route.path)
        for module in (base, data, nlp, project, process)
        for route in module.router.routes
        if isinstance(route, APIRoute)
        for method in route.methods
    }
    app = FastAPI()
    register_rag_routes(app)
    rendered = _rendered_operations(app)

    # Anti-vacuity floor: 24 operations measured on 2026-10-06.
    assert len(expected) >= 20
    assert rendered == expected
    assert not any(path.startswith("/v1/v1") for _method, path in rendered)
    assert {path.split("/")[2] for _method, path in rendered} == {"health", "data", "nlp", "admin", "processes"}
