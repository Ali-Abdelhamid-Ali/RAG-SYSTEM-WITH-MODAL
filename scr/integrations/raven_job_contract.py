"""Stable, trusted contracts for durable Raven chat handoff and delivery."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from typing import Any, Literal, Protocol, runtime_checkable
from uuid import UUID, uuid5

import httpx
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, field_validator, model_validator

from scr.shared.lms_access import parse_lms_groups
from scr.DB.validation import (
    MAX_ACCESS_USER_ID_LENGTH,
    MAX_DATABASE_INTEGER,
    MAX_RAVEN_IDENTIFIER_LENGTH,
    RagChatJobState,
    validate_access_user_id,
    validate_raven_identifier,
)
from scr.integrations.raven_persistence import RAVEN_PERSISTENCE_NAMESPACE
from scr.integrations.frappe_native_reader import CALLBACK_TOKEN_HEADER, RavenDeliverySettings
from scr.shared.service_auth import MAX_SIGNED_BODY_BYTES, ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthSettings, ServicePurpose, legacy_development_mode_enabled, sign_service_request
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.DB.schemas.pending_files import (
    FILE_STAGING_FAILED_FAILURE_KIND,
    MAX_PENDING_FILE_KEYS,
    validate_pending_file_keys,
)


MAX_QUESTION_CHARS = 12_000
MAX_REPLY_BYTES = 65_535
# Declared once in ``scr/DB/validation.py`` beside ``VALID_RAG_CHAT_JOB_STATES``.
JobStatus = RagChatJobState


class RavenLibrarySelectionRequest(BaseModel):
    """Untrusted bridge selection identifiers, resolved server-side before use."""

    model_config = ConfigDict(extra="forbid")

    course_ref: StrictStr | None = Field(default=None, pattern=r"^(?:course|lms-course)/[0-9a-f]{64}$")
    chapter_refs: list[StrictStr] = Field(default_factory=list, max_length=50)
    lesson_refs: list[StrictStr] = Field(default_factory=list, max_length=50)
    private_resource_ids: list[UUID] = Field(default_factory=list, max_length=50)
    courses: list["RavenLibraryCourseSelectionRequest"] = Field(default_factory=list, max_length=8)

    @field_validator("chapter_refs", "lesson_refs")
    @classmethod
    def _chapter_refs_are_bounded_catalog_aliases(cls, values: list[str]) -> list[str]:
        for value in values:
            if not value or len(value) > 255 or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value):
                raise ValueError("chapter_refs must contain bounded catalog aliases")
        return values

    @model_validator(mode="after")
    def _exactly_one_selection_shape(self) -> "RavenLibrarySelectionRequest":
        if self.courses:
            if self.course_ref is not None or self.chapter_refs or self.lesson_refs or self.private_resource_ids:
                raise ValueError("courses requires exclusive course entries")
        elif self.course_ref is None:
            raise ValueError("course_ref is required")
        return self


class RavenLibraryCourseSelectionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    course_ref: StrictStr = Field(pattern=r"^(?:course|lms-course)/[0-9a-f]{64}$")
    chapter_refs: list[StrictStr] = Field(default_factory=list, max_length=50)
    lesson_refs: list[StrictStr] = Field(default_factory=list, max_length=50)
    private_resource_ids: list[UUID] = Field(default_factory=list, max_length=50)

    @field_validator("chapter_refs", "lesson_refs")
    @classmethod
    def _chapter_refs_are_bounded_catalog_aliases(cls, values: list[str]) -> list[str]:
        return RavenLibrarySelectionRequest._chapter_refs_are_bounded_catalog_aliases(values)


class RavenJobRequest(BaseModel):
    """A bridge-verified source message; browser claims never reach this contract."""

    # The question is source evidence.  Do not trim or otherwise rewrite it
    # before deriving its digest or handing it to the model.
    model_config = ConfigDict(extra="forbid")

    owner_user_id: str = Field(min_length=1, max_length=MAX_ACCESS_USER_ID_LENGTH)
    channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    # Assigned exclusively by the trusted Raven bridge.  Legacy clients keep
    # revision zero and therefore retain their original UUID5 identities.
    source_revision: StrictInt = Field(default=0, ge=0, le=MAX_DATABASE_INTEGER)
    #: Empty only for an image sent with no text (B1, 2026-11-10; checked below).
    question: str = Field(min_length=0, max_length=MAX_QUESTION_CHARS)
    # IDs only: API resolves current actor/catalog ownership before freezing a
    # NativeLibrarySelection into the durable native job.
    library_selection: RavenLibrarySelectionRequest | None = None
    # An opaque Raven Image message ID only.  FastAPI resolves immutable File
    # evidence over native-read; it never accepts browser bytes or a URL here.
    image_attachment_id: StrictStr | None = Field(default=None, min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    #: 2026-11-03: the question's Raven Image message IDs in send order (up to
    #: ``MAX_QUESTION_IMAGES``).  ``image_attachment_id`` alone still means one.
    image_attachment_ids: tuple[StrictStr, ...] = Field(default=(), max_length=MAX_QUESTION_IMAGES)
    #: B9 (release 2026-11-08): the library staging keys of the student files
    #: sent in the question's batch (``raven-<message id>``).  The answer waits
    #: until each is ready and then searches it with the chosen course.
    pending_file_keys: tuple[StrictStr, ...] = Field(default=(), max_length=MAX_PENDING_FILE_KEYS)

    # The repository's own validators, imported rather than restated, so a
    # locator this contract accepts is one the job and provenance stores accept.
    @field_validator("owner_user_id")
    @classmethod
    def _repository_bounded_owner(cls, value: str) -> str:
        return validate_access_user_id(value)

    @field_validator("channel_id", "question_message_id")
    @classmethod
    def _repository_bounded_identifier(cls, value: str, info) -> str:
        return validate_raven_identifier(value, info.field_name)

    @model_validator(mode="after")
    def _image_attachment_id_is_a_plain_identifier(self) -> "RavenJobRequest":
        # M13 T15: an image may arrive without a bridge-sent selection (the
        # no-patch bridge sends none).  The API rebuilds the scope from the
        # courses the conversation chose, or answers with a fixed "choose a
        # course first" reply; an image is never answered outside a scope.
        if self.image_attachment_id is not None and self.image_attachment_ids:
            raise ValueError("send image_attachment_id or image_attachment_ids, not both")
        for value in self.attachment_ids:
            if (not value or len(value) > MAX_RAVEN_IDENTIFIER_LENGTH
                    or any(ord(char) < 32 or 0xD800 <= ord(char) <= 0xDFFF for char in value)):
                raise ValueError("image_attachment_id is invalid")
        if len(set(self.attachment_ids)) != len(self.attachment_ids):
            raise ValueError("an image may be attached only once")
        if not self.question and not self.attachment_ids:
            raise ValueError("a question without text must carry an image")
        validate_pending_file_keys(self.pending_file_keys)
        return self

    @property
    def attachment_ids(self) -> tuple[str, ...]:
        """Every attached image ID, in send order (one field or the other)."""

        if self.image_attachment_ids:
            return tuple(self.image_attachment_ids)
        return (self.image_attachment_id,) if self.image_attachment_id is not None else ()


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
    owner_user_id: str = Field(min_length=1, max_length=MAX_ACCESS_USER_ID_LENGTH)
    channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    source_revision: StrictInt = Field(default=0, ge=0, le=MAX_DATABASE_INTEGER)
    reply_message_id: UUID
    question_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reply: str = Field(min_length=1)
    lms_access_contract: Literal["lms-access-v1"]
    lms_source_lessons: list[dict[str, Any]]

    @field_validator("lms_source_lessons")
    @classmethod
    def _native_lms_provenance(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        parse_lms_groups(value)
        return value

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
    #: WS2: set only by a delivery client whose Raven reply name is assigned
    #: by Frappe (``assigns_reply_names``); it must echo the deterministic
    #: reply id the dispatcher requested, which then is the idempotency key.
    requested_reply_message_id: str | None = None


@runtime_checkable
class DeliveryPort(Protocol):
    """The dispatcher's one delivery port (review-fix-a, CLAUDE.md §11.2).

    ``RavenJobDispatcher`` hands every stored answer (and every failure
    notice) to ``deliver`` and records the receipt; it never learns where the
    answer went.  Owned here, by ``answering``.  The implementations:

    * Raven, ``legacy_bridge`` -- ``RavenBridgeDeliveryClient`` (below): one
      signed callback to the deleted bridge's ``deliver_job_result``;
    * Raven, ``rest`` -- ``RestRavenDeliveryClient``
      (``scr/integrations/frappe_rest/rest_delivery.py``): revalidate the
      question, the "⏳" reply, then its final edit;
    * mobile -- ``MobileStoredDelivery``
      (``scr/integrations/assistant_mobile/delivery.py``): the answer is
      already stored, so the receipt is issued with no network call;
    * ``MobileChannelDeliveryRouter`` (``assistant_mobile/channel.py``)
      composes the last two: mobile channels to the store, the rest to Raven.

    ``deliver`` raises ``RavenDeliveryError`` (retry later),
    ``RavenDeliveryTerminal`` or ``RavenDeliveryStaleSource`` (end the
    attempt).  ``assigns_reply_names`` is ``True`` only when the target names
    the reply itself and echoes the requested id
    (``RavenDeliveryReceipt.requested_reply_message_id``).
    """

    @property
    def assigns_reply_names(self) -> bool: ...

    async def deliver(self, payload: "RavenDeliveryCallback") -> "RavenDeliveryReceipt": ...

    async def close(self) -> None: ...


class RavenDeliveryError(RuntimeError):
    """A delivery-only error; callers must not regenerate an answer because of it."""

    def __init__(self, message: str, *, retry_after_seconds: float = 0) -> None:
        super().__init__(message)
        self.retry_after_seconds = max(float(retry_after_seconds), 0)


class RavenDeliveryTerminal(RavenDeliveryError):
    """A verified Raven-side condition makes this delivery permanently invalid."""


class GatewayAdmissionRejected(RuntimeError):
    """Gateway proved this request was refused before any model dispatch.

    ``status_code`` is the gateway's marked refusal status: ``429`` (at
    capacity or rate limited) or ``503`` (the model not ready, or its pool's
    circuit open), or ``None`` when the raiser did not say.
    """

    def __init__(self, message: str = "Gateway rejected before model dispatch", *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class RavenDeliveryStaleSource(RavenDeliveryTerminal):
    """Raven's verified source text changed after this durable job was accepted."""


