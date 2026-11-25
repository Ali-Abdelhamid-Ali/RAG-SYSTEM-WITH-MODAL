from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from io import BytesIO

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from PIL import Image

from scr.gpu_modal.gateway.app import (
    HYBRID_EMBEDDING_MODEL,
    MEDMO_MODEL,
    _authenticated_api_key_id,
    _timed_upstream_stream,
    _upstream_client,
    _validate_chat_image_payload,
    create_app,
)
from scr.gpu_modal.gateway.config import GatewaySettings


def _gateway_settings() -> GatewaySettings:
    key = "a" * 32
    return GatewaySettings(
        api_key=key,
        api_keys=(key,),
        modal_proxy_token="modal-proxy-token",
        medmo_url="https://medmo.example.invalid",
        embedding_url="https://embedding.example.invalid",
        reranker_url="https://reranker.example.invalid",
    )


def _auth_headers() -> dict[str, str]:
    return {"Authorization": "Bearer " + "a" * 32}


class _ByteStream(httpx.AsyncByteStream):
    def __init__(self, chunks: list[bytes], *, error: Exception | None = None) -> None:
        self._chunks = chunks
        self._error = error
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk
        if self._error is not None:
            raise self._error

    async def aclose(self) -> None:
        self.closed = True


class _RecordingTransport(httpx.AsyncBaseTransport):
    def __init__(self, outcomes: list[object]) -> None:
        self.outcomes = list(outcomes)
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if callable(outcome):
            return outcome(request)
        assert isinstance(outcome, httpx.Response)
        outcome.request = request
        return outcome



def _image_data_uri(*, image_format: str = "PNG", size: tuple[int, int] = (1, 1)) -> str:
    image = Image.new("RGB", size, color=(1, 2, 3))
    encoded = BytesIO()
    image.save(encoded, format=image_format)
    mime = {"PNG": "png", "JPEG": "jpeg", "WEBP": "webp"}[image_format]
    return f"data:image/{mime};base64," + base64.b64encode(encoded.getvalue()).decode("ascii")


def _tiny_png_data_uri() -> str:
    return _image_data_uri()


def _animated_png_data_uri() -> str:
    first = Image.new("RGB", (1, 1), color=(1, 2, 3))
    second = Image.new("RGB", (1, 1), color=(4, 5, 6))
    encoded = BytesIO()
    first.save(encoded, format="PNG", save_all=True, append_images=[second], duration=1)
    return "data:image/png;base64," + base64.b64encode(encoded.getvalue()).decode("ascii")


def test_chat_image_validation_accepts_one_bounded_png_data_uri() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=512, max_chat_image_request_bytes=2048)
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": 128})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()

    _validate_chat_image_payload(request, {
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "inspect"},
            {"type": "image_url", "image_url": {"url": _tiny_png_data_uri()}},
        ]}],
    })


def test_hybrid_endpoint_stays_disabled_without_an_explicit_upstream() -> None:
    app = create_app(_gateway_settings())
    with TestClient(app) as client:
        response = client.post(
            "/v1/hybrid/embeddings",
            headers=_auth_headers(),
            json={"model": HYBRID_EMBEDDING_MODEL, "input": ["myopia"]},
        )
        models = client.get("/v1/models", headers=_auth_headers()).json()["data"]
    assert response.status_code == 503
    assert HYBRID_EMBEDDING_MODEL not in {item["id"] for item in models}


def test_configured_hybrid_endpoint_relays_only_its_explicit_model() -> None:
    settings = replace(_gateway_settings(), hybrid_embedding_url="https://hybrid.example.invalid")
    transport = _RecordingTransport([httpx.Response(200, json={"object": "list", "data": []})])
    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/hybrid/embeddings",
            headers=_auth_headers(),
            json={"model": HYBRID_EMBEDDING_MODEL, "input": ["myopia"]},
        )
        wrong_model = client.post(
            "/v1/hybrid/embeddings",
            headers=_auth_headers(),
            json={"model": "bge-m3", "input": ["myopia"]},
        )

    assert response.status_code == 200
    assert wrong_model.status_code == 400
    assert [(request.method, request.url.host, request.url.path) for request in transport.requests] == [
        ("POST", "hybrid.example.invalid", "/v1/hybrid/embeddings"),
    ]


