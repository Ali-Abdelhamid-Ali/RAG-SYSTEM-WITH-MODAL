"""Gateway-specific use of the canonical Raven RFC 9421 verifier.

This module does not define a second wire format.  In signed mode the gateway
accepts only the FastAPI service's purpose-bound request, then the existing
rate limiter keys on the verified service key ID.
"""

from __future__ import annotations

from typing import Mapping

from fastapi import HTTPException, Request
from raven_service_auth import service_auth


async def verify_gateway_request(request: Request) -> str:
    """Verify exact ASGI bytes before JSON parsing, or raise a safe 401/503."""
    settings = request.app.state.service_auth_settings
    if settings is None:
        raise RuntimeError("signed gateway service authentication is unavailable")
    limit = request.app.state.settings.request_body_limit(method=request.method, path=request.url.path)
    if request.method != "POST" or request.url.path != "/v1/chat/completions":
        limit = min(limit, service_auth.MAX_SIGNED_BODY_BYTES)
    raw = await _bounded_raw_body(request, limit)
    request.state.gateway_raw_body_bytes = len(raw)
    scope = request.scope
    try:
        raw_path = scope.get("raw_path", b"")
        if not isinstance(raw_path, bytes):
            raise ValueError
        path = raw_path.decode("ascii")
        query_bytes = scope.get("query_string", b"")
        if not isinstance(query_bytes, bytes):
            raise ValueError
        query = query_bytes.decode("ascii")
        headers = _unique_headers(scope.get("headers", ()))
        authority = headers.get("host", "")
        scheme = str(scope.get("scheme", ""))
        if not authority or not scheme:
            raise ValueError
        envelope = service_auth.ServiceAuthRequest(
            method=request.method, scheme=scheme, authority=authority,
            path=path, query=query, headers=headers, body=raw,
        )
        shared = getattr(request.app.state, "replay_store", None)
        replay_store = shared or service_auth.RedisReplayStore.from_url(settings.replay_redis_url)
        try:
            principal = await service_auth.verify_http_request(
                envelope,
                settings=settings,
                purpose=service_auth.ServicePurpose.GATEWAY,
                expected_site=request.app.state.service_auth_site,
                replay_store=replay_store,
                require_owner_channel=False,
            )
        finally:
            if shared is None:
                await replay_store.close()
    except (service_auth.ServiceAuthUnavailable, service_auth.ServiceAuthConfigurationError) as exc:
        raise HTTPException(status_code=503, detail={"error": {"message": "Service authentication is temporarily unavailable", "type": "api_error"}}) from exc
    except (service_auth.ServiceAuthError, UnicodeError, ValueError) as exc:
        raise HTTPException(status_code=401, detail={"error": {"message": "Invalid service authentication", "type": "authentication_error"}}) from exc
    return principal.key_id


async def verify_gateway_startup(settings: service_auth.ServiceAuthSettings) -> None:
    """Require the dedicated replay store's durable policy before admission."""
    store = service_auth.RedisReplayStore.from_url(settings.replay_redis_url)
    try:
        await store.verify_durable_configuration()
    finally:
        await store.close()


def open_shared_replay_store(settings: service_auth.ServiceAuthSettings) -> service_auth.RedisReplayStore:
    """The worker's one replay-store client (``GATEWAY_REPLAY_STORE_SHARED``); closed at shutdown."""
    return service_auth.RedisReplayStore.from_url(settings.replay_redis_url)


async def _bounded_raw_body(request: Request, limit: int) -> bytes:
    """Read once with a hard byte bound, then replay exact bytes to FastAPI."""
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) < 0 or int(content_length) > limit:
                raise ValueError
        except ValueError:
            raise HTTPException(status_code=413, detail={"error": {"message": "Request body is too large", "type": "invalid_request_error"}}) from None
    size = 0
    chunks: list[bytes] = []
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise HTTPException(status_code=413, detail={"error": {"message": "Request body is too large", "type": "invalid_request_error"}})
        chunks.append(chunk)
    raw = b"".join(chunks)
    # Starlette's Request.stream() will replay this cached body for the later
    # JSON parser. No schema parser sees unauthenticated, reconstructed data.
    request._body = raw  # type: ignore[attr-defined]
    return raw


def _unique_headers(raw_headers) -> dict[str, str]:
    """Reject duplicates for every signed/routing header before verification."""
    protected = {
        "host", "content-digest", "signature", "signature-input", "x-raven-version",
        "x-raven-purpose", "x-raven-site", "x-chat-owner", "x-raven-channel", "authorization",
    }
    headers: dict[str, str] = {}
    total = 0
    for name, value in raw_headers:
        try:
            normalized = name.decode("ascii").lower()
            decoded = value.decode("latin-1")
        except (AttributeError, UnicodeDecodeError) as exc:
            raise ValueError("invalid gateway headers") from exc
        if len(normalized) > 128 or len(decoded) > 8_192 or any(ord(char) < 32 or ord(char) == 127 for char in decoded):
            raise ValueError("invalid gateway headers")
        total += len(normalized) + len(decoded)
        if total > 32_768:
            raise ValueError("gateway headers are too large")
        if normalized in protected and normalized in headers:
            raise ValueError("duplicate signed gateway header")
        if normalized not in headers:
            headers[normalized] = decoded
    return headers
