"""Unit coverage for `scr.gpu_modal.gateway.service_auth`."""

from __future__ import annotations

import pytest

from fastapi import HTTPException
from starlette.requests import Request

from scr.gpu_modal.gateway.service_auth import _bounded_raw_body, _unique_headers


def test_signed_gateway_rejects_duplicate_signature_or_authorization_headers_before_verification() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        _unique_headers(((b"host", b"gateway"), (b"signature", b"one"), (b"signature", b"two")))
    with pytest.raises(ValueError, match="duplicate"):
        _unique_headers(((b"authorization", b"Bearer one"), (b"authorization", b"Bearer two")))


@pytest.mark.anyio
async def test_signed_gateway_body_reader_bounds_before_json_parsing() -> None:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": b"x" * 9, "more_body": False}

    request = Request({"type": "http", "method": "POST", "headers": [], "path": "/v1/chat/completions"}, receive)
    with pytest.raises(HTTPException) as error:
        await _bounded_raw_body(request, 8)
    assert error.value.status_code == 413
