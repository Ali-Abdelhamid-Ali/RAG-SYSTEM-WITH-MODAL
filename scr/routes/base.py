"""Liveness and dependency readiness routes.

``/v1/health/live`` answers from the process alone.  ``/v1/health/ready`` runs
the probe the composition root installs (``scr.main._readiness_probe``), which
checks chat wiring, the database and, when mounted, the library -- and never a
model.  A failure answers 503 with one constant detail: the probe's exception
text is logged by type only and never reaches the body.
"""

import logging

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from scr.controllers.basecontroller import DependencyUnavailable
from scr.routes.schemes.common import HealthResponse

router = APIRouter(tags=["health"])
logger = logging.getLogger("rag.api")


@router.get("/health/live", response_model=HealthResponse)
async def live() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/health/ready", response_model=HealthResponse)
async def ready(request: Request) -> HealthResponse:
    probe = getattr(request.app.state, "rag_readiness_probe", None)
    if not callable(probe):
        raise DependencyUnavailable("RAG readiness probe is not initialized")
    try:
        await run_in_threadpool(probe)
    except DependencyUnavailable:
        raise
    except Exception as error:
        logger.warning(
            "rag_readiness_request_failed request_id=%s failure_type=%s",
            getattr(request.state, "request_id", None),
            type(error).__name__,
        )
        # Constant, in every mode.  A dependency's exception text can carry a
        # URL or a credential (a database DSN, a Qdrant endpoint), and this
        # route answers without a credential.
        raise DependencyUnavailable("RAG dependencies are not ready") from error
    return HealthResponse(status="ready")
