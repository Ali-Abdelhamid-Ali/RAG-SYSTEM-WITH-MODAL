"""Generation route using only parent-validated user and chat contexts."""

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from scr.controllers.contracts import GenerateCommand
from scr.routes.dependencies import get_nlp_controller
from scr.routes.schemes.nlp import GenerateRequest, GenerateResponse
from scr.stores.access.request_context import (
    get_chat_context,
    get_file_catalog,
    get_student_access_context,
)

router = APIRouter(prefix="/nlp", tags=["nlp"])


@router.post("/generate", response_model=GenerateResponse)
async def generate(request: Request, payload: GenerateRequest) -> GenerateResponse:
    result = await run_in_threadpool(
        get_nlp_controller(request).answer,
        command=GenerateCommand(
            chat_id=payload.chat_id,
            text=payload.text,
            image_base64=payload.image_base64,
            image_filename=payload.image_filename,
            include_private_uploads=payload.include_private_uploads,
            private_file_ids=payload.private_file_ids,
        ),
        access=get_student_access_context(request),
        chat_context=get_chat_context(request),
        file_catalog=get_file_catalog(request),
    )
    return GenerateResponse(
        answer=result.answer,
        chat_id=result.chat_id,
        used_rag=result.used_rag,
        retrieved_sources=result.retrieved_sources,
        private_chunks=result.private_chunks,
        material_chunks=result.material_chunks,
        exam_chunks=result.exam_chunks,
        selected_full_files=result.selected_full_files,
        omitted_selected_files=result.omitted_selected_files,
    )
