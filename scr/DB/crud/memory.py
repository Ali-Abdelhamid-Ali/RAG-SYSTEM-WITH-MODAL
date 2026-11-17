"""Owner-scoped short-summary and explicit long-memory persistence."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import delete, or_, select, true, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scr.stores.access import StudentAccessContext

from ..models.base import normalize_utc, utc_now
from ..models.user_memory_fact import UserMemoryFact
from ..validation import (
    MAX_CHAT_TITLE_LENGTH,
    validate_access_user_id,
    validate_memory_fact_content,
    validate_memory_fact_kind,
    validate_non_negative_int,
    validate_uuid,
)
from .ownership import ChatNotFound
from .raven_provenance import canonical_raven_provenance_key
from .memory_epoch import state_id_for_epoch, state_provenance_key
from scr.DB.schemas.course_selection import CourseSelectionState
from ..schemas.native_library import NativeLibrarySelection
from ..schemas.raven_provenance import RavenConversationRef, RavenMessageRef


class MemoryFactNotFound(PermissionError):
    pass


MAX_ACTIVE_MEMORY_FACTS = 24


@dataclass(frozen=True)
class NativeConversationMemory:
    """Assistant-owned state plus only approved facts for one Raven channel."""

    summary: str | None
    summary_watermark_message_id: str | None
    summary_version: int
    facts: tuple[UserMemoryFact, ...]


@dataclass(frozen=True)
class NativeLibraryCourseBinding:
    """Conversation-owned course lineage returned after a row-lock decision."""

    course_ref: str | None
    selection_version: int


class ChatMemoryRepository:
    """Transactional persistence for bounded chat summaries and approved facts."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def touch_facts_used_in_prompt(
        self, *, access: StudentAccessContext, fact_ids: Iterable[UUID]
    ) -> None:
        """Touch only fact IDs the caller actually rendered into a prompt.

        Native generation is the one caller: it passes the bridge-verified
        student and the IDs its prompt assembler rendered.  The statement is
        the one this method issued before the legacy projection was retired
        for a student owner -- ``user_id``, ``record_type`` and the ID set,
        with no site predicate added -- so the touched rows are unchanged.
        The development-session owner branch went with the local chat.
        """

        if not isinstance(access, StudentAccessContext):
            raise ValueError("unsupported chat owner")
        user_id = validate_access_user_id(access.user_id)
        ids = list(dict.fromkeys(fact_ids))
        for fact_id in ids:
            validate_uuid(fact_id, "fact_id")
        if ids:
            self._session.execute(
                update(UserMemoryFact)
                .where(UserMemoryFact.user_id == user_id, UserMemoryFact.owner_identity_epoch == access.identity_epoch, UserMemoryFact.record_type == "approved_fact", UserMemoryFact.id.in_(ids))
                .values(last_used_at=utc_now())
            )

    def add_native_approved_fact(
        self,
        *,
        access: StudentAccessContext,
        fact_id: UUID,
        source: RavenMessageRef,
        content: str,
        kind: str = "preference",
        expires_at: datetime | None = None,
    ) -> UserMemoryFact:
        """Store one explicitly approved fact from a bridge-verified Raven user source.

        The native adapter must construct ``source`` only after role and owner
        verification. This repository accepts no browser-selected owner/channel
        fields and never creates a legacy Chat/Message projection.
        """
        user_id = validate_access_user_id(access.user_id)
        validate_uuid(fact_id, "fact_id")
        if source.owner_user_id != user_id:
            raise MemoryFactNotFound("native fact source is not accessible")
        validate_memory_fact_content(content)
        validate_memory_fact_kind(kind)
        normalized_expiry = self._normalize_expiry(expires_at)
        key = canonical_raven_provenance_key(
            record_type="approved_fact",
            values=(source.owner_user_id, source.site, source.channel_id, source.message_id, str(fact_id)),
        )
        existing = self._session.get(UserMemoryFact, fact_id)
        if existing is not None:
            if (
                existing.record_type != "approved_fact"
                or existing.user_id != user_id
                or existing.owner_identity_epoch != access.identity_epoch
                or existing.raven_site != source.site
                or existing.raven_channel_id != source.channel_id
                or existing.raven_source_message_id != source.message_id
                or existing.raven_provenance_key != key
                or existing.content != content
                or existing.kind != kind
                or existing.expires_at != normalized_expiry
            ):
                raise ValueError("native memory fact identifier is already bound to different data")
            return existing
        active = list(self._session.scalars(
            select(UserMemoryFact.id)
            .where(
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                UserMemoryFact.raven_site == source.site,
                UserMemoryFact.record_type == "approved_fact",
                or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
            ).with_for_update()
        ))
        if len(active) >= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError("memory fact limit reached")
        fact = UserMemoryFact(
            id=fact_id,
            user_id=user_id,
            owner_identity_epoch=access.identity_epoch,
            approved_by_user_id=user_id,
            dev_session_id=None,
            source_chat_id=None,
            source_message_id=None,
            record_type="approved_fact",
            raven_site=source.site,
            raven_channel_id=source.channel_id,
            raven_source_message_id=source.message_id,
            raven_provenance_key=key,
            kind=kind,
            content=content,
            approved_at=utc_now(),
            expires_at=normalized_expiry,
        )
        try:
            with self._session.begin_nested():
                self._session.add(fact)
                self._session.flush()
            return fact
        except IntegrityError:
            winner = self._session.get(UserMemoryFact, fact_id)
            if winner is None:
                raise
            if (
                winner.owner_identity_epoch != access.identity_epoch or winner.raven_provenance_key != key or winner.content != content
                or winner.kind != kind or winner.expires_at != normalized_expiry
            ):
                raise ValueError("native memory fact identifier is already bound to different data")
            return winner

    def ensure_native_conversation_state(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        enable_default_title: bool,
    ) -> UserMemoryFact:
        """Idempotently initialize state without interpreting a Raven title."""
        state_id = state_id_for_epoch(state_id, access.identity_epoch)
        if not isinstance(enable_default_title, bool):
            raise ValueError("enable_default_title must be boolean")
        validate_uuid(state_id, "state_id")
        current = self.get_native_conversation_state(
            access=access, site=site, channel_id=channel_id
        )
        if current is not None:
            if current.id != state_id:
                raise ValueError("native conversation state identifier is already bound to different data")
            # Ensuring state is deliberately non-destructive.  A later event
            # or job acceptance must not reset a manual title or summary. The
            # sole bootstrap promotion is a neutral AI-thread state to
            # ``default`` title ownership.
            if enable_default_title and self._is_neutral_native_state(current):
                self._session.execute(
                    update(UserMemoryFact)
                    .where(
                        UserMemoryFact.id == current.id,
                        UserMemoryFact.record_type == "conversation_state",
                        UserMemoryFact.display_title.is_(None),
                        UserMemoryFact.title_source.is_(None),
                        UserMemoryFact.summary.is_(None),
                        UserMemoryFact.summary_version == 0,
                        UserMemoryFact.summary_token_count.is_(None),
                        UserMemoryFact.summary_watermark_message_id.is_(None),
                    )
                    .values(title_source="default", state_updated_at=utc_now())
                )
                self._session.refresh(current)
            return current
        return self.upsert_native_conversation_state(
            access=access, state_id=state_id, site=site, channel_id=channel_id, _epoch_id=True,
            display_title=None,
            title_source="default" if enable_default_title else None,
            summary=None, summary_version=0, summary_token_count=None,
            summary_watermark_message_id=None,
        )

    def ensure_native_conversation_state_locked(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
    ) -> UserMemoryFact:
        """Create a neutral state if absent, then hold its row lock briefly.

        Activity/event writers use this only for a short server-side bucket
        count. It never fabricates a Raven title or an approval. Lifecycle
        initialization may later set a default/generated title through its
        own explicit CAS path.
        """
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        state = self._session.scalar(
            select(UserMemoryFact)
            .where(UserMemoryFact.record_type == "conversation_state", UserMemoryFact.raven_provenance_key == key,
                   UserMemoryFact.owner_identity_epoch == access.identity_epoch)
            .with_for_update()
        )
        if state is None:
            self.ensure_native_conversation_state(
                access=access, state_id=state_id, site=site, channel_id=channel_id,
                enable_default_title=False,
            )
            state = self._session.scalar(
                select(UserMemoryFact)
                .where(
                    UserMemoryFact.record_type == "conversation_state",
                    UserMemoryFact.raven_provenance_key == key,
                    UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                )
                .with_for_update()
            )
        if state is None:
            raise ChatNotFound("native conversation state does not exist")
        return state

    def bind_native_library_selection(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        selection: NativeLibrarySelection | None,
    ) -> NativeLibraryCourseBinding | None:
        """Lock and bind a native conversation to one immutable material scope.

        This deliberately stores only the course binding in conversation
        state. Chapter and private-resource choices are per-question and are
        copied as an immutable job snapshot by the acceptance coordinator.
        A bound conversation cannot submit a null selection later to bypass
        its library access contract.
        """

        state = self.ensure_native_conversation_state_locked(
            access=access,
            state_id=state_id,
            site=site,
            channel_id=channel_id,
        )
        course_ref = state.rag_library_course_ref
        scope_digest = state.rag_library_selection_scope_digest
        version = state.rag_library_selection_version
        if selection is None:
            if course_ref is not None or scope_digest is not None:
                raise ValueError("native conversation already requires a library selection")
            return None
        if course_ref is None and scope_digest is None:
            state.rag_library_course_ref = selection.course_ref if not selection.course_selections else None
            state.rag_library_selection_scope_digest = selection.scope_digest
            if version is not None and version >= 1:
                # M13 T15: the student cleared a previous binding with
                # ``/الغاء`` (``set_course_selection(clear_library_binding=True)``).
                # Binding again opens a *new* epoch: reusing the old number
                # would pull the earlier material's turns back into history.
                state.rag_library_selection_version = version + 1
                state.summary = None
                state.summary_version = 0
                state.summary_token_count = None
                state.summary_watermark_message_id = None
            else:
                state.rag_library_selection_version = 1
            state.state_updated_at = utc_now()
            return NativeLibraryCourseBinding(state.rag_library_course_ref, state.rag_library_selection_version)
        # Legacy rows only name their course.  Preserve their established
        # lineage for the same single-course selection before recording the
        # scope digest introduced by v2.
        if scope_digest is None and course_ref == selection.course_ref and not selection.course_selections:
            state.rag_library_selection_scope_digest = selection.scope_digest
            scope_digest = selection.scope_digest
        if version is None or version < 1:
            state.rag_library_selection_version = 1
            state.state_updated_at = utc_now()
            version = 1
        if scope_digest == selection.scope_digest:
            return NativeLibraryCourseBinding(course_ref, version)
        # A new selection starts a new prompt epoch. Raven remains the owner
        # of display history, but derived summary context must not cross a
        # selected-material boundary.
        next_version = version + 1
        state.rag_library_course_ref = selection.course_ref if not selection.course_selections else None
        state.rag_library_selection_scope_digest = selection.scope_digest
        state.rag_library_selection_version = next_version
        state.summary = None
        state.summary_version = 0
        state.summary_token_count = None
        state.summary_watermark_message_id = None
        state.state_updated_at = utc_now()
        return NativeLibraryCourseBinding(state.rag_library_course_ref, next_version)

    def get_course_selection(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> CourseSelectionState:
        """The courses picked by chat command for one conversation (M13 T15).

        An absent state row, or one with nothing chosen, is the empty state.
        """

        state = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
        if state is None:
            return CourseSelectionState()
        return CourseSelectionState.from_json(state.rag_library_course_selection)

    def set_course_selection(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        selection: CourseSelectionState,
        clear_library_binding: bool,
    ) -> None:
        """Store the chosen courses and menu snapshot under the state row lock.

        ``clear_library_binding`` releases the conversation's immutable
        material binding (``bind_native_library_selection``) when the student
        deliberately leaves every course (``/الغاء``, or the last course
        withdrawn).  Only then may a later question arrive with no selection;
        without it such a question is still refused.  The derived summary of
        the old material is dropped with the binding, and the selection
        version is kept so the next binding opens a new epoch.
        """

        if not isinstance(selection, CourseSelectionState):
            raise ValueError("course selection must be a CourseSelectionState")
        if not isinstance(clear_library_binding, bool):
            raise ValueError("clear_library_binding must be boolean")
        state = self.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
        )
        state.rag_library_course_selection = selection.canonical_json
        if clear_library_binding:
            _release_library_binding(state)
        state.state_updated_at = utc_now()

    def release_native_library_binding(
        self, *, access: StudentAccessContext, state_id: UUID, site: str, channel_id: str,
    ) -> bool:
        """Release the conversation's material binding without touching its chosen courses.

        The mobile ``material: none`` question (2026-11-04): the student chose
        the model alone, which ``bind_native_library_selection`` refuses on a
        bound conversation.  The release is exactly ``/الغاء``'s
        (``set_course_selection(clear_library_binding=True)``): the old
        material's summary goes with it, and the next binding opens a new
        epoch.  Returns whether a binding was released.
        """

        state = self.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel_id,
        )
        released = _release_library_binding(state)
        if released:
            state.state_updated_at = utc_now()
        return released

    def get_native_conversation_state(
        self, *, access: StudentAccessContext, site: str, channel_id: str
    ) -> UserMemoryFact | None:
        """Return assistant-owned state for one verified native conversation.

        This does not read a Raven title. A true native display title is read
        by the Raven adapter; AI-thread generated/manual display state lives
        here because Raven has no corresponding title field.
        """

        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        state = self._session.scalar(
            select(UserMemoryFact).where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                    UserMemoryFact.owner_identity_epoch == access.identity_epoch,
            )
        )
        if state is not None and (
            state.user_id != user_id or state.raven_site != reference.site or state.raven_channel_id != reference.channel_id
        ):
            raise ValueError("native conversation state provenance conflicts")
        return state

    def list_active_native_facts(
        self, *, access: StudentAccessContext, site: str, channel_id: str, limit: int = MAX_ACTIVE_MEMORY_FACTS
    ) -> tuple[UserMemoryFact, ...]:
        """Return unexpired approved facts for one owner+site across Raven channels."""
        if not 1 <= limit <= MAX_ACTIVE_MEMORY_FACTS:
            raise ValueError(f"limit must be between 1 and {MAX_ACTIVE_MEMORY_FACTS}")
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        return tuple(self._session.scalars(
            select(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "approved_fact",
                UserMemoryFact.user_id == reference.owner_user_id,
                UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                UserMemoryFact.raven_site == reference.site,
                or_(UserMemoryFact.expires_at.is_(None), UserMemoryFact.expires_at > utc_now()),
            )
            .order_by(UserMemoryFact.approved_at.desc(), UserMemoryFact.id.desc())
            .limit(limit)
        ))

    def delete_native_fact(
        self, *, access: StudentAccessContext, site: str, fact_id: UUID
    ) -> None:
        """Delete only a native approved fact in the caller's verified site."""
        user_id = validate_access_user_id(access.user_id)
        validate_uuid(fact_id, "fact_id")
        RavenConversationRef(owner_user_id=user_id, site=site, channel_id="fact-scope")
        result = self._session.execute(
            delete(UserMemoryFact).where(
                UserMemoryFact.id == fact_id,
                UserMemoryFact.record_type == "approved_fact",
                UserMemoryFact.user_id == user_id,
                UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                UserMemoryFact.raven_site == site,
            )
        )
        if not result.rowcount:
            raise MemoryFactNotFound("native memory fact is not accessible")

    def load_native_conversation_memory(
        self, *, access: StudentAccessContext, site: str, channel_id: str, fact_limit: int = MAX_ACTIVE_MEMORY_FACTS
    ) -> NativeConversationMemory:
        """Return summary/watermark verbatim; the adapter owns Raven history ordering."""
        state = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
        return NativeConversationMemory(
            summary=state.summary if state is not None else None,
            summary_watermark_message_id=state.summary_watermark_message_id if state is not None else None,
            summary_version=state.summary_version if state is not None and state.summary_version is not None else 0,
            facts=self.list_active_native_facts(access=access, site=site, channel_id=channel_id, limit=fact_limit),
        )

    def upsert_native_conversation_state(
        self,
        *,
        access: StudentAccessContext,
        state_id: UUID,
        site: str,
        channel_id: str,
        display_title: str | None,
        title_source: str | None,
        summary: str | None,
        summary_version: int | None,
        summary_token_count: int | None,
        summary_watermark_message_id: str | None,
        _epoch_id: bool = False,
    ) -> UserMemoryFact:
        """Create or compare one typed state row without fabricating approval."""
        if not _epoch_id:
            state_id = state_id_for_epoch(state_id, access.identity_epoch)

        user_id = validate_access_user_id(access.user_id)
        validate_uuid(state_id, "state_id")
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        if display_title is not None and (
            not isinstance(display_title, str) or len(display_title) > MAX_CHAT_TITLE_LENGTH
        ):
            raise ValueError(
                f"display_title must be at most {MAX_CHAT_TITLE_LENGTH} characters or None"
            )
        if title_source not in {None, "default", "generated", "manual"}:
            raise ValueError("title_source is invalid")
        if summary is not None:
            validate_memory_fact_content(summary, name="summary", maximum_bytes=12_000)
        validate_non_negative_int(summary_version, "summary_version", nullable=True)
        validate_non_negative_int(summary_token_count, "summary_token_count", nullable=True)
        if summary_watermark_message_id is not None:
            RavenMessageRef(
                owner_user_id=user_id, site=site, channel_id=channel_id,
                message_id=summary_watermark_message_id,
            )
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        current = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
        if current is not None:
            if current.id != state_id:
                raise ValueError("native conversation state identifier is already bound to different data")
            comparable = (
                current.display_title == display_title
                and current.title_source == title_source
                and current.summary == summary
                and current.summary_version == summary_version
                and current.summary_token_count == summary_token_count
                and current.summary_watermark_message_id == summary_watermark_message_id
            )
            if comparable:
                return current
            # Activity collection may initialize a neutral, locked state before
            # the verified source reaches lifecycle initialization. The sole
            # permitted promotion is AI-thread `None -> default`; it cannot
            # overwrite a title, summary, watermark, or manual decision.
            neutral = self._is_neutral_native_state(current)
            if (
                neutral and title_source == "default" and display_title is None
                and summary is None and summary_version == 0
                and summary_token_count is None and summary_watermark_message_id is None
            ):
                current.title_source = "default"
                current.state_updated_at = utc_now()
                return current
            raise ValueError("native conversation state identifier is already bound to different data")
        state = UserMemoryFact(
            id=state_id,
            user_id=user_id,
            approved_by_user_id=None,
            dev_session_id=None,
            source_chat_id=None,
            source_message_id=None,
            record_type="conversation_state",
            owner_identity_epoch=access.identity_epoch,
            raven_site=reference.site,
            raven_channel_id=reference.channel_id,
            raven_provenance_key=key,
            content=None,
            kind="conversation_state",
            approved_at=None,
            display_title=display_title,
            title_source=title_source,
            summary=summary,
            summary_version=summary_version,
            summary_token_count=summary_token_count,
            summary_watermark_message_id=summary_watermark_message_id,
            state_updated_at=utc_now(),
        )
        try:
            with self._session.begin_nested():
                self._session.add(state)
                self._session.flush()
            return state
        except IntegrityError:
            winner = self.get_native_conversation_state(access=access, site=site, channel_id=channel_id)
            if winner is None:
                raise
            return winner

    @staticmethod
    def _is_neutral_native_state(state: UserMemoryFact) -> bool:
        return (
            state.display_title is None
            and state.title_source is None
            and state.summary is None
            and state.summary_version == 0
            and state.summary_token_count is None
            and state.summary_watermark_message_id is None
        )

    def set_native_title_if_not_manual(
        self, *, access: StudentAccessContext, site: str, channel_id: str, title: str, title_source: str
    ) -> bool:
        """Atomically update display title unless a different manual title won.

        ``manual`` may replace an earlier manual title. Automatic writers
        cannot overwrite any manual title, including a concurrent rename.
        """
        if title_source not in {"default", "generated", "manual"}:
            raise ValueError("title_source is invalid")
        if not isinstance(title, str) or not title or len(title) > MAX_CHAT_TITLE_LENGTH:
            raise ValueError(
                f"native display title must contain at most {MAX_CHAT_TITLE_LENGTH} characters"
            )
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        writable = true() if title_source == "manual" else UserMemoryFact.title_source.is_distinct_from("manual")
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                    UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                writable,
            )
            .values(display_title=title, title_source=title_source, state_updated_at=utc_now())
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return title_source == "manual"

    def compare_and_set_native_summary(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        expected_version: int,
        expected_watermark_message_id: str | None,
        summary: str,
        summary_token_count: int | None,
        watermark_message_id: str,
    ) -> bool:
        """Atomically advance native summary version and watermark."""
        validate_non_negative_int(expected_version, "expected_version")
        validate_non_negative_int(summary_token_count, "summary_token_count", nullable=True)
        validate_memory_fact_content(summary, name="summary", maximum_bytes=12_000)
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        RavenMessageRef(owner_user_id=user_id, site=site, channel_id=channel_id, message_id=watermark_message_id)
        if expected_watermark_message_id is not None:
            RavenMessageRef(owner_user_id=user_id, site=site, channel_id=channel_id, message_id=expected_watermark_message_id)
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        watermark_guard = (
            UserMemoryFact.summary_watermark_message_id.is_(None)
            if expected_watermark_message_id is None
            else UserMemoryFact.summary_watermark_message_id == expected_watermark_message_id
        )
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                    UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                UserMemoryFact.summary_version == expected_version,
                watermark_guard,
            )
            .values(
                summary=summary,
                summary_token_count=summary_token_count,
                summary_watermark_message_id=watermark_message_id,
                summary_version=expected_version + 1,
                state_updated_at=utc_now(),
            )
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return False

    def invalidate_native_summary_if_fenced(
        self,
        *,
        access: StudentAccessContext,
        site: str,
        channel_id: str,
        expected_version: int,
        expected_watermark_message_id: str | None,
    ) -> bool:
        """Clear a derived summary only when its current CAS fence still matches.

        A verified Raven source edit invalidates derived context, never the
        immutable native history, approved facts, or manual/generated title.
        The caller is responsible for holding the trusted channel lease while
        it verifies the edited source; this compare-and-set prevents an older
        worker from erasing a newer summary afterward.
        """

        validate_non_negative_int(expected_version, "expected_version")
        user_id = validate_access_user_id(access.user_id)
        reference = RavenConversationRef(owner_user_id=user_id, site=site, channel_id=channel_id)
        if expected_watermark_message_id is not None:
            RavenMessageRef(
                owner_user_id=user_id,
                site=site,
                channel_id=channel_id,
                message_id=expected_watermark_message_id,
            )
        key = state_provenance_key(owner=reference.owner_user_id, site=reference.site,
                                   channel=reference.channel_id, epoch=access.identity_epoch)
        watermark_guard = (
            UserMemoryFact.summary_watermark_message_id.is_(None)
            if expected_watermark_message_id is None
            else UserMemoryFact.summary_watermark_message_id == expected_watermark_message_id
        )
        result = self._session.execute(
            update(UserMemoryFact)
            .where(
                UserMemoryFact.record_type == "conversation_state",
                UserMemoryFact.raven_provenance_key == key,
                    UserMemoryFact.owner_identity_epoch == access.identity_epoch,
                UserMemoryFact.summary_version == expected_version,
                watermark_guard,
            )
            .values(
                summary=None,
                summary_token_count=None,
                summary_watermark_message_id=None,
                summary_version=expected_version + 1,
                state_updated_at=utc_now(),
            )
        )
        if result.rowcount:
            return True
        if self.get_native_conversation_state(access=access, site=site, channel_id=channel_id) is None:
            raise ChatNotFound("native conversation state does not exist")
        return False

    @staticmethod
    def _normalize_expiry(expires_at: datetime | None) -> datetime | None:
        if expires_at is None:
            return None
        if not isinstance(expires_at, datetime):
            raise ValueError("expires_at must be a UTC datetime or None")
        normalized = normalize_utc(expires_at).astimezone(UTC).replace(tzinfo=None)
        if normalized <= utc_now():
            raise ValueError("expires_at must be in the future or None")
        return normalized


def _release_library_binding(state: UserMemoryFact) -> bool:
    """Drop a conversation's material binding and the summary built on it; ``False`` when unbound."""

    if state.rag_library_course_ref is None and state.rag_library_selection_scope_digest is None:
        return False
    state.rag_library_course_ref = None
    state.rag_library_selection_scope_digest = None
    state.summary = None
    state.summary_version = 0
    state.summary_token_count = None
    state.summary_watermark_message_id = None
    return True
