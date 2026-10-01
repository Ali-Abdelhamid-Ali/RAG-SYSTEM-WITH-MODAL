"""Signed service-auth adapter for the Frappe/Raven bridge.

This module deliberately delegates RFC 9421 construction and verification to
the installable ``raven-service-auth`` package.  Frappe configuration contains
only paths, authority names, and mode flags; key material stays in mode-0600
keyring files mounted outside the site configuration.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from functools import lru_cache
import hmac
import json
import secrets
from typing import Mapping
from urllib.parse import urlsplit

import frappe


class BridgeServiceAuthError(RuntimeError):
    """A bridge S2S request cannot be signed or verified safely."""


class BridgeServiceAuthUnavailable(BridgeServiceAuthError):
    """The required durable verifier dependency cannot currently be reached."""


@dataclass(frozen=True, slots=True)
class _BridgeAuthConfiguration:
    environment: str
    api_authority: str
    bridge_authority: str
    replay_redis_url: str = field(repr=False)
    allow_insecure_same_host_http: bool
    outbound_keyring_file: str
    result_keyring_file: str
    read_keyring_file: str
    stream_keyring_file: str


def signed_headers(
    *,
    method: str,
    url: str,
    purpose,
    site: str,
    owner_user_id: str | None,
    channel_id: str | None,
    body: bytes,
) -> dict[str, str]:
    """Return one fresh signed header set for exact outbound bytes.

    The caller must use ``data=body`` unchanged.  A parsed JSON object must not
    be serialized again after its digest and signature are created.
    """
    core = _core()
    config = _configuration()
    parsed = urlsplit(url)
    if (
        parsed.scheme not in {"https", "http"}
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.fragment
        or parsed.netloc != config.api_authority
    ):
        raise BridgeServiceAuthError("configured API authority is invalid")
    settings = _settings(config.outbound_keyring_file, config.api_authority)
    try:
        return core.sign_service_request(
            settings=settings,
            purpose=purpose,
            site=site,
            method=method.upper(),
            transport_url=url,
            body=body,
            owner_user_id=owner_user_id,
            channel_id=channel_id,
        )
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service authentication is unavailable") from exc


def verify_frappe_request(*, purpose, owner_user_id: str, channel_id: str):
    """Verify one API-to-bridge callback/read request and bind its claims."""
    core = _core()
    if purpose not in {core.ServicePurpose.RESULT_WRITE, core.ServicePurpose.NATIVE_READ}:
        raise BridgeServiceAuthError("Raven service request purpose is invalid")
    config = _configuration()
    request = getattr(frappe, "request", None)
    if request is None or getattr(request, "method", "POST").upper() != "POST":
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    raw = request.get_data(cache=True)
    if not isinstance(raw, bytes):
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    headers = _headers(request.headers)
    host = headers.get("host", "")
    if host != config.bridge_authority:
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    scheme = "https" if getattr(request, "is_secure", False) else "http"
    target = core.ServiceAuthRequest(
        method="POST",
        scheme=scheme,
        authority=host,
        path=_request_path(request),
        query=_request_query(request),
        headers=headers,
        body=raw,
    )
    keyring = config.result_keyring_file if purpose is core.ServicePurpose.RESULT_WRITE else config.read_keyring_file
    settings = _settings(keyring, config.bridge_authority)
    try:
        principal = asyncio.run(_verify(core, target, settings, purpose, _site()))
    except getattr(core, "ServiceAuthUnavailable", RuntimeError) as exc:
        raise BridgeServiceAuthUnavailable("Raven service authentication is temporarily unavailable") from exc
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service request is unauthorized") from exc
    if not hmac.compare_digest((principal.owner_user_id or "").encode("utf-8"), owner_user_id.encode("utf-8")) or not hmac.compare_digest(
        (principal.channel_id or "").encode("utf-8"), channel_id.encode("utf-8")
    ):
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    return principal


def signed_stream_headers(*, stream_url: str, site: str) -> dict[str, str]:
    """Sign a fresh relay WebSocket handshake; no browser identity is present."""
    core = _core()
    config = _configuration()
    parsed = urlsplit(stream_url)
    if parsed.scheme not in {"ws", "wss"} or parsed.netloc != config.api_authority or parsed.query:
        raise BridgeServiceAuthError("configured stream authority is invalid")
    if parsed.scheme == "ws" and not (
        config.environment == "isolated" and config.allow_insecure_same_host_http
    ):
        raise BridgeServiceAuthError("unencrypted Raven stream transport is not allowed")
    settings = _settings(config.stream_keyring_file, config.api_authority)
    try:
        key = settings.signing_key(purpose=core.ServicePurpose.STREAM_RELAY, site=site)
        return core.sign_http_request(
            core.ServiceAuthRequest(
                method="GET", scheme=parsed.scheme, authority=parsed.netloc,
                path=parsed.path or "/", query="", headers={}, body=b"",
            ),
            key=key,
            owner_user_id=None,
            channel_id=None,
            nonce=secrets.token_urlsafe(24),
            signature_ttl_seconds=settings.signature_ttl_seconds,
        )
    except Exception as exc:
        raise BridgeServiceAuthError("Raven stream authentication is unavailable") from exc


def service_purpose(name: str):
    """Expose only the canonical purpose enum without duplicating protocol values."""
    try:
        return _core().ServicePurpose(name)
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service purpose is invalid") from exc


def verify_runtime_configuration() -> None:
    """Fail bootstrap when the dedicated replay store is not durable."""
    core = _core()
    config = _configuration()
    for keyring, authority in (
        (config.outbound_keyring_file, config.api_authority),
        (config.result_keyring_file, config.bridge_authority),
        (config.read_keyring_file, config.bridge_authority),
        (config.stream_keyring_file, config.api_authority),
    ):
        _settings(keyring, authority)
    asyncio.run(_verify_replay_store(core, config.replay_redis_url))


async def _verify(core, request, settings, purpose, site):
    store = core.RedisReplayStore.from_url(settings.replay_redis_url)
    try:
        return await core.verify_http_request(
            request,
            settings=settings,
            purpose=purpose,
            expected_site=site,
            replay_store=store,
            require_owner_channel=True,
        )
    finally:
        await store.close()


async def _verify_replay_store(core, url: str) -> None:
    store = core.RedisReplayStore.from_url(url)
    try:
        await store.verify_durable_configuration()
    finally:
        await store.close()


def _core():
    try:
        from raven_service_auth import service_auth
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service authentication package is unavailable") from exc
    return service_auth


def _configuration() -> _BridgeAuthConfiguration:
    mode = frappe.conf.get("raven_service_auth_mode")
    if mode != "signed":
        raise BridgeServiceAuthError("signed Raven service authentication is required")
    environment = _text_conf("raven_service_auth_environment")
    if environment not in {"isolated", "production"}:
        raise BridgeServiceAuthError("Raven service authentication environment is invalid")
    return _BridgeAuthConfiguration(
        environment=environment,
        api_authority=_text_conf("raven_service_auth_api_authority"),
        bridge_authority=_text_conf("raven_service_auth_bridge_authority"),
        replay_redis_url=_text_conf("raven_service_auth_replay_redis_url"),
        allow_insecure_same_host_http=frappe.conf.get("raven_service_auth_allow_insecure_same_host_http") is True,
        outbound_keyring_file=_path_conf("raven_service_auth_outbound_keyring_file"),
        result_keyring_file=_path_conf("raven_service_auth_result_keyring_file"),
        read_keyring_file=_path_conf("raven_service_auth_read_keyring_file"),
        stream_keyring_file=_path_conf("raven_service_auth_stream_keyring_file"),
    )


@lru_cache(maxsize=16)
def _settings(keyring_file: str, authority: str):
    core = _core()
    config = _configuration()
    return core.ServiceAuthSettings.from_keyring_file(
        environment=config.environment,
        authority=authority,
        keyring_file=keyring_file,
        replay_redis_url=config.replay_redis_url,
        allow_insecure_same_host_http=config.allow_insecure_same_host_http,
    )


def _site() -> str:
    value = getattr(getattr(frappe, "local", None), "site", None)
    if not isinstance(value, str) or not value:
        raise BridgeServiceAuthError("Raven site identity is unavailable")
    return value


def _text_conf(name: str) -> str:
    value = frappe.conf.get(name)
    if not isinstance(value, str) or not value or len(value) > 255 or any(ord(char) < 33 for char in value):
        raise BridgeServiceAuthError("Raven service authentication configuration is invalid")
    return value


def _path_conf(name: str) -> str:
    value = _text_conf(name)
    if not value.startswith("/") or len(value) > 512:
        raise BridgeServiceAuthError("Raven service authentication keyring path is invalid")
    return value


def _headers(values: Mapping | object) -> dict[str, str]:
    try:
        items = values.items()  # type: ignore[union-attr]
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service request is unauthorized") from exc
    result: dict[str, str] = {}
    for name, value in items:
        if not isinstance(name, str) or not isinstance(value, str):
            raise BridgeServiceAuthError("Raven service request is unauthorized")
        normalized = name.lower()
        if normalized in result or len(value) > 8192 or any(ord(char) < 32 for char in value):
            raise BridgeServiceAuthError("Raven service request is unauthorized")
        result[normalized] = value
    return result


def _request_path(request) -> str:
    value = getattr(request, "path", None)
    if not isinstance(value, str) or not value.startswith("/"):
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    return value


def _request_query(request) -> str:
    value = getattr(request, "query_string", b"")
    if isinstance(value, bytes):
        try:
            return value.decode("ascii")
        except UnicodeDecodeError as exc:
            raise BridgeServiceAuthError("Raven service request is unauthorized") from exc
    if isinstance(value, str) and value.isascii():
        return value
    raise BridgeServiceAuthError("Raven service request is unauthorized")


def json_bytes(payload: Mapping[str, object]) -> bytes:
    """Serialize once; callers sign and transmit these exact UTF-8 bytes."""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
