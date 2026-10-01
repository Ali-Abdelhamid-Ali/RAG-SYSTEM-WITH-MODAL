"""Stable, trusted contracts for durable Raven chat handoff and delivery."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator

from scr.integrations.raven_persistence import RAVEN_PERSISTENCE_NAMESPACE
from scr.shared.service_auth import ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthSettings, ServicePurpose, legacy_development_mode_enabled, sign_service_request


MAX_QUESTION_CHARS = 12_000
MAX_REPLY_BYTES = 65_535
CALLBACK_TOKEN_HEADER = "X-Raven-Callback-Token"
JobStatus = Literal["pending", "processing", "generating", "answered", "delivering", "delivered", "failed", "uncertain"]


class RavenJobRequest(BaseModel):
    """A bridge-verified source message; browser claims never reach this contract."""

    # The question is source evidence.  Do not trim or otherwise rewrite it
    # before deriving its digest or handing it to the model.
    model_config = ConfigDict(extra="forbid")

    owner_user_id: str = Field(min_length=1, max_length=140)
    channel_id: str = Field(min_length=1, max_length=255)
    question_message_id: str = Field(min_length=1, max_length=255)
    # Assigned exclusively by the trusted Raven bridge.  Legacy clients keep
    # revision zero and therefore retain their original UUID5 identities.
    source_revision: StrictInt = Field(default=0, ge=0, le=2_147_483_647)
    question: str = Field(min_length=1, max_length=MAX_QUESTION_CHARS)


class RavenJobAccepted(BaseModel):
    job_id: UUID
    reply_message_id: UUID
    status: JobStatus
    source_revision: StrictInt = Field(default=0, ge=0)


class RavenDeliveryCallback(BaseModel):
    """API-to-bridge payload, accepted only by the configured bridge callback."""

    # A stored answer must be delivered byte-for-byte.  In particular, global
    # string stripping here would make a persisted answer differ from the one
    # Raven receives on a delivery retry.
    model_config = ConfigDict(extra="forbid")

    job_id: UUID
    owner_user_id: str = Field(min_length=1, max_length=140)
    channel_id: str = Field(min_length=1, max_length=255)
    question_message_id: str = Field(min_length=1, max_length=255)
    source_revision: StrictInt = Field(default=0, ge=0, le=2_147_483_647)
    reply_message_id: UUID
    question_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reply: str = Field(min_length=1)

    @field_validator("reply")
    @classmethod
    def _reply_must_fit_raven_limit(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_REPLY_BYTES:
            raise ValueError(f"reply must not exceed {MAX_REPLY_BYTES} UTF-8 bytes")
        return value


@dataclass(frozen=True)
class RavenDeliveryReceipt:
    """Callback evidence; native row identity is absent on legacy bridges."""

    job_id: UUID
    raven_reply_message_id: str | None


class RavenDeliveryError(RuntimeError):
    """A delivery-only error; callers must not regenerate an answer because of it."""


class RavenDeliveryTerminal(RavenDeliveryError):
    """A verified Raven-side condition makes this delivery permanently invalid."""


class GatewayAdmissionRejected(RuntimeError):
    """Gateway proved this request was refused before any model dispatch."""


class RavenDeliveryStaleSource(RavenDeliveryTerminal):
    """Raven's verified source text changed after this durable job was accepted."""


def canonical_question_digest(question: str) -> str:
    """Hash exact, validated UTF-8 source text for the bridge stale-source check."""

    return sha256(question.encode("utf-8")).hexdigest()


def deterministic_job_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> UUID:
    """Stable native job identity, revision-aware after the legacy revision.

    Revision zero deliberately remains byte-for-byte compatible with v1 so
    existing accepted work and callback receipts keep their original IDs.
    """

    return _stable_uuid(
        "raven-job-v1" if source_revision == 0 else "raven-job-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def deterministic_reply_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> UUID:
    return _stable_uuid(
        "raven-reply-v1" if source_revision == 0 else "raven-reply-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def deterministic_generation_job_id(
    kind: Literal["title", "summary"],
    site: str,
    channel_id: str,
    question_message_id: str,
    source_revision: int = 0,
) -> UUID:
    """Stable IDs for low-priority work tied to the accepted source event."""

    return _stable_uuid(
        f"raven-{kind}-v1" if source_revision == 0 else f"raven-{kind}-v2",
        site,
        channel_id,
        question_message_id,
        source_revision=source_revision,
    )


def _stable_uuid(
    kind: str, site: str, channel_id: str, question_message_id: str, *, source_revision: int = 0
) -> UUID:
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= 2_147_483_647:
        raise ValueError("source_revision must be a non-negative 32-bit integer")
    values = (kind, site.strip(), channel_id.strip(), question_message_id.strip())
    if not all(values):
        raise ValueError("stable Raven identifiers require non-empty site, channel, and message IDs")
    if source_revision:
        values = (*values, source_revision)
    return uuid5(
        RAVEN_PERSISTENCE_NAMESPACE,
        json.dumps(values, ensure_ascii=False, separators=(",", ":")),
    )


@dataclass(frozen=True)
class RavenDeliverySettings:
    callback_url: str
    callback_token: str = field(repr=False)
    connect_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 30.0
    # Optional Frappe site routing for a private Compose transport.  It is
    # deployment configuration, never a request-controlled header.
    callback_host: str | None = None

    @classmethod
    def from_environment(cls) -> "RavenDeliverySettings":
        value = os.getenv("RAVEN_BRIDGE_CALLBACK_URL", "").strip()
        token = os.getenv("RAVEN_BRIDGE_CALLBACK_TOKEN", "").strip()
        callback_host = _configured_callback_host(os.getenv("RAVEN_BRIDGE_CALLBACK_HOST", ""))
        if len(token) < 32 or any(character in token for character in "\r\n"):
            raise ValueError("RAVEN_BRIDGE_CALLBACK_TOKEN must contain at least 32 characters")
        parsed = urlsplit(value)
        # A callback destination is deployment configuration, never a request
        # field.  Private HTTP is restricted to the dedicated Compose service.
        if parsed.username or parsed.password or parsed.query or parsed.fragment or not parsed.hostname:
            raise ValueError("RAVEN_BRIDGE_CALLBACK_URL is invalid")
        if parsed.scheme == "https":
            pass
        elif parsed.scheme == "http" and parsed.hostname == "raven-bridge":
            pass
        else:
            raise ValueError("RAVEN_BRIDGE_CALLBACK_URL must be HTTPS or the private raven-bridge service")
        return cls(callback_url=value.rstrip("/"), callback_token=token, callback_host=callback_host)


def _configured_callback_host(value: str) -> str | None:
    candidate = value.strip()
    if not candidate:
        return None
    # RFC Host is deliberately constrained here: no scheme, path, credentials,
    # query, whitespace, or controls can reach an upstream proxy.
    parsed = urlsplit("//" + candidate)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path
        or parsed.query
        or parsed.fragment
        or any(character.isspace() or ord(character) < 32 for character in candidate)
    ):
        raise ValueError("RAVEN_BRIDGE_CALLBACK_HOST is invalid")
    try:
        _ = parsed.port
    except ValueError:
        raise ValueError("RAVEN_BRIDGE_CALLBACK_HOST is invalid") from None
    return candidate


