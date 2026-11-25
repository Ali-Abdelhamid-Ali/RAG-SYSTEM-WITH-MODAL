"""Trusted native-Raven source validation for the isolated merge path.

This module does not access Frappe, a database, or a browser request.  A
Raven-side resolver must prove membership, the assigned bot, and source
identity before returning a candidate.  The adapter then enforces a stable,
site-scoped contract used by the durable job lifecycle.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
import json
from typing import Literal, Protocol, runtime_checkable
from uuid import UUID, uuid5

from scr.stores.access import StudentAccessContext
from scr.integrations.raven_persistence import RAVEN_PERSISTENCE_NAMESPACE


NativeRole = Literal["user", "assistant"]
_MAX_NATIVE_ID = 255
_MAX_CHANNEL_TITLE = 140
_MAX_MESSAGE_BYTES = 65_535


class RavenNativeSourceError(RuntimeError):
    """Base error that intentionally carries no native transcript content."""


class RavenNativeSourceDenied(RavenNativeSourceError):
    """The verified owner, site, channel, or assigned bot did not match."""


class RavenNativeImageUnsupported(RavenNativeSourceDenied):
    """The student's own, proven image is not a format the model reads (2026-11-16).

    Raised only after the image is proven to be the student's, so naming the
    refusal reveals nothing about anyone else's messages.
    """


class RavenNativeSourceUnavailable(RavenNativeSourceError):
    """The bridge could not supply evidence; no inference may start yet."""

    def __init__(self, message: str, *, retry_after_seconds: int = 1) -> None:
        super().__init__(message)
        self.retry_after_seconds = min(max(retry_after_seconds, 1), 60)


class RavenNativeSourceConflict(RavenNativeSourceError):
    """The same native source key was presented with different immutable data."""


@dataclass(frozen=True)
class RavenNativeSourceCandidate:
    """Output of a Raven-side resolver after its native ACL checks.

    ``content_type`` is an explicit source declaration.  Plain content may
    contain angle brackets; only HTML/text fallback is excluded from this
    transcript contract.
    """

    owner_user_id: str
    assigned_bot_id: str
    # ``conversation_channel_id`` is the verified AI thread/DM.  The source
    # message may live in its proven parent channel.
    conversation_channel_id: str
    message_channel_id: str
    # The resolver supplies a display title only when Raven has an actual
    # title field.  `Channel.channel_name` is not used for thread titles.
    source_title: str | None
    channel_created_at: datetime
    channel_last_activity_at: datetime | None
    message_id: str
    content: str
    #: ``image_only`` (2026-11-10, B1): the student's own image message sent
    #: with no text; its content is empty and it is a question only as an image.
    content_type: Literal["plain", "html", "text_fallback", "image_only"]
    message_created_at: datetime
    role: NativeRole
    # Bridge-owned monotonic edit sequence for this Raven Message.  Zero is
    # reserved for pre-revision/legacy native records.
    source_revision: int = 0


@runtime_checkable
class RavenNativeSourceResolver(Protocol):
    """Server-only port: prove native membership and assigned-bot binding.

    This is the ``MessageSourcePort`` of the integration plan (review-fix-a,
    CLAUDE.md §11.2): one message by id, proven to belong to the student's
    conversation with the assistant.  It was already sufficient, so no second
    port was added; ``MessageSourcePort`` below is its name in the plan.  The
    history window and the conversation reads are the sibling port
    ``NativeRavenHistoryProvider`` (``raven_native_history.py``).
    Implementations, chosen by the composition root:

    * ``legacy_bridge`` -- ``FrappeNativeRavenClient`` (``frappe_native_reader.py``);
    * ``rest`` -- ``FrappeRestRavenReader`` (``frappe_rest/raven_source.py``);
    * mobile -- ``MobileTurnHistory`` (``assistant_mobile/channel.py``), the
      ledger's own record of a mobile conversation.
    """

    def resolve(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        message_id: str,
    ) -> RavenNativeSourceCandidate: ...


#: The plan's name for the message source port (see ``RavenNativeSourceResolver``).
MessageSourcePort = RavenNativeSourceResolver


@dataclass(frozen=True)
class VerifiedRavenSource:
    """Six Raven source fields plus immutable, collision-resistant lineage."""

    owner_user_id: str
    assigned_bot_id: str
    site: str
    # ``conversation_channel_id`` is the verified AI thread/DM.  The source
    # message may live in its proven parent channel.
    conversation_channel_id: str
    message_channel_id: str
    # The resolver supplies a display title only when Raven has an actual
    # title field.  `Channel.channel_name` is not used for thread titles.
    source_title: str | None
    channel_created_at: datetime
    channel_last_activity_at: datetime
    last_activity_is_creation_fallback: bool
    message_id: str
    content: str
    message_created_at: datetime
    role: NativeRole
    source_key: str
    source_revision: int = 0

    @property
    def question_digest(self) -> str:
        return sha256(self.content.encode("utf-8")).hexdigest()


class RavenNativeSourceAdapter:
    """Site-bound adapter that converts only resolver-proven native rows."""

    def __init__(self, *, site: str, resolver: RavenNativeSourceResolver) -> None:
        self._site = _identifier(site, "site")
        self._resolver = resolver

    @property
    def site(self) -> str:
        return self._site

    def resolve(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_role: NativeRole | None = None,
    ) -> VerifiedRavenSource:
        channel = _identifier(channel_id, "channel_id")
        message = _identifier(message_id, "message_id")
        candidate = self._resolver.resolve(
            access=access, site=self._site, channel_id=channel, message_id=message
        )
        return self.verify_candidate(
            access=access,
            channel_id=channel,
            message_id=message,
            candidate=candidate,
            expected_role=expected_role,
        )

    def verify_candidate(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        candidate: RavenNativeSourceCandidate,
        expected_role: NativeRole | None = None,
    ) -> VerifiedRavenSource:
        """Validate bridge-supplied evidence without a second resolver call."""

        channel = _identifier(channel_id, "channel_id")
        message = _identifier(message_id, "message_id")
        if not isinstance(candidate, RavenNativeSourceCandidate):
            raise RavenNativeSourceDenied("native resolver returned an invalid source")
        if candidate.owner_user_id != access.user_id:
            raise RavenNativeSourceDenied("native source owner is not the authenticated owner")
        bot = _identifier(candidate.assigned_bot_id, "assigned_bot_id")
        if _identifier(candidate.conversation_channel_id, "conversation_channel_id") != channel or _identifier(candidate.message_id, "message_id") != message:
            raise RavenNativeSourceDenied("native source identifiers do not match the request")
        image_only = candidate.content_type == "image_only"
        if candidate.content_type != "plain" and not image_only:
            raise RavenNativeSourceDenied("native source content is not plain transcript text")
        if image_only and (candidate.role != "user" or candidate.content != ""):
            # B1: only the student's own image message, and it carries no text.
            raise RavenNativeSourceDenied("an image-only source is the student's message with no text")
        if candidate.role not in {"user", "assistant"} or (expected_role is not None and candidate.role != expected_role):
            raise RavenNativeSourceDenied("native source role is not allowed")
        source_channel = _identifier(candidate.message_channel_id, "message_channel_id")
        # A message from a parent channel is legitimate only because the
        # trusted resolver already proved it is this AI thread's root source.
        # Do not infer a display title from Raven `channel_name`.
        title = _title(candidate.source_title) if candidate.source_title is not None else None
        content = "" if image_only else _content(candidate.content)
        created = _utc(candidate.channel_created_at, "channel_created_at")
        raw_last_activity = candidate.channel_last_activity_at
        last_activity = _utc(raw_last_activity, "channel_last_activity_at") if raw_last_activity is not None else created
        message_created = _utc(candidate.message_created_at, "message_created_at")
        revision = _source_revision(candidate.source_revision)
        return VerifiedRavenSource(
            owner_user_id=access.user_id,
            assigned_bot_id=bot,
            site=self._site,
            conversation_channel_id=channel,
            message_channel_id=source_channel,
            source_title=title,
            channel_created_at=created,
            channel_last_activity_at=last_activity,
            last_activity_is_creation_fallback=raw_last_activity is None,
            message_id=message,
            content=content,
            message_created_at=message_created,
            role=candidate.role,
            source_key=_source_key(
                owner_user_id=access.user_id,
                site=self._site,
                channel_id=channel,
                message_id=message,
                message_channel_id=source_channel,
            ),
            source_revision=revision,
        )


def _source_key(*, owner_user_id: str, site: str, channel_id: str, message_id: str, message_channel_id: str) -> str:
    """Canonical JSON prevents delimiter ambiguity before hashing lineage."""
    raw = json.dumps(
        ["raven-source-v1", owner_user_id, site, channel_id, message_channel_id, message_id],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256(raw).hexdigest()


def deterministic_native_conversation_state_id(site: str, channel_id: str) -> UUID:
    """One assistant-state row per trusted native site/channel, never a chat projection."""
    return uuid5(
        RAVEN_PERSISTENCE_NAMESPACE,
        json.dumps(["raven-conversation-state-v1", _identifier(site, "site"), _identifier(channel_id, "channel_id")], ensure_ascii=False, separators=(",", ":")),
    )


def _identifier(value: str, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_NATIVE_ID
        or value != value.strip()
        or any(character.isspace() and character not in {" ", "\t"} for character in value)
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise RavenNativeSourceDenied(f"invalid native {field}")
    return value


def _title(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > _MAX_CHANNEL_TITLE:
        raise RavenNativeSourceDenied("invalid native channel title")
    return value


def _content(value: str) -> str:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > _MAX_MESSAGE_BYTES:
        raise RavenNativeSourceDenied("invalid native message content")
    return value


def _source_revision(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 2_147_483_647:
        raise RavenNativeSourceDenied("invalid native source_revision")
    return value


def _utc(value: datetime, field: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise RavenNativeSourceDenied(f"native {field} must be normalized to UTC by the resolver")
    return value.astimezone(UTC)

class RavenNativeJobLifecycle:
    """Explicit isolated-only bridge from verified Raven evidence to jobs.

    Calling code opts into this facade deliberately.  It does not replace the
    legacy projection path, infer a native source from a UUID, or enable itself
    from observed data.  The future native-only job writer may replace the
    internal acceptance call once its additive schema is available.
    """

    def __init__(
        self, *, source_adapter: RavenNativeSourceAdapter, job_service: object,
        image_resolver: object | None = None,
    ) -> None:
        self._source_adapter = source_adapter
        self._job_service = job_service
        self._image_resolver = image_resolver

    def resolve_question(
        self, *, access: StudentAccessContext, channel_id: str, message_id: str
    ) -> VerifiedRavenSource:
        """Resolve evidence without changing durable job state."""
        return self._source_adapter.resolve(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            expected_role="user",
        )

    def resolve_image_reference(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        question_message_id: str,
        question_source_revision: int,
        attachment_id: str,
    ) -> object:
        """Resolve an opaque Raven Image ID without admitting bytes to HTTP."""

        resolve = getattr(self._image_resolver, "resolve_image_reference", None)
        if not callable(resolve):
            raise RavenNativeSourceError("native image resolver is not configured")
        return resolve(
            access=access,
            channel_id=channel_id,
            question_message_id=question_message_id,
            question_source_revision=question_source_revision,
            attachment_id=attachment_id,
        )

    async def accept_verified_source(
        self, source: VerifiedRavenSource, *, library_selection: object | None = None,
        assistant_turn: bool = False, image_needs_course: bool = False,
        pending_file_keys: tuple[str, ...] = (),
        question_quota: object | None = None,
    ) -> object:
        """Persist only a source the caller has already compared to its request.

        ``assistant_turn`` (M13 T15) marks a message the dispatcher answers
        itself (a course command, a choice that cannot be honoured, or --
        ``image_needs_course`` -- an image sent before any course was chosen).
        It is passed only when set, so a job service without it keeps
        accepting every other message unchanged.  ``pending_file_keys`` (B9)
        is the files the answer waits for; it needs a library selection.
        """
        accept = getattr(self._job_service, "accept_verified_raven_source", None)
        if not callable(accept):
            raise RavenNativeSourceError("native durable acceptance is not configured")
        quota_arguments = {"question_quota": question_quota} if question_quota is not None else {}
        if image_needs_course and not assistant_turn:
            raise RavenNativeSourceError("an image without a course is an assistant turn")
        if assistant_turn:
            if library_selection is not None:
                raise RavenNativeSourceError("an assistant turn carries no library selection")
            if image_needs_course:
                return await accept(source, **quota_arguments, assistant_turn=True, image_needs_course=True)
            return await accept(source, **quota_arguments, assistant_turn=True)
        if library_selection is None:
            if pending_file_keys:
                raise RavenNativeSourceError("a question waiting for files needs a chosen course")
            return await accept(source, **quota_arguments)
        if pending_file_keys:
            # B9: passed only when set, like ``assistant_turn``.
            return await accept(source, **quota_arguments, library_selection=library_selection, pending_file_keys=pending_file_keys)
        return await accept(source, **quota_arguments, library_selection=library_selection)

    def revalidate_delivery_source(
        self,
        *,
        access: StudentAccessContext,
        channel_id: str,
        message_id: str,
        expected_digest: str,
        expected_revision: int = 0,
    ) -> VerifiedRavenSource:
        source = self._source_adapter.resolve(
            access=access,
            channel_id=channel_id,
            message_id=message_id,
            expected_role="user",
        )
        if source.question_digest != expected_digest or source.source_revision != _source_revision(expected_revision):
            raise RavenNativeSourceConflict("native source changed after acceptance")
        return source