def test_chat_image_validation_rejects_large_non_image_payload_and_malformed_or_mismatched_image() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=64, max_chat_image_request_bytes=2048)

    def request(raw_bytes: int):
        return type("Request", (), {
            "state": type("State", (), {"gateway_raw_body_bytes": raw_bytes})(),
            "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
        })()

    image = _tiny_png_data_uri()
    encoded_size = len(image.partition(",")[2])
    with pytest.raises(HTTPException) as oversized_text:
        _validate_chat_image_payload(request(encoded_size + 65), {"messages": [{"content": [
            {"type": "text", "text": "x" * 65},
            {"type": "image_url", "image_url": {"url": image}},
        ]}]})
    assert oversized_text.value.status_code == 413

    jpeg_as_png = _image_data_uri(image_format="JPEG").replace("data:image/jpeg", "data:image/png", 1)
    with pytest.raises(HTTPException) as mismatched:
        _validate_chat_image_payload(request(len(jpeg_as_png)), {"messages": [{"content": [
            {"type": "image_url", "image_url": {"url": jpeg_as_png}},
        ]}]})
    assert mismatched.value.status_code == 400

    magic_only = "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\nnot-a-real-image").decode("ascii")
    with pytest.raises(HTTPException) as invalid:
        _validate_chat_image_payload(request(len(magic_only)), {"messages": [{"content": [
            {"type": "image_url", "image_url": {"url": magic_only}},
        ]}]})
    assert invalid.value.status_code == 400


def _chat_image_request(raw_bytes: int):
    settings = replace(_gateway_settings(), max_request_bytes=64, max_chat_image_request_bytes=4096)
    return type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": raw_bytes})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()


def _png_bytes() -> bytes:
    encoded = BytesIO()
    Image.new("RGB", (2, 2), color=(1, 2, 3)).save(encoded, format="PNG")
    return encoded.getvalue()


def _corrupt_idat_crc(png: bytes) -> bytes:
    """Flip one byte of the IDAT chunk's CRC; the chunk body stays intact."""
    start = png.index(b"IDAT") - 4
    length = int.from_bytes(png[start : start + 4], "big")
    crc = start + 8 + length
    return png[:crc] + bytes([png[crc] ^ 0xFF]) + png[crc + 1 :]


@pytest.mark.parametrize(
    "corrupt",
    [
        pytest.param(_corrupt_idat_crc, id="bad-idat-crc"),
        pytest.param(lambda png: png[: png.index(b"IEND") + 2], id="truncated-inside-iend"),
    ],
)
def test_a_corrupt_png_is_a_400_not_an_unhandled_error(corrupt) -> None:
    # pillow's verify() raises SyntaxError for these; uncaught it was a 500,
    # which the chat client records as uncertain upstream_5xx, not a refusal.
    png = corrupt(_png_bytes())
    image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    with pytest.raises(HTTPException) as rejected:
        _validate_chat_image_payload(_chat_image_request(len(image)), {"messages": [{"content": [
            {"type": "image_url", "image_url": {"url": image}},
        ]}]})
    assert rejected.value.status_code == 400
    assert rejected.value.detail["error"]["type"] == "invalid_request_error"


@pytest.mark.parametrize("image_format", ["PNG", "JPEG", "WEBP"])
def test_a_valid_image_of_every_supported_format_is_accepted_by_its_own_plugin(
    monkeypatch: pytest.MonkeyPatch, image_format: str
) -> None:
    # WEBP is the one supported format outside pillow's preinit() set, so a
    # formats= restriction that broke its plugin lookup would refuse every WEBP.
    from PIL import JpegImagePlugin, PngImagePlugin, WebPImagePlugin

    plugins = {
        "PNG": PngImagePlugin.PngImageFile,
        "JPEG": JpegImagePlugin.JpegImageFile,
        "WEBP": WebPImagePlugin.WebPImageFile,
    }
    tried: list[str] = []
    for name, plugin in plugins.items():
        original = plugin._open

        def spy(self, _original=original, _name=name):
            tried.append(_name)
            return _original(self)

        monkeypatch.setattr(plugin, "_open", spy)

    image = _image_data_uri(image_format=image_format, size=(2, 2))
    _validate_chat_image_payload(_chat_image_request(len(image)), {"messages": [{"content": [
        {"type": "image_url", "image_url": {"url": image}},
    ]}]})
    assert tried == [image_format]


