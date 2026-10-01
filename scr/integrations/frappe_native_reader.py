"""S2S client for bridge-verified Raven source and history evidence.

It uses the existing private callback destination and token.  No browser
identity, Raven credential, or direct Frappe database connection enters this
process.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from scr.integrations.raven_job_contract import CALLBACK_TOKEN_HEADER, RavenDeliverySettings
from scr.shared.service_auth import ServiceAuthConfigurationError, ServiceAuthError, ServiceAuthSettings, ServicePurpose, legacy_development_mode_enabled, sign_service_request
from scr.integrations.raven_native_source import (
    RavenNativeSourceCandidate,
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
    RavenNativeSourceAdapter,
    VerifiedRavenSource,
)
from scr.stores.access.backend_client import StudentAccessContext


class NativeVerifiedHistoryWindow(tuple):
    """Chronological sources plus whether the bounded window omits older rows."""

    def __new__(cls, sources: tuple[VerifiedRavenSource, ...], has_more_before: bool):
        value = tuple.__new__(cls, sources)
        value.has_more_before = has_more_before
        return value


@dataclass(frozen=True)
class FrappeNativeReaderSettings:
    """Derived sibling endpoints for the configured private bridge callback."""

    source_url: str
    history_url: str
    conversation_url: str
    page_url: str
    callback_token: str = field(repr=False)
    callback_host: str | None = None
    service_auth_settings: ServiceAuthSettings | None = field(default=None, repr=False)
    site: str | None = None
    connect_timeout_seconds: float = 10.0
    request_timeout_seconds: float = 30.0

    @classmethod
    def from_delivery_settings(
        cls,
        settings: RavenDeliverySettings,
        *,
        service_auth_settings: ServiceAuthSettings | None = None,
        site: str | None = None,
    ) -> "FrappeNativeReaderSettings":
        return cls(
            source_url=_bridge_method_url(settings.callback_url, "resolve_native_source"),
            history_url=_bridge_method_url(settings.callback_url, "native_history_window"),
            conversation_url=_bridge_method_url(settings.callback_url, "native_conversation"),
            page_url=_bridge_method_url(settings.callback_url, "native_history_page"),
            callback_token=settings.callback_token,
            callback_host=settings.callback_host,
            service_auth_settings=service_auth_settings,
            site=site,
            connect_timeout_seconds=settings.connect_timeout_seconds,
            request_timeout_seconds=settings.request_timeout_seconds,
        )


class FrappeNativeRavenClient:
    """Synchronous resolver port; callers run it outside the API event loop."""

    def __init__(self, settings: FrappeNativeReaderSettings, *, client: httpx.Client | None = None) -> None:
        self._settings = settings
        self._owns_client = client is None
        self._client = client or httpx.Client(follow_redirects=False)

    def resolve(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        message_id: str,
    ) -> RavenNativeSourceCandidate:
        payload = self._post(
            self._settings.source_url,
            {
                "owner_user_id": access.user_id,
                "channel_id": channel_id,
                "message_id": message_id,
                # Adapter applies the exact expected-role check after parsing.
                "expected_role": "user",
            },
        )
        return _candidate(payload, site=site)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self, *, url: str, payload: dict[str, Any], body: bytes) -> dict[str, str]:
        auth = self._settings.service_auth_settings
        if auth is not None and auth.mode == "signed":
            site = self._settings.site
            if not site:
                raise RavenNativeSourceDenied("signed native reader site is not configured")
            owner = payload.get("owner_user_id")
            channel = payload.get("channel_id")
            if not isinstance(owner, str) or not isinstance(channel, str):
                raise RavenNativeSourceDenied("native reader routing claims are invalid")
            try:
                return sign_service_request(
                    settings=auth,
                    purpose=ServicePurpose.NATIVE_READ,
                    site=site,
                    method="POST",
                    transport_url=url,
                    body=body,
                    owner_user_id=owner,
                    channel_id=channel,
                    effective_authority=self._settings.callback_host,
                )
            except (ServiceAuthConfigurationError, ServiceAuthError) as error:
                raise RavenNativeSourceDenied("native reader signing is unavailable") from error
        if not legacy_development_mode_enabled():
            raise RavenNativeSourceDenied("legacy native reader authentication is disabled")
        headers = {CALLBACK_TOKEN_HEADER: self._settings.callback_token, "content-type": "application/json"}
        if self._settings.callback_host is not None:
            headers["Host"] = self._settings.callback_host
        return headers

    def _post(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            response = self._client.post(
                url,
                headers=self._headers(url=url, payload=payload, body=body),
                content=body,
                timeout=httpx.Timeout(self._settings.request_timeout_seconds, connect=self._settings.connect_timeout_seconds),
            )
        except httpx.HTTPError as error:
            raise RavenNativeSourceUnavailable("native Raven bridge is unavailable") from error
        if response.status_code in {401, 403, 404}:
            raise RavenNativeSourceDenied("native Raven bridge denied the source")
        if response.status_code == 429 or response.status_code >= 500:
            raise RavenNativeSourceUnavailable(
                "native Raven bridge is unavailable",
                retry_after_seconds=_retry_after_seconds(response.headers.get("Retry-After")),
            )
        if not 200 <= response.status_code < 300:
            raise RavenNativeSourceDenied("native Raven bridge rejected the source")
        try:
            body = response.json()
        except (ValueError, json.JSONDecodeError) as error:
            raise RavenNativeSourceDenied("native Raven bridge returned invalid evidence") from error
        result = body.get("message") if isinstance(body, dict) and isinstance(body.get("message"), dict) else body
        if not isinstance(result, dict):
            raise RavenNativeSourceDenied("native Raven bridge returned invalid evidence")
        return result


class FrappeNativeRavenHistory:
    """Trusted history port backed only by the bridge's callback-token reader."""

    def __init__(self, *, adapter: RavenNativeSourceAdapter, resolver: FrappeNativeRavenClient) -> None:
        self._adapter = adapter
        self._resolver = resolver

    def history_through_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        limit: int,
        expected_final_role: Literal["user", "assistant"] = "user",
    ) -> NativeVerifiedHistoryWindow:
        if not 1 <= limit <= 100:
            raise RavenNativeSourceDenied("native history limit is invalid")
        payload = self._resolver._post(
            self._resolver._settings.history_url,
            {
                "owner_user_id": access.user_id,
                "channel_id": channel_id,
                "message_id": message_id,
                "expected_final_role": expected_final_role,
                "limit": limit,
            },
        )
        raw_sources = payload.get("sources")
        has_more_before = payload.get("has_more_before")
        if not isinstance(raw_sources, list) or not isinstance(has_more_before, bool) or not raw_sources or len(raw_sources) > limit:
            raise RavenNativeSourceDenied("native Raven bridge returned invalid history")
        sources = tuple(
            self._adapter.verify_candidate(
                access=access,
                channel_id=channel_id,
                message_id=_required_identifier(raw.get("message_id"), "message_id"),
                candidate=_candidate(raw, site=self._adapter.site),
                expected_role=raw.get("role"),
            )
            for raw in raw_sources
            if isinstance(raw, dict)
        )
        if len(sources) != len(raw_sources):
            raise RavenNativeSourceDenied("native Raven bridge returned invalid history")
        _validate_window(sources, expected_message_id=message_id, expected_role=expected_final_role)
        return NativeVerifiedHistoryWindow(sources, has_more_before)

    def list_page(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        before: Any | None,
        limit: int,
    ) -> Any:
        """Return a verified, newest-first page for the canonical native facade."""

        from scr.integrations.raven_native_history import NativeHistoryCursor, NativeHistoryPage

        if not 1 <= limit <= 100:
            raise RavenNativeSourceDenied("native history limit is invalid")
        if before is not None and not isinstance(before, NativeHistoryCursor):
            raise RavenNativeSourceDenied("native history cursor is invalid")
        request = {
            "owner_user_id": access.user_id,
            "channel_id": channel_id,
            "limit": limit,
        }
        if before is not None:
            timestamp = before.timestamp
            if not isinstance(timestamp, datetime) or timestamp.tzinfo is None or timestamp.utcoffset() is None:
                raise RavenNativeSourceDenied("native history cursor is invalid")
            request["before_timestamp"] = timestamp.astimezone(UTC).isoformat().replace("+00:00", "Z")
            request["before_message_id"] = before.message_id
        payload = self._resolver._post(self._resolver._settings.page_url, request)
        raw_sources = payload.get("sources")
        has_more = payload.get("has_more")
        if not isinstance(raw_sources, list) or len(raw_sources) > limit or not isinstance(has_more, bool):
            raise RavenNativeSourceDenied("native Raven bridge returned invalid history page")
        sources: list[VerifiedRavenSource] = []
        for raw in raw_sources:
            if not isinstance(raw, dict):
                raise RavenNativeSourceDenied("native Raven bridge returned invalid history page")
            role = raw.get("role")
            if role not in {"user", "assistant"}:
                raise RavenNativeSourceDenied("native Raven bridge returned invalid history page")
            sources.append(
                self._adapter.verify_candidate(
                    access=access,
                    channel_id=channel_id,
                    message_id=_required_identifier(raw.get("message_id"), "message_id"),
                    candidate=_candidate(raw, site=self._adapter.site),
                    expected_role=role,
                )
            )
        _validate_newest_page(tuple(sources), before=before)
        if has_more and not sources:
            raise RavenNativeSourceDenied("native history page cannot advance without a cursor")
        return NativeHistoryPage(messages=tuple(sources), has_more=has_more)

    def resolve_verified_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: Literal["user", "assistant"],
    ) -> VerifiedRavenSource:
        payload = self._resolver._post(
            self._resolver._settings.source_url,
            {
                "owner_user_id": access.user_id,
                "channel_id": channel_id,
                "message_id": message_id,
                "expected_role": expected_role,
            },
        )
        return self._adapter.verify_candidate(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            candidate=_candidate(payload, site=self._adapter.site),
            expected_role=expected_role,
        )

    def get_conversation(self, *, access: StudentAccessContext, channel_id: str) -> Any:
        """Supply C's read facade without inventing a channel title."""

        from scr.integrations.raven_native_history import NativeConversationMetadata

        payload = self._resolver._post(
            self._resolver._settings.conversation_url,
            {"owner_user_id": access.user_id, "channel_id": channel_id},
        )
        try:
            metadata = NativeConversationMetadata(
                owner_user_id=_required_identifier(payload.get("owner_user_id"), "owner_user_id"),
                site=_required_identifier(payload.get("site"), "site"),
                conversation_channel_id=_required_identifier(payload.get("conversation_channel_id"), "conversation_channel_id"),
                assigned_bot_id=_required_identifier(payload.get("assigned_bot_id"), "assigned_bot_id"),
                created_at=_datetime(payload.get("created_at")),
                last_activity_at=_datetime(payload.get("last_activity_at")),
                last_activity_is_creation_fallback=payload.get("last_activity_is_creation_fallback"),
            )
        except (TypeError, ValueError) as error:
            raise RavenNativeSourceDenied("native Raven bridge returned invalid conversation") from error
        if (
            metadata.owner_user_id != access.user_id
            or metadata.site != self._adapter.site
            or metadata.conversation_channel_id != channel_id
            or not isinstance(metadata.last_activity_is_creation_fallback, bool)
        ):
            raise RavenNativeSourceDenied("native Raven bridge denied the conversation")
        return metadata


