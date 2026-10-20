"""The API's signed client for the bridge's LMS read methods (M13, T6 + T7).

Three whitelisted bridge methods, all ``POST`` with a JSON body
(``scr/integrations/lms_contract.py`` is the wire contract and explains the
signing decision):

* ``raven_chat_bridge.lms_read.lms_catalog`` -> ``{"message": LmsCatalogPage}``;
* ``raven_chat_bridge.lms_read.lms_lesson_content`` -> ``{"message": LmsLessonContent}``;
* ``raven_chat_bridge.lms_read.lms_file`` -> one raw byte range, not JSON.

What this client guarantees
---------------------------
* **One signer, one principal.**  Every request is RFC 9421-signed with
  purpose ``native-read`` (the existing read keyring), owner-only (no channel
  claim), and the owner claim is the configured ``RAVEN_LMS_SYNC_PRINCIPAL``,
  which is also the body's ``owner_user_id``.  There is no unsigned mode: the
  bridge's LMS methods accept only a signature, so a development-mode
  configuration is refused at construction rather than at the first call.
* **The same destination as every other bridge call.**  The method URLs are
  derived from ``RAVEN_BRIDGE_CALLBACK_URL`` exactly as
  ``frappe_native_reader`` derives its own (the ``deliver_job_result`` marker
  is replaced by the method path), and the optional ``RAVEN_BRIDGE_CALLBACK_HOST``
  is the signed ``@authority``.  Both are read through
  ``RavenDeliverySettings``, so the two clients cannot disagree.
* **No redirects.**  The signature covers the target URI, so every request
  is sent with ``follow_redirects=False`` whatever client was injected, and an
  injected client configured to follow redirects is refused at construction.
  A 3xx is ``unexpected_status``; the signed body and headers never reach a
  second target.
* **Bounded reads.**  A JSON answer is read as a stream and abandoned past
  ``max_json_response_bytes``; a file chunk past the requested length.  Every
  request asks for ``accept-encoding: identity`` (outside the signed
  components) and an answer with any other ``content-encoding`` is refused
  before a byte is read, so the limit counts the bytes that reach memory, not
  a compressed size a small chunk could expand past.  Each request also has a
  wall-clock deadline on top of httpx's per-read timeout, so a bridge that
  trickles bytes cannot hold the worker.
* **Validated answers.**  Every JSON answer must be exactly
  ``{"message": <model>}`` with no duplicate key, and the model is validated
  with the contract's ``extra="forbid"`` models.  A lesson answer must name the
  lesson asked for.  A file is read in ranges of at most
  ``MAX_LMS_FILE_CHUNK_BYTES``; every range must be exactly the requested
  length, the total must equal the attachment's size, which may not exceed
  ``min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES)``, the ``content-type`` must be
  exactly ``application/octet-stream`` (an allowlist: an HTML or text page of
  the right length is not a file), and the SHA-256 must match the attachment's
  digest, refreshing a targeted lesson manifest when necessary.
* **No partial results.**  The catalogue iterator raises when a cursor repeats
  (a bridge that does not advance) or after ``max_catalog_pages``; it never
  stops quietly, because a consumer would read a truncated catalogue as the
  deletion of everything after it.
* **Fixed errors.**  ``LmsReaderUnavailable`` (transient: transport failure,
  timeout, 429, 5xx, and a signing key that is missing or ambiguous in the
  reloadable keyring, which a rotation can fix) and ``LmsReaderRejected``
  (everything else, including ``misconfigured``: a signing configuration the
  signer refuses permanently, such as plain HTTP outside the isolated stack or
  a Host override it does not allow) carry a fixed message and a closed
  ``code``; no text from the bridge's answer, and no lesson body or file
  byte, ever reaches an exception or a log.  ``LmsReaderSettings`` also signs
  one probe request per method URL at construction, so a ``misconfigured``
  deployment fails when it is built, not at the first sync.

Every byte request binds the expected whole-file digest and size. The bridge
checks both on the same descriptor pass that captures that range. A missing
digest triggers a fresh targeted manifest read within the bridge's existing
hash budget; if no manifest hint exists or hashing races a mutation, the read
returns an explicit retryable failure without accepting any file bytes.

"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from time import monotonic
from typing import Any, Literal, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import BaseModel, ValidationError

from scr.helper import MAX_UPLOAD_BYTES
from scr.integrations.frappe_native_reader import RavenDeliverySettings
from scr.integrations.lms_contract import (
    MAX_LMS_FILE_BYTES,
    MAX_LMS_FILE_CHUNK_BYTES,
    LmsCatalogPage,
    LmsCatalogRequest,
    LmsFileRequest,
    LmsLessonContent,
    LmsLessonContentRequest,
    validate_lms_sync_principal,
)
from scr.shared.service_auth import (
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthSettings,
    ServicePurpose,
    sign_service_request,
)

__all__ = [
    "DEFAULT_MAX_JSON_RESPONSE_BYTES",
    "LMS_CATALOG_METHOD",
    "LMS_FILE_METHOD",
    "LMS_LESSON_CONTENT_METHOD",
    "MAX_LMS_CATALOG_PAGES",
    "FrappeLmsReader",
    "LmsReaderError",
    "LmsReaderRejected",
    "LmsReaderSettings",
    "LmsReaderUnavailable",
    "lms_method_url",
]

LMS_CATALOG_METHOD = "lms_catalog"
LMS_LESSON_CONTENT_METHOD = "lms_lesson_content"
LMS_FILE_METHOD = "lms_file"
_LMS_METHODS = frozenset({LMS_CATALOG_METHOD, LMS_LESSON_CONTENT_METHOD, LMS_FILE_METHOD})
_LMS_METHOD_PREFIX = "/api/method/raven_chat_bridge.lms_read."
# The same marker ``frappe_native_reader`` replaces: the callback URL is the
# one configured bridge destination, and every method lives beside it.
_CALLBACK_MARKER = "/api/method/raven_chat_bridge.events.deliver_job_result"

# A lesson answer can legitimately need about 3.1 MiB (a 512 KiB body whose
# every byte is JSON-escaped as ``\\u00XX``, plus 64 attachments); a
# catalogue page of 500 ordinary nodes is far below that.  8 MiB leaves room,
# and an operator can raise it to 32 MiB.
DEFAULT_MAX_JSON_RESPONSE_BYTES = 8 * 1024 * 1024
_MIN_JSON_RESPONSE_BYTES = 4 * 1024 * 1024
_MAX_JSON_RESPONSE_BYTES = 32 * 1024 * 1024
# 500 nodes a page: a million-node LMS, far beyond any faculty's.  A bridge
# that keeps paging past it is broken, not large.
MAX_LMS_CATALOG_PAGES = 2_000

_SHA256 = re.compile(r"[0-9a-f]{64}")
_OCTET_STREAM = "application/octet-stream"

RejectedCode = Literal[
    "denied",
    "unexpected_status",
    "invalid_request",
    "invalid_response",
    "response_too_large",
    "cursor_not_advancing",
    "too_many_pages",
    "file_too_large",
    "file_size_mismatch",
    "file_digest_mismatch",
    "misconfigured",
]
UnavailableCode = Literal["transport", "timeout", "busy", "signing", "file_digest_unavailable"]


class LmsReaderError(RuntimeError):
    """Base of the reader's fixed errors; the message never quotes the bridge."""


