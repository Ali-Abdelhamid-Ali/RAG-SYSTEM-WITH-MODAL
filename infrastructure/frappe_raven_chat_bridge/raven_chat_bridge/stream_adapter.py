"""Frappe-session adapter for the dedicated Raven stream relay.

It contains no provisioning and no Custom Field creation.  It derives every
subscription from the authenticated Frappe session and a server-side Raven
binding check, then sends a short local IPC command to the dedicated relay.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid5

import frappe

from .provisioning import has_configured_student_role
from .service_auth import BridgeServiceAuthError, signed_stream_headers
from .stream_relay import NativeBindingAuthorizer, RavenStreamRelay, RealtimePublisher, StreamRelayError, StreamSubscription, send_control_subscription

_RAVEN_PERSISTENCE_NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")


@dataclass(frozen=True, slots=True)
class NativeBinding:
    site: str
    owner_user_id: str
    channel_id: str
    question_message_id: str
    bot_id: str
    question_digest: str
    source_revision: int = 0


class FrappeRealtimePublisher(RealtimePublisher):
    """Publish in a bounded worker thread with fresh Frappe site context."""

    def __init__(self, site: str) -> None:
        self._site = site

    async def publish(self, *, user: str, event: dict[str, Any]) -> None:
        import asyncio

        await asyncio.to_thread(self._publish_in_thread, user, dict(event))

    def _publish_in_thread(self, user: str, event: dict[str, Any]) -> None:
        import frappe

        # Never share Frappe's request-local DB connection with the relay's
        # worker thread. This merely establishes the site context for realtime.
        frappe.init(site=self._site)
        try:
            frappe.connect()
            frappe.publish_realtime("raven_assistant_stream", event, user=user)
        finally:
            frappe.destroy()


class FrappeNativeBindingAuthorizer(NativeBindingAuthorizer):
    """Relay-side bounded recheck in a fresh Frappe site/thread context."""

    def __init__(self, site: str) -> None:
        self._site = site

    async def verify(self, subscription: StreamSubscription) -> bool:
        import asyncio

        # The relay event loop must not run Frappe DB reads synchronously. Each
        # recheck gets a fresh connection and context; no request-local Frappe
        # connection is shared with the relay thread.
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._verify_in_thread, subscription), timeout=1.0
            )
        except (Exception, asyncio.TimeoutError):
            return False

    def _verify_in_thread(self, subscription: StreamSubscription) -> bool:
        import frappe

        try:
            frappe.init(site=self._site)
            frappe.connect()
            # Start a fresh read view before every TTL recheck. The relay makes
            # no DB writes, so rollback only ends an old Repeatable Read view.
            frappe.db.rollback()
            binding = _resolve_native_binding(
                site=subscription.site,
                owner_user_id=subscription.owner_user_id,
                channel_id=subscription.channel_id,
                question_message_id=subscription.question_message_id,
            )
            return (
                binding.site == subscription.site
                and binding.owner_user_id == subscription.owner_user_id
                and binding.channel_id == subscription.channel_id
                and binding.question_message_id == subscription.question_message_id
                and binding.bot_id == subscription.bot_id
                and binding.question_digest == subscription.question_digest
                and binding.source_revision == subscription.source_revision
            )
        except Exception:
            return False
        finally:
            with __import__("contextlib").suppress(Exception):
                frappe.destroy()


def configured_relay(*, connector) -> RavenStreamRelay:
    """Build the dedicated relay from server configuration; it is never a web request."""
    import frappe

    signed_mode = frappe.conf.get("raven_service_auth_mode") == "signed"
    return RavenStreamRelay(
        stream_url=_stream_url(),
        service_token=None if signed_mode else _development_stream_token(),
        site=_site(),
        connector=connector,
        authorizer=FrappeNativeBindingAuthorizer(_site()),
        publisher=FrappeRealtimePublisher(_site()),
        header_provider=(lambda: _signed_stream_headers(_stream_url(), _site())) if signed_mode else None,
        auth_ttl_seconds=_auth_ttl_seconds(),
    )


@frappe.whitelist(methods=["POST"])
def subscribe_stream(channel_id: str, question_message_id: str) -> dict[str, str]:
    """Register one active native question without exposing the FastAPI WS to a browser."""
    user = _session_student()
    _identifier(channel_id, "Raven channel")
    _identifier(question_message_id, "Raven message")
    subscription = _derived_subscription(user=user, channel_id=channel_id, question_message_id=question_message_id)
    send_control_subscription(_control_socket_path(), subscription)
    # This only confirms local relay registration. It never means a model call,
    # generation, or final Raven message exists.
    return {"status": "requested", "job_id": subscription.job_id}


@frappe.whitelist(methods=["POST"])
def subscribe_active_streams(channel_id: str) -> dict[str, object]:
    """Auto-register recent active questions for a native thread open/send.

    Browser code supplies only its current channel. The server derives the Frappe
    user, filters its own native sources, and independently authorizes each one.
    It is a bounded registration, not polling and not a model/job submission.
    """
    import frappe

    user = _session_student()
    _identifier(channel_id, "Raven channel")
    source_ids = _active_source_ids(user=user, channel_id=channel_id)
    job_ids: list[str] = []
    for source_id in source_ids:
        subscription = _derived_subscription(user=user, channel_id=channel_id, question_message_id=source_id)
        send_control_subscription(_control_socket_path(), subscription)
        job_ids.append(subscription.job_id)
    return {"status": "requested", "job_ids": job_ids}


def _derived_subscription(*, user: str, channel_id: str, question_message_id: str) -> StreamSubscription:
    binding = _resolve_native_binding(
        site=_site(), owner_user_id=user, channel_id=channel_id, question_message_id=question_message_id
    )
    return StreamSubscription(
        job_id=_job_id(binding.site, binding.channel_id, binding.question_message_id, binding.source_revision),
        site=binding.site,
        owner_user_id=binding.owner_user_id,
        channel_id=binding.channel_id,
        question_message_id=binding.question_message_id,
        bot_id=binding.bot_id,
        question_digest=binding.question_digest,
        source_revision=binding.source_revision,
    )


def _session_student() -> str:
    import frappe

    user = getattr(frappe.session, "user", None)
    if not isinstance(user, str) or not user or user in {"Guest", "Administrator"}:
        raise frappe.PermissionError("An authenticated Raven student session is required")
    if not has_configured_student_role(user) or frappe.db.get_value("User", user, "enabled") != 1:
        raise frappe.PermissionError("An authenticated Raven student session is required")
    return user


def _active_source_ids(*, user: str, channel_id: str) -> list[str]:
    """Current-bridge compatibility only; post-merge injects a native resolver."""
    import frappe

    resolver_path = frappe.conf.get("raven_chat_stream_active_source_resolver")
    if isinstance(resolver_path, str) and resolver_path:
        values = frappe.get_attr(resolver_path)(site=_site(), owner_user_id=user, channel_id=channel_id)
        if not isinstance(values, (list, tuple)) or any(not isinstance(value, str) for value in values):
            raise frappe.ValidationError("Raven stream source resolver returned an invalid result")
        return list(values[:4])

    from .provisioning import HANDOFF_CHANNEL_FIELD, HANDOFF_STATE_FIELD

    meta = frappe.get_meta("Raven Message")
    if not meta.has_field(HANDOFF_STATE_FIELD) or not meta.has_field(HANDOFF_CHANNEL_FIELD):
        # Do not infer managed messages from arbitrary native membership.
        raise frappe.ValidationError("Raven stream source resolver must be configured")
    active_states = ("pending", "retryable", "accepted", "queued", "dispatching", "generating", "delivering")
    rows = frappe.get_all(
        "Raven Message",
        # The root question which creates an AI thread remains physically in
        # its parent DM.  The bridge stores its verified target thread in the
        # handoff field, which is therefore the only safe conversation lookup
        # for both that root and later in-thread follow-ups.
        filters={HANDOFF_CHANNEL_FIELD: channel_id, "owner": user, "is_bot_message": 0, HANDOFF_STATE_FIELD: ["in", active_states]},
        pluck="name",
        order_by="creation desc",
        limit_page_length=4,
    )
    return [value for value in rows if isinstance(value, str)]


def _resolve_native_binding(*, site: str, owner_user_id: str, channel_id: str, question_message_id: str) -> NativeBinding:
    """Use a post-merge resolver when configured, otherwise read legacy binding safely.

    The compatibility path reads the currently installed Raven mapping only. It
    never calls provisioning, ensure functions, hooks, or Custom Field DDL.  It
    is intentionally replaceable because the immutable-Raven merge requires a
    different durable binding contract before this code can be deployed there.
    """
    import frappe

    resolver_path = frappe.conf.get("raven_chat_stream_binding_resolver")
    if isinstance(resolver_path, str) and resolver_path:
        result = frappe.get_attr(resolver_path)(
            site=site,
            owner_user_id=owner_user_id,
            channel_id=channel_id,
            question_message_id=question_message_id,
        )
        return _coerce_binding(result, site, owner_user_id, channel_id, question_message_id)
    return _legacy_binding(site, owner_user_id, channel_id, question_message_id)


def _legacy_binding(site: str, owner_user_id: str, channel_id: str, question_message_id: str) -> NativeBinding:
    """Read-only compatibility for a validated existing bridge installation."""
    import frappe
    from raven_chat_bridge import events

    if frappe.db.get_value("User", owner_user_id, "enabled") != 1:
        raise frappe.PermissionError("Raven student is unavailable")
    if not frappe.has_permission("Raven Channel", "read", channel_id, user=owner_user_id):
        raise frappe.PermissionError("Raven channel is unavailable")
    source = frappe.get_doc("Raven Message", question_message_id)
    question = events._text(source)
    bot = events._authorized_request(channel_id, owner_user_id, question_message_id, question)
    bot_id = getattr(bot, "name", None) if bot is not None else None
    if not isinstance(bot_id, str) or not bot_id:
        raise frappe.PermissionError("Raven assistant binding is unavailable")
    revision = getattr(source, "rag_chat_source_revision", 0)
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise frappe.PermissionError("Raven source revision is unavailable")
    return NativeBinding(site, owner_user_id, channel_id, question_message_id, bot_id, events._question_digest(question), revision)


def _coerce_binding(value: Any, site: str, owner: str, channel: str, question: str) -> NativeBinding:
    if isinstance(value, NativeBinding):
        binding = value
    elif isinstance(value, dict):
        binding = NativeBinding(
            site=value.get("site", ""),
            owner_user_id=value.get("owner_user_id", ""),
            channel_id=value.get("channel_id", ""),
            question_message_id=value.get("question_message_id", ""),
            bot_id=value.get("bot_id", ""),
            question_digest=value.get("question_digest", ""),
            source_revision=value.get("source_revision", 0),
        )
    else:
        raise RuntimeError("Raven stream binding resolver returned an invalid result")
    if (
        binding.site != site
        or binding.owner_user_id != owner
        or binding.channel_id != channel
        or binding.question_message_id != question
        or not isinstance(binding.bot_id, str)
        or not binding.bot_id
        or not isinstance(binding.question_digest, str)
        or len(binding.question_digest) != 64
        or any(char not in "0123456789abcdef" for char in binding.question_digest)
        or isinstance(binding.source_revision, bool)
        or not isinstance(binding.source_revision, int)
        or binding.source_revision < 0
    ):
        raise RuntimeError("Raven stream binding resolver rejected the source")
    return binding


def _job_id(site: str, channel_id: str, question_message_id: str, source_revision: int = 0) -> str:
    if isinstance(source_revision, bool) or not isinstance(source_revision, int) or not 0 <= source_revision <= 2_147_483_647:
        raise frappe.ValidationError("Raven source revision is invalid")
    values = ["raven-job-v1" if source_revision == 0 else "raven-job-v2", site.strip(), channel_id.strip(), question_message_id.strip()]
    if source_revision:
        values.append(source_revision)
    name = json.dumps(
        values,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return str(uuid5(_RAVEN_PERSISTENCE_NAMESPACE, name))


def _site() -> str:
    import frappe

    value = getattr(frappe.local, "site", None)
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise frappe.ValidationError("Raven site identity is required")
    return value


def _stream_url() -> str:
    import frappe

    value = frappe.conf.get("raven_chat_stream_url")
    if not isinstance(value, str) or not value:
        raise frappe.ValidationError("Raven stream URL must be configured")
    return value


def _control_socket_path() -> str:
    import frappe

    value = frappe.conf.get("raven_chat_stream_control_socket")
    if not isinstance(value, str) or not value.startswith("/") or len(value) > 100:
        raise frappe.ValidationError("Raven stream relay is unavailable")
    return value


def _required_conf(name: str, minimum: int) -> str:
    import frappe

    value = frappe.conf.get(name)
    if not isinstance(value, str) or len(value) < minimum:
        raise frappe.ValidationError(f"{name} must be configured")
    return value


def _auth_ttl_seconds() -> float:
    import frappe

    value = frappe.conf.get("raven_chat_stream_auth_ttl_seconds", 60)
    try:
        value = float(value)
    except (TypeError, ValueError):
        raise frappe.ValidationError("Raven stream authorization TTL is invalid") from None
    if not 15 <= value <= 60:
        raise frappe.ValidationError("Raven stream authorization TTL must be 15..60 seconds")
    return value


def _signed_stream_headers(stream_url: str, site: str) -> dict[str, str]:
    try:
        return signed_stream_headers(stream_url=stream_url, site=site)
    except BridgeServiceAuthError:
        raise frappe.ValidationError("Raven stream service authentication is unavailable") from None


def _development_stream_token() -> str:
    import frappe

    if frappe.conf.get("raven_service_auth_mode") != "development":
        raise frappe.ValidationError("Raven stream service authentication is required")
    return _required_conf("raven_chat_stream_service_token", 32)


def _identifier(value: str, label: str) -> None:
    import frappe

    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise frappe.ValidationError(f"{label} is invalid")
