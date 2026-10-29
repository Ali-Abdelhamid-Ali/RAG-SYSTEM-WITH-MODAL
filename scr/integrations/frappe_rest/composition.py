"""Composition root: choose the Raven adapters by ``RAVEN_INTEGRATION_MODE`` (WS1).

* ``legacy_bridge`` (the default): the existing bridge clients, built exactly
  as before (``build_native_raven_runtime_ports``, ``RavenLibraryIdentityClient``,
  ``RavenBridgeDeliveryClient``).  Nothing here changes their construction.
* ``rest``: the standard Frappe/Raven REST API through one shared
  ``FrappeRestClient`` (one connection pool, one circuit breaker).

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

from collections.abc import Callable, Mapping
from dataclasses import replace
from threading import Lock
from typing import Any

from scr.integrations.assistant_mobile.channel import (
    MobileChannelDeliveryRouter,
    MobileChannelHistoryRouter,
    MobileTurnHistory,
)
from scr.integrations.frappe_native_reader import build_native_raven_runtime_ports
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.delivery import FrappeRestReplyPublisher
from scr.integrations.frappe_rest.identity import (
    FrappeRestStudentDirectory,
    StudentDirectoryDenied,
    StudentDirectoryUnavailable,
)
from scr.integrations.frappe_rest.raven_source import build_rest_native_raven_ports
from scr.integrations.frappe_rest.rest_delivery import RestRavenDeliveryClient
from scr.integrations.frappe_rest.settings import (
    FrappeRestSettings,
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
    ) -> None:
        if mode == "rest" and rest_settings is None and rest_client is None:
            raise ValueError("rest mode needs FrappeRestSettings")
        self.mode = mode
        self.inbox_settings = inbox_settings if inbox_settings is not None else RavenInboxSettings()
        # ``None``: read ``RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD`` once, when
        # the identity client is first built (rest mode only).
        self._student_record_required = student_record_required
        self._rest_settings = rest_settings if rest_settings is not None else getattr(rest_client, "settings", None)
        # An injected client (tests, or a caller that owns the pool) is used as is.
        self._client: FrappeRestClient | None = rest_client
        self._lock = Lock()

    def rest_client(self) -> FrappeRestClient:
        if self.mode != "rest" or self._rest_settings is None:
            raise RuntimeError("the Frappe REST client exists only in rest mode")
        with self._lock:
            if self._client is None:
                self._client = FrappeRestClient.from_settings(self._rest_settings)
            return self._client

    def native_ports(
        self, *, site: str, service_auth_settings: Any | None = None,
        session_factory: Callable[[], Any] | None = None,
    ) -> Any:
        """Source adapter, history provider and image reader for one process.

        WS3: in ``rest`` mode with a ``session_factory`` (the dispatcher), the
        history provider also answers mobile conversations from the ledger.
        """

        if self.mode == "legacy_bridge":
            return build_native_raven_runtime_ports(site=site, service_auth_settings=service_auth_settings)
        ports = build_rest_native_raven_ports(site=site, client=self.rest_client())
        if session_factory is None:
            return ports
        return replace(ports, history_provider=MobileChannelHistoryRouter(
            raven=ports.history_provider, mobile=MobileTurnHistory(session_factory, site=site),
        ))

    def library_identity_client(self) -> RestLibraryIdentityClient:
        """REST identity for the library resolver (rest mode only)."""

        if self._student_record_required is None:
            self._student_record_required = library_student_record_required_from_environment()
        return RestLibraryIdentityClient(
            FrappeRestStudentDirectory(self.rest_client(), student_record_required=self._student_record_required)
        )

    def reply_publisher(self) -> FrappeRestReplyPublisher:
        """The two-step REST delivery port ("⏳", then the final edit)."""

        return FrappeRestReplyPublisher(self.rest_client())

    def dispatcher_delivery_client(self, *, site: str, service_auth_settings: Any | None = None) -> Any:
        """WS2: revalidate the question over REST, then the placeholder and its final edit."""

        if self.mode != "rest":
            raise RuntimeError("the REST delivery client exists only in rest mode")
        del service_auth_settings
        ports = build_rest_native_raven_ports(site=site, client=self.rest_client())
        # WS3: a mobile job's answer is stored, never posted to Raven.
        return MobileChannelDeliveryRouter(RestRavenDeliveryClient(
            source_adapter=ports.source_adapter,
            publisher=self.reply_publisher(),
            superseded_text=self.inbox_settings.superseded_text,
        ))

    def close(self) -> None:
        with self._lock:
            client, self._client = self._client, None
        if client is not None:
            client.close()


def raven_integration_from_environment(environ: Mapping[str, str] | None = None) -> RavenIntegration:
    """Read the mode (and, for ``rest``, every ``FRAPPE_REST_*`` setting) once."""

    mode = RavenIntegrationSettings.from_environment(environ).mode
    if mode == "legacy_bridge":
        return RavenIntegration(mode=mode)
    return RavenIntegration(
        mode=mode,
        rest_settings=FrappeRestSettings.from_environment(environ),
        inbox_settings=RavenInboxSettings.from_environment(environ),
    )


def raven_integration_for(app: Any) -> RavenIntegration:
    """The integration installed on ``app.state``; built from the environment once."""

    integration = getattr(app.state, _APP_STATE_ATTRIBUTE, None)
    if not isinstance(integration, RavenIntegration):
        integration = raven_integration_from_environment()
        setattr(app.state, _APP_STATE_ATTRIBUTE, integration)
    return integration
