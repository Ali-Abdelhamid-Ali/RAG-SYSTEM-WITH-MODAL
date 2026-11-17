"""Composition root: choose the Raven adapters by ``RAVEN_INTEGRATION_MODE`` (WS1).

* ``legacy_bridge``: the existing bridge clients, built exactly as before
  (``build_native_raven_runtime_ports``, ``RavenLibraryIdentityClient``,
  ``RavenBridgeDeliveryClient``, ``FrappeLmsReader``).  Nothing here changes
  their construction.
* ``rest`` (the default since WS4): the standard Frappe/Raven REST API through
  one shared ``FrappeRestClient`` (one connection pool, one circuit breaker).

Each family implements the same named ports, so callers never learn which one
they got (review-fix-a, CLAUDE.md §11.2): ``StudentIdentityPort``
(``library_access``), ``LmsContentReader`` (``lms_ports``), the message source
``RavenNativeSourceResolver`` / ``NativeRavenHistoryProvider`` and the
dispatcher's ``DeliveryPort`` (``raven_job_contract``).

This module is mapped to the composition root because it is the one place
that joins the ``raven`` adapters to the ``library`` slice's identity types
(``RestLibraryIdentityClient`` below), the same reason
``raven_job_trace_loader.py`` is.

Delivery in ``rest`` mode is two steps ("⏳" then ``PUT``) through the
``delivery.RavenReplyPublisher`` port.  WS2 wires it into the dispatcher
(``dispatcher_delivery_client`` returns ``rest_delivery.RestRavenDeliveryClient``)
and into the inbox poller (``inbox_runtime.py``), which replaces the bridge's
inbound event.

Mobile conversations (WS3, ``scr/integrations/assistant_mobile/``) live in
the same job ledger under ``mobile:`` channels.  In ``rest`` mode the
dispatcher's ports route them away from Raven: ``native_ports`` (given the
session factory) answers their history from ``rag_chat_jobs``, and
``dispatcher_delivery_client`` stores their answers without a Raven call.
Every other channel reaches the Raven adapters unchanged.
"""

from __future__ import annotations

import os

from collections.abc import Callable, Mapping
from dataclasses import replace
from functools import partial
from threading import Lock
from typing import Any
from urllib.parse import urlsplit

from scr.integrations.load_test_identity import LoadTestIdentity, LoadTestIdentitySettings
from scr.helper import MAX_UPLOAD_BYTES
from scr.shared.bidi import BidiSettings
from scr.integrations.assistant_mobile.delivery import MobileStoredDelivery
from scr.shared.image_input import ImageInputSettings
from scr.integrations.assistant_mobile.question_images import (
    ImageBytesStore,
    MobileChannelImageRouter,
    MobileImageStoreSettings,
    MobileQuestionImageResolver,
    forget_question_image,
    mobile_image_store,
)
from scr.integrations.assistant_mobile.channel import (
    MobileChannelDeliveryRouter,
    MobileChannelHistoryRouter,
    MobileTurnHistory,
)
from scr.integrations.dev_identity import LibraryIdentitySourceSettings, StaticStudentIdentity
from scr.integrations.frappe_native_reader import build_native_raven_runtime_ports
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
from scr.integrations.frappe_rest.identity import (
    FrappeRestStudentDirectory,
    StudentDirectoryDenied,
    StudentDirectoryUnavailable,
)
from scr.integrations.frappe_rest.lms_changes import LmsChangePoller, LmsChangeSink
from scr.integrations.frappe_rest.lms_reader import FrappeRestLmsReader
from scr.integrations.frappe_rest.raven_source import build_rest_native_raven_ports
from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient
from scr.integrations.frappe_rest.settings import (
    FrappeRestSettings,
    LmsChangePollSettings,
    LmsRestReaderSettings,
    RavenInboxSettings,
    RavenIntegrationMode,
    RavenIntegrationSettings,
)
from scr.integrations.library_access import (
    LibraryIdentityDenied,
    LibraryIdentityEvidence,
    LibraryIdentityUnavailable,
    library_student_record_required_from_environment,
)
from scr.integrations.lms_contract import MAX_LMS_FILE_BYTES
from scr.integrations.lms_reader import FrappeLmsReader, LmsReaderSettings

