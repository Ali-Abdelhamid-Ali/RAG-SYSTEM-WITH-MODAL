"""Owner-scoped analytics ingestion for the authenticated Raven bridge.

This module accepts only server-derived Raven identity fields from the bridge.
It records compact metadata; it never accepts prompts, browser timestamps, IPs,
or a browser-supplied user identifier.
"""

from __future__ import annotations

import hmac
import os
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

import anyio
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from scr.integrations.service_auth import require_service_request
from scr.shared.service_auth import ServicePurpose

from scr.integrations.api_contracts import (
    AnalyticsSummaryResponse,
    ApiErrorResponse,
    TrainingExportPageResponse,
    TrainingMutationResponse,
    TrainingReviewPageResponse,
)


analytics_router = APIRouter()


class RavenAnalyticsReportRequest(BaseModel):
    """Bounded aggregate window; no transcript fields are accepted."""

    model_config = ConfigDict(extra="forbid")

    start_at: datetime
    end_at: datetime
    limit: int = Field(default=24, ge=1, le=100)
    owner_user_id: str | None = Field(default=None, min_length=1, max_length=140)


class RavenTrainingDraftRequest(BaseModel):
    """One canonical endpoint with an explicit projection or native lineage mode.

    Native source locators are not authority claims: the server-installed
    provider resolves their owner/site/channel/content before persistence.
    """

    model_config = ConfigDict(extra="forbid")

    source: Literal["legacy", "native"] = "legacy"
    chat_id: UUID
    question_message_id: UUID | None = None
    answer_message_id: UUID | None = None
    native_question_message_id: str | None = Field(default=None, min_length=1, max_length=255)
    native_answer_message_id: str | None = Field(default=None, min_length=1, max_length=255)
    dataset_version: str = Field(min_length=1, max_length=64)
    model_run_id: UUID | None = None
    source_feedback_id: UUID | None = None
    use_suggested_answer: bool = False

    @model_validator(mode="after")
    def _one_lineage(self) -> "RavenTrainingDraftRequest":
        if self.source == "legacy":
            if self.question_message_id is None or self.answer_message_id is None:
                raise ValueError("legacy training requires projected question and answer IDs")
            if self.native_question_message_id is not None or self.native_answer_message_id is not None:
                raise ValueError("legacy training cannot include native message IDs")
        else:
            if self.native_question_message_id is None or self.native_answer_message_id is None:
                raise ValueError("native training requires native question and answer IDs")
            if self.question_message_id is not None or self.answer_message_id is not None or self.model_run_id is None:
                raise ValueError("native training requires model run provenance without projected message IDs")
        return self


class RavenTrainingReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_state: Literal["approved", "rejected"]
    expected_review_version: int = Field(ge=0)


class RavenTrainingEditRequest(BaseModel):
    """A reviewer correction resets approval and requires a fresh review."""

    model_config = ConfigDict(extra="forbid")

    completion_snapshot: str = Field(min_length=1, max_length=12_000)
    expected_review_version: int = Field(ge=0)


class RavenTrainingListRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    review_state: Literal["pending", "approved", "rejected"] | None = None
    dataset_version: str | None = Field(default=None, min_length=1, max_length=64)
    cursor: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=99, ge=1, le=99)


class RavenTrainingExportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dataset_version: str = Field(min_length=1, max_length=64)
    cursor: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=99, ge=1, le=99)


BRIDGE_ANALYTICS_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "Missing or invalid Raven bridge bearer token."},
    404: {"model": ApiErrorResponse, "description": "The chat is absent or outside the authorized owner scope."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
}
ADMIN_ANALYTICS_ERRORS = {
    401: {"model": ApiErrorResponse, "description": "Missing or invalid analytics administration service credential."},
    404: {"model": ApiErrorResponse, "description": "Administration is disabled or the requested resource is not available."},
    409: {"model": ApiErrorResponse, "description": "The immutable source or optimistic review version conflicts."},
    422: {"model": ApiErrorResponse, "description": "Shared-app validation, safe domain, or standalone FastAPI validation envelope."},
}

