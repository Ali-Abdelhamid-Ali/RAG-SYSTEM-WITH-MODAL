"""One shared, bounded HTTP client for the standard Frappe/Raven REST API.

What it guarantees
------------------
* **Two principals, one pool.**  ``assistant`` (the Raven assistant account:
  messages, channels, files) and ``service`` (a read-only service user: users,
  LMS enrolments, courses).  Both send ``Authorization: token key:secret``
  from their key files; ``get_logged_user`` alone takes a caller's bearer,
  and ``introspect_token`` (a guest method) sends no credential at all.
* **Retries only what can be retried.**  A transport error or a 5xx is retried
  with exponential backoff, but only for an idempotent request (GET, PUT); a
  POST is retried only when the connection was never made, so a message is
  never sent twice by the client.  A 4xx (429 included) is never retried.
* **A circuit breaker.**  After ``circuit_failure_threshold`` consecutive
  transient failures every call fails fast with ``FrappeUnavailable`` for
  ``circuit_reset_seconds``; then one trial call decides.
* **One log line per call** (plan 2026-11-10, phase 1).  Every call ends in
  one ``frappe_call`` metric: the Frappe method as a code label
  (``route_label``, e.g. ``get_messages``, ``get_raven_message``), its
  duration, the last HTTP status, the attempts made and, on failure, the
  error class; a call refused by the open circuit says
  ``refusal_reason=circuit_open``.  Each breaker transition is a line of its
  own (``transition`` = ``circuit_opened|circuit_half_open|circuit_closed``).
  No URL, filter, document name, body or credential is ever logged.
* **Bounded reads, no redirects.**  A body larger than its limit is refused
  while it is read.  ``follow_redirects=False`` always.
* **No secret anywhere.**  Errors carry fixed text, an HTTP status and at most
  Frappe's ``exc_type``.  Transport exceptions are not chained, because their
  text can include the request URL and its filters.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Callable, Mapping, Sequence
from threading import Lock
from typing import Any, Literal
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx

from scr.integrations.frappe_rest.credentials import FrappeApiCredential, load_api_credential
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeProtocolError,
    FrappeRateLimited,
    FrappeRequestRejected,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.oauth import TokenIntrospection, parse_token_introspection
from scr.integrations.frappe_rest.settings import FrappeRestSettings
from scr.observability import log_metric, operational_stages_enabled

__all__ = [
    "MESSAGE_FIELDS",
    "CircuitBreaker",
    "CircuitOpen",
    "FrappeRestClient",
    "Principal",
]

Principal = Literal["assistant", "service"]

#: The ``Raven Message`` fields every adapter reads.
MESSAGE_FIELDS: tuple[str, ...] = (
    "name",
    "owner",
    "creation",
    "modified",
    "channel_id",
    "text",
    "content",
    "message_type",
    "file",
    "is_edited",
    "is_reply",
    "linked_message",
    "is_bot_message",
    "json",
    # WS2: a question and the image sent with it share one batch id.
    "message_batch_id",
)

_IDEMPOTENT_METHODS = frozenset({"GET", "PUT", "HEAD"})
_MAX_LIST_LIMIT = 500
_MAX_ERROR_BODY_BYTES = 64 * 1024
_FILE_PREFIXES = ("/private/files/", "/files/")
_METHOD_PREFIX = "/api/method/"
_RESOURCE_PREFIX = "/api/resource/"
_LABEL_UNSAFE = re.compile(r"[^a-z0-9]+")
_LABEL_MAX = 64
#: ``CircuitBreaker`` transitions, as logged in ``frappe_call.transition``.
CircuitTransition = Literal["circuit_opened", "circuit_half_open", "circuit_closed"]


class CircuitBreaker:
    """Consecutive-failure breaker: closed -> open -> one half-open trial.

    ``on_transition`` (optional) hears every state change once, outside the
    lock: ``circuit_opened`` (threshold reached or the trial failed),
    ``circuit_half_open`` (the trial call starts), ``circuit_closed`` (a
    success after the circuit was open).
    """

    def __init__(
        self, *, threshold: int, reset_seconds: float, clock: Callable[[], float] = time.monotonic,
        on_transition: Callable[[CircuitTransition], None] | None = None,
    ) -> None:
        self._threshold = threshold
        self._reset_seconds = reset_seconds
        self._clock = clock
        self._on_transition = on_transition
        self._lock = Lock()
        self._failures = 0
        self._opened_at: float | None = None
        self._trial_in_flight = False

    @property
    def is_open(self) -> bool:
        with self._lock:
            return self._opened_at is not None

    def before_call(self) -> None:
        with self._lock:
            if self._opened_at is None:
                return
            remaining = self._opened_at + self._reset_seconds - self._clock()
            if remaining > 0 or self._trial_in_flight:
                raise CircuitOpen(
                    "Frappe circuit is open", retry_after_seconds=max(int(remaining) + 1, 1)
                )
            self._trial_in_flight = True
        self._notify("circuit_half_open")

    def record_success(self) -> None:
        with self._lock:
            was_open = self._opened_at is not None
            self._failures = 0
            self._opened_at = None
            self._trial_in_flight = False
        if was_open:
            self._notify("circuit_closed")

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            opened = False
            if self._trial_in_flight or self._failures >= self._threshold:
                opened = self._opened_at is None or self._trial_in_flight
                self._opened_at = self._clock()
            self._trial_in_flight = False
        if opened:
            self._notify("circuit_opened")

    def _notify(self, transition: CircuitTransition) -> None:
        if self._on_transition is None:
            return
        try:
            self._on_transition(transition)
        except Exception:  # noqa: BLE001 - telemetry never changes a call's result
            return


class CircuitOpen(FrappeUnavailable):
    """``FrappeUnavailable`` raised without a request because the circuit is open."""


@dataclass(slots=True)
class _CallRecord:
    """What one ``_request`` did, for its ``frappe_call`` line."""

    attempts: int = 0
    http_status: int | None = None
    circuit_open: bool = False


class FrappeRestClient:
    """Synchronous client; async callers run it in a worker thread."""

    def __init__(
        self,
        settings: FrappeRestSettings,
        *,
        assistant_credential: FrappeApiCredential,
        service_credential: FrappeApiCredential,
        http_client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if http_client is not None and http_client.follow_redirects:
            raise ValueError("the Frappe REST client must not follow redirects")
        self._settings = settings
        self._credentials: dict[str, FrappeApiCredential] = {
            "assistant": assistant_credential,
            "service": service_credential,
        }
        self._owns_client = http_client is None
        self._http = http_client or httpx.Client(
            follow_redirects=False,
            limits=httpx.Limits(max_connections=settings.pool_size, max_keepalive_connections=settings.pool_size),
        )
        self._sleep = sleep
        self._breaker = CircuitBreaker(
            threshold=settings.circuit_failure_threshold,
            reset_seconds=settings.circuit_reset_seconds,
            clock=clock,
            on_transition=_log_circuit_transition,
        )

    @classmethod
    def from_settings(cls, settings: FrappeRestSettings, *, http_client: httpx.Client | None = None) -> "FrappeRestClient":
        return cls(
            settings,
            assistant_credential=load_api_credential(settings.assistant_key_file, label="FRAPPE_REST_ASSISTANT_KEY_FILE"),
            service_credential=load_api_credential(settings.service_key_file, label="FRAPPE_REST_SERVICE_KEY_FILE"),
            http_client=http_client,
        )

    @classmethod
    def for_token_checks(cls, base_url: str, *, http_client: httpx.Client | None = None) -> "FrappeRestClient":
        """A client for the two bearer-check calls only (``introspect_token``, ``get_logged_user``).

        Both send no API key (a guest call and the student's own bearer), so no
        key file is read: the placeholder credentials below are never sent.  Used
        by the local backend's real-token mode and ``tools/dev/check_mobile_bearer.py``.
        """

        settings = FrappeRestSettings(
            base_url=base_url,
            assistant_key_file=Path("/unused/assistant.key"),
            service_key_file=Path("/unused/service.key"),
            assistant_user="unused",
        )
        unused = FrappeApiCredential(api_key="unused", api_secret="unused")
        return cls(settings, assistant_credential=unused, service_credential=unused, http_client=http_client)

    def __repr__(self) -> str:
        return f"FrappeRestClient(base_url={self._settings.base_url!r})"

    @property
    def settings(self) -> FrappeRestSettings:
        return self._settings

    @property
    def circuit_open(self) -> bool:
        return self._breaker.is_open

    def close(self) -> None:
        if self._owns_client:
            self._http.close()

    # -- identity ---------------------------------------------------------

    def get_logged_user(self, bearer_token: str) -> str:
        """The user an OAuth bearer token belongs to (``frappe.auth.get_logged_user``)."""

        if not isinstance(bearer_token, str) or not bearer_token or any(ord(c) < 33 for c in bearer_token):
            raise FrappeAuthError("bearer token is malformed")
        body = self._request(
            "GET", "/api/method/frappe.auth.get_logged_user", authorization=f"Bearer {bearer_token}"
        )
        user = body.get("message")
        if not isinstance(user, str) or not user or user == "Guest":
            raise FrappeAuthError("bearer token names no user")
        return user

    def introspect_token(self, token: str) -> TokenIntrospection:
        """``frappe.integrations.oauth2.introspect_token`` for an access token (no credential sent).

        Read-only, so it is retried like a GET.  The token travels only in the
        form body; it never enters an error.  ``active`` means only "not
        revoked" (see ``oauth.py``): the caller checks ``exp`` and the user.
        """

        if not isinstance(token, str) or not token or any(ord(c) < 33 for c in token):
            raise FrappeAuthError("bearer token is malformed")
        body = self._request(
            "POST",
            "/api/method/frappe.integrations.oauth2.introspect_token",
            authorization="",
            form_body={"token": token, "token_type_hint": "access_token"},
            idempotent=True,
        )
        return parse_token_introspection(body)

    # -- generic documents ------------------------------------------------

    def get_document(self, doctype: str, name: str, *, principal: Principal) -> dict[str, Any]:
        body = self._request("GET", _resource_path(doctype, name), principal=principal)
        return _data_object(body)

    def list_documents(
        self,
        doctype: str,
        *,
        principal: Principal,
        filters: Sequence[Sequence[Any]] = (),
        fields: Sequence[str] = ("name",),
        order_by: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_LIST_LIMIT:
            raise ValueError("list limit is out of range")
        params: dict[str, str] = {
            "filters": json.dumps([list(item) for item in filters], ensure_ascii=False, separators=(",", ":")),
            "fields": json.dumps(list(fields), separators=(",", ":")),
            "limit_page_length": str(limit),
        }
        if order_by is not None:
            params["order_by"] = order_by
        body = self._request("GET", _resource_path(doctype), principal=principal, params=params)
        rows = body.get("data")
        if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(row, dict) for row in rows):
            raise FrappeProtocolError("Frappe list response is invalid")
        return rows

    # -- Raven (assistant principal) ---------------------------------------

    def get_channel(self, channel_id: str) -> dict[str, Any]:
        return self.get_document("Raven Channel", channel_id, principal="assistant")

    def list_channel_members(self, channel_id: str, *, limit: int = 10) -> list[str]:
        rows = self.list_documents(
            "Raven Channel Member",
            principal="assistant",
            filters=(("channel_id", "=", channel_id),),
            fields=("user_id",),
            limit=limit,
        )
        members = [row.get("user_id") for row in rows]
        if not all(isinstance(member, str) and member for member in members):
            raise FrappeProtocolError("Frappe channel members are invalid")
        return members  # type: ignore[return-value]

    def list_direct_message_channels(self) -> list[dict[str, Any]]:
        """The assistant's DM channels (``raven.api.raven_channel.get_all_channels``), newest activity first.

        Raven scopes ``get_list`` of ``Raven Message`` to the caller's own rows
        and ``Raven Channel Member`` to the caller's own membership
        (``raven/permissions.py``), so the assistant finds its students' DMs
        through Raven's own member API, which returns each DM's
        ``dm_user_1``/``dm_user_2`` and ``last_message_timestamp``.
        """

        body = self._request(
            "POST", "/api/method/raven.api.raven_channel.get_all_channels", principal="assistant",
            json_body={"hide_archived": True}, idempotent=True,
        )
        message = body.get("message")
        channels = message.get("dm_channels") if isinstance(message, dict) else None
        if not isinstance(channels, list) or not all(isinstance(row, dict) for row in channels):
            raise FrappeProtocolError("Frappe get_all_channels response is invalid")
        return channels

    def list_dm_threads(self, *, limit: int, start_after: int = 0) -> list[dict[str, Any]]:
        """The assistant's human (non-AI) threads, latest activity first (W6, 2026-11-05).

        ``raven.api.threads.get_all_threads`` (Raven 3 ``fac2b92``): threads
        the caller is a member of.  ``create_thread`` on a message of a DM
        adds the DM peer, so a thread a student opens in the assistant's DM
        lists here.  Each row carries the thread channel's ``name``,
        ``is_dm_thread``, ``last_message_timestamp`` and its root message's
        ``channel_id`` (the parent DM).  ``fetch_members`` is off: members are
        read per thread only when it is proven (``thread_members``).
        """

        if not 1 <= limit <= _MAX_LIST_LIMIT or start_after < 0:
            raise ValueError("thread page is out of range")
        body = self._request(
            "GET", "/api/method/raven.api.threads.get_all_threads", principal="assistant",
            params={"is_ai_thread": "0", "start_after": str(start_after), "limit": str(limit),
                    "fetch_members": "false"},
        )
        rows = body.get("message")
        if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(row, dict) for row in rows):
            raise FrappeProtocolError("Frappe get_all_threads response is invalid")
        return rows

    def thread_members(self, thread_id: str) -> frozenset[str]:
        """Every member of one thread (``raven.api.threads.get_thread_details``)."""

        body = self._request(
            "GET", "/api/method/raven.api.threads.get_thread_details", principal="assistant",
            params={"thread_id": thread_id},
        )
        message = body.get("message")
        members = message.get("members") if isinstance(message, dict) else None
        if not isinstance(members, dict) or not all(isinstance(user, str) and user for user in members):
            raise FrappeProtocolError("Frappe get_thread_details response is invalid")
        return frozenset(members)

    def create_thread(self, message_id: str) -> str:
        """Open a thread on one message as the assistant; returns the thread id (2026-11-09).

        ``raven.api.threads.create_thread`` (Raven 3 ``fac2b92``, whitelisted
        POST; the ``Raven User`` role may create a ``Raven Channel``).  The
        thread channel is named after its root message, and in a DM Raven adds
        the message's author as the second member.  Not retried by the client:
        a second call for the same message is refused as a duplicate, and the
        caller re-reads the message (``is_thread``) instead.
        """

        body = self._request(
            "POST", "/api/method/raven.api.threads.create_thread", principal="assistant",
            json_body={"message_id": message_id},
        )
        message = body.get("message")
        thread_id = message.get("thread_id") if isinstance(message, dict) else None
        if thread_id != message_id:
            raise FrappeProtocolError("Frappe create_thread response is invalid")
        return thread_id

    def channel_messages(
        self, channel_id: str, *, limit: int, base_message: str | None = None
    ) -> list[dict[str, Any]]:
        """Messages of one channel the assistant is a member of, newest first.

        ``raven.api.chat_stream.get_messages``: the latest ``limit`` messages,
        or, with ``base_message``, about ``limit / 2`` on each side of it (the
        newer half includes it).  ``update_last_visit`` is off, so a read never
        writes to Raven.  Every row carries ``owner``, ``content``,
        ``message_type``, ``file`` and ``message_batch_id``.
        """

        if not 1 <= limit <= _MAX_LIST_LIMIT:
            raise ValueError("channel message limit is out of range")
        payload: dict[str, Any] = {"channel_id": channel_id, "limit": limit, "update_last_visit": False}
        if base_message is not None:
            payload["base_message"] = base_message
        body = self._request(
            "POST", "/api/method/raven.api.chat_stream.get_messages", principal="assistant",
            json_body=payload, idempotent=True,
        )
        message = body.get("message")
        rows = message.get("messages") if isinstance(message, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise FrappeProtocolError("Frappe get_messages response is invalid")
        return rows

    def older_channel_messages(self, channel_id: str, *, from_message: str, limit: int) -> list[dict[str, Any]]:
        """``raven.api.chat_stream.get_older_messages``: up to ``limit`` messages before one, newest first."""

        if not 1 <= limit <= _MAX_LIST_LIMIT:
            raise ValueError("channel message limit is out of range")
        body = self._request(
            "POST", "/api/method/raven.api.chat_stream.get_older_messages", principal="assistant",
            json_body={"channel_id": channel_id, "from_message": from_message, "limit": limit}, idempotent=True,
        )
        message = body.get("message")
        rows = message.get("messages") if isinstance(message, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise FrappeProtocolError("Frappe get_older_messages response is invalid")
        return rows

    def get_message(self, message_id: str) -> dict[str, Any]:
        return self.get_document("Raven Message", message_id, principal="assistant")

    def list_messages(
        self,
        *,
        filters: Sequence[Sequence[Any]],
        fields: Sequence[str] = MESSAGE_FIELDS,
        order_by: str = "modified asc",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return self.list_documents(
            "Raven Message", principal="assistant", filters=filters, fields=fields, order_by=order_by, limit=limit
        )

    def send_message(
        self,
        channel_id: str,
        text_html: str,
        *,
        linked_message: str | None = None,
        json_content: Mapping[str, Any] | None = None,
        send_silently: bool = False,
    ) -> dict[str, Any]:
        """``raven.api.raven_message.send_message``; returns the new message doc."""

        payload: dict[str, Any] = {
            "channel_id": channel_id,
            "text": text_html,
            "is_reply": 1 if linked_message else 0,
            "linked_message": linked_message,
            "json_content": dict(json_content) if json_content is not None else None,
            "send_silently": 1 if send_silently else 0,
        }
        body = self._request(
            "POST", "/api/method/raven.api.raven_message.send_message", principal="assistant", json_body=payload
        )
        message = body.get("message")
        if not isinstance(message, dict) or not isinstance(message.get("name"), str) or not message["name"]:
            raise FrappeProtocolError("Frappe send_message response is invalid")
        return message

    def edit_message(self, message_id: str, text_html: str) -> dict[str, Any]:
        """``PUT /api/resource/Raven Message/<id>``; only the owner may edit."""

        body = self._request(
            "PUT", _resource_path("Raven Message", message_id), principal="assistant", json_body={"text": text_html}
        )
        return _data_object(body)

    def download_file(self, file_url: str, *, principal: Principal = "assistant", limit: int | None = None) -> bytes:
        """Bytes of a ``/private/files/...`` (or ``/files/...``) URL, bounded.

        ``principal`` is the assistant for a chat attachment and the service
        user for an LMS attachment (review-fix-a); ``limit`` defaults to
        ``FRAPPE_REST_MAX_FILE_BYTES``.
        """

        if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 1):
            raise ValueError("file byte limit is invalid")
        return self._request(
            "GET",
            _file_path(file_url),
            principal=principal,
            raw=True,
            limit=self._settings.max_file_bytes if limit is None else limit,
        )

    # -- LMS and users (service principal) --------------------------------

    def get_user(self, user: str) -> dict[str, Any]:
        return self.get_document("User", user, principal="service")

    def list_enrollments(self, user: str, *, course: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        filters: list[tuple[str, str, str]] = [("member", "=", user)]
        if course is not None:
            filters.append(("course", "=", course))
        return self.list_documents(
            "LMS Enrollment", principal="service", filters=filters, fields=("course", "progress"), limit=limit
        )

    def list_student_records(self, user: str, *, limit: int = 2) -> list[dict[str, Any]]:
        """Education ``Student`` rows linked to ``user`` (WS2, ``has_student_record``)."""

        return self.list_documents(
            "Student", principal="service", filters=(("user", "=", user),), fields=("name", "enabled"), limit=limit
        )

    def get_course(self, course: str) -> dict[str, Any]:
        return self.get_document("LMS Course", course, principal="service")

    def list_course_lessons(self, course: str, *, names: Sequence[str], limit: int = 100) -> list[dict[str, Any]]:
        return self.list_documents(
            "Course Lesson",
            principal="service",
            filters=(("course", "=", course), ("name", "in", list(names))),
            fields=("name", "chapter", "course"),
            limit=limit,
        )

    # -- transport --------------------------------------------------------

    def _request(
        self,
        method: str,
        path: str,
        *,
        principal: Principal | None = None,
        authorization: str | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        form_body: Mapping[str, str] | None = None,
        raw: bool = False,
        limit: int | None = None,
        idempotent: bool | None = None,
    ) -> Any:
        """One bounded call; ``authorization=""`` sends no ``Authorization`` header (a guest method).

        Every call, whatever its end, writes one ``frappe_call`` line (module docstring).
        """

        route_label = _route_label(method, path)
        record = _CallRecord()
        started = time.monotonic()
        try:
            result = self._request_with_retries(
                method, path, record, principal=principal, authorization=authorization, params=params,
                json_body=json_body, form_body=form_body, raw=raw, limit=limit, idempotent=idempotent,
            )
        except Exception as error:
            _log_call(route_label, record, started, error, method=method)
            raise
        _log_call(route_label, record, started, None, method=method)
        return result

    def _request_with_retries(
        self,
        method: str,
        path: str,
        record: _CallRecord,
        *,
        principal: Principal | None,
        authorization: str | None,
        params: Mapping[str, str] | None,
        json_body: Mapping[str, Any] | None,
        form_body: Mapping[str, str] | None,
        raw: bool,
        limit: int | None,
        idempotent: bool | None,
    ) -> Any:
        header = authorization if authorization is not None else self._credentials[principal or ""].authorization()
        headers = {"Accept": "application/json" if not raw else "*/*"}
        if header:
            headers["Authorization"] = header
        content: bytes | None = None
        if json_body is not None:
            content = json.dumps(dict(json_body), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif form_body is not None:
            content = urlencode(dict(form_body)).encode("ascii")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        idempotent = method in _IDEMPOTENT_METHODS if idempotent is None else idempotent
        url = self._settings.base_url + path
        byte_limit = limit if limit is not None else self._settings.max_response_bytes
        attempts = self._settings.max_retries + 1
        for attempt in range(attempts):
            try:
                self._breaker.before_call()
            except CircuitOpen:
                record.circuit_open = True
                raise
            record.attempts = attempt + 1
            outcome = self._attempt(method, url, headers, params, content, byte_limit)
            if outcome is _TOO_LARGE:
                self._breaker.record_success()
                raise FrappeProtocolError("Frappe response exceeds its byte limit")
            if isinstance(outcome, _TransportFailure):
                # Raised outside the ``except`` block on purpose: the httpx
                # exception (whose text can hold the URL) is not even kept as
                # ``__context__``.
                self._breaker.record_failure()
                if (idempotent or outcome.never_sent) and attempt + 1 < attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                raise FrappeUnavailable("Frappe is unreachable")
            status, body_bytes, response_headers = outcome
            record.http_status = status
            if status >= 500:
                self._breaker.record_failure()
                if idempotent and attempt + 1 < attempts:
                    self._sleep(self._backoff(attempt))
                    continue
                raise FrappeUnavailable(
                    "Frappe answered with a server error",
                    status=status,
                    exc_type=_exc_type(body_bytes),
                    retry_after_seconds=_retry_after(response_headers.get("retry-after")),
                )
            self._breaker.record_success()
            if status >= 400:
                raise _client_error(status, body_bytes, response_headers)
            if not 200 <= status < 300:
                raise FrappeProtocolError("Frappe answered with an unexpected status", status=status)
            if raw:
                return body_bytes
            try:
                parsed = json.loads(body_bytes)
            except (ValueError, UnicodeDecodeError):
                raise FrappeProtocolError("Frappe response is not JSON", status=status) from None
            if not isinstance(parsed, dict):
                raise FrappeProtocolError("Frappe response is not an object", status=status)
            return parsed
        raise FrappeUnavailable("Frappe is unreachable")  # pragma: no cover - loop always returns or raises

    def _attempt(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        content: bytes | None,
        byte_limit: int,
    ) -> Any:
        try:
            return self._send(method, url, headers, params, content, byte_limit)
        except _BodyTooLarge:
            return _TOO_LARGE
        except httpx.TransportError as error:
            return _TransportFailure(never_sent=isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)))

    def _send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        content: bytes | None,
        byte_limit: int,
    ) -> tuple[int, bytes, httpx.Headers]:
        timeout = httpx.Timeout(self._settings.request_timeout_seconds, connect=self._settings.connect_timeout_seconds)
        with self._http.stream(
            method, url, headers=dict(headers), params=params, content=content, timeout=timeout
        ) as response:
            limit = byte_limit if 200 <= response.status_code < 300 else _MAX_ERROR_BODY_BYTES
            declared = response.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > limit and 200 <= response.status_code < 300:
                raise _BodyTooLarge
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > limit:
                    if 200 <= response.status_code < 300:
                        raise _BodyTooLarge
                    break
                chunks.append(chunk)
            return response.status_code, b"".join(chunks), response.headers

    def _backoff(self, attempt: int) -> float:
        return min(self._settings.backoff_max_seconds, self._settings.backoff_seconds * (2**attempt))


class _BodyTooLarge(Exception):
    pass


_TOO_LARGE = object()


@dataclass(frozen=True, slots=True)
class _TransportFailure:
    never_sent: bool


def _code_label(text: str) -> str:
    label = _LABEL_UNSAFE.sub("_", text.lower()).strip("_")[:_LABEL_MAX].rstrip("_")
    return label if label and label[0].isalpha() else "unknown_route"


def _route_label(method: str, path: str) -> str:
    """The Frappe method of a call as a code label; never a document name or a file path.

    ``/api/method/raven.api.chat_stream.get_messages`` -> ``get_messages``;
    ``GET /api/resource/Raven Message/<name>`` -> ``get_raven_message``
    (``list_`` without a name, ``update_`` for a PUT); a file -> ``download_file``.
    """

    if path.startswith(_METHOD_PREFIX):
        return _code_label(path[len(_METHOD_PREFIX):].rsplit(".", 1)[-1])
    if path.startswith(_RESOURCE_PREFIX):
        parts = path[len(_RESOURCE_PREFIX):].split("/")
        verb = "list" if len(parts) == 1 else {"GET": "get", "PUT": "update", "DELETE": "delete"}.get(method, "post")
        return _code_label(f"{verb}_{unquote(parts[0])}")
    if path.startswith(_FILE_PREFIXES):
        return "download_file"
    return "unknown_route"


def _log_call(route_label: str, record: _CallRecord, started: float, error: BaseException | None, *, method: str = "unknown") -> None:
    """The one ``frappe_call`` line of a call (allowlisted fields only)."""

    fields: dict[str, Any] = {
        "route_label": route_label,
        "duration_ms": max(int((time.monotonic() - started) * 1000), 0),
        "attempts": record.attempts,
        "outcome": "success" if error is None else "failure",
    }
    if operational_stages_enabled():
        fields["http_method"] = method
    if record.http_status is not None:
        fields["http_status"] = record.http_status
    if error is not None:
        fields["error_class"] = type(error).__name__
    if record.circuit_open:
        fields["refusal_reason"] = "circuit_open"
    log_metric("frappe_call", **fields)


def _log_circuit_transition(transition: CircuitTransition) -> None:
    log_metric("frappe_call", route_label="circuit_breaker", transition=transition,
               outcome="failure" if transition == "circuit_opened" else "success")


def _resource_path(doctype: str, name: str | None = None) -> str:
    for value in (doctype, name):
        if value is not None and (not isinstance(value, str) or not value or len(value) > 255 or any(ord(c) < 32 for c in value)):
            raise ValueError("Frappe document identifier is invalid")
    path = "/api/resource/" + quote(doctype, safe="")
    return path if name is None else path + "/" + quote(name, safe="")


def _file_path(file_url: str) -> str:
    if not isinstance(file_url, str) or any(ord(c) < 33 for c in file_url.replace(" ", "x")):
        raise ValueError("Frappe file URL is invalid")
    parsed = urlsplit(file_url)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("Frappe file URL must be a site-relative path")
    path = parsed.path
    if not path.startswith(_FILE_PREFIXES) or ".." in path.split("/") or path.endswith("/"):
        raise ValueError("Frappe file URL must name a file under /files or /private/files")
    return quote(path, safe="/%")


def _data_object(body: Mapping[str, Any]) -> dict[str, Any]:
    data = body.get("data")
    if not isinstance(data, dict):
        raise FrappeProtocolError("Frappe document response is invalid")
    return data


def _exc_type(body: bytes) -> str | None:
    try:
        parsed = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return None
    return parsed.get("exc_type") if isinstance(parsed, dict) else None


def _retry_after(value: str | None) -> int:
    if value is None:
        return 1
    try:
        return min(max(int(value, 10), 1), 60)
    except ValueError:
        return 1


def _client_error(status: int, body: bytes, headers: httpx.Headers) -> Exception:
    exc_type = _exc_type(body)
    if status == 401:
        return FrappeAuthError("Frappe refused the credential", status=status, exc_type=exc_type)
    if status == 403:
        return FrappePermissionDenied("Frappe denied the request", status=status, exc_type=exc_type)
    if status == 404:
        return FrappeNotFound("Frappe document was not found", status=status, exc_type=exc_type)
    if status == 429:
        return FrappeRateLimited(
            "Frappe rate-limited the request",
            status=status,
            exc_type=exc_type,
            retry_after_seconds=_retry_after(headers.get("retry-after")),
        )
    return FrappeRequestRejected("Frappe rejected the request", status=status, exc_type=exc_type)