def test_chat_image_validation_parses_only_with_the_declared_formats_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    from PIL import GifImagePlugin, JpegImagePlugin

    settings = replace(_gateway_settings(), max_request_bytes=64, max_chat_image_request_bytes=4096)
    tried: list[str] = []
    for plugin in (GifImagePlugin.GifImageFile, JpegImagePlugin.JpegImageFile):
        original = plugin._open

        def spy(self, _original=original, _name=plugin.format):
            tried.append(_name)
            return _original(self)

        monkeypatch.setattr(plugin, "_open", spy)

    gif = BytesIO()
    Image.new("RGB", (1, 1), color=(1, 2, 3)).save(gif, format="GIF")
    gif_as_png = "data:image/png;base64," + base64.b64encode(gif.getvalue()).decode("ascii")
    jpeg_as_webp = _image_data_uri(image_format="JPEG").replace("data:image/jpeg", "data:image/webp", 1)
    for image in (gif_as_png, jpeg_as_webp):
        request = type("Request", (), {
            "state": type("State", (), {"gateway_raw_body_bytes": len(image)})(),
            "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
        })()
        with pytest.raises(HTTPException) as rejected:
            _validate_chat_image_payload(request, {"messages": [{"content": [
                {"type": "image_url", "image_url": {"url": image}},
            ]}]})
        assert rejected.value.status_code == 400
    assert tried == []

    # The spies are live: a correctly declared JPEG reaches its own plugin.
    jpeg = _image_data_uri(image_format="JPEG")
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": len(jpeg)})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()
    _validate_chat_image_payload(request, {"messages": [{"content": [
        {"type": "image_url", "image_url": {"url": jpeg}},
    ]}]})
    assert tried == ["JPEG"]


def test_chat_image_validation_rejects_pixel_bomb_before_decode() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=64, max_chat_image_request_bytes=4096)
    oversized = _image_data_uri(size=(5_000, 5_000))
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": len(oversized)})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()
    with pytest.raises(HTTPException) as rejected:
        _validate_chat_image_payload(request, {"messages": [{"content": [
            {"type": "image_url", "image_url": {"url": oversized}},
        ]}]})
    assert rejected.value.status_code == 400


def test_chat_image_validation_rejects_processor_incompatible_shape_and_animation() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=64, max_chat_image_request_bytes=4096)

    def request(raw_bytes: int):
        return type("Request", (), {
            "state": type("State", (), {"gateway_raw_body_bytes": raw_bytes})(),
            "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
        })()

    for image in (_image_data_uri(size=(1, 201)), _animated_png_data_uri()):
        with pytest.raises(HTTPException) as rejected:
            _validate_chat_image_payload(request(len(image)), {"messages": [{"content": [
                {"type": "image_url", "image_url": {"url": image}},
            ]}]})
        assert rejected.value.status_code == 400


def test_chat_image_validation_rejects_external_url_and_large_text_only_envelope() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=32, max_chat_image_request_bytes=1024)
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": 128})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()

    with pytest.raises(HTTPException) as external:
        _validate_chat_image_payload(request, {
            "messages": [{"content": [{"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}]}]
        })
    assert external.value.status_code == 400
    with pytest.raises(HTTPException) as text_only:
        _validate_chat_image_payload(request, {"messages": [{"content": "x" * 64}]})
    assert text_only.value.status_code == 413


def test_chat_image_validation_rejects_multiple_or_invalid_image_parts() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=32, max_chat_image_request_bytes=1024)
    request = type("Request", (), {
        "state": type("State", (), {"gateway_raw_body_bytes": 128})(),
        "app": type("App", (), {"state": type("State", (), {"settings": settings})()})(),
    })()
    image = {"type": "image_url", "image_url": {"url": _tiny_png_data_uri()}}

    # Up to MAX_CHAT_IMAGES (4) pass (2026-11-03); a fifth is refused.
    _validate_chat_image_payload(request, {"messages": [{"content": [image] * 4}]})
    with pytest.raises(HTTPException) as multiple:
        _validate_chat_image_payload(request, {"messages": [{"content": [image] * 5}]})
    assert multiple.value.status_code == 400
    with pytest.raises(HTTPException) as unknown:
        _validate_chat_image_payload(request, {"messages": [{"content": [{"type": "input_image"}]}]})
    assert unknown.value.status_code == 400


def test_chat_only_allows_the_larger_envelope_for_a_valid_image() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=512, max_chat_image_request_bytes=2048)
    transport = _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, json={"id": "safe-response"}),
    ])
    payload = {
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "inspect"},
            {"type": "image_url", "image_url": {"url": _tiny_png_data_uri()}},
        ]}],
    }
    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post("/v1/chat/completions", headers=_auth_headers(), json=payload)

    assert response.status_code == 200
    assert [(item.method, item.url.path) for item in transport.requests] == [
        ("GET", "/readyz"), ("POST", "/v1/chat/completions"),
    ]