class RavenAnalyticsAdminSettings:
    """Optional administration reviewer and stable pagination secret.

    Signed service authentication authorizes the request through the dedicated
    ``admin`` scope.  It must not also require the retired bearer token.  The
    cursor secret is separate because pagination MACs must survive signing-key
    rotation.
    """

    def __init__(
        self,
        *,
        reviewer_user_id: str,
        cursor_secret: str,
        token: str | None = None,
    ) -> None:
        self.token = token
        self.reviewer_user_id = reviewer_user_id
        self.cursor_secret = cursor_secret

    @classmethod
    def from_environment(cls) -> "RavenAnalyticsAdminSettings | None":
        token = os.getenv("RAVEN_ANALYTICS_ADMIN_TOKEN", "").strip()
        reviewer = os.getenv("RAVEN_ANALYTICS_ADMIN_REVIEWER_USER_ID", "").strip()
        cursor_secret = os.getenv("RAVEN_ANALYTICS_ADMIN_CURSOR_SECRET", "").strip()
        mode = os.getenv("RAVEN_SERVICE_AUTH_MODE", "signed").strip().lower()
        if mode == "signed":
            if not reviewer and not cursor_secret:
                return None
            if (
                not reviewer
                or len(reviewer) > 140
                or len(cursor_secret.encode("utf-8")) < 32
                or any(ch in cursor_secret for ch in "\r\n")
            ):
                raise RuntimeError("signed analytics administration settings are incomplete")
            return cls(reviewer_user_id=reviewer, cursor_secret=cursor_secret)
        if not token and not reviewer:
            return None
        if len(token) < 32 or not reviewer or len(reviewer) > 140 or any(ch in token for ch in "\r\n"):
            raise RuntimeError("analytics admin settings are incomplete")
        return cls(token=token, reviewer_user_id=reviewer, cursor_secret=token)


