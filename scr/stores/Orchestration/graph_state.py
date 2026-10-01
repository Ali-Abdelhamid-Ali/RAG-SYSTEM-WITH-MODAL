from typing import Annotated, Any, TypedDict

from langchain_core.messages import BaseMessage
from langgraph.graph.message import add_messages

from scr.stores.access.backend_client import StudentAccessContext


class RAGState(TypedDict, total=False):
    """Data passed between the API-side LangGraph nodes."""

    user_id: str
    thread_id: str
    access_context: StudentAccessContext
    text: str | None
    image_bytes: bytes | None
    image_filename: str | None
    use_rag: bool
    include_private_uploads: bool
    private_file_ids: list[str] | None
    direct_contexts: list[dict[str, str]]
    messages: Annotated[list[BaseMessage], add_messages]
    profile: dict[str, Any]
    retrieved_entries: dict[str, list[dict[str, Any]]]
    retrieved_sources: list[dict[str, Any]]
    source_counts: dict[str, int]
    prompt_prefix_sections: list[str]
    prompt_suffix_sections: list[str]
    prompt_input_token_budget: int
    prompt_retrieval_token_budget: int
    model_input: str
    cache_epoch: str
    answer: str
    retrieval_analytics_context: Any
    retrieval_recorder: Any
    rag_model_telemetry_call: Any
