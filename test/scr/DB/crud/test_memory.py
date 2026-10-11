"""Real native conversation-state writer against disposable MariaDB."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from scr.DB.crud.memory import ChatMemoryRepository, MAX_ACTIVE_MEMORY_FACTS
from scr.DB.crud.ownership import ChatNotFound
from scr.DB.models import UserMemoryFact
from scr.DB.crud.memory import MemoryFactNotFound
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access.backend_client import StudentAccessContext


@pytest.mark.non_rag_mariadb
def test_ensure_native_state_commits_default_title_without_approval(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    state_id = uuid4()
    channel = f"thread-{state_id.hex}"
    with Session(migrated_native_schema) as session:
        state = ChatMemoryRepository(session).ensure_native_conversation_state(access=access, state_id=state_id, site="synthetic.test", channel_id=channel, enable_default_title=True)
        session.commit()
    with Session(migrated_native_schema) as session:
        stored = session.get(type(state), state_id)
        assert stored is not None
        assert (stored.record_type, stored.title_source, stored.approved_at, stored.content, stored.summary_version) == ("conversation_state", "default", None, None, 0)

@pytest.mark.non_rag_mariadb
def test_native_approved_fact_replays_exactly_and_cross_owner_expiry_is_denied(migrated_native_schema) -> None:
    from datetime import UTC, datetime, timedelta

    from scr.DB.crud.memory import MemoryFactNotFound
    from scr.DB.schemas.raven_provenance import RavenMessageRef

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    fact_id = uuid4()
    source = RavenMessageRef(
        owner_user_id=access.user_id,
        site="synthetic.test",
        channel_id=f"thread-{fact_id.hex}",
        message_id=f"source-{fact_id.hex}",
    )
    expiry = datetime.now(UTC) + timedelta(days=1)
    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        first = repository.add_native_approved_fact(
            access=access, fact_id=fact_id, source=source, content="synthetic preference", expires_at=expiry
        )
        first_id = first.id
        session.commit()
    with Session(migrated_native_schema) as session:
        replay = ChatMemoryRepository(session).add_native_approved_fact(
            access=access, fact_id=fact_id, source=source, content="synthetic preference", expires_at=expiry
        )
        replay_id = replay.id
        session.commit()
    assert replay_id == first_id == fact_id

    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    with Session(migrated_native_schema) as session:
        # The expiry is set at approval (the PATCH that changed it later was
        # removed on 2026-10-11); another owner cannot mutate the fact.
        with pytest.raises(MemoryFactNotFound, match="not accessible"):
            ChatMemoryRepository(session).delete_native_fact(
                access=other, site=source.site, fact_id=fact_id
            )
        session.rollback()
    with Session(migrated_native_schema) as session:
        stored = session.get(type(first), fact_id)
        assert stored is not None
        assert stored.expires_at == expiry.replace(tzinfo=None)
        assert (stored.record_type, stored.user_id, stored.raven_site, stored.raven_channel_id, stored.content) == (
            "approved_fact", access.user_id, source.site, source.channel_id, "synthetic preference"
        )


@pytest.mark.non_rag_mariadb
def test_native_memory_fact_expiry_touch_delete_and_state_cas_are_owner_site_fenced(migrated_native_schema) -> None:
    """Exercise live native writer transitions, not direct ORM state seeding."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    site = "synthetic.test"
    channel = f"thread-{uuid4().hex}"
    fact_id, state_id = uuid4(), uuid4()
    source = RavenMessageRef(
        owner_user_id=access.user_id,
        site=site,
        channel_id=channel,
        message_id=f"source-{uuid4().hex}",
    )
    expiry = datetime.now(UTC) + timedelta(days=1)
    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        # The expiry is given at approval, the only live writer of it since
        # ``set_native_fact_expiry`` (no caller) was removed on 2026-10-11.
        assert repository.add_native_approved_fact(
            access=access,
            fact_id=fact_id,
            source=source,
            content="Synthetic approved preference.",
            expires_at=expiry,
        ).id == fact_id
        state = repository.ensure_native_conversation_state(
            access=access,
            state_id=state_id,
            site=site,
            channel_id=channel,
            enable_default_title=True,
        )
        # The site-scoped ``touch_native_facts_used_in_prompt`` (no caller) was removed on
        # 2026-10-11; the dispatcher touches rendered facts through ``touch_facts_used_in_prompt``.
        repository.touch_facts_used_in_prompt(access=access, fact_ids=(fact_id, fact_id))
        assert repository.set_native_title_if_not_manual(
            access=access, site=site, channel_id=channel, title="Generated title", title_source="generated"
        ) is True
        assert repository.compare_and_set_native_summary(
            access=access,
            site=site,
            channel_id=channel,
            expected_version=0,
            expected_watermark_message_id=None,
            summary="Synthetic summary.",
            summary_token_count=2,
            watermark_message_id="assistant-reply-1",
        ) is True
        # The stale version must not overwrite the durable summary.
        assert repository.compare_and_set_native_summary(
            access=access,
            site=site,
            channel_id=channel,
            expected_version=0,
            expected_watermark_message_id=None,
            summary="stale",
            summary_token_count=1,
            watermark_message_id="assistant-reply-2",
        ) is False
        session.commit()

    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        memory = repository.load_native_conversation_memory(access=access, site=site, channel_id=channel)
        assert memory.summary == "Synthetic summary."
        assert memory.summary_watermark_message_id == "assistant-reply-1"
        assert memory.summary_version == 1
        assert [fact.id for fact in memory.facts] == [fact_id]
        stored_fact = session.get(UserMemoryFact, fact_id)
        stored_state = session.get(UserMemoryFact, state_id)
        assert stored_fact is not None and stored_state is not None
        assert stored_fact.expires_at == expiry.replace(tzinfo=None)
        assert stored_fact.last_used_at is not None
        assert (stored_state.display_title, stored_state.title_source, stored_state.summary_token_count) == (
            "Generated title", "generated", 2
        )
        # A manual title is final for automatic writers but a later manual edit
        # is deliberately permitted.
        assert repository.set_native_title_if_not_manual(
            access=access, site=site, channel_id=channel, title="Manual title", title_source="manual"
        ) is True
        assert repository.set_native_title_if_not_manual(
            access=access, site=site, channel_id=channel, title="Automatic overwrite", title_source="generated"
        ) is False
        with pytest.raises(MemoryFactNotFound, match="not accessible"):
            repository.delete_native_fact(access=other, site=site, fact_id=fact_id)
        session.rollback()

    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        repository.delete_native_fact(access=access, site=site, fact_id=fact_id)
        session.commit()
    with Session(migrated_native_schema) as session:
        assert session.get(UserMemoryFact, fact_id) is None


