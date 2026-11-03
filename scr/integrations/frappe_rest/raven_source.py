"""Raven source, history and image evidence over the standard REST API (WS1).

The REST replacement of ``frappe_native_reader.FrappeNativeRavenClient`` and
``FrappeNativeRavenHistory``.  It satisfies the same ports, with the same
method signatures:

* ``RavenNativeSourceResolver.resolve`` (``raven_native_source``);
* ``NativeRavenHistoryProvider`` and ``NativeRavenConversationProvider``
  (``raven_native_history``);
* the image-resolver methods ``resolve_image_reference`` and
  ``read_verified_image`` that ``RavenNativeJobLifecycle`` and the dispatcher
  call.

How a source is proven (instead of the deleted bridge's checks)
---------------------------------------------------------------
Every read uses the assistant account, so Frappe's own permissions already
limit it to channels the assistant belongs to.  On top of that each call
proves that the channel is a direct message whose members are exactly the
student and the assistant, that the message lives in that channel, and that
its owner is one of the two (``user`` / ``assistant``).  Only ``Text``
messages are transcript; their ``content`` field is Raven's plain text.
Frappe timestamps are naive in the site's time zone
(``FRAPPE_REST_SITE_TIMEZONE``) and are returned as aware UTC.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from scr.integrations.frappe_native_reader import NativeVerifiedHistoryWindow
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import FrappeRestError, FrappeUnavailable
from scr.integrations.frappe_rest.parsing import (
    FrappeValueError,
    frappe_bool,
    frappe_datetime,
    message_source_revision,
    required_name,
    sniff_image_media_type,
)
from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
from scr.shared.image_input import ImageInputRefused, ImageInputSettings, prepare_question_image
from scr.integrations.raven_native_history import (
    NativeConversationMetadata,
    NativeHistoryCursor,
    NativeHistoryPage,
)
from scr.integrations.raven_native_source import (
    RavenNativeSourceAdapter,
    RavenNativeSourceCandidate,
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
    VerifiedRavenSource,
)
from scr.stores.access import StudentAccessContext

__all__ = [
    "FrappeRestRavenHistory",
    "FrappeRestRavenReader",
    "RestNativeRavenRuntimePorts",
    "build_rest_native_raven_ports",
]

Role = Literal["user", "assistant"]
_TEXT = "Text"
_IMAGE = "Image"
# Rows that share a creation timestamp with a cursor are dropped client-side,
# so a page asks for a few more than it returns.
_TIE_SLACK = 16
_MAX_HISTORY_LIMIT = 100


@contextmanager
def _as_source_errors() -> Iterator[None]:
    """Map client errors onto the source port's two error kinds."""

    try:
        yield
    except FrappeUnavailable as error:
        raise RavenNativeSourceUnavailable(
            "Frappe REST is unavailable", retry_after_seconds=error.retry_after_seconds
        ) from None
    except FrappeRestError:
        raise RavenNativeSourceDenied("Frappe REST denied the source") from None
    except (FrappeValueError, ValueError, TypeError, KeyError):
        raise RavenNativeSourceDenied("Frappe REST returned invalid evidence") from None


@dataclass(frozen=True, slots=True)
class _ProvenChannel:
    channel_id: str
    created_at: datetime
    last_activity_at: datetime | None


