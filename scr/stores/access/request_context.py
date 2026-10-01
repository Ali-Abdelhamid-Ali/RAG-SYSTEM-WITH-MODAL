"""Resolve RAG dependencies injected by the authenticated parent FastAPI app."""

from fastapi import Request

from scr.controllers.basecontroller import DependencyUnavailable

from .backend_client import (
    ChatContext,
    FileCatalog,
    IngestionJobQueue,
    ResourceCatalog,
    StudentAccessContext,
)


def get_student_access_context(request: Request) -> StudentAccessContext:
    context = getattr(request.state, "student_access_context", None)
    if not isinstance(context, StudentAccessContext):
        raise DependencyUnavailable(
            "Parent FastAPI middleware must set request.state.student_access_context"
        )
    return context


def get_file_catalog(request: Request) -> FileCatalog:
    catalog = getattr(request.app.state, "rag_file_catalog", None)
    if catalog is None:
        raise DependencyUnavailable("Parent FastAPI app must set app.state.rag_file_catalog")
    return catalog


def get_chat_context(request: Request) -> ChatContext:
    context = getattr(request.state, "chat_context", None)
    if not isinstance(context, ChatContext):
        raise DependencyUnavailable(
            "Parent FastAPI middleware must set request.state.chat_context"
        )
    return context


def get_resource_catalog(request: Request) -> ResourceCatalog:
    catalog = getattr(request.app.state, "rag_resource_catalog", None)
    if catalog is None:
        raise DependencyUnavailable("Parent FastAPI app must set app.state.rag_resource_catalog")
    return catalog


def get_job_queue(request: Request) -> IngestionJobQueue:
    queue = getattr(request.app.state, "rag_job_queue", None)
    if queue is None:
        raise DependencyUnavailable("Parent FastAPI app must set app.state.rag_job_queue")
    return queue