@pytest.mark.non_rag_mariadb
def test_native_summary_invalidation_is_owner_channel_watermark_cas_and_preserves_other_state(
    migrated_native_schema,
) -> None:
    """An edited source fences stale summary writers without deleting facts/title."""

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    site, channel = "synthetic-edit.test", f"thread-{uuid4().hex}"
    state_id, fact_id = uuid4(), uuid4()
    watermark = f"assistant-{uuid4().hex}"
    with Session(migrated_native_schema) as session:
        memory = ChatMemoryRepository(session)
        memory.ensure_native_conversation_state(
            access=access, state_id=state_id, site=site, channel_id=channel, enable_default_title=True
        )
        assert memory.set_native_title_if_not_manual(
            access=access, site=site, channel_id=channel, title="Preserved title", title_source="generated"
        )
        assert memory.compare_and_set_native_summary(
            access=access,
            site=site,
            channel_id=channel,
            expected_version=0,
            expected_watermark_message_id=None,
            summary="Derived text that must be invalidated.",
            summary_token_count=7,
            watermark_message_id=watermark,
        )
        memory.add_native_approved_fact(
            access=access,
            fact_id=fact_id,
            source=RavenMessageRef(
                owner_user_id=access.user_id,
                site=site,
                channel_id=channel,
                message_id=f"source-{uuid4().hex}",
            ),
            content="Approved fact survives an edit.",
        )
        # A foreign owner gets no existence oracle and cannot clear state.
        with pytest.raises(ChatNotFound):
            memory.invalidate_native_summary_if_fenced(
                access=other,
                site=site,
                channel_id=channel,
                expected_version=1,
                expected_watermark_message_id=watermark,
            )
        assert memory.invalidate_native_summary_if_fenced(
            access=access,
            site=site,
            channel_id=channel,
            expected_version=1,
            expected_watermark_message_id="assistant-other",
        ) is False
        assert memory.invalidate_native_summary_if_fenced(
            access=access,
            site=site,
            channel_id=channel,
            expected_version=1,
            expected_watermark_message_id=watermark,
        ) is True
        session.commit()

    with Session(migrated_native_schema) as session:
        state = session.get(UserMemoryFact, state_id)
        fact = session.get(UserMemoryFact, fact_id)
        assert state is not None and fact is not None
        assert (
            state.summary,
            state.summary_token_count,
            state.summary_watermark_message_id,
            state.summary_version,
            state.display_title,
            state.title_source,
            fact.content,
        ) == (None, None, None, 2, "Preserved title", "generated", "Approved fact survives an edit.")


