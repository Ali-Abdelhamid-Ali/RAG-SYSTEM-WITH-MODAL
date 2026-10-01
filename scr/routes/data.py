"""Private student-file routes; identity/catalog/queue are parent-injected."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, Response, UploadFile, status
from starlette.concurrency import run_in_threadpool

from scr.controllers.contracts import UploadCommand, WebImportCommand
from scr.routes.dependencies import get_data_controller
from scr.routes.schemes.common import JobAcceptedResponse
from scr.routes.schemes.data import PrivateFileListResponse, WebIngestRequest
from scr.routes.uploads import read_upload_limited
from scr.stores.access.request_context import (
    get_chat_context,
    get_file_catalog,
    get_job_queue,
    get_student_access_context,
)

router = APIRouter(prefix="/data", tags=["data"])


@router.post("/documents", status_code=status.HTTP_202_ACCEPTED, response_model=JobAcceptedResponse)
async def submit_document(
    request: Request,
    chat_id: Annotated[str, Form(min_length=1, max_length=128)],
    file: Annotated[UploadFile, File(...)],
) -> JobAcceptedResponse:
    """Create a pending private-file record and delegate work to the host queue."""
    try:
        content = await read_upload_limited(file)
        result = await run_in_threadpool(
            get_data_controller(request).submit_upload,
            access=get_student_access_context(request),
            chat_context=get_chat_context(request),
            file_catalog=get_file_catalog(request),
            job_queue=get_job_queue(request),
            command=UploadCommand(
                chat_id=chat_id,
                filename=file.filename or "upload",
                content=content,
                content_type=file.content_type,
            ),
        )
    finally:
        await file.close()
    return JobAcceptedResponse(job_id=result.job_id, file_id=result.subject_id, status=result.status)


@router.post("/web", status_code=status.HTTP_202_ACCEPTED, response_model=JobAcceptedResponse)
async def submit_web(request: Request, payload: WebIngestRequest) -> JobAcceptedResponse:
    result = await run_in_threadpool(
        get_data_controller(request).submit_web,
        access=get_student_access_context(request),
        chat_context=get_chat_context(request),
        file_catalog=get_file_catalog(request),
        job_queue=get_job_queue(request),
        command=WebImportCommand(chat_id=payload.chat_id, url=str(payload.url)),
    )
    return JobAcceptedResponse(job_id=result.job_id, file_id=result.subject_id, status=result.status)


@router.get("/my-files", response_model=PrivateFileListResponse)
async def list_my_files(
    request: Request,
    cursor: str | None = Query(default=None, max_length=512),
    limit: int = Query(default=50, ge=1, le=100),
) -> PrivateFileListResponse:
    result = await run_in_threadpool(
        get_data_controller(request).list_files,
        access=get_student_access_context(request),
        file_catalog=get_file_catalog(request),
        cursor=cursor,
        limit=limit,
    )
    return PrivateFileListResponse.from_catalog(result)


@router.delete("/my-files/{file_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_my_file(request: Request, file_id: str) -> Response:
    await run_in_threadpool(
        get_data_controller(request).delete_file,
        access=get_student_access_context(request),
        file_catalog=get_file_catalog(request),
        file_id=file_id,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/my-files/{file_id}/reindex",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=JobAcceptedResponse,
)
async def reindex_my_file(request: Request, file_id: str) -> JobAcceptedResponse:
    result = await run_in_threadpool(
        get_data_controller(request).reindex_file,
        access=get_student_access_context(request),
        file_catalog=get_file_catalog(request),
        job_queue=get_job_queue(request),
        file_id=file_id,
    )
    return JobAcceptedResponse(job_id=result.job_id, file_id=result.subject_id, status=result.status)