class FrappeRestRavenReader:
    """``RavenNativeSourceResolver`` + image reader over Raven REST."""

    def __init__(self, client: FrappeRestClient, *, image_settings: ImageInputSettings | None = None) -> None:
        self._client = client
        self._assistant = client.settings.assistant_user
        self._zone = client.settings.zone
        #: How a downloaded image becomes the image MedMO reads (``scr.shared.image_input``).
        self._image_settings = image_settings or ImageInputSettings()

    @property
    def assistant_user(self) -> str:
        return self._assistant

    def close(self) -> None:
        self._client.close()

    # -- RavenNativeSourceResolver ----------------------------------------

    def resolve(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        message_id: str,
    ) -> RavenNativeSourceCandidate:
        del site  # the adapter binds the site; Frappe REST has one site per base URL
        with _as_source_errors():
            channel = self.prove_channel(access=access, channel_id=channel_id)
            return self.message_candidate(message_id, access=access, channel=channel)

    # -- image reader -----------------------------------------------------

    def resolve_image_reference(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        question_message_id: str,
        question_source_revision: int,
        attachment_id: str,
    ) -> NativeImageAttachmentReference:
        with _as_source_errors():
            channel = self.prove_channel(access=access, channel_id=channel_id)
            question = self.message_candidate(question_message_id, access=access, channel=channel)
            if question.role != "user" or question.source_revision != question_source_revision:
                raise RavenNativeSourceDenied("native question changed or is not the student's")
            file_url = self._student_image_file(access=access, channel=channel, attachment_id=attachment_id)
            content = self._prepared(self._client.download_file(file_url))
            media_type = sniff_image_media_type(content)
            try:
                return NativeImageAttachmentReference(
                    attachment_id=attachment_id,
                    source_message_id=question_message_id,
                    source_revision=question_source_revision,
                    server_handle=file_url,
                    media_type=media_type,  # type: ignore[arg-type]
                    byte_size=len(content),
                    sha256=sha256(content).hexdigest(),
                )
            except ValueError:
                raise RavenNativeSourceDenied("native image is not an accepted image") from None

    def read_verified_image(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        reference: NativeImageAttachmentReference,
    ) -> VerifiedNativeImageAttachment:
        with _as_source_errors():
            channel = self.prove_channel(access=access, channel_id=channel_id)
            file_url = self._student_image_file(
                access=access, channel=channel, attachment_id=reference.attachment_id
            )
            if file_url != reference.server_handle:
                raise RavenNativeSourceDenied("native image evidence changed")
            content = self._prepared(self._client.download_file(file_url))
            try:
                return VerifiedNativeImageAttachment(reference=reference, content=content)
            except ValueError:
                raise RavenNativeSourceDenied("native image evidence changed") from None

    def _prepared(self, content: bytes) -> bytes:
        """The model-ready JPEG of a downloaded image (the same bytes on every read)."""

        try:
            return prepare_question_image(content, self._image_settings)
        except ImageInputRefused:
            raise RavenNativeSourceDenied("native image is not an accepted image") from None

    # -- shared proofs (also used by the history provider) -----------------

    def prove_channel(self, *, access: StudentAccessContext, channel_id: str) -> _ProvenChannel:
        """A DM whose members are exactly the student and the assistant."""

        student = required_name(access.user_id)
        if student == self._assistant:
            raise RavenNativeSourceDenied("the assistant cannot be the conversation owner")
        channel = self._client.get_channel(channel_id)
        if required_name(channel.get("name")) != channel_id or not frappe_bool(channel.get("is_direct_message", 0)):
            raise RavenNativeSourceDenied("native channel is not a direct message")
        if set(self._client.list_channel_members(channel_id)) != {student, self._assistant}:
            raise RavenNativeSourceDenied("native channel members are not the student and the assistant")
        last = channel.get("last_message_timestamp")
        return _ProvenChannel(
            channel_id=channel_id,
            created_at=frappe_datetime(channel.get("creation"), self._zone),
            last_activity_at=frappe_datetime(last, self._zone) if last else None,
        )

    def message_candidate(
        self, message_id: str, *, access: StudentAccessContext, channel: _ProvenChannel
    ) -> RavenNativeSourceCandidate:
        """Read one message by name and prove it (see ``candidate``)."""

        return self.candidate(self._client.get_message(message_id), access=access, channel=channel)

    def candidate(
        self, message: dict[str, Any], *, access: StudentAccessContext, channel: _ProvenChannel
    ) -> RavenNativeSourceCandidate:
        """One proven ``Text`` message as the source port's candidate."""

        if required_name(message.get("channel_id")) != channel.channel_id:
            raise RavenNativeSourceDenied("native message is not in the proven channel")
        if message.get("message_type") != _TEXT:
            raise RavenNativeSourceDenied("native message is not text")
        content = message.get("content")
        if not isinstance(content, str) or not content:
            raise RavenNativeSourceDenied("native message has no plain text")
        return RavenNativeSourceCandidate(
            owner_user_id=access.user_id,
            assigned_bot_id=self._assistant,
            conversation_channel_id=channel.channel_id,
            message_channel_id=channel.channel_id,
            source_title=None,
            channel_created_at=channel.created_at,
            channel_last_activity_at=channel.last_activity_at,
            message_id=required_name(message.get("name")),
            content=content,
            content_type="plain",
            message_created_at=frappe_datetime(message.get("creation"), self._zone),
            role=self._role(message, access=access),
            source_revision=message_source_revision(
                content=content, is_edited=frappe_bool(message.get("is_edited", 0))
            ),
        )

    def list_text_messages(
        self, *, channel_id: str, created_at_or_before: datetime, limit: int
    ) -> list[dict[str, Any]]:
        """Newest-first ``Text`` messages of one channel at or before a UTC time."""

        bound = created_at_or_before.astimezone(self._zone).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")
        return self._client.list_messages(
            filters=(
                ("channel_id", "=", channel_id),
                ("message_type", "=", _TEXT),
                ("creation", "<=", bound),
            ),
            order_by="creation desc, name desc",
            limit=limit,
        )

    def _role(self, message: dict[str, Any], *, access: StudentAccessContext) -> Role:
        owner = message.get("owner")
        if owner == access.user_id:
            return "user"
        if owner == self._assistant:
            return "assistant"
        raise RavenNativeSourceDenied("native message owner is not a conversation member")

    def _student_image_file(self, *, access: StudentAccessContext, channel: _ProvenChannel, attachment_id: str) -> str:
        attachment = self._client.get_message(attachment_id)
        if (
            required_name(attachment.get("channel_id")) != channel.channel_id
            or attachment.get("message_type") != _IMAGE
            or attachment.get("owner") != access.user_id
        ):
            raise RavenNativeSourceDenied("native image is not the student's image in this channel")
        return required_name(attachment.get("file"))