class RavenAnalyticsService:
    """Use a fresh, short SQLAlchemy transaction for each bounded event."""

    def __init__(self, *, session_factory: Any, adapter: Any) -> None:
        self._session_factory = session_factory
        self._adapter = adapter

    async def summary(
        self,
        *,
        start_at: datetime,
        end_at: datetime,
        limit: int,
        owner_user_id: str | None = None,
        dev_session_digest: str | None = None,
    ) -> dict[str, Any]:
        from scr.integrations.analytics_reporting import AnalyticsReportService

        return await AnalyticsReportService(session_factory=self._session_factory).summary(
            start_at=start_at,
            end_at=end_at,
            limit=limit,
            owner_user_id=owner_user_id,
            dev_session_digest=dev_session_digest,
        )

    async def create_training_draft(
        self, payload: RavenTrainingDraftRequest, *, native_pair_provider: Any | None = None
    ) -> dict[str, Any]:
        if payload.source == "native":
            if native_pair_provider is None:
                raise RuntimeError("native training source is not configured")

            def resolve_pair() -> tuple[Any, Any]:
                return native_pair_provider.resolve_training_pair(
                    chat_locator=payload.chat_id,
                    question_message_id=payload.native_question_message_id,
                    answer_message_id=payload.native_answer_message_id,
                )

            question, answer = await anyio.to_thread.run_sync(resolve_pair)

            def native_write() -> dict[str, Any]:
                from scr.DB.crud.native_analytics import NativeAnalyticsRepository
                from scr.DB.schemas.native_analytics import NativeTrainingDraftCreate

                with self._session_factory() as session:
                    with session.begin():
                        example = NativeAnalyticsRepository(session).create_training_draft(
                            question=question,
                            answer=answer,
                            payload=NativeTrainingDraftCreate(
                                dataset_version=payload.dataset_version,
                                model_run_id=payload.model_run_id,
                                source_feedback_id=payload.source_feedback_id,
                                use_suggested_answer=payload.use_suggested_answer,
                            ),
                        )
                        session.flush()
                        return {
                            "example_id": str(example.id),
                            "review_state": example.review_state,
                            "eligible": example.eligible,
                            "review_version": example.review_version,
                        }

            return await anyio.to_thread.run_sync(native_write)

        def legacy_write() -> dict[str, Any]:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import TrainingExampleDraftCreate

            with self._session_factory() as session:
                with session.begin():
                    example = AnalyticsRepository(session).create_training_draft(
                        payload=TrainingExampleDraftCreate(
                            chat_id=payload.chat_id,
                            question_message_id=payload.question_message_id,
                            answer_message_id=payload.answer_message_id,
                            dataset_version=payload.dataset_version,
                            model_run_id=payload.model_run_id,
                            source_feedback_id=payload.source_feedback_id,
                            use_suggested_answer=payload.use_suggested_answer,
                        )
                    )
                    session.flush()
                    return {
                        "example_id": str(example.id),
                        "review_state": example.review_state,
                        "eligible": example.eligible,
                        "review_version": example.review_version,
                    }

        return await anyio.to_thread.run_sync(legacy_write)

    async def edit_training_draft(
        self, *, example_id: UUID, payload: RavenTrainingEditRequest
    ) -> dict[str, Any]:
        def write() -> dict[str, Any]:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import TrainingExampleEdit

            with self._session_factory() as session:
                with session.begin():
                    example = AnalyticsRepository(session).edit_training_draft(
                        example_id=example_id,
                        payload=TrainingExampleEdit(**payload.model_dump()),
                    )
                    return {
                        "example_id": str(example.id),
                        "review_state": example.review_state,
                        "eligible": example.eligible,
                        "review_version": example.review_version,
                    }

        return await anyio.to_thread.run_sync(write)

    async def review_training_example(
        self, *, example_id: UUID, reviewer_user_id: str, payload: RavenTrainingReviewRequest
    ) -> dict[str, Any]:
        def write() -> dict[str, Any]:
            from scr.DB.crud.analytics import AnalyticsRepository
            from scr.DB.schemas.analytics import TrainingExampleReview

            with self._session_factory() as session:
                with session.begin():
                    example = AnalyticsRepository(session).review_training_example(
                        example_id=example_id,
                        reviewer_user_id=reviewer_user_id,
                        payload=TrainingExampleReview(**payload.model_dump()),
                    )
                    return {
                        "example_id": str(example.id),
                        "review_state": example.review_state,
                        "eligible": example.eligible,
                        "review_version": example.review_version,
                    }

        return await anyio.to_thread.run_sync(write)

    async def list_training(self, payload: RavenTrainingListRequest, *, cursor_secret: str) -> dict[str, Any]:
        from scr.integrations.analytics_reporting import AnalyticsReportService

        return await AnalyticsReportService(session_factory=self._session_factory).list_training(
            review_state=payload.review_state,
            dataset_version=payload.dataset_version,
            cursor=payload.cursor,
            limit=payload.limit,
            cursor_secret=cursor_secret,
        )

    async def export_training(self, payload: RavenTrainingExportRequest, *, cursor_secret: str) -> dict[str, Any]:
        from scr.integrations.analytics_reporting import AnalyticsReportService

        return await AnalyticsReportService(session_factory=self._session_factory).export_training(
            dataset_version=payload.dataset_version,
            cursor=payload.cursor,
            limit=payload.limit,
            cursor_secret=cursor_secret,
        )


def initialize_raven_analytics_service(app: Any, *, session_factory: Any, adapter: Any) -> None:
    """Install only after Raven chat configuration and DB construction succeed."""
    app.state.raven_analytics_service = RavenAnalyticsService(
        session_factory=session_factory,
        adapter=adapter,
    )
    app.state.raven_analytics_admin_settings = RavenAnalyticsAdminSettings.from_environment()


def install_raven_analytics_routes(app: Any) -> None:
    app.include_router(analytics_router)


def _mounted_service(request: Request) -> RavenAnalyticsService:
    service = getattr(request.app.state, "raven_analytics_service", None)
    if not isinstance(service, RavenAnalyticsService):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    return service



