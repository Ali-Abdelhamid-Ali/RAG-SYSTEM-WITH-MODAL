"""Liveness and dependency readiness routes."""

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
        detail = "RAG dependencies are not ready"
        if getattr(request.app.state, "rag_development_mode_enabled", False):
            detail = f"{detail}: {type(error).__name__}: {error}"
        raise DependencyUnavailable(detail) from error
    return HealthResponse(status="ready")
