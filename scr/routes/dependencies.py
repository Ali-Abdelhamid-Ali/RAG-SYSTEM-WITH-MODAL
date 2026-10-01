"""Request dependencies for controllers built by the app factory/lifespan."""

from fastapi import Request

from scr.controllers.basecontroller import DependencyUnavailable
from scr.controllers.datacontroller import DataController
from scr.controllers.nlpcontroller import NLPController
from scr.controllers.processcontroller import ProcessController
from scr.controllers.projectcontroller import ProjectController


def _service(request: Request, name: str, expected_type: type):
    service = getattr(request.app.state, name, None)
    if not isinstance(service, expected_type):
        raise DependencyUnavailable(f"RAG service {name} is not initialized")
    return service


def get_data_controller(request: Request) -> DataController:
    return _service(request, "rag_data_controller", DataController)


def get_project_controller(request: Request) -> ProjectController:
    return _service(request, "rag_project_controller", ProjectController)


def get_process_controller(request: Request) -> ProcessController:
    return _service(request, "rag_process_controller", ProcessController)


def get_nlp_controller(request: Request) -> NLPController:
    return _service(request, "rag_nlp_controller", NLPController)