async def _require_admin(request: Request) -> RavenAnalyticsAdminSettings:
    """Authorize the separate administration scope, never the bridge scope."""

    settings = getattr(request.app.state, "raven_analytics_admin_settings", None)
    bridge_settings = getattr(request.app.state, "raven_chat_settings", None)
    site = getattr(bridge_settings, "site", None)
    if not isinstance(settings, RavenAnalyticsAdminSettings) or not isinstance(site, str) or not site:
        raise HTTPException(status_code=404, detail="not_found")
    auth = getattr(request.app.state, "raven_service_auth_settings", None)
    signed = getattr(auth, "mode", None) == "signed"
    if not signed:
        bridge_token = getattr(bridge_settings, "service_token", "")
        if (
            not isinstance(settings.token, str)
            or not isinstance(bridge_token, str)
            or hmac.compare_digest(settings.token, bridge_token)
        ):
            raise HTTPException(status_code=404, detail="not_found")
    await require_service_request(
        request,
        purpose=ServicePurpose.ADMIN,
        expected_site=site,
        legacy_token=None if signed else settings.token,
        require_owner_channel=False,
    )
    return settings


@analytics_router.post("/v1/admin/analytics/report", tags=["admin-analytics"], response_model=AnalyticsSummaryResponse, operation_id="get_admin_analytics_report", summary="Read bounded aggregate analytics without transcript content", responses=ADMIN_ANALYTICS_ERRORS)
async def analytics_report(
    payload: RavenAnalyticsReportRequest,
    request: Request,
    _: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return await _mounted_service(request).summary(**payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_report_window") from exc


@analytics_router.post("/v1/admin/training/drafts", tags=["admin-training"], response_model=TrainingMutationResponse, operation_id="create_training_draft", summary="Create a pending human-curated training draft", responses=ADMIN_ANALYTICS_ERRORS)
async def create_training_draft(
    payload: RavenTrainingDraftRequest,
    request: Request,
    _: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        native_pair_provider = getattr(request.app.state, "raven_native_training_pair_provider", None)
        return await _mounted_service(request).create_training_draft(
            payload,
            native_pair_provider=native_pair_provider if payload.source == "native" else None,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="native_training_not_configured") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="training_conflict") from exc


@analytics_router.patch("/v1/admin/training/{example_id}", tags=["admin-training"], response_model=TrainingMutationResponse, operation_id="edit_training_draft", summary="Correct a draft completion and require fresh review", responses=ADMIN_ANALYTICS_ERRORS)
async def edit_training_draft(
    example_id: UUID,
    payload: RavenTrainingEditRequest,
    request: Request,
    _: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return await _mounted_service(request).edit_training_draft(example_id=example_id, payload=payload)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="training_conflict") from exc


@analytics_router.post("/v1/admin/training/{example_id}/review", tags=["admin-training"], response_model=TrainingMutationResponse, operation_id="review_training_draft", summary="Approve or reject a versioned training draft", responses=ADMIN_ANALYTICS_ERRORS)
async def review_training_draft(
    example_id: UUID,
    payload: RavenTrainingReviewRequest,
    request: Request,
    settings: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return await _mounted_service(request).review_training_example(
            example_id=example_id,
            reviewer_user_id=settings.reviewer_user_id,
            payload=payload,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="training_conflict") from exc


@analytics_router.post("/v1/admin/training/list", tags=["admin-training"], response_model=TrainingReviewPageResponse, operation_id="list_training_drafts", summary="List bounded curated drafts for review", responses=ADMIN_ANALYTICS_ERRORS)
async def list_training(
    payload: RavenTrainingListRequest,
    request: Request,
    admin: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return await _mounted_service(request).list_training(payload, cursor_secret=admin.cursor_secret)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_training_cursor") from exc


@analytics_router.post("/v1/admin/training/export", tags=["admin-training"], response_model=TrainingExportPageResponse, operation_id="export_approved_training_examples", summary="Export approved and eligible curated examples", responses=ADMIN_ANALYTICS_ERRORS)
async def export_training(
    payload: RavenTrainingExportRequest,
    request: Request,
    admin: RavenAnalyticsAdminSettings = Depends(_require_admin),
) -> dict[str, Any]:
    try:
        return await _mounted_service(request).export_training(payload, cursor_secret=admin.cursor_secret)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_export") from exc
