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
    library_keyring_file: str
    result_keyring_file: str
    read_keyring_file: str
    stream_keyring_file: str
    # Optional on purpose.  The ADMIN keyring exists only for the identity
    # retirement confirmation, which is off unless a deployment deliberately
    # enables it.  Making it required would stop every already-running bench
    # from passing ``verify_runtime_configuration`` at bootstrap.
    admin_keyring_file: str | None = None
    native_feedback_keyring_file: str | None = None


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
    library_purposes = {core.ServicePurpose.LIBRARY, core.ServicePurpose.LIBRARY_ADMIN}
    native_feedback=purpose is core.ServicePurpose.NATIVE_FEEDBACK
    if native_feedback:
        if config.native_feedback_keyring_file is None:raise BridgeServiceAuthError('native feedback keyring is not configured')
        keyring=config.native_feedback_keyring_file
    elif purpose is core.ServicePurpose.ADMIN:
        if config.admin_keyring_file is None:
            raise BridgeServiceAuthError("Raven admin service authentication is not configured")
        keyring = config.admin_keyring_file
    elif purpose in library_purposes:
        keyring = config.library_keyring_file
    else:
        keyring = config.outbound_keyring_file
    try:
        settings = _settings(keyring, config.api_authority)
        return core.sign_service_request(
            settings=settings,
            purpose=purpose,
            site=site,
            method=method.upper(),
            transport_url=url,
            body=body,
            owner_user_id=owner_user_id,
            channel_id=channel_id,
            **({"key_id":_text_conf("raven_chat_bridge_native_feedback_key_id")}if native_feedback else{}),
        )
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service authentication is unavailable") from exc


def verify_frappe_request(*, purpose, owner_user_id: str, channel_id: str | None = None):
    """Verify one API-to-bridge callback/read request and bind its claims.

    ``channel_id`` is the channel the request speaks for.  Passing ``None``
    selects the **owner-only** variant, for the one operation that genuinely
    has no channel: identity resolution.  Its semantics mirror the API side's
    ``require_owner=True, allow_owner_without_channel=True`` rather than
    inventing a second rule.

    Exactly one requirement changes, and it is a *different* requirement, not
    a skipped comparison:

    * the channel routing claim must be **absent** instead of equal to a given
      value.  A signature that carries a channel claim is refused here, so a
      channel-scoped signature cannot be presented at the channel-less method;
      and the six channel-bound methods still demand an exact channel match,
      so a channel-less signature cannot be presented at one of them either.

    Everything that makes the variant sufficient is untouched:

    * the owner claim is still compared byte-for-byte with
      ``hmac.compare_digest``, and ``require_owner=True`` turns an *absent*
      owner claim into a verification failure rather than an empty-string
      match against an empty argument;
    * ``content-digest`` remains a covered component and is still compared
      against a digest of the exact received body, so the single request
      parameter cannot be altered after signing;
    * ``@method``, ``@authority`` and ``@target-uri`` remain covered, so the
      signature is bound to this method's own path and cannot be replayed at
      another one, and the ``Host`` check below still pins the authority;
    * purpose, site, the key's purpose/site binding, the signature freshness
      window and single-use nonce consumption are all unchanged.
    """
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
        principal = asyncio.run(
            _verify(core, target, settings, purpose, _site(), require_channel=channel_id is not None)
        )
    except getattr(core, "ServiceAuthUnavailable", RuntimeError) as exc:
        raise BridgeServiceAuthUnavailable("Raven service authentication is temporarily unavailable") from exc
    except Exception as exc:
        raise BridgeServiceAuthError("Raven service request is unauthorized") from exc
    if not isinstance(owner_user_id, str) or not owner_user_id:
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    if not hmac.compare_digest((principal.owner_user_id or "").encode("utf-8"), owner_user_id.encode("utf-8")):
        raise BridgeServiceAuthError("Raven service request is unauthorized")
    if channel_id is None:
        # Absent, not unchecked.  The verifier permits owner+channel under the
        # owner-only flags, so refusing a channel-bearing signature here is
        # what stops a channel-scoped signature being reused at this method.
        if principal.channel_id is not None:
            raise BridgeServiceAuthError("Raven service request is unauthorized")
    elif not hmac.compare_digest((principal.channel_id or "").encode("utf-8"), channel_id.encode("utf-8")):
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
        (config.library_keyring_file, config.api_authority),
        (config.result_keyring_file, config.bridge_authority),
        (config.read_keyring_file, config.bridge_authority),
        (config.stream_keyring_file, config.api_authority),
    ):
        _settings(keyring, authority)
    # Verified only when a deployment opted into it; an unconfigured ADMIN
    # keyring means the retirement confirmation is off, not that bootstrap
    # should fail.
    if config.admin_keyring_file is not None:
        _settings(config.admin_keyring_file, config.api_authority)
    asyncio.run(_verify_replay_store(core, config.replay_redis_url))


async def _verify(core, request, settings, purpose, site, *, require_channel: bool = True):
    store = core.RedisReplayStore.from_url(settings.replay_redis_url)
    try:
        return await core.verify_http_request(
            request,
            settings=settings,
            purpose=purpose,
            expected_site=site,
            replay_store=store,
            require_owner_channel=require_channel,
            # Owner-only: the owner claim stays mandatory, only its pairing
            # with a channel is relaxed.  ``require_owner_channel=False`` on
            # its own would also admit a request with no owner claim at all.
            require_owner=not require_channel,
            allow_owner_without_channel=not require_channel,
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
        library_keyring_file=_path_conf("raven_service_auth_library_keyring_file"),
        result_keyring_file=_path_conf("raven_service_auth_result_keyring_file"),
        read_keyring_file=_path_conf("raven_service_auth_read_keyring_file"),
        stream_keyring_file=_path_conf("raven_service_auth_stream_keyring_file"),
        admin_keyring_file=_optional_path_conf("raven_service_auth_admin_keyring_file"),
        native_feedback_keyring_file=_optional_path_conf("raven_service_auth_native_feedback_keyring_file"),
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
    value = frappe.conf.get(name)
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or len(value) > 512
        or any(ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise BridgeServiceAuthError("Raven service authentication keyring path is invalid")
    return value


def _optional_path_conf(name: str) -> str | None:
    """Return a configured keyring path, or ``None`` when the key is absent.

    An absent key is *not* an invalid one.  A present but malformed key still
    fails closed through ``_path_conf``, so a typo cannot silently disable the
    purpose it was meant to enable.
    """
    value = frappe.conf.get(name)
    if value is None or value == "":
        return None
    return _path_conf(name)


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