@pytest.mark.non_rag_mariadb
def test_native_state_lock_promotes_only_neutral_state_and_rejects_conflicting_upsert(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic.test", f"thread-{uuid4().hex}"
    state_id = uuid4()
    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        locked = repository.ensure_native_conversation_state_locked(
            access=access, state_id=state_id, site=site, channel_id=channel
        )
        assert (locked.id, locked.title_source, locked.summary, locked.summary_version) == (state_id, None, None, 0)
        # Activity may create a neutral row first.  Lifecycle can promote only
        # that precise state to default title ownership.
        promoted = repository.ensure_native_conversation_state(
            access=access, state_id=state_id, site=site, channel_id=channel, enable_default_title=True
        )
        assert promoted.title_source == "default"
        assert repository.upsert_native_conversation_state(
            access=access,
            state_id=state_id,
            site=site,
            channel_id=channel,
            display_title=None,
            title_source="default",
            summary=None,
            summary_version=0,
            summary_token_count=None,
            summary_watermark_message_id=None,
        ).id == state_id
        with pytest.raises(ValueError, match="identifier is already bound"):
            repository.upsert_native_conversation_state(
                access=access,
                state_id=uuid4(),
                site=site,
                channel_id=channel,
                display_title=None,
                title_source="default",
                summary=None,
                summary_version=0,
                summary_token_count=None,
                summary_watermark_message_id=None,
            )
        session.rollback()


@pytest.mark.non_rag_mariadb
def test_native_fact_cap_and_expiry_validation_preserve_existing_facts(migrated_native_schema) -> None:
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic.test", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        for index in range(MAX_ACTIVE_MEMORY_FACTS):
            repository.add_native_approved_fact(
                access=access,
                fact_id=uuid4(),
                source=RavenMessageRef(
                    owner_user_id=access.user_id,
                    site=site,
                    channel_id=channel,
                    message_id=f"source-cap-{index}",
                ),
                content=f"Synthetic fact {index}",
            )
        with pytest.raises(ValueError, match="memory fact limit"):
            repository.add_native_approved_fact(
                access=access,
                fact_id=uuid4(),
                source=RavenMessageRef(
                    owner_user_id=access.user_id,
                    site=site,
                    channel_id=channel,
                    message_id="source-over-cap",
                ),
                content="Synthetic over-cap fact",
            )
        with pytest.raises(ValueError, match="future"):
            repository.add_native_approved_fact(
                access=access,
                fact_id=uuid4(),
                source=RavenMessageRef(
                    owner_user_id=access.user_id,
                    site=site,
                    channel_id=channel,
                    message_id="source-expired",
                ),
                content="Synthetic expired fact",
                expires_at=datetime.now(UTC) - timedelta(seconds=1),
            )
        session.commit()
    with Session(migrated_native_schema) as session:
        rows = ChatMemoryRepository(session).list_active_native_facts(
            access=access, site=site, channel_id=channel
        )
    assert len(rows) == MAX_ACTIVE_MEMORY_FACTS


@pytest.mark.non_rag_mariadb
def test_two_mariadb_sessions_can_advance_one_native_summary_version_only_once(migrated_native_schema) -> None:
    """Two real sessions race one SQL compare-and-set without a process lock."""
    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    site, channel = "synthetic.test", f"thread-{uuid4().hex}"
    with Session(migrated_native_schema) as session:
        ChatMemoryRepository(session).ensure_native_conversation_state(
            access=access, state_id=uuid4(), site=site, channel_id=channel, enable_default_title=True
        )
        session.commit()

    barrier = Barrier(2)

    def attempt(summary: str, watermark: str) -> bool:
        with Session(migrated_native_schema) as session:
            barrier.wait(timeout=5)
            result = ChatMemoryRepository(session).compare_and_set_native_summary(
                access=access,
                site=site,
                channel_id=channel,
                expected_version=0,
                expected_watermark_message_id=None,
                summary=summary,
                summary_token_count=1,
                watermark_message_id=watermark,
            )
            session.commit()
            return result

    with ThreadPoolExecutor(max_workers=2) as workers:
        outcomes = list(workers.map(lambda values: attempt(*values), (("first", "reply-1"), ("second", "reply-2"))))

    assert sorted(outcomes) == [False, True]
    with Session(migrated_native_schema) as session:
        state = ChatMemoryRepository(session).get_native_conversation_state(
            access=access, site=site, channel_id=channel
        )
    assert state is not None
    assert state.summary_version == 1
    assert (state.summary, state.summary_watermark_message_id) in {
        ("first", "reply-1"), ("second", "reply-2"),
    }


@pytest.mark.non_rag_mariadb
def test_prompt_fact_touch_marks_only_the_students_own_rendered_facts(migrated_native_schema) -> None:
    """``touch_facts_used_in_prompt`` is what native generation calls after a prompt.

    It survived the legacy projection's retirement narrowed to the student
    owner it is actually called with.  It must touch exactly the rendered IDs
    the caller owns -- never a candidate it was not given and never another
    student's fact passed in the same list -- and it must still refuse an
    owner type it no longer supports rather than guessing a predicate.
    """
    from scr.DB.crud.ownership import DevSessionOwner

    access = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    site = "synthetic.test"

    def approve(owner: StudentAccessContext) -> object:
        fact_id = uuid4()
        source = RavenMessageRef(
            owner_user_id=owner.user_id,
            site=site,
            channel_id=f"thread-{fact_id.hex}",
            message_id=f"source-{fact_id.hex}",
        )
        with Session(migrated_native_schema) as session:
            ChatMemoryRepository(session).add_native_approved_fact(
                access=owner, fact_id=fact_id, source=source, content=f"Synthetic preference {fact_id.hex[:8]}."
            )
            session.commit()
        return fact_id

    rendered, not_rendered, foreign = approve(access), approve(access), approve(other)
    with Session(migrated_native_schema) as session:
        ChatMemoryRepository(session).touch_facts_used_in_prompt(
            access=access, fact_ids=[rendered, rendered, foreign]
        )
        session.commit()
    with Session(migrated_native_schema) as session:
        touched = {
            fact_id: session.get(UserMemoryFact, fact_id).last_used_at
            for fact_id in (rendered, not_rendered, foreign)
        }
    assert touched[rendered] is not None
    assert touched[not_rendered] is None
    assert touched[foreign] is None

    with Session(migrated_native_schema) as session:
        with pytest.raises(ValueError, match="unsupported chat owner"):
            ChatMemoryRepository(session).touch_facts_used_in_prompt(
                access=DevSessionOwner("a" * 64), fact_ids=[rendered]
            )