class RavenBridgeDeliveryClient:
    """Deliver a durable result to Raven; it does not initiate model generation."""

    def __init__(
        self,
        settings: RavenDeliverySettings,
        *,
        client: httpx.AsyncClient | None = None,
        service_auth_settings: ServiceAuthSettings | None = None,
        site: str | None = None,
    ) -> None:
        self._settings = settings
        self._service_auth_settings = service_auth_settings
        self._site = site
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(follow_redirects=False)

    async def deliver(self, payload: RavenDeliveryCallback) -> RavenDeliveryReceipt:
        try:
            body = json.dumps(payload.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            response = await self._client.post(
                self._settings.callback_url,
                headers=self._headers(payload=payload, body=body),
                content=body,
                timeout=httpx.Timeout(
                    self._settings.request_timeout_seconds,
                    connect=self._settings.connect_timeout_seconds,
                ),
            )
        except httpx.HTTPError as error:
            raise RavenDeliveryError("bridge callback unavailable") from error
        if response.status_code == 409:
            # Bridge uses this only for its verified stale-source guard.  It is
            # terminal: retrying delivery cannot make the original source true.
            raise RavenDeliveryStaleSource("bridge source no longer matches the accepted job")
        if response.status_code in {403, 404}:
            # These bridge responses mean the verified owner/source is gone.
            # Retrying cannot safely create or deliver a reply somewhere else.
            raise RavenDeliveryTerminal("bridge source is no longer deliverable")
        if not 200 <= response.status_code < 300:
            raise RavenDeliveryError("bridge callback rejected the durable reply")
        try:
            receipt = response.json()
            message = receipt["message"]
            receipt_job_id = UUID(str(message["job_id"]))
            receipt_status = message["status"]
            native_reply_id = message.get("raven_reply_message_id")
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
            raise RavenDeliveryError("bridge callback returned no valid delivery receipt") from error
        if receipt_job_id != payload.job_id or receipt_status != "delivered":
            raise RavenDeliveryError("bridge callback receipt does not confirm this delivery")
        if native_reply_id is not None and (
            not isinstance(native_reply_id, str) or not native_reply_id or len(native_reply_id.encode("utf-8")) > 255
        ):
            raise RavenDeliveryError("bridge callback returned an invalid native reply identity")
        return RavenDeliveryReceipt(job_id=receipt_job_id, raven_reply_message_id=native_reply_id)

    def _headers(self, *, payload: RavenDeliveryCallback, body: bytes) -> dict[str, str]:
        auth = self._service_auth_settings
        if auth is not None and auth.mode == "signed":
            if not self._site:
                raise RavenDeliveryError("signed callback site is not configured")
            try:
                return sign_service_request(
                    settings=auth,
                    purpose=ServicePurpose.RESULT_WRITE,
                    site=self._site,
                    method="POST",
                    transport_url=self._settings.callback_url,
                    body=body,
                    owner_user_id=payload.owner_user_id,
                    channel_id=payload.channel_id,
                    effective_authority=self._settings.callback_host,
                )
            except (ServiceAuthConfigurationError, ServiceAuthError) as error:
                raise RavenDeliveryError("bridge callback signing is unavailable") from error
        if not legacy_development_mode_enabled():
            raise RavenDeliveryError("legacy callback authentication is disabled")
        headers = {CALLBACK_TOKEN_HEADER: self._settings.callback_token, "content-type": "application/json"}
        if self._settings.callback_host is not None:
            headers["Host"] = self._settings.callback_host
        return headers

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
