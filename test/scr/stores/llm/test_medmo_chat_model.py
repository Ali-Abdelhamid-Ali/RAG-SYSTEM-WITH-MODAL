from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_chat_service import ModelAnswer
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.llm.medmo_chat_model import MedMoChatModel


class _FakeGatewayClient:
    def __init__(self) -> None:
        self._settings = type("Settings", (), {"medmo_model": "medmo-test"})()
        self.messages = None

    async def generate_with_telemetry(self, *, messages, on_delta, **_kwargs):
        self.messages = messages
        await on_delta("أ")
        await on_delta("ب")
        return ModelAnswer(
            text="أب",
            output_tokens=None,
            input_tokens=None,
            total_tokens=None,
            usage_source=None,
            returned_model="medmo-test",
            finish_reason="length",
        )


def _model(client: _FakeGatewayClient) -> MedMoChatModel:
    return MedMoChatModel(
        client=client,
        user_id="student-a",
        chat_id=uuid4(),
        invocation=ModelInvocation(
            run_id=uuid4(),
            chat_id=uuid4(),
            kind="answer",
            configured_model="medmo-test",
            owner=StudentAccessContext(user_id="student-a", role="student", course_offering_ids=()),
        ),
    )


def test_async_model_streams_exact_answer_chunks_and_keeps_unknown_usage_null() -> None:
    async def scenario() -> None:
        client = _FakeGatewayClient()
        model = _model(client)
        chunks = [chunk async for chunk in model.astream([SystemMessage(content="system"), HumanMessage(content="question")])]
        assert [chunk.text for chunk in chunks] == ["أ", "ب", ""]
        assert chunks[-1].response_metadata == {"model": "medmo-test", "finish_reason": "length"}
        assert model.last_answer is not None
        assert model.last_answer.output_tokens is None
        assert [(item.role, item.content) for item in client.messages] == [
            ("system", "system"),
            ("user", "question"),
        ]

    asyncio.run(scenario())


def test_async_model_rejects_sync_generation_and_non_text_messages() -> None:
    model = _model(_FakeGatewayClient())
    with pytest.raises(RuntimeError, match="async-stream-only"):
        model._generate([HumanMessage(content="question")])
    with pytest.raises(ValueError, match="non-empty text"):
        model._chat_messages([AIMessage(content="")])


def test_async_model_accepts_only_a_typed_verified_user_image() -> None:
    verified = VerifiedNativeImageAttachment(
        reference=NativeImageAttachmentReference(
            attachment_id="raven-image-message",
            source_message_id="question-message",
            source_revision=3,
            server_handle="private-file-id",
            media_type="image/png",
            byte_size=4,
            sha256="9f64a747e1b97f131fabb6b447296c9b6f0201e79fb3c5356e6c77e89b6a806a",
        ),
        content=b"\x01\x02\x03\x04",
    )
    rendered = HumanMessage(
        content=[
            {"type": "text", "text": "صف الصورة التعليمية"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AQIDBA=="}},
        ],
        additional_kwargs={"raven_verified_images": (verified,)},
    )

    [message] = MedMoChatModel._chat_messages([rendered])
    assert message.role == "user"
    assert message.content == "صف الصورة التعليمية"
    assert message.image is verified
    with pytest.raises(ValueError, match="verified user image"):
        MedMoChatModel._chat_messages([
            HumanMessage(content=[{"type": "text", "text": "external"}, {"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}])
        ])
