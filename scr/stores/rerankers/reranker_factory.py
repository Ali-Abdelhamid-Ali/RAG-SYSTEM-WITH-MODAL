import os

from .providers.modal_bge_reranker import ModalBGEReranker
from .reranker_interface import RerankerInterface


def create_reranker() -> RerankerInterface:
    if os.getenv("RERANKER_PROVIDER", "modal").lower() == "modal":
        return ModalBGEReranker()
    raise ValueError("RERANKER_PROVIDER must be 'modal'")
