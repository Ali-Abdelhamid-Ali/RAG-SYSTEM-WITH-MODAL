"""Status and retry routes for parent-owned durable ingestion jobs."""

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from scr.routes.dependencies import get_process_controller
from scr.routes.schemes.process import ProcessStatusResponse
from scr.stores.access.request_context import get_job_queue, get_student_access_context

router = APIRouter(prefix="/processes", tags=["processes"])


@router.get("/{job_id}", response_model=ProcessStatusResponse)
async def get_process(request: Request, job_id: str) -> ProcessStatusResponse:
    result = await run_in_threadpool(
        get_process_controller(request).get_status,
        access=get_student_access_context(request),
        job_queue=get_job_queue(request),
        job_id=job_id,
    )
    return ProcessStatusResponse.model_validate(result, from_attributes=True)


@router.post("/{job_id}/retry", response_model=ProcessStatusResponse)
async def retry_process(request: Request, job_id: str) -> ProcessStatusResponse:
    result = await run_in_threadpool(
        get_process_controller(request).retry,
        access=get_student_access_context(request),
        job_queue=get_job_queue(request),
        job_id=job_id,
    )
    return ProcessStatusResponse.model_validate(result, from_attributes=True)