def test_embedding_keeps_the_general_envelope_limit() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=32, max_chat_image_request_bytes=1024)
    transport = _RecordingTransport([])
    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/embeddings", headers=_auth_headers(),
            content=b'{"input":"this exceeds the general endpoint body limit"}',
        )

    assert response.status_code == 413
    assert transport.requests == []

def test_gateway_authentication_rejects_non_ascii_and_oversized_values_without_throwing() -> None:
    keys = ("a" * 32,)

    assert _authenticated_api_key_id(["Bearer café"], keys) is None
    assert _authenticated_api_key_id(["Bearer " + "a" * 1025], keys) is None


def test_gateway_authentication_rejects_multiple_authorization_headers() -> None:
    key = "a" * 32

    assert _authenticated_api_key_id([f"Bearer {key}", f"Bearer {key}"], (key,)) is None


def test_gateway_authentication_accepts_one_valid_bearer_key_without_exposing_it() -> None:
    key = "a" * 32

    key_id = _authenticated_api_key_id([f"Bearer {key}"], (key,))

    assert key_id is not None
    assert key not in key_id


def test_gateway_health_returns_401_for_missing_or_invalid_bearer_without_reaching_modal() -> None:
    with TestClient(create_app(_gateway_settings())) as client:
        missing = client.get("/health")
        invalid = client.get("/health", headers={"Authorization": "Bearer " + "b" * 32})

    assert missing.status_code == 401
    assert invalid.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"


def test_gateway_accepts_traceparent_only_after_bearer_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    """A caller cannot create trace context before its API key is accepted."""
    import scr.gpu_modal.gateway.app as gateway_app

    created: list[tuple[str, str | None, dict[str, object]]] = []
    ended: list[BaseException | None] = []

    class _Span:
        def end(self, error: BaseException | None = None) -> None:
            ended.append(error)

    def start(name: str, *, traceparent: str | None = None, **fields: object) -> _Span:
        created.append((name, traceparent, fields))
        return _Span()

    monkeypatch.setattr(gateway_app, "start_observability_span", start)
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    with TestClient(create_app(_gateway_settings())) as client:
        rejected = client.get("/health", headers={"traceparent": traceparent})
        accepted = client.get("/health", headers={**_auth_headers(), "traceparent": traceparent})

    assert rejected.status_code == 401
    assert accepted.status_code == 200
    assert created == [("gateway_request", traceparent, {"request_id": accepted.headers["x-request-id"]})]
    assert ended == [None]


def test_gateway_marks_handled_authenticated_http_failure_on_the_span(monkeypatch: pytest.MonkeyPatch) -> None:
    """A validation 400 is a failed request even though FastAPI handles it."""
    import scr.gpu_modal.gateway.app as gateway_app

    ended: list[BaseException | None] = []

    class _Span:
        def end(self, error: BaseException | None = None) -> None:
            ended.append(error)

    monkeypatch.setattr(gateway_app, "start_observability_span", lambda *_args, **_kwargs: _Span())
    with TestClient(create_app(_gateway_settings())) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"model": "wrong-model", "messages": []},
        )

    assert response.status_code == 400
    assert len(ended) == 1
    assert type(ended[0]).__name__ == "_GatewayHttpFailure"


