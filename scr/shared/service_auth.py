"""Shared RFC 9421 verification primitives for Raven service traffic.

This module deliberately has no FastAPI, Frappe, database, or chat imports so
the API, Gateway, and bridge can use the same wire contract.  It validates a
service credential; callers must still revalidate the Raven source and owner.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
import hashlib
import hmac
import json
import os
import secrets
from pathlib import Path
import stat
from threading import Lock
import time
from typing import Mapping, Protocol
from urllib.parse import quote, unquote_to_bytes, urlsplit

from http_message_signatures import (
    HTTPMessageSigner,
    HTTPMessageVerifier,
    HTTPSignatureKeyResolver,
    algorithms,
    http_sfv,
)
from requests import Request as RequestsRequest


SIGNATURE_TAG = "raven-s2s-v1"
SERVICE_AUTH_VERSION = "1"
CONTENT_DIGEST_HEADER = "content-digest"
VERSION_HEADER = "x-raven-version"
PURPOSE_HEADER = "x-raven-purpose"
SITE_HEADER = "x-raven-site"
OWNER_HEADER = "x-chat-owner"
CHANNEL_HEADER = "x-raven-channel"
REQUIRED_COVERED_COMPONENTS = (
    "@method",
    "@authority",
    "@target-uri",
    CONTENT_DIGEST_HEADER,
    VERSION_HEADER,
    PURPOSE_HEADER,
    SITE_HEADER,
    OWNER_HEADER,
    CHANNEL_HEADER,
)
MAX_SIGNED_BODY_BYTES = 98_304
# The Gateway accepts exactly one larger signed envelope: an inline, validated
# image on the native chat-completions route.  The route/path check below keeps
# every other Gateway operation at the generic cap, including embeddings and
# reranking.  Keep this in sync with the Gateway's independent transport cap.
# 14 -> 32 MiB (owner, 2026-11-16): every image goes to the model lossless,
# so four full-size PNGs (about 4.9 MB each before base64) must fit.
MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES = 32 * 1024 * 1024
# Library uploads have their own larger signed envelope: the content ceiling
# plus 64 KiB for multipart framing and small resource fields.  The ceiling is
# ``MAX_UPLOAD_BYTES`` (``scr/helper``, default 50 MiB), read here by the same
# name because this package is installed on its own (the Gateway image), so the
# two can never disagree.  All remaining purpose/route combinations retain the
# tighter general envelope.
DEFAULT_LIBRARY_UPLOAD_BYTES = 50 * 1024 * 1024
LIBRARY_SIGNED_BODY_FRAMING_BYTES = 64 * 1024


def _library_upload_bytes() -> int:
    raw = os.getenv("MAX_UPLOAD_BYTES", "").strip()
    if not raw:
        return DEFAULT_LIBRARY_UPLOAD_BYTES
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError("MAX_UPLOAD_BYTES must be an integer") from None
    if value < 1:
        raise RuntimeError("MAX_UPLOAD_BYTES must be at least 1")
    return value


MAX_LIBRARY_SIGNED_BODY_BYTES = _library_upload_bytes() + LIBRARY_SIGNED_BODY_FRAMING_BYTES
SIGNED_BODY_READ_TIMEOUT_SECONDS = 5.0
REPLAY_COMMAND_TIMEOUT_SECONDS = 2.0


class ServiceAuthError(RuntimeError):
    """A request cannot be accepted as authenticated S2S traffic."""


class ServiceAuthConfigurationError(RuntimeError):
    """A deployment cannot safely enable the configured auth mode."""


class ServiceAuthUnavailable(ServiceAuthError):
    """A required shared security dependency is unavailable; fail closed."""


#: The service-auth mode variable and its default, declared once.  Every reader
#: goes through ``declared_service_auth_mode`` below.
SERVICE_AUTH_MODE_VARIABLE = "RAVEN_SERVICE_AUTH_MODE"
DEFAULT_SERVICE_AUTH_MODE = "signed"


def declared_service_auth_mode(environ: Mapping[str, str] | None = None) -> str | None:
    """The mode the deployment declared, normalised, or ``None`` when unset.

    ``None`` (absent) is not the empty string (set but blank): settings apply
    ``DEFAULT_SERVICE_AUTH_MODE`` only to an absent variable, so a blank value
    is still refused as an unknown mode.  Callers that ask "did the deployment
    explicitly declare signed or development mode?" compare the declared value
    and never assume the default.
    """

    raw = (os.environ if environ is None else environ).get(SERVICE_AUTH_MODE_VARIABLE)
    return None if raw is None else raw.strip().lower()


def legacy_development_mode_enabled() -> bool:
    """Return true only for the explicit compatibility mode, never by absence."""

    return (
        declared_service_auth_mode() == "development"
        and os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower() == "development"
    )


class ServicePurpose(StrEnum):
    JOBS = "jobs"
    CHAT_METADATA = "chat-metadata"
    NATIVE_FEEDBACK = "native-feedback"
    NATIVE_READ = "native-read"
    RESULT_WRITE = "result-write"
    STREAM_RELAY = "stream-relay"
    GATEWAY = "gateway"
    ADMIN = "admin"
    LIBRARY = "library"
    LIBRARY_ADMIN = "library-admin"


@dataclass(frozen=True, slots=True)
class ServiceKey:
    """One site-bound, purpose-bound symmetric signing key."""

    key_id: str
    purpose: ServicePurpose
    site: str
    secret: bytes = field(repr=False)
    status: str = "active"
    not_after: int | None = None

    def validate(self) -> None:
        if not self.key_id or len(self.key_id) > 128 or not self.key_id.isascii():
            raise ServiceAuthConfigurationError("service key id is invalid")
        if not self.site or len(self.site) > 255 or any(char.isspace() or ord(char) < 33 for char in self.site):
            raise ServiceAuthConfigurationError("service key site is invalid")
        if len(self.secret) < 32:
            raise ServiceAuthConfigurationError("service key is too short")
        if self.status not in {"active", "retiring", "revoked"}:
            raise ServiceAuthConfigurationError("service key status is invalid")
        if self.not_after is not None and (isinstance(self.not_after, bool) or not isinstance(self.not_after, int)):
            raise ServiceAuthConfigurationError("service key retirement time is invalid")
        if self.status == "retiring" and self.not_after is None:
            raise ServiceAuthConfigurationError("retiring service keys require a retirement time")


@dataclass(frozen=True, slots=True)
class ServicePrincipal:
    """Verified service identity and only its signed routing claims."""

    key_id: str
    purpose: ServicePurpose
    site: str
    owner_user_id: str | None
    channel_id: str | None


@dataclass(slots=True)
class ServiceAuthSettings:
    """Fail-closed signed auth, or an explicit development-only legacy mode."""

    mode: str
    environment: str
    authority: str | None
    keys: tuple[ServiceKey, ...]
    replay_redis_url: str | None = field(repr=False)
    allow_insecure_same_host_http: bool = False
    replay_ttl_seconds: int = 420
    signature_ttl_seconds: int = 300
    clock_skew_seconds: int = 60
    websocket_lease_seconds: int = 60
    keyring_file: Path | None = field(default=None, repr=False)
    keyring_refresh_seconds: int = 30
    _keyring_mtime_ns: int | None = field(default=None, init=False, repr=False)
    _keyring_loaded_at: float = field(default=0.0, init=False, repr=False)
    _keyring_lock: Lock = field(default_factory=Lock, init=False, repr=False)

    @classmethod
    def from_environment(cls) -> "ServiceAuthSettings":
        declared = declared_service_auth_mode()
        mode = DEFAULT_SERVICE_AUTH_MODE if declared is None else declared
        environment = os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "production").strip().lower()
        authority = os.getenv("RAVEN_SERVICE_AUTH_AUTHORITY", "").strip() or None
        allow_http = os.getenv("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", "").strip().lower() == "true"
        keyring_file = os.getenv("RAVEN_SERVICE_AUTH_KEYRING_FILE", "").strip()
        replay_url = os.getenv("RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL", "").strip() or None
        if mode == "development":
            if environment != "development":
                raise ServiceAuthConfigurationError("legacy service auth is limited to development")
            return cls(mode=mode, environment=environment, authority=authority, keys=(), replay_redis_url=None)
        if mode != "signed":
            raise ServiceAuthConfigurationError("RAVEN_SERVICE_AUTH_MODE must be signed or development")
        if environment not in {"production", "isolated"}:
            raise ServiceAuthConfigurationError("signed service auth requires production or isolated environment")
        if not authority or _invalid_authority(authority):
            raise ServiceAuthConfigurationError("RAVEN_SERVICE_AUTH_AUTHORITY is required in signed mode")
        if allow_http and environment != "isolated":
            raise ServiceAuthConfigurationError("insecure HTTP is allowed only for an isolated same-host deployment")
        if not replay_url or not replay_url.startswith(("redis://", "rediss://")):
            raise ServiceAuthConfigurationError("a dedicated replay Redis URL is required in signed mode")
        if not keyring_file:
            raise ServiceAuthConfigurationError("RAVEN_SERVICE_AUTH_KEYRING_FILE is required in signed mode")
        path = Path(keyring_file)
        keys = _read_keyring_file(path)
        settings = cls(
            mode=mode,
            environment=environment,
            authority=authority,
            keys=keys,
            replay_redis_url=replay_url,
            allow_insecure_same_host_http=allow_http,
            keyring_file=path,
        )
        settings.validate()
        return settings

    @classmethod
    def from_keyring_file(
        cls,
        *,
        environment: str,
        authority: str,
        keyring_file: str | Path,
        replay_redis_url: str,
        allow_insecure_same_host_http: bool = False,
    ) -> "ServiceAuthSettings":
        """Load a least-privilege file keyring for API, bridge, or Gateway wiring."""

        path = Path(keyring_file)
        settings = cls(
            mode="signed",
            environment=environment,
            authority=authority,
            keys=_read_keyring_file(path),
            replay_redis_url=replay_redis_url,
            allow_insecure_same_host_http=allow_insecure_same_host_http,
            keyring_file=path,
        )
        settings.validate()
        return settings

    def key(self, key_id: str, *, purpose: ServicePurpose, site: str) -> ServiceKey:
        keys = self._reload_keyring_if_needed()
        for candidate in keys:
            if candidate.key_id == key_id and candidate.purpose is purpose and candidate.site == site:
                if candidate.status == "revoked" or (
                    candidate.not_after is not None and candidate.not_after <= int(datetime.now(UTC).timestamp())
                ):
                    raise ServiceAuthError("service key is revoked or expired")
                return candidate
        raise ServiceAuthError("unknown or out-of-scope service key")

    def signing_key(self, *, purpose: ServicePurpose, site: str) -> ServiceKey:
        """Return exactly one current active key; never start traffic with retiring keys."""

        current = int(datetime.now(UTC).timestamp())
        candidates = [
            key
            for key in self._reload_keyring_if_needed()
            if key.purpose is purpose
            and key.site == site
            and key.status == "active"
            and (key.not_after is None or key.not_after > current)
        ]
        if len(candidates) != 1:
            raise ServiceAuthError("service signing key is unavailable or ambiguous")
        return candidates[0]

    def validate(self) -> None:
        if self.mode not in {"signed", "development"}:
            raise ServiceAuthConfigurationError("service auth mode is invalid")
        if self.mode == "development":
            if self.environment != "development":
                raise ServiceAuthConfigurationError("legacy service auth is limited to development")
            return
        if self.environment not in {"production", "isolated"} or not self.authority or _invalid_authority(self.authority):
            raise ServiceAuthConfigurationError("signed service auth settings are invalid")
        if self.allow_insecure_same_host_http and self.environment != "isolated":
            raise ServiceAuthConfigurationError("insecure HTTP is allowed only for an isolated same-host deployment")
        if not self.replay_redis_url or not self.replay_redis_url.startswith(("redis://", "rediss://")):
            raise ServiceAuthConfigurationError("a dedicated replay Redis URL is required in signed mode")
        if not self.replay_redis_url or self.replay_ttl_seconds < 420 or self.signature_ttl_seconds != 300 or self.clock_skew_seconds != 60:
            raise ServiceAuthConfigurationError("signed service auth timing settings are invalid")
        if not 1 <= self.websocket_lease_seconds <= 60 or not 1 <= self.keyring_refresh_seconds <= 60:
            raise ServiceAuthConfigurationError("service auth bounded lifetime is invalid")
        for key in self._reload_keyring_if_needed():
            key.validate()

    def _reload_keyring_if_needed(self) -> tuple[ServiceKey, ...]:
        if self.keyring_file is None:
            return self.keys
        now = time.monotonic()
        with self._keyring_lock:
            try:
                metadata = self.keyring_file.stat()
            except OSError as exc:
                raise ServiceAuthConfigurationError("service keyring file is unavailable") from exc
            changed = self._keyring_mtime_ns != metadata.st_mtime_ns
            if changed or now - self._keyring_loaded_at >= self.keyring_refresh_seconds:
                keys = _read_keyring_file(self.keyring_file, metadata=metadata)
                self.keys = keys
                self._keyring_mtime_ns = metadata.st_mtime_ns
                self._keyring_loaded_at = now
            return self.keys


class ReplayStore(Protocol):
    """Durable atomic nonce consumption. False means a replay."""

    async def consume(self, *, key: str, ttl_seconds: int) -> bool: ...


class RedisReplayStore:
    """Dedicated Redis replay namespace; startup verifies AOF and noeviction."""

    def __init__(self, client, *, namespace: str = "raven:service-auth:nonce:v1") -> None:
        self._client = client
        self._namespace = namespace

    @classmethod
    def from_url(cls, url: str) -> "RedisReplayStore":
        import redis.asyncio as redis

        return cls(
            redis.from_url(
                url,
                decode_responses=True,
                socket_connect_timeout=REPLAY_COMMAND_TIMEOUT_SECONDS,
                socket_timeout=REPLAY_COMMAND_TIMEOUT_SECONDS,
                retry_on_timeout=False,
            )
        )

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        accepted = await asyncio.wait_for(
            self._client.set(f"{self._namespace}:{key}", "1", nx=True, ex=ttl_seconds),
            timeout=REPLAY_COMMAND_TIMEOUT_SECONDS,
        )
        return bool(accepted)

    async def verify_durable_configuration(self) -> None:
        try:
            await asyncio.wait_for(self._client.ping(), timeout=REPLAY_COMMAND_TIMEOUT_SECONDS)
            appendonly = await asyncio.wait_for(self._client.config_get("appendonly"), timeout=REPLAY_COMMAND_TIMEOUT_SECONDS)
            appendfsync = await asyncio.wait_for(self._client.config_get("appendfsync"), timeout=REPLAY_COMMAND_TIMEOUT_SECONDS)
            policy = await asyncio.wait_for(self._client.config_get("maxmemory-policy"), timeout=REPLAY_COMMAND_TIMEOUT_SECONDS)
            persistence = await asyncio.wait_for(self._client.info("persistence"), timeout=REPLAY_COMMAND_TIMEOUT_SECONDS)
            durable = (
                str(appendonly.get("appendonly", "")).lower() == "yes"
                and str(appendfsync.get("appendfsync", "")).lower() == "always"
                and str(policy.get("maxmemory-policy", "")).lower() == "noeviction"
                and int(persistence.get("aof_enabled", 0)) == 1
                and str(persistence.get("aof_last_write_status", "")).lower() == "ok"
            )
        except Exception as exc:  # Redis ACL/config failure is fail-closed.
            raise ServiceAuthConfigurationError("replay store durability cannot be verified") from exc
        if not durable:
            raise ServiceAuthConfigurationError("replay store must use durable AOF always/noeviction")

    async def close(self) -> None:
        close = getattr(self._client, "aclose", None)
        if callable(close):
            await close()


@dataclass(frozen=True, slots=True)
class ServiceAuthRequest:
    """Framework-neutral HTTP request facts used to verify an RFC 9421 envelope."""

    method: str
    scheme: str
    authority: str
    path: str
    query: str
    headers: Mapping[str, str]
    body: bytes

    @property
    def target_uri(self) -> str:
        return f"{self.scheme}://{self.authority}{self.path}" + (f"?{self.query}" if self.query else "")


async def verify_http_request(
    request: ServiceAuthRequest,
    *,
    settings: ServiceAuthSettings,
    purpose: ServicePurpose,
    expected_site: str,
    replay_store: ReplayStore | None,
    require_owner_channel: bool,
    require_owner: bool = False,
    allow_owner_without_channel: bool = False,
    now: datetime | None = None,
) -> ServicePrincipal:
    """Verify signature, covered claims, body digest, freshness, and nonce atomically."""

    if settings.mode != "signed":
        raise ServiceAuthConfigurationError("signed verification requires signed auth mode")
    settings.validate()
    _validate_request_shape(request, settings, purpose=purpose)
    body_digest = content_digest(request.body)
    if not hmac.compare_digest(_header(request.headers, CONTENT_DIGEST_HEADER), body_digest):
        raise ServiceAuthError("content digest mismatch")
    if _header(request.headers, PURPOSE_HEADER) != purpose.value or _header(request.headers, SITE_HEADER) != expected_site:
        raise ServiceAuthError("service claims are out of scope")
    owner = _decode_routing_claim(_header(request.headers, OWNER_HEADER)) or None
    channel = _decode_routing_claim(_header(request.headers, CHANNEL_HEADER)) or None
    if require_owner_channel and (owner is None or channel is None):
        raise ServiceAuthError("owner and channel claims are required")
    if require_owner and owner is None:
        raise ServiceAuthError("owner claim is required")
    if owner is None and channel is not None:
        raise ServiceAuthError("channel claim requires an owner claim")
    if owner is not None and channel is None and not allow_owner_without_channel:
        raise ServiceAuthError("owner and channel claims must be paired")

    prepared = RequestsRequest(
        method=request.method,
        url=request.target_uri,
        headers=dict(request.headers),
        data=request.body,
    ).prepare()
    key_resolver = _KeyResolver(settings, purpose=purpose, site=expected_site)
    verifier = HTTPMessageVerifier(signature_algorithm=algorithms.HMAC_SHA256, key_resolver=key_resolver)
    try:
        results = verifier.verify(
            prepared,
            max_age=timedelta(seconds=settings.signature_ttl_seconds + settings.clock_skew_seconds),
            expect_tag=SIGNATURE_TAG,
        )
    except Exception as exc:
        raise ServiceAuthError("invalid HTTP message signature") from exc
    if len(results) != 1:
        raise ServiceAuthError("exactly one service signature is required")
    result = results[0]
    _validate_signature_result(
        result,
        settings=settings,
        purpose=purpose,
        site=expected_site,
        request=request,
        now=now or datetime.now(UTC),
    )
    key_id = str(result.parameters.get("keyid", ""))
    settings.key(key_id, purpose=purpose, site=expected_site)
    nonce = str(result.parameters.get("nonce", ""))
    if replay_store is None:
        raise ServiceAuthConfigurationError("signed auth requires a replay store")
    replay_key = hashlib.sha256(f"{key_id}\x00{purpose.value}\x00{expected_site}\x00{nonce}".encode()).hexdigest()
    try:
        accepted = await asyncio.wait_for(
            replay_store.consume(key=replay_key, ttl_seconds=settings.replay_ttl_seconds),
            timeout=REPLAY_COMMAND_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        raise ServiceAuthUnavailable("replay store unavailable") from exc
    if not accepted:
        raise ServiceAuthError("replayed service request")
    return ServicePrincipal(key_id=key_id, purpose=purpose, site=expected_site, owner_user_id=owner, channel_id=channel)


def sign_http_request(
    request: ServiceAuthRequest,
    *,
    key: ServiceKey,
    owner_user_id: str | None,
    channel_id: str | None,
    nonce: str,
    created: datetime | None = None,
    signature_ttl_seconds: int = 300,
) -> dict[str, str]:
    """Build one RFC 9421 header set from exact outbound bytes.

    The caller sends the returned headers with the *unchanged* ``request.body``;
    it must not serialize a parsed JSON object a second time.
    """

    key.validate()
    if len(request.body) > signed_body_limit(
        key.purpose,
        method=request.method,
        path=request.path,
    ):
        raise ServiceAuthConfigurationError("request exceeds signed-envelope bounds")
    current = int((created or datetime.now(UTC)).astimezone(UTC).timestamp())
    if key.status != "active" or (key.not_after is not None and key.not_after <= current):
        raise ServiceAuthConfigurationError("only a current active key may sign a new request")
    if not isinstance(nonce, str) or not nonce.isascii() or not 16 <= len(nonce) <= 128:
        raise ServiceAuthConfigurationError("signature nonce is invalid")
    timestamp = (created or datetime.now(UTC)).astimezone(UTC)
    headers = dict(request.headers)
    headers[CONTENT_DIGEST_HEADER] = content_digest(request.body)
    headers[VERSION_HEADER] = SERVICE_AUTH_VERSION
    headers[PURPOSE_HEADER] = key.purpose.value
    headers[SITE_HEADER] = key.site
    headers[OWNER_HEADER] = _encode_routing_claim(owner_user_id)
    headers[CHANNEL_HEADER] = _encode_routing_claim(channel_id)
    prepared = RequestsRequest(
        method=request.method,
        url=request.target_uri,
        headers=headers,
        data=request.body,
    ).prepare()
    signer = HTTPMessageSigner(signature_algorithm=algorithms.HMAC_SHA256, key_resolver=_SingleKeyResolver(key))
    signer.sign(
        prepared,
        key_id=key.key_id,
        created=timestamp,
        expires=timestamp + timedelta(seconds=signature_ttl_seconds),
        nonce=nonce,
        tag=SIGNATURE_TAG,
        covered_component_ids=REQUIRED_COVERED_COMPONENTS,
    )
    return {name: value for name, value in prepared.headers.items()}


def sign_service_request(
    *,
    settings: ServiceAuthSettings,
    purpose: ServicePurpose,
    site: str,
    method: str,
    transport_url: str,
    body: bytes,
    owner_user_id: str | None,
    channel_id: str | None,
    effective_authority: str | None = None,
    key_id: str | None = None,
) -> dict[str, str]:
    """Sign an outbound service request without changing its transport bytes.

    ``effective_authority`` is only for an explicit same-host isolated Host
    override. The signature binds the Host that the receiving service sees;
    production refuses a transport-host/Host mismatch instead of relying on an
    unauthenticated private-network convention.
    """

    parsed = urlsplit(transport_url)
    if parsed.username or parsed.password or not parsed.hostname or parsed.fragment:
        raise ServiceAuthConfigurationError("service transport URL is invalid")
    if not parsed.path.startswith("/") or not parsed.path or any(char in parsed.path for char in "\r\n"):
        raise ServiceAuthConfigurationError("service transport path is invalid")
    transport_authority = parsed.netloc
    authority = effective_authority or transport_authority
    if not authority or not authority.isascii() or any(char.isspace() or ord(char) < 33 for char in authority):
        raise ServiceAuthConfigurationError("service authority is invalid")
    if authority != transport_authority:
        if settings.environment != "isolated" or not settings.allow_insecure_same_host_http:
            raise ServiceAuthConfigurationError("Host override is limited to isolated same-host service traffic")
    if parsed.scheme not in {"https", "http"}:
        raise ServiceAuthConfigurationError("service transport scheme is invalid")
    if parsed.scheme == "http" and not (settings.environment == "isolated" and settings.allow_insecure_same_host_http):
        raise ServiceAuthConfigurationError("insecure service transport is not allowed")
    # A caller may select only a configured, purpose- and site-bound service
    # principal.  This is intentionally an opaque server configuration value;
    # request content and headers never participate in key selection.
    key = (
        settings.key(key_id, purpose=purpose, site=site)
        if key_id is not None
        else settings.signing_key(purpose=purpose, site=site)
    )
    headers: dict[str, str] = {"content-type": "application/json"}
    if effective_authority is not None:
        headers["host"] = authority
    return sign_http_request(
        ServiceAuthRequest(
            method=method,
            scheme=parsed.scheme,
            authority=authority,
            path=parsed.path,
            query=parsed.query,
            headers=headers,
            body=body,
        ),
        key=key,
        owner_user_id=owner_user_id,
        channel_id=channel_id,
        nonce=secrets.token_urlsafe(24),
    )


def content_digest(body: bytes) -> str:
    """Return the exact RFC structured-field digest form required on the wire."""

    return str(http_sfv.Dictionary({"sha-256": hashlib.sha256(body).digest()}))


def signed_body_limit(
    purpose: ServicePurpose,
    *,
    method: str | None = None,
    path: str | None = None,
) -> int:
    """Return the raw-envelope cap for one purpose-scoped request.

    Only the signed Gateway chat-completions route can carry its bounded inline
    image envelope.  The allowance is path- and method-bound in both signing
    and verification, so a Gateway credential cannot apply it to another
    endpoint.
    """

    if purpose in {ServicePurpose.LIBRARY, ServicePurpose.LIBRARY_ADMIN}:
        return MAX_LIBRARY_SIGNED_BODY_BYTES
    if purpose is ServicePurpose.GATEWAY and method and path:
        if method.upper() == "POST" and path == "/v1/chat/completions":
            return MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES
    return MAX_SIGNED_BODY_BYTES


def _validate_request_shape(
    request: ServiceAuthRequest, settings: ServiceAuthSettings, *, purpose: ServicePurpose
) -> None:
    if request.method.upper() not in {"GET", "POST", "PATCH", "PUT", "DELETE"}:
        raise ServiceAuthError("HTTP method is not eligible for service authentication")
    if (
        not request.path.startswith("/")
        or request.path.startswith("//")
        or len(request.path) > 2_048
        or any(char in request.path for char in "\r\n")
    ):
        raise ServiceAuthError("request target is invalid")
    if len(request.body) > signed_body_limit(
        purpose,
        method=request.method,
        path=request.path,
    ) or len(request.query) > 2_048:
        raise ServiceAuthError("request exceeds signed-envelope bounds")
    if request.authority.lower() != (settings.authority or "").lower():
        raise ServiceAuthError("request authority is not configured")
    if request.scheme in {"https", "wss"}:
        return
    if request.scheme in {"http", "ws"} and settings.environment == "isolated" and settings.allow_insecure_same_host_http:
        return
    raise ServiceAuthError("insecure service transport is not allowed")


def _validate_signature_result(result, *, settings: ServiceAuthSettings, purpose: ServicePurpose, site: str, request: ServiceAuthRequest, now: datetime) -> None:
    parameters = result.parameters
    if parameters.get("alg") != "hmac-sha256" or parameters.get("tag") != SIGNATURE_TAG:
        raise ServiceAuthError("signature algorithm or tag is invalid")
    created = parameters.get("created")
    nonce = parameters.get("nonce")
    if isinstance(created, bool) or not isinstance(created, int):
        raise ServiceAuthError("signature creation time is invalid")
    if not isinstance(nonce, str) or not nonce.isascii() or not 16 <= len(nonce) <= 128:
        raise ServiceAuthError("signature nonce is invalid")
    current = int(now.astimezone(UTC).timestamp())
    expires = parameters.get("expires")
    if isinstance(expires, bool) or not isinstance(expires, int):
        raise ServiceAuthError("signature expiry is required")
    if expires < created or expires > created + settings.signature_ttl_seconds:
        raise ServiceAuthError("signature expiry exceeds the configured lifetime")
    if expires < current - settings.clock_skew_seconds:
        raise ServiceAuthError("signature has expired")
    if created > current + settings.clock_skew_seconds or created < current - (
        settings.signature_ttl_seconds + settings.clock_skew_seconds
    ):
        raise ServiceAuthError("signature timestamp is outside the accepted window")
    covered = result.covered_components
    normalized = {key.strip('"').lower(): value for key, value in covered.items()}
    required = {component.lower() for component in REQUIRED_COVERED_COMPONENTS}
    if not required.issubset(normalized):
        raise ServiceAuthError("required service claims are not covered")
    expected = {
        "@method": request.method.upper(),
        "@authority": request.authority,
        "@target-uri": request.target_uri,
        CONTENT_DIGEST_HEADER: content_digest(request.body),
        VERSION_HEADER: SERVICE_AUTH_VERSION,
        PURPOSE_HEADER: purpose.value,
        SITE_HEADER: site,
        OWNER_HEADER: _header(request.headers, OWNER_HEADER),
        CHANNEL_HEADER: _header(request.headers, CHANNEL_HEADER),
    }
    for component, value in expected.items():
        if normalized.get(component) != value:
            raise ServiceAuthError("signed component mismatch")


class _KeyResolver(HTTPSignatureKeyResolver):
    def __init__(self, settings: ServiceAuthSettings, *, purpose: ServicePurpose, site: str) -> None:
        self._settings = settings
        self._purpose = purpose
        self._site = site

    def resolve_public_key(self, key_id: str):
        return self._settings.key(key_id, purpose=self._purpose, site=self._site).secret

    def resolve_private_key(self, key_id: str):
        return self._settings.key(key_id, purpose=self._purpose, site=self._site).secret


class _SingleKeyResolver(HTTPSignatureKeyResolver):
    def __init__(self, key: ServiceKey) -> None:
        self._key = key

    def resolve_public_key(self, key_id: str):
        if key_id != self._key.key_id:
            raise ServiceAuthError("unknown signing key")
        return self._key.secret

    def resolve_private_key(self, key_id: str):
        return self.resolve_public_key(key_id)


def _header(headers: Mapping[str, str], name: str) -> str:
    for key, value in headers.items():
        if key.lower() == name:
            if not isinstance(value, str) or any(ord(char) < 32 or ord(char) > 126 for char in value):
                raise ServiceAuthError("service header is invalid")
            return value
    return ""


def _encode_routing_claim(value: str | None) -> str:
    """Encode a signed routing claim into canonical ASCII HTTP header bytes."""

    if value is None:
        return ""
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > 255 or any(ord(char) < 32 for char in value):
        raise ServiceAuthConfigurationError("routing claim is invalid")
    encoded = quote(value, safe="-._~")
    if len(encoded) > 1024:
        raise ServiceAuthConfigurationError("routing claim exceeds header bounds")
    return encoded


def _decode_routing_claim(value: str) -> str:
    if not value:
        return ""
    try:
        decoded = unquote_to_bytes(value).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceAuthError("routing claim encoding is invalid") from exc
    # Reject non-canonical percent encodings and encoded delimiter aliases so
    # two wire forms never map to the same owner/channel identity. Bad peer
    # input is an authentication failure, never a server misconfiguration.
    try:
        canonical = _encode_routing_claim(decoded)
    except ServiceAuthConfigurationError as exc:
        raise ServiceAuthError("routing claim encoding is invalid") from exc
    if canonical != value:
        raise ServiceAuthError("routing claim encoding is non-canonical")
    return decoded


def _parse_keyring(raw: str) -> tuple[ServiceKey, ...]:
    if not raw or len(raw) > 32_768:
        raise ServiceAuthConfigurationError("a bounded service keyring is required")
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ServiceAuthConfigurationError("service keyring is invalid JSON") from exc
    if not isinstance(payload, list) or not 1 <= len(payload) <= 64:
        raise ServiceAuthConfigurationError("service keyring is invalid")
    keys: list[ServiceKey] = []
    seen: set[str] = set()
    for item in payload:
        if not isinstance(item, dict) or set(item) != {"key_id", "purpose", "site", "secret", "status", "not_after"}:
            raise ServiceAuthConfigurationError("service keyring entry is invalid")
        try:
            encoded = item["secret"]
            if not isinstance(encoded, str):
                raise ValueError
            secret = base64.b64decode(encoded.encode("ascii"), validate=True)
            key = ServiceKey(
                key_id=str(item["key_id"]),
                purpose=ServicePurpose(str(item["purpose"])),
                site=str(item["site"]),
                secret=secret,
                status=str(item["status"]),
                not_after=item["not_after"],
            )
            key.validate()
        except (ValueError, TypeError, binascii.Error) as exc:
            raise ServiceAuthConfigurationError("service keyring entry is invalid") from exc
        if key.key_id in seen:
            raise ServiceAuthConfigurationError("service key ids must be unique")
        seen.add(key.key_id)
        keys.append(key)
    return tuple(keys)


def _read_keyring_file(path: Path, *, metadata=None) -> tuple[ServiceKey, ...]:
    try:
        file_metadata = metadata or path.stat()
        if not stat.S_ISREG(file_metadata.st_mode) or file_metadata.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ServiceAuthConfigurationError("service keyring file permissions are unsafe")
        if file_metadata.st_size < 2 or file_metadata.st_size > 32_768:
            raise ServiceAuthConfigurationError("service keyring file size is invalid")
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ServiceAuthConfigurationError("service keyring file is unavailable") from exc
    return _parse_keyring(raw)


def _invalid_authority(value: str) -> bool:
    parsed = urlsplit("//" + value)
    return bool(
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(char.isspace() or ord(char) < 33 for char in value)
    )
