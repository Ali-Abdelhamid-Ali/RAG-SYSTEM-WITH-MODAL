"""P11: the gateway forwards W3C ``traceparent`` on the gateway -> model-service hop.

Kept in its own file so it does not entangle with the broad ``test_app.py``.
Every upstream is the in-process ``_RecordingTransport``; the directory's
``conftest.py`` fails any real socket attempt.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

import scr.gpu_modal.gateway.app as gateway_app
from scr.gpu_modal.gateway.app import create_app
from scr.observability import validate_traceparent
from test.scr.gpu_modal.gateway.test_app import _auth_headers, _ByteStream, _gateway_settings, _RecordingTransport

TRACE_ID = "fedcba9876543210fedcba9876543210"
INBOUND = f"00-{TRACE_ID}-0123456789abcdef-01"


def _chat(transport: _RecordingTransport, headers: dict[str, str]) -> httpx.Response:
    with TestClient(create_app(_gateway_settings(), transport=transport)) as client:
        return client.post(
            "/v1/chat/completions",
            headers={**_auth_headers(), **headers},
            json={"messages": [{"role": "user", "content": "question"}], "stream": True},
        )


def _streaming_transport() -> _RecordingTransport:
    return _RecordingTransport([
        httpx.Response(200, json={"status": "ready"}),
        httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=_ByteStream([b"data: [DONE]\n\n"])),
    ])


def test_the_model_service_request_carries_a_child_of_the_authenticated_trace() -> None:
    transport = _streaming_transport()
    response = _chat(transport, {"traceparent": INBOUND})

    assert response.status_code == 200
    assert len(transport.requests) == 2, "readiness preflight plus the generation request"
    for upstream in transport.requests:
        forwarded = validate_traceparent(upstream.headers.get("traceparent"))
        assert forwarded is not None, "the gateway -> model hop dropped the trace context"
        _, trace_id, span_id, _ = forwarded.split("-")
        assert trace_id == TRACE_ID, "the model-side span must nest under the caller's trace"
        assert span_id != "0123456789abcdef", "the hop parent is the gateway span, not the caller's span"
        assert upstream.headers["authorization"] == "Bearer modal-proxy-token"


def test_without_an_inbound_traceparent_the_hop_still_has_one_trace_parent() -> None:
    transport = _streaming_transport()
    assert _chat(transport, {}).status_code == 200
    forwarded = [validate_traceparent(request.headers.get("traceparent")) for request in transport.requests]
    assert all(forwarded)
    assert len({value.split("-")[1] for value in forwarded if value}) == 1


def test_a_malformed_inbound_traceparent_is_never_forwarded_verbatim() -> None:
    transport = _streaming_transport()
    hostile = "00-not-a-trace-id-xx\r\nX-Injected: 1"
    response = _chat(transport, {"traceparent": hostile.replace("\r\n", " ")})
    assert response.status_code == 200
    for upstream in transport.requests:
        value = upstream.headers.get("traceparent")
        assert value is None or validate_traceparent(value) == value
        assert "not-a-trace-id" not in (value or "")
        assert "x-injected" not in upstream.headers


def test_removing_the_forwarding_makes_these_tests_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check: neutralise ``outbound_trace_headers`` in the gateway."""

    monkeypatch.setattr(gateway_app, "outbound_trace_headers", lambda: {})
    with pytest.raises(AssertionError):
        test_the_model_service_request_carries_a_child_of_the_authenticated_trace()