def test_gateway_stream_keeps_authenticated_trace_context_until_transport_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pure ASGI wrapper owns the span until the complete streaming body exits."""
    import scr.gpu_modal.gateway.app as gateway_app

    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    stream = _ByteStream([b"data: [DONE]\n\n"])
    transport = _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream),
    ])
    ended_after_close: list[bool] = []
    emitted: list[tuple[str, dict[str, object]]] = []

    class _Span:
        def end(self, _error: BaseException | None = None) -> None:
            ended_after_close.append(stream.closed)

    monkeypatch.setattr(gateway_app, "start_observability_span", lambda *_args, **_kwargs: _Span())
    monkeypatch.setattr(gateway_app, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)

    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={**_auth_headers(), "traceparent": traceparent},
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        )

    assert response.status_code == 200
    assert response.content == b"data: [DONE]\n\n"
    assert ended_after_close == [True]
    assert any(event == "stage_end" and fields.get("stage") == "stream_closed" for event, fields in emitted)


def test_gateway_stream_metrics_inherit_authenticated_trace_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """Admission and stream-close records share the accepted W3C trace ID."""
    import scr.gpu_modal.gateway.app as gateway_app

    trace_id = "fedcba9876543210fedcba9876543210"
    traceparent = f"00-{trace_id}-0123456789abcdef-01"
    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(gateway_app, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)
    transport = _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_ByteStream([b"data: [DONE]\n\n"])),
    ])

    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers={**_auth_headers(), "traceparent": traceparent},
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        )

    assert response.status_code == 200
    stages = [
        fields for event, fields in emitted
        if event == "stage_end" and fields.get("stage") in {"admission", "stream_closed"}
    ]
    assert {fields.get("stage") for fields in stages} == {"admission", "stream_closed"}
    assert all(fields.get("trace_id") == trace_id for fields in stages)


def test_authenticated_chat_body_limit_rejects_before_any_readiness_or_generation_dispatch() -> None:
    settings = replace(_gateway_settings(), max_request_bytes=32, max_chat_image_request_bytes=32)
    transport = _RecordingTransport([])
    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            content=b'{"messages":[{"role":"user","content":"body exceeds the small test limit"}]}',
        )

    assert response.status_code == 413
    assert response.json()["error"]["type"] == "invalid_request_error"
    assert transport.requests == []


def test_readiness_retries_only_its_get_probe_and_never_reposts_a_generation(monkeypatch: pytest.MonkeyPatch) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr("scr.gpu_modal.gateway.app.asyncio.sleep", no_sleep)
    transport = _RecordingTransport(
        [
            httpx.ConnectError("synthetic preflight connection failure"),
            httpx.Response(200, json={"status": "ready"}),
            httpx.Response(503, json={"error": "upstream generation uncertain"}),
        ]
    )
    settings = replace(
        _gateway_settings(),
        cold_start_retry_budget_seconds=10,
        cold_start_retry_max_attempts=2,
    )

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}]},
        )

    assert response.status_code == 503
    assert [(request.method, request.url.path) for request in transport.requests] == [
        ("GET", "/readyz"),
        ("GET", "/readyz"),
        ("POST", "/v1/chat/completions"),
    ]
    # Readiness succeeded, so this upstream generation POST is ambiguous.
    # Never re-label an after-POST 503 as a safe pre-dispatch refusal.
    assert "X-RAG-Dispatch-State" not in response.headers


def test_readiness_terminal_failure_logs_bounded_attempt_and_status_evidence_before_dispatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(gateway_app, "log_metric", lambda event, **fields: emitted.append((event, fields)) or True)
    transport = _RecordingTransport([httpx.Response(503, json={"status": "warming"})])
    settings = replace(
        _gateway_settings(),
        cold_start_retry_budget_seconds=10,
        cold_start_retry_max_attempts=1,
    )

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}]},
        )

    assert response.status_code == 503
    assert [(request.method, request.url.path) for request in transport.requests] == [("GET", "/readyz")]
    readiness = next(
        fields for event, fields in emitted
        if event == "stage_failure" and fields.get("stage") == "readiness"
    )
    assert readiness["refusal_reason"] == "not_dispatched" and readiness["attempts"] == 1
    assert isinstance(readiness["health_http_total_ms"], int)
    assert readiness["http_status"] == 503 and readiness["error_class"] is None
    request_line = next(
        fields for event, fields in emitted
        if event == "stage_failure" and fields.get("stage") == "http_request"
    )
    assert request_line["route_label"] == "chat" and request_line["refusal_reason"] == "not_ready"
    assert request_line["http_status"] == 503 and request_line["request_id"]
    assert "warming" not in repr(emitted)


def test_query_readyz_refusal_is_proven_pre_dispatch_without_a_generation_post() -> None:
    transport = _RecordingTransport([httpx.Response(503, json={"status": "unavailable"})])
    settings = replace(
        _gateway_settings(),
        medmo_readiness_path="/readyz",
        cold_start_retry_budget_seconds=10,
        cold_start_retry_max_attempts=1,
    )

    with TestClient(create_app(settings, transport=transport)) as client:
        response = client.post(
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}]},
        )

    assert response.status_code == 503
    assert response.headers["X-RAG-Dispatch-State"] == "not-dispatched"
    assert [(request.method, request.url.path) for request in transport.requests] == [("GET", "/readyz")]


def test_streamed_sse_bytes_are_relayed_exactly_and_admission_is_released_after_consumer_close() -> None:
    chunks = [b"data: {\"delta\":\"A\"}\n\n", b"data: [DONE]\n\n"]
    stream = _ByteStream(chunks)
    transport = _RecordingTransport(
        [
            httpx.Response(200, json={"status": "ready"}),
            lambda request: httpx.Response(200, stream=stream, headers={"content-type": "text/event-stream"}),
        ]
    )
    settings = replace(_gateway_settings(), max_inflight_requests=1, max_inflight_chat=1)
    app = create_app(settings, transport=transport)

    with TestClient(app) as client:
        with client.stream(
            "POST",
            "/v1/chat/completions",
            headers=_auth_headers(),
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        ) as response:
            assert response.status_code == 200
            assert response.read() == b"".join(chunks)
        assert app.state.global_limit._value == 1
        chat_pool = app.state.route_pools["chat"]
        assert (chat_pool.inflight, chat_pool.by_route["chat"]) == (0, 0)

    assert stream.closed is True


def test_stream_transport_error_releases_admission_without_inserting_or_retrying_content() -> None:
    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        stream = _ByteStream([b"data: partial\n\n"], error=httpx.ReadError("synthetic read failure"))
        upstream = httpx.Response(200, stream=stream)
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-test",
            stream_started=0.0,
        )
        assert await anext(relay) == b"data: partial\n\n"
        with pytest.raises(httpx.ReadError):
            await anext(relay)
        assert semaphore._value == 1
        assert stream.closed is True

    asyncio.run(scenario())


@pytest.mark.parametrize("shared", (False, True))
def test_signed_gateway_accepts_one_rfc9421_request_and_rejects_its_replay(
    monkeypatch: pytest.MonkeyPatch, tmp_path, shared: bool
) -> None:
    """The real ASGI gateway receives exact signed bytes; bearer is not a fallback."""
    import base64
    import json
    import os

    from raven_service_auth import service_auth
    from scr.gpu_modal.gateway import service_auth as gateway_auth

    keyring = tmp_path / "gateway-keyring.json"
    keyring.write_text(json.dumps([{
        "key_id": "api-gateway", "purpose": "gateway", "site": "raven.localhost",
        "secret": base64.b64encode(b"k" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]), encoding="utf-8")
    os.chmod(keyring, 0o600)
    for name, value in {
        "RAVEN_SERVICE_AUTH_MODE": "signed",
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated",
        "RAVEN_SERVICE_AUTH_AUTHORITY": "testserver",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE": str(keyring),
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL": "redis://replay.invalid:6379/0",
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP": "true",
    }.items():
        monkeypatch.setenv(name, value)

    consumed: set[str] = set()
    lifecycle = {"opened": 0, "closed": 0}

    class ReplayStore:
        @classmethod
        def from_url(cls, _url: str, **_settings):
            lifecycle["opened"] += 1
            return cls()

        async def consume(self, *, key: str, ttl_seconds: int) -> bool:
            assert ttl_seconds == 420
            if key in consumed:
                return False
            consumed.add(key)
            return True

        async def verify_durable_configuration(self) -> None:
            return None

        async def close(self) -> None:
            lifecycle["closed"] += 1

    monkeypatch.setattr(gateway_auth.service_auth, "RedisReplayStore", ReplayStore)
    auth_settings = service_auth.ServiceAuthSettings.from_environment()
    headers = service_auth.sign_http_request(
        service_auth.ServiceAuthRequest(
            method="GET", scheme="http", authority="testserver", path="/health", query="", headers={}, body=b"",
        ),
        key=auth_settings.signing_key(purpose=service_auth.ServicePurpose.GATEWAY, site="raven.localhost"),
        owner_user_id=None, channel_id=None, nonce="a" * 24,
    )
    from dataclasses import replace

    settings = replace(
        _gateway_settings(), service_auth_mode="signed", environment="isolated", service_auth_site="raven.localhost",
        replay_store_shared=shared,
    )
    with TestClient(create_app(settings)) as client:
        accepted = client.get("/health", headers=headers)
        replayed = client.get("/health", headers=headers)
        bearer_only = client.get("/health", headers={"Authorization": "Bearer " + "a" * 32})

    assert accepted.status_code == 200
    assert replayed.status_code == 401
    assert bearer_only.status_code == 401
    # The start-up durability check opens one store; then per-request mode
    # opens one for every request, even an unsigned one (3), and shared mode
    # exactly one for the app's life (plan 2026-11-11 wave 2.1).  Every store
    # opened is closed.
    assert lifecycle["opened"] == (2 if shared else 4)
    assert lifecycle["closed"] == lifecycle["opened"]


def _captured_gateway_logs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Capture formatted gateway records without allowing stream content into them."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[str] = []

    def capture(template: str, *args: object) -> None:
        emitted.append(template % args if args else template)

    monkeypatch.setattr(gateway_app.LOGGER, "info", capture)
    return emitted


def _captured_gateway_metrics(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, object]]]:
    """Capture the structured records before formatter filtering for assertions."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(
        gateway_app,
        "log_metric",
        lambda event, **fields: emitted.append((event, fields)) or True,
    )
    return emitted


