"""LangChain adapter for one MedMo Gateway chat answer stream.

This adapter deliberately has no tools, retrieval, retry, checkpoint, or
persistence behavior.  The caller supplies the already-authorized model
invocation and persists the completed answer through its own durable flow.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, AsyncIterator
from uuid import UUID

from langchain_core.callbacks.manager import AsyncCallbackManagerForLLMRun, CallbackManagerForLLMRun
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from pydantic import ConfigDict, PrivateAttr

from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_chat_service import ChatMessage, MedMoHttpChatClient, ModelAnswer


class MedMoChatModel(BaseChatModel):
    """A narrow ``BaseChatModel`` backed exclusively by ``MedMoHttpChatClient``."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    _client: MedMoHttpChatClient = PrivateAttr()
    _user_id: str = PrivateAttr()
    _chat_id: UUID = PrivateAttr()
    _invocation: ModelInvocation = PrivateAttr()
    _response_format: dict[str, Any] | None = PrivateAttr(default=None)
    _min_tokens: int | None = PrivateAttr(default=None)
    _last_answer: ModelAnswer | None = PrivateAttr(default=None)

    def __init__(
        self,
        *,
        client: MedMoHttpChatClient,
        user_id: str,
        chat_id: UUID,
        invocation: ModelInvocation,
        response_format: dict[str, Any] | None = None,
        min_tokens: int | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self._client = client
        self._user_id = user_id
        self._chat_id = chat_id
        self._invocation = invocation
        self._response_format = response_format
        # The study-answer floor (plan 2026-11-08 A1); the client sends it only when positive.
        self._min_tokens = min_tokens

    @property
    def _llm_type(self) -> str:
        return "medmo-gateway-chat"

    @property
    def _identifying_params(self) -> dict[str, str]:
        return {"provider": "gateway", "model": self._client._settings.medmo_model}

    @property
    def last_answer(self) -> ModelAnswer | None:
        """Most recent completed result, useful for a no-persistence probe only."""
        return self._last_answer

    @staticmethod
    def _chat_messages(messages: list[BaseMessage]) -> list[ChatMessage]:
        roles = {"human": "user", "ai": "assistant", "system": "system"}
        converted: list[ChatMessage] = []
        for message in messages:
            role = roles.get(message.type)
            if role is None:
                raise ValueError(f"unsupported chat message type: {message.type}")
            if isinstance(message.content, str):
                if not message.content:
                    raise ValueError("MedMo chat messages must contain non-empty text")
                converted.append(ChatMessage(role=role, content=message.content))
                continue
            if not isinstance(message.content, list):
                raise ValueError("MedMo chat messages must contain text or typed image parts")
            text_parts = [
                part.get("text")
                for part in message.content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            ]
            images = tuple(getattr(message, "additional_kwargs", {}).get("raven_verified_images") or ())
            if len(text_parts) != 1 or not text_parts[0] or not images or role != "user":
                raise ValueError("MedMo image messages require verified user images and text")
            # Import here avoids making LangChain adapter construction a native
            # source dependency.  The objects themselves were produced by trusted
            # API code, never parsed from a browser data URL.
            from scr.integrations.raven_multimodal import VerifiedNativeImageAttachment
            if not all(isinstance(image, VerifiedNativeImageAttachment) for image in images):
                raise ValueError("MedMo image messages require verified native images")
            converted.append(ChatMessage(role=role, content=text_parts[0], images=images))
        return converted

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: CallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        # The service owns one shared AsyncClient. Running it in a temporary
        # loop would bind pooled connections to the wrong loop, so this adapter
        # intentionally supports only the paid async stream path.
        raise RuntimeError("MedMoChatModel is async-stream-only; use astream()")

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        if stop:
            raise ValueError("MedMo Gateway stop sequences are not configured")
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=32)

        async def on_delta(delta: str) -> None:
            await queue.put(delta)

        task = asyncio.create_task(
            self._client.generate_with_telemetry(
                user_id=self._user_id,
                chat_id=self._chat_id,
                messages=self._chat_messages(messages),
                invocation=self._invocation,
                on_delta=on_delta,
                **({"response_format": self._response_format} if self._response_format is not None else {}),
                **({"min_tokens": self._min_tokens} if self._min_tokens else {}),
            )
        )
        try:
            while not task.done() or not queue.empty():
                receive = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait({task, receive}, return_when=asyncio.FIRST_COMPLETED)
                if receive in done:
                    delta = receive.result()
                    chunk = ChatGenerationChunk(message=AIMessageChunk(content=delta), text=delta)
                    if run_manager is not None:
                        callback_result = run_manager.on_llm_new_token(delta, chunk=chunk)
                        if inspect.isawaitable(callback_result):
                            await callback_result
                    yield chunk
                else:
                    receive.cancel()
                    await asyncio.gather(receive, return_exceptions=True)
            answer = await task
            self._last_answer = answer
            metadata = {
                key: value
                for key, value in {
                    "model": answer.returned_model,
                    "finish_reason": answer.finish_reason,
                    "gateway_request_id": answer.gateway_request_id,
                }.items()
                if value is not None
            }
            yield ChatGenerationChunk(
                message=AIMessageChunk(content="", chunk_position="last", response_metadata=metadata),
                text="",
            )
        except BaseException:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
