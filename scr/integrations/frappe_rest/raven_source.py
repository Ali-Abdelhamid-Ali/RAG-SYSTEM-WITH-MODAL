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
student and the assistant -- or a thread the student opened on a message of
that DM, whose members are exactly the two (W6, 2026-11-05; a thread is its
own conversation) -- that the message lives in that channel, and that its
owner is one of the two (``user`` / ``assistant``).  A thread's root message
lives in the parent DM but opens the thread (Raven shows it at its top): it is
the thread's first message, and the only one allowed outside the thread's own
channel (2026-11-09, ``reply_threads``: the assistant opens a thread on each
new DM question, so the question is that root).  Only ``Text``
messages are transcript; their ``content`` field is Raven's plain text.
Frappe timestamps are naive in the site's time zone
(``FRAPPE_REST_SITE_TIMEZONE``) and are returned as aware UTC.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from typing import Any, Literal

from scr.integrations.frappe_native_reader import NativeVerifiedHistoryWindow
from scr.integrations.frappe_rest.client import FrappeRestClient
from scr.integrations.frappe_rest.errors import FrappeRestError, FrappeUnavailable
from scr.integrations.frappe_rest.identity import TtlCache
from scr.integrations.frappe_rest.parsing import (
    FrappeValueError,
    frappe_bool,
    frappe_datetime,
    is_question_image_message,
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
    RavenNativeImageUnsupported,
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
# Rows that share a creation timestamp with a cursor are dropped client-side,
# so a page asks for a few more than it returns.
_TIE_SLACK = 16
_MAX_HISTORY_LIMIT = 100
#: The most messages one ``get_messages`` window asks for.
_MAX_CHANNEL_WINDOW = 2 * (_MAX_HISTORY_LIMIT + 1 + _TIE_SLACK)


def _created_at(row: dict[str, Any], zone: Any) -> datetime | None:
    """A row's ``creation`` as aware UTC; ``None`` when it is unreadable (the row is skipped)."""

    try:
        return frappe_datetime(row.get("creation"), zone)
    except FrappeValueError:
        return None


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
    #: The DM a proven thread hangs off (W6); ``None`` for the DM itself.
    parent_channel_id: str | None = None
    #: A proven thread's root message, read while proving it (2026-11-09).
    root_message: dict[str, Any] | None = field(default=None, compare=False)

    def is_root(self, message: dict[str, Any]) -> bool:
        """Whether ``message`` is this thread's root: named after the thread, in its parent DM."""

        return (
            self.parent_channel_id is not None
            and message.get("name") == self.channel_id
            and message.get("channel_id") == self.parent_channel_id
        )


class FrappeRestRavenReader:
    """``RavenNativeSourceResolver`` + image reader over Raven REST."""

    def __init__(self, client: FrappeRestClient, *, image_settings: ImageInputSettings | None = None) -> None:
        self._client = client
        self._assistant = client.settings.assistant_user
        self._zone = client.settings.zone
        #: How a downloaded image becomes the image MedMO reads (``scr.shared.image_input``).
        self._image_settings = image_settings or ImageInputSettings()
        # Plan 2026-11-23, Part 3 (ب)1: proven channels, positive only, per student.
        settings = client.settings
        self._proven: TtlCache[tuple[str, str], _ProvenChannel] = TtlCache(
            ttl_seconds=getattr(settings, "channel_proof_seconds", 0.0),
            max_entries=getattr(settings, "identity_cache_entries", 512),
        )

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
            file_url = self._student_image_file(
                access=access, channel=channel, attachment_id=attachment_id, question_message_id=question_message_id,
            )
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
                access=access, channel=channel, attachment_id=reference.attachment_id,
                question_message_id=reference.source_message_id,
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
            raise RavenNativeImageUnsupported("native image is not an accepted image") from None

    # -- shared proofs (also used by the history provider) -----------------

    def prove_channel(self, *, access: StudentAccessContext, channel_id: str) -> _ProvenChannel:
        """The student's DM with the assistant, or a thread of that DM (W6, 2026-11-05).

        A thread is one conversation of its own (the owner's decision: Raven
        threads, not a command, separate conversations); see ``_prove_thread``.
        """

        student = required_name(access.user_id)
        if student == self._assistant:
            raise RavenNativeSourceDenied("the assistant cannot be the conversation owner")
        # A proof younger than ``FRAPPE_REST_CHANNEL_PROOF_SECONDS`` is reused
        # (ب1); a refusal is never kept.  Its ``last_activity_at`` is then that
        # old, which only the retired chat-API headers read.
        key = (student, channel_id)
        proven = self._proven.get(key)
        if proven is not None:
            return proven
        channel = self._client.get_channel(channel_id)
        if required_name(channel.get("name")) != channel_id:
            raise RavenNativeSourceDenied("native channel is not the requested one")
        if frappe_bool(channel.get("is_thread", 0)):
            proven = self._prove_thread(channel, student=student)
        else:
            proven = self._prove_dm(channel, student=student)
        self._proven.put(key, proven)
        return proven

    def _prove_dm(self, channel: dict[str, Any], *, student: str) -> _ProvenChannel:
        """A DM between exactly the student and the assistant.

        Raven lists ``Raven Channel Member`` rows only for the caller itself
        (``raven_channel_member_query``), so the two members are read from the
        channel's own ``dm_user_1``/``dm_user_2`` (set on every DM since Raven
        2.6); a self-message, a thread or a DM missing them is refused.
        """

        if (
            not frappe_bool(channel.get("is_direct_message", 0))
            or frappe_bool(channel.get("is_self_message", 0))
            or frappe_bool(channel.get("is_thread", 0))
        ):
            raise RavenNativeSourceDenied("native channel is not a direct message")
        if {channel.get("dm_user_1"), channel.get("dm_user_2")} != {student, self._assistant}:
            raise RavenNativeSourceDenied("native channel members are not the student and the assistant")
        last = channel.get("last_message_timestamp")
        return _ProvenChannel(
            channel_id=required_name(channel.get("name")),
            created_at=frappe_datetime(channel.get("creation"), self._zone),
            last_activity_at=frappe_datetime(last, self._zone) if last else None,
        )

    def _prove_thread(self, channel: dict[str, Any], *, student: str) -> _ProvenChannel:
        """A human thread opened on a message of the student's DM with the assistant.

        Raven 3 (``raven/api/threads.py`` ``create_thread``): the thread channel
        is named after its root message, ``is_dm_thread`` copies the parent's
        ``is_direct_message`` and the DM peer is added as a member.  Proven
        here: not an AI thread, ``is_dm_thread``, the root message lives in a
        DM proven for this student, and the thread's members are exactly the
        student and the assistant (``get_thread_details``).
        """

        thread_id = required_name(channel.get("name"))
        if (
            not frappe_bool(channel.get("is_dm_thread", 0))
            or frappe_bool(channel.get("is_ai_thread", 0))
            or frappe_bool(channel.get("is_direct_message", 0))
        ):
            raise RavenNativeSourceDenied("native thread is not a thread of a direct message")
        root = self._client.get_message(thread_id)
        parent_id = required_name(root.get("channel_id"))
        if parent_id == thread_id:
            raise RavenNativeSourceDenied("native thread root is not in its parent channel")
        parent = self._prove_dm(self._client.get_channel(parent_id), student=student)
        if self._client.thread_members(thread_id) != frozenset({student, self._assistant}):
            raise RavenNativeSourceDenied("native thread members are not the student and the assistant")
        last = channel.get("last_message_timestamp")
        return _ProvenChannel(
            channel_id=thread_id,
            created_at=frappe_datetime(channel.get("creation"), self._zone),
            last_activity_at=frappe_datetime(last, self._zone) if last else None,
            parent_channel_id=parent.channel_id,
            root_message=root,
        )

    def message_candidate(
        self, message_id: str, *, access: StudentAccessContext, channel: _ProvenChannel
    ) -> RavenNativeSourceCandidate:
        """Read one message by name and prove it (see ``candidate``)."""

        return self.candidate(self._client.get_message(message_id), access=access, channel=channel)

    def candidate(
        self, message: dict[str, Any], *, access: StudentAccessContext, channel: _ProvenChannel
    ) -> RavenNativeSourceCandidate:
        """One proven ``Text`` message (or the student's own image message, B1) as the source port's candidate.

        B1 (2026-11-10): a student's ``Image`` (or DICOM) message sent with no
        text is a question as an image: an ``image_only`` candidate with empty
        content.  The history reads ``Text`` rows only, so it never sees one.
        """

        message_channel = required_name(message.get("channel_id"))
        if message_channel != channel.channel_id and not channel.is_root(message):
            raise RavenNativeSourceDenied("native message is not in the proven channel")
        image_only = message.get("message_type") != _TEXT and is_question_image_message(message)
        if message.get("message_type") != _TEXT and not image_only:
            raise RavenNativeSourceDenied("native message is not text")
        if image_only and message.get("owner") != access.user_id:
            raise RavenNativeSourceDenied("an image question is the student's own message")
        content = "" if image_only else message.get("content")
        if not image_only and (not isinstance(content, str) or not content):
            raise RavenNativeSourceDenied("native message has no plain text")
        return RavenNativeSourceCandidate(
            owner_user_id=access.user_id,
            assigned_bot_id=self._assistant,
            conversation_channel_id=channel.channel_id,
            message_channel_id=message_channel,
            source_title=None,
            channel_created_at=channel.created_at,
            channel_last_activity_at=channel.last_activity_at,
            message_id=required_name(message.get("name")),
            content=content,
            content_type="image_only" if image_only else "plain",
            message_created_at=frappe_datetime(message.get("creation"), self._zone),
            role=self._role(message, access=access),
            source_revision=message_source_revision(
                content=content, is_edited=frappe_bool(message.get("is_edited", 0))
            ),
        )

    def list_text_messages(
        self, *, channel_id: str, created_at_or_before: datetime, limit: int, around_message_id: str | None = None,
        root_of: _ProvenChannel | None = None,
    ) -> list[dict[str, Any]]:
        """Newest-first ``Text`` messages of one channel at or before a UTC time.

        Read through Raven's member API (``FrappeRestClient.channel_messages``):
        ``get_list`` of ``Raven Message`` returns only the assistant's own
        rows.  With ``around_message_id`` the window is centred on that message,
        so twice the limit is asked for to keep ``limit`` rows before it.
        A proven thread (``root_of``) also lists its root message, which lives
        in the parent DM (2026-11-09); the window is not centred on the root.
        """

        around = around_message_id
        if root_of is not None and root_of.root_message is not None and around == root_of.channel_id:
            around = None  # the root is not in the thread's own channel
        window = min(2 * limit if around is not None else limit, _MAX_CHANNEL_WINDOW)
        rows = self._client.channel_messages(channel_id, limit=window, base_message=around)
        if root_of is not None and root_of.root_message is not None and channel_id == root_of.channel_id:
            names = {row.get("name") for row in rows}
            if root_of.channel_id not in names:
                rows = [*rows, root_of.root_message]
        bound = created_at_or_before.astimezone(UTC)
        eligible = [
            row for row in rows
            if row.get("message_type") == _TEXT and _created_at(row, self._zone) is not None
            and _created_at(row, self._zone) <= bound
        ]
        eligible.sort(key=lambda row: (_created_at(row, self._zone), str(row.get("name"))), reverse=True)
        return eligible[:limit]

    def _role(self, message: dict[str, Any], *, access: StudentAccessContext) -> Role:
        owner = message.get("owner")
        if owner == access.user_id:
            return "user"
        if owner == self._assistant:
            return "assistant"
        raise RavenNativeSourceDenied("native message owner is not a conversation member")

    def _student_image_file(
        self, *, access: StudentAccessContext, channel: _ProvenChannel, attachment_id: str, question_message_id: str,
    ) -> str:
        """The file of the student's image sent with the question, in the question's own channel.

        A thread root's images were sent with it in the parent DM (2026-11-09).
        """

        attachment = self._client.get_message(attachment_id)
        image_channel = (
            channel.parent_channel_id
            if channel.parent_channel_id is not None and question_message_id == channel.channel_id
            else channel.channel_id
        )
        if (
            required_name(attachment.get("channel_id")) != image_channel
            or not is_question_image_message(attachment)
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
                around_message_id=message_id,
                root_of=channel,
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
                channel_id=channel_id, created_at_or_before=upper, limit=limit + 1 + _TIE_SLACK,
                around_message_id=before.message_id if before is not None and before.message_id else None,
                root_of=channel,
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