def _bridge_method_url(callback_url: str, method: str) -> str:
    parsed = urlsplit(callback_url)
    marker = "/api/method/raven_chat_bridge.events.deliver_job_result"
    if not parsed.path.endswith(marker):
        raise ValueError("RAVEN_BRIDGE_CALLBACK_URL must name deliver_job_result for native reader composition")
    path = parsed.path[: -len(marker)] + f"/api/method/raven_chat_bridge.native_reader.{method}"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _candidate(value: Any, *, site: str) -> RavenNativeSourceCandidate:
    if not isinstance(value, dict):
        raise RavenNativeSourceDenied("native Raven bridge returned invalid evidence")
    try:
        return RavenNativeSourceCandidate(
            owner_user_id=_required_identifier(value.get("owner_user_id"), "owner_user_id"),
            assigned_bot_id=_required_identifier(value.get("assigned_bot_id"), "assigned_bot_id"),
            conversation_channel_id=_required_identifier(value.get("conversation_channel_id"), "conversation_channel_id"),
            message_channel_id=_required_identifier(value.get("message_channel_id"), "message_channel_id"),
            source_title=value.get("source_title") if value.get("source_title") is None or isinstance(value.get("source_title"), str) else _invalid(),
            channel_created_at=_datetime(value.get("channel_created_at")),
            channel_last_activity_at=_datetime(value.get("channel_last_activity_at")) if value.get("channel_last_activity_at") is not None else None,
            message_id=_required_identifier(value.get("message_id"), "message_id"),
            content=value.get("content") if isinstance(value.get("content"), str) else _invalid(),
            content_type=value.get("content_type") if value.get("content_type") in {"plain", "html", "text_fallback"} else _invalid(),
            message_created_at=_datetime(value.get("message_created_at")),
            role=value.get("role") if value.get("role") in {"user", "assistant"} else _invalid(),
            source_revision=value.get("source_revision", 0),
        )
    except (TypeError, ValueError) as error:
        raise RavenNativeSourceDenied("native Raven bridge returned invalid evidence") from error