class FrappeRestRavenHistory:
    """``NativeRavenHistoryProvider`` + ``NativeRavenConversationProvider`` over REST."""

    def __init__(self, *, adapter: RavenNativeSourceAdapter, reader: FrappeRestRavenReader) -> None:
        self._adapter = adapter
        self._reader = reader

    def history_through_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        limit: int,
        expected_final_role: Literal["user", "assistant"] = "user",
    ) -> NativeVerifiedHistoryWindow:
        _check_limit(limit)
        with _as_source_errors():
            channel = self._reader.prove_channel(access=access, channel_id=channel_id)
            target = self._reader.message_candidate(message_id, access=access, channel=channel)
            rows = self._reader.list_text_messages(
                channel_id=channel_id,
                created_at_or_before=target.message_created_at,
                limit=limit + 1 + _TIE_SLACK,
            )
            target_key = (target.message_created_at, target.message_id)
            eligible = self._newest_first(rows, access=access, channel=channel, at_or_before=target_key)
        if not eligible or eligible[0].message_id != message_id:
            raise RavenNativeSourceDenied("native history does not end at the source")
        window = list(reversed(eligible[:limit]))
        sources = tuple(self._verify(access, channel_id, candidate) for candidate in window)
        terminal = sources[-1]
        if terminal.message_id != message_id or terminal.role != expected_final_role:
            raise RavenNativeSourceDenied("native history has an invalid terminal source")
        return NativeVerifiedHistoryWindow(sources, len(eligible) > limit)

    def list_page(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        before: NativeHistoryCursor | None,
        limit: int,
    ) -> NativeHistoryPage:
        _check_limit(limit)
        if before is not None and (
            not isinstance(before, NativeHistoryCursor)
            or not isinstance(before.timestamp, datetime)
            or before.timestamp.utcoffset() is None
        ):
            raise RavenNativeSourceDenied("native history cursor is invalid")
        with _as_source_errors():
            channel = self._reader.prove_channel(access=access, channel_id=channel_id)
            upper = before.timestamp if before is not None else datetime.now(UTC)
            rows = self._reader.list_text_messages(
                channel_id=channel_id, created_at_or_before=upper, limit=limit + 1 + _TIE_SLACK
            )
            eligible = self._newest_first(
                rows,
                access=access,
                channel=channel,
                before=(before.timestamp.astimezone(UTC), before.message_id) if before is not None else None,
            )
        page = tuple(self._verify(access, channel_id, candidate) for candidate in eligible[:limit])
        return NativeHistoryPage(messages=page, has_more=len(eligible) > limit)

    def resolve_verified_message(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: Literal["user", "assistant"],
    ) -> VerifiedRavenSource:
        with _as_source_errors():
            channel = self._reader.prove_channel(access=access, channel_id=channel_id)
            candidate = self._reader.message_candidate(message_id, access=access, channel=channel)
        return self._adapter.verify_candidate(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            candidate=candidate,
            expected_role=expected_role,
        )

    def get_conversation(self, *, access: StudentAccessContext, channel_id: str) -> NativeConversationMetadata:
        with _as_source_errors():
            channel = self._reader.prove_channel(access=access, channel_id=channel_id)
        return NativeConversationMetadata(
            owner_user_id=access.user_id,
            site=self._adapter.site,
            conversation_channel_id=channel_id,
            assigned_bot_id=self._reader.assistant_user,
            created_at=channel.created_at,
            last_activity_at=channel.last_activity_at or channel.created_at,
            last_activity_is_creation_fallback=channel.last_activity_at is None,
        )

    def _newest_first(
        self,
        rows: list[dict[str, Any]],
        *,
        access: StudentAccessContext,
        channel: _ProvenChannel,
        at_or_before: tuple[datetime, str] | None = None,
        before: tuple[datetime, str] | None = None,
    ) -> list[RavenNativeSourceCandidate]:
        candidates = [self._reader.candidate(row, access=access, channel=channel) for row in rows]
        keyed = sorted(
            ((candidate.message_created_at, candidate.message_id), candidate) for candidate in candidates
        )
        keyed.reverse()
        names = [key[1] for key, _ in keyed]
        if len(set(names)) != len(names):
            raise RavenNativeSourceDenied("native history repeats a message")
        return [
            candidate
            for key, candidate in keyed
            if (at_or_before is None or key <= at_or_before) and (before is None or key < before)
        ]

    def _verify(
        self, access: StudentAccessContext, channel_id: str, candidate: RavenNativeSourceCandidate
    ) -> VerifiedRavenSource:
        return self._adapter.verify_candidate(
            access=access,
            channel_id=channel_id,
            message_id=candidate.message_id,
            candidate=candidate,
            expected_role=candidate.role,
        )


def _check_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= _MAX_HISTORY_LIMIT:
        raise RavenNativeSourceDenied("native history limit is invalid")


@dataclass
class RestNativeRavenRuntimePorts:
    """The same three members as ``frappe_native_reader.NativeRavenRuntimePorts``."""

    source_adapter: RavenNativeSourceAdapter
    history_provider: FrappeRestRavenHistory
    client: FrappeRestRavenReader

    def close(self) -> None:
        self.client.close()


def build_rest_native_raven_ports(
    *, site: str, client: FrappeRestClient, image_settings: ImageInputSettings | None = None,
) -> RestNativeRavenRuntimePorts:
    """Wire the REST reader into the existing source adapter, as the bridge one was."""

    reader = FrappeRestRavenReader(client, image_settings=image_settings)
    adapter = RavenNativeSourceAdapter(site=site, resolver=reader)
    return RestNativeRavenRuntimePorts(
        source_adapter=adapter,
        history_provider=FrappeRestRavenHistory(adapter=adapter, reader=reader),
        client=reader,
    )