def test_timed_stream_logs_first_byte_and_clean_terminal_totals(monkeypatch: pytest.MonkeyPatch) -> None:
    """A clean upstream stream reports transport timings and byte totals only."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((10.125, 10.750))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))
    private_chunks = [b"data: private student text\n\n", b"data: [DONE]\n\n"]
    stream = _ByteStream(private_chunks)
    upstream = httpx.Response(200, stream=stream)

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-success",
            stream_started=10.0,
        )
        assert [chunk async for chunk in relay] == private_chunks
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()

    asyncio.run(scenario())

    # 2026-11-10: the former free-text LOGGER lines are gone; the metric
    # lines below carry every field they had.
    assert emitted == []
    first_metric = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "first_transport_byte"
    )
    closed_metric = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "stream_closed"
    )
    assert first_metric == {
        "stage": "first_transport_byte", "trace_id": "gateway-stream-success",
        "request_id": "gateway-stream-success", "provider": "gateway",
        "bytes_received": len(private_chunks[0]), "chunk_count": 1,
        "outcome": "success", "duration_ms": 125,
    }
    assert closed_metric == {
        "stage": "stream_closed", "trace_id": "gateway-stream-success",
        "request_id": "gateway-stream-success", "provider": "gateway",
        "duration_ms": 750, "bytes_received": sum(map(len, private_chunks)),
        "chunk_count": 2, "transport_result": "closed", "error_class": None,
        "outcome": "success", "route_label": "chat", "latency_ms": 125,
    }
    assert "private student text" not in repr(metrics)
    assert stream.closed is True


def test_timed_stream_logs_error_terminal_without_stream_content_or_error_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A transport failure retains its safe class and releases the admission slot."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((20.020, 20.030))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))
    stream = _ByteStream([b"data: confidential response\n\n"], error=httpx.ReadError("https://secret.invalid/?token=hidden"))
    upstream = httpx.Response(200, stream=stream)

    async def scenario() -> None:
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-error",
            stream_started=20.0,
        )
        assert await anext(relay) == b"data: confidential response\n\n"
        with pytest.raises(httpx.ReadError):
            await anext(relay)
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()

    asyncio.run(scenario())

    assert emitted == []
    terminal = next(
        fields for event, fields in metrics
        if event == "stage_failure" and fields.get("stage") == "stream_closed"
    )
    assert terminal["request_id"] == "gateway-stream-error"
    assert terminal["duration_ms"] == 30
    assert terminal["transport_result"] == "stream_error"
    assert terminal["error_class"] == "ReadError"
    assert sum(fields.get("stage") == "stream_closed" for _, fields in metrics) == 1
    assert "confidential response" not in repr(metrics)
    assert "secret.invalid" not in repr(metrics)
    assert "token=hidden" not in repr(metrics)
    assert stream.closed is True


def test_timed_stream_logs_client_cancellation_and_releases_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling a waiting consumer is terminal, observable, and non-leaking."""
    import scr.gpu_modal.gateway.app as gateway_app

    emitted = _captured_gateway_logs(monkeypatch)
    metrics = _captured_gateway_metrics(monkeypatch)
    monotonic = iter((30.045,))
    monkeypatch.setattr(gateway_app.time, "perf_counter", lambda: next(monotonic))

    class _BlockingStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.closed = False

        async def __aiter__(self):
            self.started.set()
            await asyncio.Event().wait()
            yield b"unreachable"

        async def aclose(self) -> None:
            self.closed = True

    async def scenario() -> _BlockingStream:
        stream = _BlockingStream()
        upstream = httpx.Response(200, stream=stream)
        semaphore = asyncio.Semaphore(1)
        await semaphore.acquire()
        relay = _timed_upstream_stream(
            upstream=upstream,
            semaphore=semaphore,
            service=MEDMO_MODEL,
            request_id="gateway-stream-cancel",
            stream_started=30.0,
        )
        waiter = asyncio.create_task(anext(relay))
        await stream.started.wait()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await asyncio.wait_for(semaphore.acquire(), timeout=0.01)
        semaphore.release()
        return stream

    stream = asyncio.run(scenario())

    assert emitted == []
    terminal = next(
        fields for event, fields in metrics
        if event == "stage_end" and fields.get("stage") == "stream_closed"
    )
    assert terminal["request_id"] == "gateway-stream-cancel"
    assert terminal["duration_ms"] == 45
    assert terminal["transport_result"] == "consumer_closed"
    assert terminal["outcome"] == "cancelled"
    assert sum(fields.get("stage") == "stream_closed" for _, fields in metrics) == 1
    assert stream.closed is True