def _validate_newest_page(sources: tuple[VerifiedRavenSource, ...], *, before: Any | None) -> None:
    previous: tuple[datetime, str] | None = None
    before_key = None
    if before is not None:
        before_key = (before.timestamp, before.message_id)
    seen: set[str] = set()
    for source in sources:
        key = (source.message_created_at, source.message_id)
        if source.message_id in seen or (previous is not None and key >= previous):
            raise RavenNativeSourceDenied("native Raven bridge history page is not newest-first")
        if before_key is not None and key >= before_key:
            raise RavenNativeSourceDenied("native Raven bridge history page violates cursor boundary")
        seen.add(source.message_id)
        previous = key


def _validate_window(
    sources: tuple[VerifiedRavenSource, ...], *, expected_message_id: str, expected_role: str
) -> None:
    prior: tuple[datetime, str] | None = None
    for source in sources:
        key = (source.message_created_at, source.message_id)
        if prior is not None and key <= prior:
            raise RavenNativeSourceDenied("native Raven bridge history is not chronological")
        prior = key
    terminal = sources[-1]
    if terminal.message_id != expected_message_id or terminal.role != expected_role:
        raise RavenNativeSourceDenied("native Raven bridge history has an invalid terminal source")


def _datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp is invalid")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must be UTC-aware")
    return parsed


