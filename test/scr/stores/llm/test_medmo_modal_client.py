from __future__ import annotations

import json

import httpx
import pytest

from scr.stores.llm.medmo_modal_client import (
    MedMoBusyError,
    MedMoModalClient,
    MedMoRequestError,
    _provider_usage,
)


def _configure(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MODEL_GATEWAY_URL", "http://gateway.invalid")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "gateway-test-key")
    monkeypatch.setenv("MEDMO_CACHE_SALT_SECRET", "s" * 32)
    monkeypatch.setenv("MEDMO_SERVED_MODEL_NAME", "medmo-test")


def _client(handler: httpx.MockTransport) -> MedMoModalClient:
    return MedMoModalClient(http_client=httpx.Client(transport=handler))


def test_predict_preserves_nonempty_length_limited_provider_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """The non-stream RAG-adjacent client preserves real text without telemetry."""

    _configure(monkeypatch)
    received: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        return httpx.Response(
            200,
            headers={"X-Request-ID": "safe-gateway-id"},
            json={
                "model": "medmo-test",
                "choices": [{"message": {"content": "أولاً: معلومة."}, "finish_reason": "length"}],
            },
        )

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MedMoModalClient(http_client=http)
    try:
        assert client.predict(text="synthetic question", max_new_tokens=32) == "أولاً: معلومة."
    finally:
        http.close()

    assert received[0].url == httpx.URL("http://gateway.invalid/v1/chat/completions")
    assert json.loads(received[0].content)["max_tokens"] == 32


def test_predict_rejects_pre_dispatch_capacity_without_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)
    calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(503, headers={"X-RAG-Dispatch-State": "not-dispatched"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MedMoModalClient(http_client=http)
    try:
        with pytest.raises(MedMoBusyError, match="before dispatch"):
            client.predict(text="synthetic question", max_new_tokens=32)
    finally:
        http.close()
    assert calls == 1


def test_predict_rejects_empty_provider_answer_and_usage_never_invents_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    _configure(monkeypatch)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"usage": {"prompt_tokens": "3", "completion_tokens": -1}, "choices": []})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    client = MedMoModalClient(http_client=http)
    try:
        with pytest.raises(MedMoRequestError, match="no valid text answer"):
            client.predict(text="synthetic question", max_new_tokens=32)
    finally:
        http.close()

    usage = _provider_usage({"usage": {"prompt_tokens": "3", "completion_tokens": -1, "total_tokens": None}})
    assert usage.input_tokens is None
    assert usage.output_tokens is None
    assert usage.total_tokens is None
