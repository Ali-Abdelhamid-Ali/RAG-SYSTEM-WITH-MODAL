"""Direct Frappe/Raven REST integration (``raven`` slice, WS1 of 2026-10-29).

The public API of the package.  ``composition.py`` is not re-exported: it is
the composition root's module that chooses between these adapters and the
legacy bridge ones by ``RAVEN_INTEGRATION_MODE``.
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
from scr.integrations.frappe_rest.identity import (
    FrappeRestStudentDirectory,
    FrappeStudentFacts,
    StudentDirectoryDenied,
    StudentDirectoryError,
    StudentDirectoryUnavailable,
)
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
    RavenIntegrationMode,
    RavenIntegrationSettings,
)

__all__ = [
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
    "FrappeRestRavenHistory",
    "FrappeRestRavenReader",
    "FrappeRestReplyPublisher",
    "FrappeRestSettings",
    "FrappeRestSettingsError",
    "FrappeRestStudentDirectory",
    "FrappeStudentFacts",
    "FrappeUnavailable",
    "Principal",
    "PublishedReply",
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
