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


@pytest.mark.anyio
async def test_body_admission_limits_concurrent_readers_and_times_out() -> None:
    import asyncio
    from types import SimpleNamespace
    from scr.gpu_modal.gateway.service_auth import _read_authenticated_body

    gate = asyncio.Event()
    async def receive():
        await gate.wait()
        return {"type": "http.request", "body": b"ok", "more_body": False}

    settings = SimpleNamespace(body_read_timeout_seconds=0.03)
    state = SimpleNamespace(body_read_limit=asyncio.Semaphore(1), settings=settings)
    scope = {"type": "http", "method": "POST", "headers": [], "path": "/"}
    request = Request(scope, receive)
    request.scope["app"] = SimpleNamespace(state=state)
    first = asyncio.create_task(_read_authenticated_body(request, 10))
    await asyncio.sleep(0.005)
    second = Request(dict(scope), receive)
    with pytest.raises(HTTPException) as error:
        await _read_authenticated_body(second, 10)
    assert error.value.status_code in (408, 429)
    with pytest.raises(HTTPException) as error:
        await first
    assert error.value.status_code == 408
    assert state.body_read_limit._value == 1


@pytest.mark.anyio
async def test_cancelled_body_read_releases_admission() -> None:
    import asyncio
    from types import SimpleNamespace
    from scr.gpu_modal.gateway.service_auth import _read_authenticated_body

    started = asyncio.Event()
    async def receive():
        started.set()
        await asyncio.Event().wait()
    state = SimpleNamespace(body_read_limit=asyncio.Semaphore(1), settings=SimpleNamespace(body_read_timeout_seconds=1))
    request = Request({"type": "http", "method": "POST", "headers": [], "path": "/", "app": SimpleNamespace(state=state)}, receive)
    task = asyncio.create_task(_read_authenticated_body(request, 10))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert state.body_read_limit._value == 1
