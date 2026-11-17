"""One image question end to end, decoded exactly as the served model recommends (owner, 2026-11-16).

Four worst-case images (1280x1280 noise, the largest lossless PNG a student
can make) go through the real preparation, the real chat client, the Gateway's
image validation and the GPU server's chat route, with no model and no network.
"""

from __future__ import annotations

import asyncio
import json
from hashlib import sha256
from io import BytesIO

import numpy
from PIL import Image

from scr.gpu_modal.gateway import config as gateway_config
from scr.gpu_modal.gateway.app import _validate_chat_image_payload
from scr.gpu_modal.query_path_inference import http_server
from scr.integrations import raven_chat_service as rcs
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.prompt_budget import MAX_ANSWER_TOKENS
from scr.shared.image_input import prepare_question_image
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.service_auth import MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES
from test.scr.gpu_modal.gateway.test_app import _gateway_settings
from test.scr.gpu_modal.query_path_inference.test_http_server import _request, _Runtime, _sglang_client
from test.scr.integrations.test_raven_chat_sampling import _capturing_client, _min_tokens_settings


def _worst_case_images() -> list[bytes]:
    rng = numpy.random.default_rng(5)
    images = []
    for _ in range(MAX_QUESTION_IMAGES):
        out = BytesIO()
        Image.fromarray(rng.integers(0, 256, (1280, 1280, 3), dtype=numpy.uint8)).save(out, format="PNG")
        images.append(prepare_question_image(out.getvalue()))
    return images


def _verified(content: bytes, index: int) -> VerifiedNativeImageAttachment:
    return VerifiedNativeImageAttachment(
        reference=NativeImageAttachmentReference(
            attachment_id=f"image-{index}", source_message_id="question", source_revision=1,
            server_handle=f"file-{index}", media_type="image/png", byte_size=len(content),
            sha256=sha256(content).hexdigest(),
        ),
        content=content,
    )


def test_four_lossless_images_reach_the_model_with_its_own_decoding() -> None:
    images = _worst_case_images()
    assert all(Image.open(BytesIO(image)).format == "PNG" for image in images), "never re-encoded to JPEG"

    client, sent = _capturing_client(_min_tokens_settings())
    message = rcs.ChatMessage(role="user", content="What do these show?",
                              images=tuple(_verified(image, n) for n, image in enumerate(images)))
    asyncio.run(client.generate_with_telemetry(user_id="u", chat_id=None, messages=[message], invocation=None))
    payload = sent[0]

    # The model's generation_config, its answer ceiling, and nothing added.
    assert (payload["temperature"], payload["top_p"], payload["top_k"]) == (0.7, 0.8, 20)
    assert payload["max_tokens"] == MAX_ANSWER_TOKENS == 8000
    for absent in ("repetition_penalty", "presence_penalty", "frequency_penalty", "min_tokens", "decoding_guard"):
        assert absent not in payload
    # The card's message: the images, then the text; no system.
    [user] = payload["messages"]
    assert [part["type"] for part in user["content"]] == ["image_url"] * 4 + ["text"]

    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(body) < MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES
    assert len(body) < gateway_config.MAX_CHAT_IMAGE_REQUEST_BYTES
    assert len(body) < http_server.MAX_CHAT_REQUEST_BYTES

    # The Gateway's own image checks accept the real body.
    settings = _gateway_settings()
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": len(body)})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()
    _validate_chat_image_payload(request, payload)

    # The GPU server's chat route accepts it and forwards it unchanged to SGLang.
    async def gpu() -> dict:
        seen: list[dict] = []
        upstream = _sglang_client(seen)
        try:
            app = http_server.create_app(runtime=_Runtime(), sglang_client=upstream)
            response = await _request(app, "POST", "/v1/chat/completions", content=body,
                                      headers={"content-type": "application/json"})
        finally:
            await upstream.aclose()
        assert response.status_code == 200, response.text
        return json.loads(seen[0]["body"])

    forwarded = asyncio.run(gpu())
    assert forwarded["max_tokens"] == 8000
    assert (forwarded["temperature"], forwarded["top_p"], forwarded["top_k"]) == (0.7, 0.8, 20)
    assert [part["image_url"]["url"] for part in forwarded["messages"][0]["content"][:4]] == [
        part["image_url"]["url"] for part in user["content"][:4]
    ], "the GPU server forwards the lossless images byte for byte"


def test_a_text_answer_decodes_as_measured_and_classifiers_stay_greedy() -> None:
    """nx-d (owner, 2026-11-17): greedy with repetition penalty 1.1; the floor is sent by the dispatcher only."""
    settings = _min_tokens_settings()
    client, sent = _capturing_client(settings)
    asyncio.run(client.generate_with_telemetry(
        user_id="u", chat_id=None, messages=[rcs.ChatMessage(role="user", content="What is the cornea?")], invocation=None,
    ))
    assert (sent[0]["temperature"], sent[0]["top_p"], sent[0]["top_k"], sent[0]["max_tokens"]) == (0.0, 0.8, 20, 8000)
    assert sent[0]["repetition_penalty"] == 1.1 and "min_tokens" not in sent[0]
    assert settings.structured_temperature == 0.0
