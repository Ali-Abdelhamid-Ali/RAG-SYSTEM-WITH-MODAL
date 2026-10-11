"""Status and retry routes for isolated-library ingestion jobs.

Both routes resolve a signed library actor through
``scr.integrations.library_api.resolve_library_actor``; with no library runtime
mounted that answers 503 ``library_not_configured`` in the canonical envelope.
The legacy parent job-queue branches were retired on 2026-10-06.
"""

from uuid import UUID

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from scr.controllers.basecontroller import BadRequest
from scr.integrations.library_api import LibraryApiService, library_error_http, resolve_library_actor
from scr.routes.schemes.process import ProcessStatusResponse
from scr.shared.service_auth import ServicePurpose

router = APIRouter(prefix="/processes", tags=["processes"])


@router.get("/{job_id}", response_model=ProcessStatusResponse)
async def get_process(request: Request, job_id: str) -> ProcessStatusResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        job = await run_in_threadpool(
            LibraryApiService(resolved.runtime).job_status,
            actor=resolved.actor,
            job_id=_library_uuid(job_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return ProcessStatusResponse(
        job_id=str(job.id),
        status=job.state,
        subject_id=str(job.resource_id),
        subject_type="library_resource",
        error_code=job.failure_code,
    )


@router.post("/{job_id}/retry", response_model=ProcessStatusResponse)
async def retry_process(request: Request, job_id: str) -> ProcessStatusResponse:
    resolved = await resolve_library_actor(request, purpose=ServicePurpose.LIBRARY)
    try:
        accepted = await run_in_threadpool(
            LibraryApiService(resolved.runtime).retry_job,
            actor=resolved.actor, job_id=_library_uuid(job_id),
        )
    except Exception as error:
        raise library_error_http(error) from error
    return ProcessStatusResponse(
        job_id=str(accepted.job_id), status=accepted.status,
        subject_id=str(accepted.resource_id), subject_type="library_resource", error_code=None,
    )


def _library_uuid(value: str) -> UUID:
    try:
        return UUID(value)
    except (TypeError, ValueError) as error:
        raise BadRequest("library job id is invalid") from error
