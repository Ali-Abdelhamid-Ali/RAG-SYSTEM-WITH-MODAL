"""Loopback-only analytics ingestion for the anonymous development chat profile.

The cookie capability is validated by ``local_dev_chat`` before the repository
receives its SHA-256 digest.  These routes intentionally do not accept an owner
or role in a browser request.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Cookie, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from scr.integrations.local_dev_chat import (
    COOKIE_NAME,
    _digest_from_cookie,
    _loopback_request,
    _runtime,
    local_anonymous_enabled,
)


router = APIRouter()


from scr.integrations.api_contracts import (
    AnalyticsSummaryResponse,
    ApiErrorResponse,
)


LOCAL_ANALYTICS_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "Missing or invalid local session cookie."},
    403: {"model": ApiErrorResponse, "description": "Loopback origin validation failed."},
    404: {"model": ApiErrorResponse, "description": "Local analytics is disabled or the resource is outside this session."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
}
LOCAL_COOKIE_SECURITY = {"LocalAnonymousCookie": []}


def _session_factory(request: Request) -> Any:
    factory = getattr(request.app.state, "local_dev_analytics_session_factory", None)
    if factory is None:
        raise HTTPException(status_code=404, detail="not_found")
    return factory


@router.get("/v1/analytics/summary", response_model=AnalyticsSummaryResponse, tags=["chat-analytics"], operation_id="get_local_analytics_summary", summary="Read cookie-scoped aggregate analytics without content", responses=LOCAL_ANALYTICS_ERRORS, openapi_extra={"security": [LOCAL_COOKIE_SECURITY]})
async def local_analytics_summary(
    request: Request,
    start_at: datetime = Query(),
    end_at: datetime = Query(),
    limit: int = Query(default=24, ge=1, le=100),
    session: str | None = Cookie(default=None, alias=COOKIE_NAME),
) -> dict[str, Any]:
    """Return only this cookie session's aggregate metrics, never content."""
    settings, _, _, _ = _runtime(request)
    _loopback_request(request, state_changing=False, trusted_docker_peer=settings.trusted_docker_peer)
    digest = _digest_from_cookie(session, settings.cookie_key)
    from scr.integrations.analytics_reporting import AnalyticsReportService

    try:
        report = await AnalyticsReportService(session_factory=_session_factory(request)).summary(
            start_at=start_at,
            end_at=end_at,
            limit=limit,
            dev_session_digest=digest,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_report_window") from exc
    return report

def install_local_analytics_routes(app: Any) -> None:
    if local_anonymous_enabled():
        app.include_router(router)