@pytest.mark.parametrize("field", ["custom_logit_processor", "custom_params"])
def test_chat_refuses_a_client_logit_processor_before_any_upstream_call(field) -> None:
    """2026-11-08: a processor string is executable in SGLang; only the GPU server sets it."""
    transport = _RecordingTransport([httpx.Response(200, json={"status": "ready"})])
    payload = {"messages": [{"role": "user", "content": "hi"}], field: "anything"}
    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        response = client.post("/v1/chat/completions", headers=_auth_headers(), json=payload)
    assert response.status_code == 400
    assert transport.requests == []


def test_the_gateway_and_the_gpu_server_refuse_the_same_fields() -> None:
    from scr.gpu_modal.gateway.app import SERVER_ONLY_CHAT_FIELDS as gateway_fields
    from scr.gpu_modal.query_path_inference.http_server import SERVER_ONLY_CHAT_FIELDS as server_fields

    assert gateway_fields == server_fields


def test_the_upstream_client_keeps_httpx_limits_unless_the_connection_ceiling_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Capacity plan 2026-11-09: GATEWAY_UPSTREAM_MAX_CONNECTIONS replaces httpx's 100."""
    import scr.gpu_modal.gateway.app as gateway_app

    built: list[dict[str, object]] = []

    class Recording:
        def __init__(self, **kwargs: object) -> None:
            built.append(kwargs)

    monkeypatch.setattr(gateway_app.httpx, "AsyncClient", Recording)
    _upstream_client(_gateway_settings())
    _upstream_client(replace(_gateway_settings(), upstream_max_connections=400))
    unset, configured = built
    assert "limits" not in unset
    limits = configured["limits"]
    assert isinstance(limits, httpx.Limits)
    assert (limits.max_connections, limits.max_keepalive_connections) == (400, 400)
    for options in built:
        timeout = options["timeout"]
        assert isinstance(timeout, httpx.Timeout)
        assert (timeout.read, timeout.connect) == (660.0, 10.0)
        assert options["follow_redirects"] is False

@pytest.mark.parametrize("stream", [False, True])
def test_cancel_while_waiting_for_global_capacity_releases_breaker_probe(stream: bool) -> None:
    async def scenario() -> None:
        settings = replace(_gateway_settings(), breaker_open_seconds=0.001, breaker_failure_threshold=1)
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            breaker = app.state.breakers[app.state.route_pools["chat"].label]
            breaker.record_failure()
            await asyncio.sleep(0.002)
            await app.state.global_limit.acquire()
            # Exhaust all available slots regardless of the configured default.
            while app.state.global_limit._value:
                await app.state.global_limit.acquire()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
                task = asyncio.create_task(client.post(
                    "/v1/chat/completions", headers=_auth_headers(),
                    json={"messages": [{"role": "user", "content": "question"}], "stream": stream},
                ))
                for _ in range(100):
                    if breaker._half_open_inflight:
                        break
                    await asyncio.sleep(0.0001)
                assert breaker._half_open_inflight == 1
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                probe = breaker.admit()
                assert probe is not None
                probe.cancel()

    asyncio.run(scenario())
