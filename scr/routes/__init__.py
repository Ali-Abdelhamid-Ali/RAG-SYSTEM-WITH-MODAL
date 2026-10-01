"""One mountable router for the complete RAG module."""

from fastapi import APIRouter, FastAPI

from .base import router as base_router
from .data import router as data_router
from .nlp import router as nlp_router
from .process import router as process_router
from .project import router as project_router

# The version boundary is mounted once so individual RAG route modules retain
# their business-only resource paths and cannot accidentally become /v1/v1.
api_router = APIRouter(prefix="/v1")
api_router.include_router(base_router)
api_router.include_router(data_router)
api_router.include_router(nlp_router)
api_router.include_router(project_router)
api_router.include_router(process_router)


def register_rag_routes(app: FastAPI) -> None:
    """Mount routes once; host apps may call this from their own factory."""
    app.include_router(api_router)