__all__ = [
    "RavenIntegration",
    "RestLibraryIdentityClient",
    "raven_integration_for",
    "raven_integration_from_environment",
]

_APP_STATE_ATTRIBUTE = "raven_integration"


class RestLibraryIdentityClient:
    """The bridge identity client's three methods, answered from Frappe REST.

    ``LibraryIdentityEvidence`` gets ``program=None`` and no programme
    courses (REST mode grants only through ``LMS Enrollment``).
    ``has_student_record`` (WS2 decision) is read from the Education
    ``Student`` linked to the user, with the service account, only when
    ``RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD=true`` (the default); a service
    user that may not read ``Student`` denies, with one clear log line.  With
    the variable ``false`` it stays ``None`` and is not read.
    """

    def __init__(self, directory: FrappeRestStudentDirectory) -> None:
        self._directory = directory

    def fetch(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self._evidence(self._call(self._directory.fetch, owner_user_id))

    def fetch_fresh(self, owner_user_id: str) -> LibraryIdentityEvidence:
        return self._evidence(self._call(self._directory.fetch_fresh, owner_user_id))

    def authorize_lms_lessons(self, *, owner_user_id: str, course: str, lessons: tuple[str, ...]) -> frozenset[str]:
        return self._call(
            lambda: self._directory.authorize_lms_lessons(owner_user_id=owner_user_id, course=course, lessons=lessons)
        )

    def close(self) -> None:
        self._directory.close()

    @staticmethod
    def _call(function: Any, *args: Any) -> Any:
        try:
            return function(*args)
        except StudentDirectoryDenied:
            raise LibraryIdentityDenied("library identity evidence was refused") from None
        except StudentDirectoryUnavailable:
            raise LibraryIdentityUnavailable("library identity source is unavailable") from None

    @staticmethod
    def _evidence(facts: Any) -> LibraryIdentityEvidence:
        return LibraryIdentityEvidence(
            owner_user_id=facts.user_id,
            enabled=facts.enabled,
            roles=facts.roles,
            program=None,
            course_source_ids=frozenset(),
            lms_course_ids=facts.lms_course_ids,
            has_student_record=facts.has_student_record,
            account_created=getattr(facts, "account_created", None),
        )


class RavenIntegration:
    """The chosen adapter family.  ``rest`` shares one lazily built client."""

    def __init__(
        self,
        *,
        mode: RavenIntegrationMode,
        rest_settings: FrappeRestSettings | None = None,
        rest_client: FrappeRestClient | None = None,
        inbox_settings: RavenInboxSettings | None = None,
        student_record_required: bool | None = None,
        lms_reader_settings: LmsRestReaderSettings | None = None,
        lms_change_settings: LmsChangePollSettings | None = None,
        identity_source: LibraryIdentitySourceSettings | None = None,
        bidi_settings: BidiSettings | None = None,
    ) -> None:
        if mode == "rest" and rest_settings is None and rest_client is None:
            raise ValueError("rest mode needs FrappeRestSettings")
        self.mode = mode
        self.inbox_settings = inbox_settings if inbox_settings is not None else RavenInboxSettings()
        self.lms_reader_settings = lms_reader_settings if lms_reader_settings is not None else LmsRestReaderSettings()
        self.lms_change_settings = lms_change_settings if lms_change_settings is not None else LmsChangePollSettings()
        self.identity_source = identity_source if identity_source is not None else LibraryIdentitySourceSettings()
        # Plan P3: the bidi isolation of a delivered Arabic answer (default on).
        self.bidi_settings = bidi_settings if bidi_settings is not None else BidiSettings()
        # ``None``: read ``RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD`` once, when
        # the identity client is first built (rest mode only).
        self._student_record_required = student_record_required
        self._rest_settings = rest_settings if rest_settings is not None else getattr(rest_client, "settings", None)
        # An injected client (tests, or a caller that owns the pool) is used as is.
        self._client: FrappeRestClient | None = rest_client
        self._admission_client: FrappeRestClient | None = None
        self._lock = Lock()

    def rest_client(self) -> FrappeRestClient:
        if self.mode != "rest" or self._rest_settings is None:
            raise RuntimeError("the Frappe REST client exists only in rest mode")
        with self._lock:
            if self._client is None:
                self._client = FrappeRestClient.from_settings(self._rest_settings)
            return self._client

    def admission_identity_client(self) -> FrappeRestClient:
        """A dedicated no-retry client for identity checks held under SQL locks.

        The same service credential and verified TLS policy apply. The 3-second
        httpx phase timeout is a configuration bound, not an end-to-end SLA.
        """
        if self.mode != "rest" or self._rest_settings is None:
            raise RuntimeError("the admission identity client exists only in rest mode")
        with self._lock:
            if self._admission_client is None:
                settings = replace(self._rest_settings, max_retries=0,
                    request_timeout_seconds=min(3.0, self._rest_settings.request_timeout_seconds),
                    connect_timeout_seconds=min(3.0, self._rest_settings.connect_timeout_seconds))
                self._admission_client = FrappeRestClient.from_settings(settings)
            return self._admission_client

    def native_ports(
        self, *, site: str, service_auth_settings: Any | None = None,
        session_factory: Callable[[], Any] | None = None, mobile_images: Any | None = None,
    ) -> Any:
        """Source adapter, history provider and image reader for one process.

        WS3: in ``rest`` mode with a ``session_factory`` (the dispatcher), the
        history provider also answers mobile conversations from the ledger.
        """

        if self.mode == "legacy_bridge":
            return build_native_raven_runtime_ports(site=site, service_auth_settings=service_auth_settings)
        ports = build_rest_native_raven_ports(
            site=site, client=self.rest_client(), image_settings=ImageInputSettings.from_environment(),
        )
        if session_factory is None:
            return ports
        ports = replace(ports, history_provider=MobileChannelHistoryRouter(
            raven=ports.history_provider, mobile=MobileTurnHistory(session_factory, site=site),
        ))
        if mobile_images is None:
            return ports
        # 2026-11-03: a mobile question's image is read back from Redis, a Raven one from Raven.
        return replace(ports, client=MobileChannelImageRouter(
            raven=ports.client, mobile=MobileQuestionImageResolver(mobile_images),
        ))

    def mobile_image_store(self, redis_url: str) -> ImageBytesStore:
        """Where a mobile question's image waits (the API writes, the dispatcher reads).

        ``ASSISTANT_MOBILE_IMAGE_STORE``: the chat Redis (default) or a shared
        directory (capacity review 2026-11-09, B9).
        """

        return mobile_image_store(MobileImageStoreSettings.from_environment(os.environ), redis_url=redis_url)

    def library_identity_client(self) -> Any:
        """The library resolver's identity (rest mode only).

        ``LIBRARY_IDENTITY_SOURCE=dev_static`` answers from a local file
        (development only, ``scr/integrations/dev_identity.py``); the default
        reads Frappe REST.
        """

        if self.identity_source.source == "dev_static":
            return StaticStudentIdentity.from_settings(self.identity_source)
        if self._student_record_required is None:
            self._student_record_required = library_student_record_required_from_environment()
        client = RestLibraryIdentityClient(
            FrappeRestStudentDirectory(self.rest_client(), student_record_required=self._student_record_required)
        )
        # Plan 2026-11-10: synthetic ``@load-test.invalid`` students, only while
        # the operator has switched the load test on (``load_test_identity``).
        load_test = LoadTestIdentitySettings.from_environment(os.environ)
        return LoadTestIdentity(client, load_test) if load_test.enabled else client

    def lms_content_reader(self) -> FrappeLmsReader | FrappeRestLmsReader:
        """The ``LmsContentReader`` of this mode (review-fix-a).

        ``legacy_bridge``: the signed bridge client, from ``LmsReaderSettings``
        (``RAVEN_BRIDGE_CALLBACK_URL`` and the native-read keyring), exactly
        as before.  ``rest``: ``FrappeRestLmsReader`` over the shared client
        and the service account.  Both raise ``LmsReaderUnavailable`` /
        ``LmsReaderRejected``.
        """

        if self.mode == "legacy_bridge":
            return FrappeLmsReader(LmsReaderSettings.from_environment())
        return FrappeRestLmsReader(
            self.rest_client(),
            settings=self.lms_reader_settings,
            max_file_bytes=min(MAX_LMS_FILE_BYTES, MAX_UPLOAD_BYTES),
        )

    def lms_change_poller(self, *, cursor_store: Any, sink: LmsChangeSink) -> LmsChangePoller | None:
        """The REST change poller that replaces the bridge's notice, or ``None`` (off, or legacy)."""

        if self.mode != "rest" or not self.lms_change_settings.enabled:
            return None
        client = self.rest_client()
        site = urlsplit(client.settings.base_url).hostname or client.settings.base_url
        return LmsChangePoller(
            client=client, cursor_store=cursor_store, sink=sink, settings=self.lms_change_settings, site=site,
        )

    def reply_publisher(self) -> FrappeRestReplyPublisher:
        """The two-step REST delivery port ("⏳", then the final edit)."""

        return FrappeRestReplyPublisher(self.rest_client())

    def dispatcher_delivery_client(
        self, *, site: str, service_auth_settings: Any | None = None, mobile_images: Any | None = None
    ) -> Any:
        """WS2: revalidate the question over REST, then the placeholder and its final edit."""

        if self.mode != "rest":
            raise RuntimeError("the REST delivery client exists only in rest mode")
        del service_auth_settings
        ports = build_rest_native_raven_ports(site=site, client=self.rest_client())
        # WS3: a mobile job's answer is stored, never posted to Raven.
        forget = partial(forget_question_image, mobile_images) if mobile_images is not None else None
        return MobileChannelDeliveryRouter(RestRavenDeliveryClient(
            source_adapter=ports.source_adapter,
            publisher=self.reply_publisher(),
            superseded_text=self.inbox_settings.superseded_text,
            present_text=self.bidi_settings.present,
        ), mobile=MobileStoredDelivery(forget_image=forget))

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
            admission, self._admission_client = self._admission_client, None
        try:
            if client is not None:
                client.close()
        finally:
            if admission is not None:
                admission.close()


def raven_integration_from_environment(environ: Mapping[str, str] | None = None) -> RavenIntegration:
    """Read the mode (and, for ``rest``, every ``FRAPPE_REST_*`` setting) once."""

    mode = RavenIntegrationSettings.from_environment(environ).mode
    if mode == "legacy_bridge":
        return RavenIntegration(mode=mode)
    return RavenIntegration(
        mode=mode,
        rest_settings=FrappeRestSettings.from_environment(environ),
        inbox_settings=RavenInboxSettings.from_environment(environ),
        lms_reader_settings=LmsRestReaderSettings.from_environment(environ),
        lms_change_settings=LmsChangePollSettings.from_environment(environ),
        identity_source=LibraryIdentitySourceSettings.from_environment(environ),
        bidi_settings=BidiSettings.from_environment(environ),
    )


def raven_integration_for(app: Any) -> RavenIntegration:
    """The integration installed on ``app.state``; built from the environment once."""

    integration = getattr(app.state, _APP_STATE_ATTRIBUTE, None)
    if not isinstance(integration, RavenIntegration):
        integration = raven_integration_from_environment()
        setattr(app.state, _APP_STATE_ATTRIBUTE, integration)
    return integration