def _required_identifier(value: Any, _: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 255 or value != value.strip():
        raise ValueError("identifier is invalid")
    return value


def _invalid():
    raise ValueError("field is invalid")


# Kept as a narrow port spelling for existing injection-oriented tests.
FrappeNativeRavenResolver = FrappeNativeRavenClient

@dataclass
class NativeRavenRuntimePorts:
    """Explicitly owned bridge reader resources for one API/worker process."""

    source_adapter: RavenNativeSourceAdapter
    history_provider: FrappeNativeRavenHistory
    client: FrappeNativeRavenClient

    def close(self) -> None:
        self.client.close()


def build_native_raven_runtime_ports(
    *,
    site: str,
    delivery_settings: RavenDeliverySettings | None = None,
    client: httpx.Client | None = None,
    service_auth_settings: ServiceAuthSettings | None = None,
) -> NativeRavenRuntimePorts:
    """Build native evidence ports solely from existing callback configuration."""

    active = delivery_settings or RavenDeliverySettings.from_environment()
    reader = FrappeNativeRavenClient(
        FrappeNativeReaderSettings.from_delivery_settings(
            active, service_auth_settings=service_auth_settings, site=site
        ),
        client=client,
    )
    adapter = RavenNativeSourceAdapter(site=site, resolver=reader)
    return NativeRavenRuntimePorts(
        source_adapter=adapter,
        history_provider=FrappeNativeRavenHistory(adapter=adapter, resolver=reader),
        client=reader,
    )


def install_native_raven_job_lifecycle(app: Any) -> NativeRavenRuntimePorts:
    """Install the native acceptance lifecycle only when its feature gate is on.

    The caller already constructed normal Raven dependencies. This replacement
    has no generic-owner fallback: all native acceptance first traverses the
    bridge callback-token reader.
    """

    if not getattr(app.state, "raven_native_persistence_enabled", False):
        raise RuntimeError("native Raven persistence is disabled")
    session_factory = getattr(app.state, "raven_chat_session_factory", None)
    chat_service = getattr(app.state, "chat_service", None)
    settings = getattr(app.state, "raven_chat_settings", None)
    if session_factory is None or chat_service is None or settings is None:
        raise RuntimeError("native Raven lifecycle requires configured chat runtime")
    from scr.DB.crud.jobs import RagChatJobNativeStore
    from scr.integrations.raven_job_service import RavenJobRuntimeSettings, RavenJobService
    from scr.integrations.raven_native_source import RavenNativeJobLifecycle

    ports = build_native_raven_runtime_ports(
        site=settings.site,
        service_auth_settings=getattr(app.state, "raven_service_auth_settings", None),
    )
    runtime = RavenJobRuntimeSettings.from_environment()
    job_service = RavenJobService(
        session_factory=session_factory,
        adapter=chat_service._adapter,
        global_queue_limit=runtime.global_queue_limit,
        owner_queue_limit=runtime.owner_queue_limit,
        native_acceptor_factory=lambda: RagChatJobNativeStore(session_factory),
        stream_publisher=getattr(app.state, "raven_stream_publisher", None),
    )
    app.state.raven_job_service = job_service
    app.state.raven_native_job_lifecycle = RavenNativeJobLifecycle(
        source_adapter=ports.source_adapter,
        job_service=job_service,
    )
    # Canonical native routes consume this complete verified read facade.  It
    # has no projection-ID or browser-owner fallback and shares the same
    # callback-token bridge client as acceptance and worker context.
    from scr.integrations.raven_native_history import (
        NativeRavenReadFacade,
        SqlAlchemyNativeConversationStateReader,
    )

    app.state.raven_native_history_provider = ports.history_provider
    app.state.raven_native_read_facade = NativeRavenReadFacade(
        site=settings.site,
        conversation_provider=ports.history_provider,
        history_provider=ports.history_provider,
        state_reader=SqlAlchemyNativeConversationStateReader(session_factory),
    )
    # Native persistence has now installed the complete, callback-token-backed
    # reader used by the canonical chat resources.  Set this only after the
    # facade exists: a partially configured native runtime must fail closed
    # rather than silently read legacy Chat/Message projections.
    app.state.raven_native_read_enabled = True
    app.state.raven_native_runtime_ports = ports
    return ports


def _retry_after_seconds(value: str | None) -> int:
    """Use only bounded delta-seconds retry hints from a transient bridge response."""

    if value is None:
        return 1
    try:
        parsed = int(value, 10)
    except (TypeError, ValueError):
        return 1
    return min(max(parsed, 1), 60)