class LmsReaderUnavailable(LmsReaderError):
    """A transient outage: retry later (``retry_after_seconds`` is bounded)."""

    def __init__(self, message: str, *, code: UnavailableCode, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.code: UnavailableCode = code
        self.retry_after_seconds = retry_after_seconds


class LmsReaderRejected(LmsReaderError):
    """The bridge refused the read, or answered outside the contract."""

    def __init__(self, message: str, *, code: RejectedCode) -> None:
        super().__init__(message)
        self.code: RejectedCode = code


def lms_method_url(callback_url: str, method: str) -> str:
    """The bridge LMS method URL beside the configured callback destination."""

    if method not in _LMS_METHODS:
        raise ValueError("LMS bridge method is unknown")
    parsed = urlsplit(callback_url)
    if not parsed.path.endswith(_CALLBACK_MARKER):
        raise ValueError("RAVEN_BRIDGE_CALLBACK_URL must name deliver_job_result for LMS reader composition")
    path = parsed.path[: -len(_CALLBACK_MARKER)] + _LMS_METHOD_PREFIX + method
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


@dataclass(frozen=True)
class LmsReaderSettings:
    """Deployment configuration of the LMS reader; never a request field."""

    catalog_url: str
    lesson_content_url: str
    file_url: str
    site: str
    principal: str
    service_auth_settings: ServiceAuthSettings = field(repr=False)
    bridge_host: str | None = None
    connect_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 30.0
    request_deadline_seconds: float = 120.0
    max_json_response_bytes: int = DEFAULT_MAX_JSON_RESPONSE_BYTES
    file_chunk_bytes: int = MAX_LMS_FILE_CHUNK_BYTES
    max_file_bytes: int = field(default_factory=lambda: min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES))
    max_catalog_pages: int = MAX_LMS_CATALOG_PAGES

    def __post_init__(self) -> None:
        validate_lms_sync_principal(self.principal)
        if not self.site or any(character.isspace() or ord(character) < 33 for character in self.site):
            raise ValueError("LMS reader site is invalid")
        for url, method in (
            (self.catalog_url, LMS_CATALOG_METHOD),
            (self.lesson_content_url, LMS_LESSON_CONTENT_METHOD),
            (self.file_url, LMS_FILE_METHOD),
        ):
            parsed = urlsplit(url)
            if (
                parsed.scheme not in {"https", "http"}
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or not parsed.path.endswith(_LMS_METHOD_PREFIX + method)
            ):
                raise ValueError("LMS reader method URL is invalid")
        if getattr(self.service_auth_settings, "mode", None) != "signed":
            raise ValueError("LMS reads require signed service auth")
        for value in (self.connect_timeout_seconds, self.request_timeout_seconds, self.request_deadline_seconds):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value <= 600:
                raise ValueError("LMS reader timeout is invalid")
        if self.request_deadline_seconds < self.request_timeout_seconds:
            raise ValueError("LMS reader deadline is shorter than its read timeout")
        if not _bounded_int(self.max_json_response_bytes, 1, _MAX_JSON_RESPONSE_BYTES):
            raise ValueError("LMS reader response cap is invalid")
        if not _bounded_int(self.file_chunk_bytes, 1, MAX_LMS_FILE_CHUNK_BYTES):
            raise ValueError("LMS reader chunk size is invalid")
        if not _bounded_int(self.max_file_bytes, 1, min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES)):
            raise ValueError("LMS reader file cap is invalid")
        if not _bounded_int(self.max_catalog_pages, 1, MAX_LMS_CATALOG_PAGES):
            raise ValueError("LMS reader page cap is invalid")
        # A probe signature per URL: the signer's permanent refusals (plain
        # HTTP outside the isolated stack, a Host override it does not allow,
        # an invalid authority) surface here instead of as an endless retry.
        # A missing or ambiguous key is not checked here: the keyring is
        # reloadable, so that stays a transient ``signing`` outage per call.
        for url in (self.catalog_url, self.lesson_content_url, self.file_url):
            try:
                _sign(self, url=url, body=b"{}")
            except ServiceAuthConfigurationError:
                raise ValueError("LMS reader signing configuration is invalid") from None
            except ServiceAuthError:
                pass

    @classmethod
    def from_environment(
        cls,
        *,
        service_auth_settings: ServiceAuthSettings | None = None,
        site: str | None = None,
        delivery_settings: RavenDeliverySettings | None = None,
    ) -> "LmsReaderSettings":
        """Read the reader's configuration.

        Every failure is a ``RuntimeError`` (``ServiceAuthConfigurationError``
        included) that names the variable, never its value.
        """

        resolved_site = (site if site is not None else os.getenv("RAVEN_CHAT_SITE", "")).strip()
        if not resolved_site:
            raise RuntimeError("RAVEN_CHAT_SITE must be configured for LMS reads")
        try:
            principal = validate_lms_sync_principal(os.getenv("RAVEN_LMS_SYNC_PRINCIPAL", "").strip())
        except ValueError:
            raise RuntimeError(
                "RAVEN_LMS_SYNC_PRINCIPAL must be <label>@service.invalid and equal the bench's "
                "raven_chat_bridge_lms_sync_principal"
            ) from None
        auth = service_auth_settings if service_auth_settings is not None else ServiceAuthSettings.from_environment()
        if auth.mode != "signed":
            raise RuntimeError("LMS reads require RAVEN_SERVICE_AUTH_MODE=signed")
        try:
            delivery = delivery_settings or RavenDeliverySettings.from_environment()
        except ValueError as exc:
            # ``RavenDeliverySettings`` raises fixed messages that name the
            # variable (never its value); keep them, as a RuntimeError.
            raise RuntimeError(f"LMS reads need a valid bridge destination: {exc}") from None
        try:
            urls = {method: lms_method_url(delivery.callback_url, method) for method in _LMS_METHODS}
        except ValueError:
            raise RuntimeError(
                "RAVEN_BRIDGE_CALLBACK_URL must name deliver_job_result for LMS reader composition"
            ) from None
        try:
            return cls(
                catalog_url=urls[LMS_CATALOG_METHOD],
                lesson_content_url=urls[LMS_LESSON_CONTENT_METHOD],
                file_url=urls[LMS_FILE_METHOD],
                site=resolved_site,
                principal=principal,
                service_auth_settings=auth,
                bridge_host=delivery.callback_host,
                connect_timeout_seconds=_env_seconds("RAVEN_LMS_READ_CONNECT_TIMEOUT_SECONDS", 10.0, maximum=60.0),
                request_timeout_seconds=_env_seconds("RAVEN_LMS_READ_TIMEOUT_SECONDS", 30.0, maximum=120.0),
                request_deadline_seconds=_env_seconds("RAVEN_LMS_READ_DEADLINE_SECONDS", 120.0, maximum=600.0),
                max_json_response_bytes=_env_bytes(
                    "RAVEN_LMS_READ_MAX_RESPONSE_BYTES",
                    DEFAULT_MAX_JSON_RESPONSE_BYTES,
                    minimum=_MIN_JSON_RESPONSE_BYTES,
                    maximum=_MAX_JSON_RESPONSE_BYTES,
                ),
            )
        except ValueError as exc:
            # Construction refusals (timeouts out of order, a signing
            # configuration the signer refuses, a bad site) are fixed texts.
            raise RuntimeError(f"LMS reader configuration is invalid: {exc}") from None


