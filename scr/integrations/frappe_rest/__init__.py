"""Direct Frappe/Raven REST integration (``raven`` slice, WS1 of 2026-10-29).

The public API of the package.  ``composition.py``, ``rest_delivery.py`` and
``inbox_runtime.py`` are not re-exported: they are the composition root's
modules (adapter choice by ``RAVEN_INTEGRATION_MODE``, the dispatcher's REST
delivery client, and the inbox process wiring, WS2).
"""

from scr.integrations.frappe_rest.client import MESSAGE_FIELDS, CircuitBreaker, FrappeRestClient, Principal
from scr.integrations.frappe_rest.credentials import FrappeApiCredential, FrappeCredentialError, load_api_credential
from scr.integrations.frappe_rest.delivery import (
    FrappeRestReplyPublisher,
    PublishedReply,
    RavenReplyError,
    RavenReplyPublisher,
    RavenReplyTerminal,
    RavenReplyUnavailable,
    plain_text_to_raven_html,
)
from scr.integrations.frappe_rest.errors import (
    FrappeAuthError,
    FrappeNotFound,
    FrappePermissionDenied,
    FrappeProtocolError,
    FrappeRateLimited,
    FrappeRequestRejected,
    FrappeRestError,
    FrappeUnavailable,
)
from scr.integrations.frappe_rest.inbox import (
    InboxAcceptance,
    InboxCursor,
    InboxCursorStore,
    InboxQuestion,
    InboxQuestionAcceptor,
    InboxUnavailable,
    OpenAnswerJob,
    OpenAnswerJobs,
    RavenInboxPoller,
    RavenInboxReconciler,
    RavenInboxService,
)
from scr.integrations.frappe_rest.identity import (
    FrappeRestStudentDirectory,
    FrappeStudentFacts,
    StudentDirectoryDenied,
    StudentDirectoryError,
    StudentDirectoryUnavailable,
)
from scr.integrations.frappe_rest.lms_changes import (
    LMS_CHANGE_SOURCES,
    LmsChangePoller,
    LmsChangePollRunner,
    LmsChangeReport,
    LmsChangeSink,
)
from scr.integrations.frappe_rest.lms_reader import FrappeRestLmsReader
from scr.integrations.frappe_rest.raven_source import (
    FrappeRestRavenHistory,
    FrappeRestRavenReader,
    RestNativeRavenRuntimePorts,
    build_rest_native_raven_ports,
)
from scr.integrations.frappe_rest.settings import (
    RAVEN_INTEGRATION_MODES,
    FrappeRestSettings,
    FrappeRestSettingsError,
    LmsChangePollSettings,
    LmsRestReaderSettings,
    RavenInboxSettings,
    RavenIntegrationMode,
    RavenIntegrationSettings,
)

__all__ = [
    "LMS_CHANGE_SOURCES",
    "MESSAGE_FIELDS",
    "RAVEN_INTEGRATION_MODES",
    "CircuitBreaker",
    "FrappeApiCredential",
    "FrappeAuthError",
    "FrappeCredentialError",
    "FrappeNotFound",
    "FrappePermissionDenied",
    "FrappeProtocolError",
    "FrappeRateLimited",
    "FrappeRequestRejected",
    "FrappeRestClient",
    "FrappeRestError",
    "FrappeRestLmsReader",
    "FrappeRestRavenHistory",
    "FrappeRestRavenReader",
    "FrappeRestReplyPublisher",
    "FrappeRestSettings",
    "FrappeRestSettingsError",
    "FrappeRestStudentDirectory",
    "FrappeStudentFacts",
    "FrappeUnavailable",
    "InboxAcceptance",
    "InboxCursor",
    "InboxCursorStore",
    "InboxQuestion",
    "InboxQuestionAcceptor",
    "InboxUnavailable",
    "LmsChangePollRunner",
    "LmsChangePollSettings",
    "LmsChangePoller",
    "LmsChangeReport",
    "LmsChangeSink",
    "LmsRestReaderSettings",
    "OpenAnswerJob",
    "OpenAnswerJobs",
    "Principal",
    "PublishedReply",
    "RavenInboxPoller",
    "RavenInboxReconciler",
    "RavenInboxService",
    "RavenInboxSettings",
    "RavenIntegrationMode",
    "RavenIntegrationSettings",
    "RavenReplyError",
    "RavenReplyPublisher",
    "RavenReplyTerminal",
    "RavenReplyUnavailable",
    "RestNativeRavenRuntimePorts",
    "StudentDirectoryDenied",
    "StudentDirectoryError",
    "StudentDirectoryUnavailable",
    "build_rest_native_raven_ports",
    "load_api_credential",
    "plain_text_to_raven_html",
]
