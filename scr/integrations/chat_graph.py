"""Minimal chat-only LangGraph path for one paid MedMo answer stream."""

from __future__ import annotations

from typing import Awaitable, Callable, TypedDict

from langchain_core.messages import AIMessage, BaseMessage

from scr.integrations.raven_chat_service import ModelAnswer
from langgraph.config import get_stream_writer
from langgraph.graph import END, START, StateGraph

from scr.stores.llm.medmo_chat_model import MedMoChatModel


class ChatStreamState(TypedDict, total=False):
    messages: list[BaseMessage]
    answer: str


def build_chat_stream_graph(*, model: MedMoChatModel):
    """Compile a no-retry/no-checkpoint graph that forwards real answer deltas."""

    async def generate_answer(state: ChatStreamState) -> ChatStreamState:
        writer = get_stream_writer()
        pieces: list[str] = []
        async for chunk in model.astream(state["messages"]):
            if not isinstance(chunk.content, str) or not chunk.content:
                continue
            pieces.append(chunk.content)
            writer({"event": "delta", "delta": chunk.content})
        answer = "".join(pieces)
        if not answer.strip():
            raise RuntimeError("MedMo stream completed without answer text")
        return {"answer": answer, "messages": [*state["messages"], AIMessage(content=answer)]}

    workflow = StateGraph(ChatStreamState)
    workflow.add_node("generate_answer", generate_answer)
    workflow.add_edge(START, "generate_answer")
    workflow.add_edge("generate_answer", END)
    return workflow.compile()


async def stream_chat_answer(
    *,
    model: MedMoChatModel,
    messages: list[BaseMessage],
    on_delta: Callable[[str], Awaitable[None]],
) -> ModelAnswer:
    """Run the graph's actual custom stream and return its one completed answer.

    This is the worker-facing seam: it never persists data, creates a retry, or
    leaks LangChain chunks.  The supplied callback receives only ordered answer
    text from the graph's delta events.
    """

    graph = build_chat_stream_graph(model=model)
    async for event in graph.astream({"messages": messages}, stream_mode="custom"):
        if event.get("event") != "delta":
            continue
        delta = event.get("delta")
        if isinstance(delta, str) and delta:
            await on_delta(delta)
    answer = model.last_answer
    if answer is None:
        raise RuntimeError("MedMo graph completed without a model answer")
    return answer