ModelT = TypeVar("ModelT", bound=BaseModel)


class FrappeLmsReader:
    """Synchronous LMS reader; callers run it outside the API event loop.

    Satisfies ``scr.stores.library.lms_ports.LmsContentReader`` with
    ``LmsCatalogPage`` and ``LmsLessonContent``.
    """

    def __init__(self, settings: LmsReaderSettings, *, client: httpx.Client | None = None) -> None:
        # No redirects: the signature covers the target URI, so a redirect is
        # a configuration error, never something to follow.  An injected
        # client that would follow one is refused, and every request also
        # passes ``follow_redirects=False`` explicitly.
        if client is not None and client.follow_redirects:
            raise ValueError("LMS reader client must not follow redirects")
        self._settings = settings
        self._manifest_lessons: dict[str, str] = {}
        self._owns_client = client is None
        self._client = client or httpx.Client(follow_redirects=False)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def catalog_pages(self) -> Iterator[LmsCatalogPage]:
        settings = self._settings
        cursor: str | None = None
        sent: set[str | None] = {None}
        for _ in range(settings.max_catalog_pages):
            request = _request(LmsCatalogRequest, owner_user_id=settings.principal, cursor=cursor)
            page = self._read_json(settings.catalog_url, request, LmsCatalogPage)
            yield page
            if page.next_cursor is None:
                return
            if page.next_cursor in sent:
                raise LmsReaderRejected("LMS catalogue cursor did not advance", code="cursor_not_advancing")
            sent.add(page.next_cursor)
            cursor = page.next_cursor
        raise LmsReaderRejected("LMS catalogue has too many pages", code="too_many_pages")

    def lesson_content(self, lesson: str, *, digest_file: str | None = None) -> LmsLessonContent:
        request = _request(LmsLessonContentRequest, owner_user_id=self._settings.principal, lesson=lesson, digest_file=digest_file)
        content = self._read_json(self._settings.lesson_content_url, request, LmsLessonContent)
        if content.lesson != lesson:
            raise LmsReaderRejected("LMS lesson answer names another lesson", code="invalid_response")
        # A bounded hint for resolving a missing digest; never an authorization cache.
        self._manifest_lessons = {attachment.file: lesson for attachment in content.attachments}
        return content

    def file_bytes(self, file: str, size: int, *, digest: str | None = None) -> bytes:
        settings = self._settings
        if isinstance(size, bool) or not isinstance(size, int) or size < 1:
            raise LmsReaderRejected("LMS file size is invalid", code="invalid_request")
        if size > settings.max_file_bytes:
            raise LmsReaderRejected("LMS file exceeds the size limit", code="file_too_large")
        if digest is not None and (not isinstance(digest, str) or _SHA256.fullmatch(digest) is None):
            raise LmsReaderRejected("LMS file digest is invalid", code="invalid_request")
        if digest is None:
            lesson = self._manifest_lessons.get(file)
            if lesson is None:
                raise LmsReaderUnavailable("Refresh the lesson manifest before reading a file without a digest", code="file_digest_unavailable")
            refreshed = self.lesson_content(lesson, digest_file=file)
            attachment = next((item for item in refreshed.attachments if item.file == file), None)
            if attachment is None or attachment.size != size:
                raise LmsReaderRejected("LMS file listing changed", code="file_size_mismatch")
            digest = attachment.digest
            if digest is None:
                raise LmsReaderUnavailable("LMS file changed while hashing; refresh the lesson manifest", code="file_digest_unavailable")
        content = bytearray()
        offset = 0
        while offset < size:
            length = min(settings.file_chunk_bytes, size - offset)
            request = _request(
                LmsFileRequest, owner_user_id=settings.principal, file=file, offset=offset, length=length,
                expected_digest=digest, expected_size=size
            )
            chunk = self._read_range(settings.file_url, request, length=length)
            content += chunk
            offset += length
        if digest is not None and not hmac.compare_digest(hashlib.sha256(content).hexdigest(), digest):
            raise LmsReaderRejected("LMS file digest does not match its listing", code="file_digest_mismatch")
        return bytes(content)

    def _read_json(self, url: str, request: BaseModel, model: type[ModelT]) -> ModelT:
        raw, _ = self._exchange(url, request, limit=self._settings.max_json_response_bytes, exact=None)
        try:
            envelope = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_keys)
        except (UnicodeDecodeError, ValueError):
            raise LmsReaderRejected("LMS bridge answer is not valid JSON", code="invalid_response") from None
        if not isinstance(envelope, dict) or set(envelope) != {"message"}:
            raise LmsReaderRejected("LMS bridge answer is not a method result", code="invalid_response")
        try:
            return model.model_validate(envelope["message"])
        except ValidationError:
            raise LmsReaderRejected("LMS bridge answer violates the contract", code="invalid_response") from None

    def _read_range(self, url: str, request: BaseModel, *, length: int) -> bytes:
        raw, _ = self._exchange(url, request, limit=length, exact=length, content_type=_OCTET_STREAM)
        return raw

    def _exchange(
        self, url: str, request: BaseModel, *, limit: int, exact: int | None, content_type: str | None = None
    ) -> tuple[bytes, str]:
        settings = self._settings
        body = json.dumps(request.model_dump(mode="json"), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = self._headers(url=url, body=body)
        # Not a signed component: it only stops a compressed answer from
        # expanding past ``limit`` inside httpx before the limit is checked.
        headers["accept-encoding"] = "identity"
        deadline = monotonic() + settings.request_deadline_seconds
        try:
            with self._client.stream(
                "POST",
                url,
                headers=headers,
                content=body,
                timeout=httpx.Timeout(settings.request_timeout_seconds, connect=settings.connect_timeout_seconds),
                follow_redirects=False,
            ) as response:
                _check_status(response)
                encoding = response.headers.get("content-encoding", "").strip().lower()
                if encoding not in {"", "identity"}:
                    raise LmsReaderRejected("LMS bridge answer is encoded", code="invalid_response")
                answered_type = response.headers.get("content-type", "")
                if content_type is not None and answered_type.split(";", 1)[0].strip().lower() != content_type:
                    raise LmsReaderRejected("LMS file answer is not a byte range", code="invalid_response")
                declared = response.headers.get("content-length")
                if declared is not None:
                    try:
                        declared_length = int(declared, 10)
                    except ValueError:
                        raise LmsReaderRejected("LMS bridge answer length is invalid", code="invalid_response") from None
                    if declared_length > limit:
                        raise LmsReaderRejected("LMS bridge answer exceeds its limit", code="response_too_large")
                received = bytearray()
                for piece in response.iter_bytes():
                    received += piece
                    if len(received) > limit:
                        raise LmsReaderRejected("LMS bridge answer exceeds its limit", code="response_too_large")
                    if monotonic() > deadline:
                        raise LmsReaderUnavailable("LMS bridge answer is too slow", code="timeout")
                if monotonic() > deadline:
                    raise LmsReaderUnavailable("LMS bridge answer is too slow", code="timeout")
        except httpx.TimeoutException:
            raise LmsReaderUnavailable("LMS bridge timed out", code="timeout") from None
        except httpx.HTTPError:
            raise LmsReaderUnavailable("LMS bridge is unavailable", code="transport") from None
        if exact is not None and len(received) != exact:
            raise LmsReaderRejected("LMS file range has the wrong length", code="file_size_mismatch")
        return bytes(received), answered_type

    def _headers(self, *, url: str, body: bytes) -> dict[str, str]:
        try:
            return _sign(self._settings, url=url, body=body)
        except ServiceAuthConfigurationError:
            # Permanent: retrying cannot fix the signer's refusal of this
            # configuration, so it must fail loudly, not be retried forever.
            raise LmsReaderRejected("LMS reader signing is misconfigured", code="misconfigured") from None
        except ServiceAuthError:
            # A missing or ambiguous key in the reloadable keyring; a rotation
            # can fix it, so it stays a transient outage.
            raise LmsReaderUnavailable("LMS reader signing is unavailable", code="signing") from None


def _sign(settings: LmsReaderSettings, *, url: str, body: bytes) -> dict[str, str]:
    return sign_service_request(
        settings=settings.service_auth_settings,
        purpose=ServicePurpose.NATIVE_READ,
        site=settings.site,
        method="POST",
        transport_url=url,
        body=body,
        # Owner-only: the LMS sync principal is the whole claim; an LMS read
        # has no student and no channel.
        owner_user_id=settings.principal,
        channel_id=None,
        effective_authority=settings.bridge_host,
    )


def _check_status(response: httpx.Response) -> None:
    status = response.status_code
    if 200 <= status < 300:
        return
    if status in {401, 403, 404}:
        raise LmsReaderRejected("LMS bridge denied the read", code="denied")
    if status == 429 or status >= 500:
        raise LmsReaderUnavailable(
            "LMS bridge is unavailable",
            code="busy",
            retry_after_seconds=_retry_after_seconds(response.headers.get("Retry-After")),
        )
    # A redirect would invalidate the signature; anything else is not a
    # contract answer.
    raise LmsReaderRejected("LMS bridge answered an unexpected status", code="unexpected_status")


def _request(model: type[ModelT], **values: Any) -> ModelT:
    try:
        return model(**values)
    except ValidationError:
        raise LmsReaderRejected("LMS read request is invalid", code="invalid_request") from None


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _bounded_int(value: object, minimum: int, maximum: int) -> bool:
    return not isinstance(value, bool) and isinstance(value, int) and minimum <= value <= maximum


def _env_seconds(name: str, default: float, *, maximum: float) -> float:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a number of seconds") from None
    if not 0 < value <= maximum:
        raise RuntimeError(f"{name} must be above 0 and at most {maximum:g}")
    return value


def _env_bytes(name: str, default: int, *, minimum: int, maximum: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw, 10)
    except ValueError:
        raise RuntimeError(f"{name} must be an integer") from None
    if not minimum <= value <= maximum:
        raise RuntimeError(f"{name} must be between {minimum} and {maximum}")
    return value


def _retry_after_seconds(value: str | None) -> int:
    """Only a bounded delta-seconds hint; anything else is one second."""

    if value is None:
        return 1
    try:
        parsed = int(value, 10)
    except ValueError:
        return 1
    return min(max(parsed, 1), 60)
