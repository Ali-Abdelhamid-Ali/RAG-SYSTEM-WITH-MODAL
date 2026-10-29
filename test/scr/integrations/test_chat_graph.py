from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.errors import NodeCancelledError

from scr.integrations.chat_graph import stream_chat_answer
from scr.integrations.raven_chat_service import ModelAnswer


class _DeterministicFakeModel:
    """A deterministic graph seam; it never contacts MedMo or a gateway."""

    def __init__(self, chunks: tuple[str, ...], *, error: BaseException | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.seen_messages = []
        self._last_answer = None

    @property
    def last_answer(self):
        return self._last_answer

    async def astream(self, messages):
        self.seen_messages = list(messages)
        try:
            for value in self.chunks:
                yield SimpleNamespace(content=value)
            if self.error is not None:
                raise self.error
            self._last_answer = ModelAnswer(text="".join(self.chunks))
        finally:
            self.closed = True


def test_graph_stream_forwards_ordered_nonempty_chunks_and_returns_one_answer() -> None:
    async def scenario() -> None:
        model = _DeterministicFakeModel(("أولاً", "، ", "ثانياً"))
        received: list[str] = []

        async def on_delta(value: str) -> None:
            received.append(value)

        answer = await stream_chat_answer(
            model=model,
            messages=[SystemMessage(content="safe"), HumanMessage(content="question")],
            on_delta=on_delta,
        )
        assert received == ["أولاً", "، ", "ثانياً"]
        assert answer.text == "أولاً، ثانياً"
        assert [message.content for message in model.seen_messages] == ["safe", "question"]
        assert model.closed is True

    asyncio.run(scenario())


def test_graph_propagates_provider_error_without_fabricating_an_answer() -> None:
    async def scenario() -> None:
        model = _DeterministicFakeModel(("partial",), error=RuntimeError("transport"))
        received: list[str] = []

        async def on_delta(value: str) -> None:
            received.append(value)

        with pytest.raises(RuntimeError, match="transport"):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=on_delta)
        assert received == ["partial"]
        assert model.last_answer is None
        assert model.closed is True

    asyncio.run(scenario())


def test_graph_propagates_cancellation_and_rejects_empty_completed_stream() -> None:
    async def cancelled() -> None:
        model = _DeterministicFakeModel((), error=asyncio.CancelledError())
        # LangGraph represents a user-raised node cancellation as its explicit
        # graph cancellation error; it must not become a successful answer.
        with pytest.raises(NodeCancelledError):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=lambda _value: asyncio.sleep(0))
        assert model.closed is True

    async def empty() -> None:
        model = _DeterministicFakeModel(("",))
        with pytest.raises(RuntimeError, match="without answer text"):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=lambda _value: asyncio.sleep(0))
        assert model.closed is True

    asyncio.run(cancelled())
    asyncio.run(empty())