#: The only text a failed answer ever delivers to Raven (first-question fixes,
#: 2026-10-11).  It is a closed vocabulary chosen by failure class: it carries
#: no internal detail (no failure kind, identifier, provider or exception) and
#: no student text, and it is deterministic per job, so a callback retry
#: delivers byte-identical text and the bridge's idempotent insert accepts it.
FAILURE_NOTICE_GENERAL = "عذرًا، تعذّر إكمال الإجابة عن هذا السؤال. يُرجى إعادة إرساله بعد قليل."
FAILURE_NOTICE_LIBRARY = (
    "عذرًا، تعذّر الوصول إلى المواد الدراسية المحددة للإجابة عن هذا السؤال. "
    "يُرجى إعادة المحاولة بعد قليل أو اختيار مواد أخرى."
)
#: B9 (release 2026-11-08): a file sent with the question was refused by
#: indexing (``failure_kind=file_staging_failed``), so the answer it waited
#: for is not given.  A file still indexing at the queue deadline keeps the
#: general notice (``file_staging``): sending it again may then succeed.
FAILURE_NOTICE_FILE_STAGING = (
    "عذرًا، تعذّرت قراءة الملف المرسَل مع هذا السؤال، لذلك لم تكتمل الإجابة. "
    "يُرجى التأكد من الملف وإعادة إرساله مع السؤال."
)
FAILURE_NOTICE_TEXTS = frozenset({FAILURE_NOTICE_GENERAL, FAILURE_NOTICE_LIBRARY, FAILURE_NOTICE_FILE_STAGING})


def failure_notice_text(failure_kind: str | None) -> str:
    """Choose the student-facing failure notice for one terminal failure kind."""

    if isinstance(failure_kind, str) and failure_kind.startswith("library_context"):
        return FAILURE_NOTICE_LIBRARY
    if failure_kind == FILE_STAGING_FAILED_FAILURE_KIND:
        return FAILURE_NOTICE_FILE_STAGING
    return FAILURE_NOTICE_GENERAL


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
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= MAX_DATABASE_INTEGER:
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


class RavenBridgeDeliveryClient:
    """Deliver a durable result to Raven; it does not initiate model generation.

    The ``legacy_bridge`` implementation of ``DeliveryPort``.
    """

    #: The bridge inserts the reply under the requested id (name equality).
    assigns_reply_names = False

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
            if len(body) > MAX_SIGNED_BODY_BYTES:
                raise RavenDeliveryTerminal("bridge callback exceeds its encoded byte limit")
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
