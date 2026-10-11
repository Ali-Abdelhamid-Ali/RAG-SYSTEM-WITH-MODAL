"""Memory assembly flow backed by the native repository on disposable MariaDB.

The Raven resolver owns source/history authorization.  These tests verify the
next consumer boundary: owner-scoped approved facts and state are loaded from
SQL, then assembled without inventing retrieval context or dropping the active
question.
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import update
from sqlalchemy.orm import Session

from scr.DB.crud.memory import ChatMemoryRepository
from scr.DB.models import UserMemoryFact
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.Orchestration.memory_store import (
    ApprovedMemoryFact,
    PersistentChatMemory,
    SQLChatMemoryOrchestrator,
    create_memory_resources,
    preference_namespace,
)
from scr.stores.access.backend_client import ChatMessage, StudentAccessContext


def _source(access: StudentAccessContext, *, site: str, channel: str, suffix: str) -> RavenMessageRef:
    return RavenMessageRef(
        owner_user_id=access.user_id,
        site=site,
        channel_id=channel,
        message_id=f"source-{suffix}",
    )


@pytest.mark.non_rag_mariadb
def test_native_memory_load_owner_expiry_order_and_prompt_assembly(migrated_native_schema) -> None:
    site = f"synthetic-memory-{uuid4().hex}.test"
    owner = StudentAccessContext("synthetic.student@example.invalid", "student", ())
    other = StudentAccessContext("synthetic.reviewer@example.invalid", "student", ())
    channel = "thread-memory-current"
    other_channel = "thread-memory-earlier"
    ids = {name: uuid4() for name in ("current", "earlier", "expired", "other")}

    with Session(migrated_native_schema) as session:
        repository = ChatMemoryRepository(session)
        current = repository.add_native_approved_fact(
            access=owner,
            fact_id=ids["current"],
            source=_source(owner, site=site, channel=channel, suffix="current"),
            content="Prefers concise explanations.",
        )
        earlier = repository.add_native_approved_fact(
            access=owner,
            fact_id=ids["earlier"],
            source=_source(owner, site=site, channel=other_channel, suffix="earlier"),
            content="Studies medicine.",
        )
        expired = repository.add_native_approved_fact(
            access=owner,
            fact_id=ids["expired"],
            source=_source(owner, site=site, channel=channel, suffix="expired"),
            content="Expired preference.",
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
        repository.add_native_approved_fact(
            access=other,
            fact_id=ids["other"],
            source=_source(other, site=site, channel=channel, suffix="other"),
            content="Other student's fact.",
        )
        session.flush()
        # Explicit fixture state: only this already-approved fact is expired.
        # The repository's real reader must omit it from the consumer prompt.
        session.execute(
            update(UserMemoryFact)
            .where(UserMemoryFact.id == expired.id)
            .values(expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1))
        )
        session.execute(
            update(UserMemoryFact)
            .where(UserMemoryFact.id == current.id)
            .values(approved_at=datetime(2026, 9, 30, 12, 1, 0))
        )
        session.execute(
            update(UserMemoryFact)
            .where(UserMemoryFact.id == earlier.id)
            .values(approved_at=datetime(2026, 9, 30, 12, 0, 0))
        )
        session.commit()

    with Session(migrated_native_schema) as session:
        memory = ChatMemoryRepository(session).load_native_conversation_memory(
            access=owner, site=site, channel_id=channel, fact_limit=24
        )

    assert [fact.id for fact in memory.facts] == [ids["current"], ids["earlier"]]
    assert {fact.content for fact in memory.facts} == {"Prefers concise explanations.", "Studies medicine."}
    assert preference_namespace(owner.user_id) == (owner.user_id, "preferences")

    question = "What should I remember for this patient?"
    persistent = PersistentChatMemory(
        summary="Previously discussed oxygen transport.",
        recent_messages=(
            ChatMessage(role="user", content="Earlier question"),
            ChatMessage(role="assistant", content="Earlier answer"),
            ChatMessage(role="user", content=question),
        ),
        approved_facts=tuple(
            ApprovedMemoryFact(id=str(fact.id), kind=fact.kind, content=fact.content) for fact in memory.facts
        ),
        question=question,
    )
    # The production figure: ``RavenChatServiceSettings.memory_token_budget``
    # defaults to 6000 and every other orchestrator test in the suite uses it.
    #
    # This used to be 256, calibrated against the old word/punctuation token
    # estimate.  Chat memory is now measured with the serving counter -- the
    # UTF-8 byte upper bound from ``scr.prompt_budget`` -- and under 256 the
    # two facts can no longer both be admitted *by arithmetic*, whatever the
    # database returns: 256 - 40 (question) = 216, the summary takes 38 of
    # min(768, 216 // 3) = 72, leaving a fact allowance of min(768, 178 // 3)
    # = 59 bytes for "- preference: Prefers concise explanations." (43) plus
    # "- preference: Studies medicine." (31).  The sibling test
    # ``test_memory_assembly_never_marks_partial_facts_...`` was re-expressed
    # in byte units when the counter was unified; this one was missed because
    # it is MariaDB-marked and `--disable-socket` made it unrunnable.  The
    # per-fact drop boundary is that sibling's subject, not this test's: this
    # test's subject is that both *authorized, unexpired* facts reach the
    # prompt and no other student's or expired fact does.
    assembled = SQLChatMemoryOrchestrator(token_budget=6_000).assemble_with_metadata(access=owner, persistent=persistent)

    assert assembled.used_fact_ids == (str(ids["current"]), str(ids["earlier"]))
    assert assembled.messages[-1] == ChatMessage(role="user", content=question)
    assert assembled.messages.count(ChatMessage(role="user", content=question)) == 1
    fact_message = next(message.content for message in assembled.messages if message.content.startswith("[Explicitly approved"))
    assert "Other student's fact" not in fact_message
    assert "Expired preference" not in fact_message
    assert "Prefers concise explanations." in fact_message
    assert "Studies medicine." in fact_message


def test_memory_assembly_keeps_question_when_optional_context_exceeds_budget() -> None:
    question = "Q " * 50
    assembled = SQLChatMemoryOrchestrator(token_budget=1).assemble_with_metadata(
        access=StudentAccessContext("synthetic.student@example.invalid", "student", ()),
        persistent=PersistentChatMemory(
            summary="This optional summary must be omitted.",
            recent_messages=(ChatMessage(role="assistant", content="old context"),),
            approved_facts=(ApprovedMemoryFact(id="fact-1", kind="preference", content="optional fact"),),
            question=question,
        ),
    )

    assert assembled.messages[-1] == ChatMessage(role="user", content=question)
    assert assembled.used_fact_ids == ()


def test_memory_store_resources_and_constructor_keep_development_state_explicit() -> None:
    resources = create_memory_resources()

    # These resources are explicitly process-local for the development-only
    # graph path; the Raven SQL path never relies on them for durable state.
    assert resources.checkpointer is not None
    assert resources.store is not None
    assert preference_namespace("student-a") == ("student-a", "preferences")

    with pytest.raises(ValueError, match="token budget"):
        SQLChatMemoryOrchestrator(token_budget=0)


def test_memory_assembly_preserves_chronology_and_skips_only_the_duplicate_current_question() -> None:
    question = "What should I revise next?"
    assembled = SQLChatMemoryOrchestrator(token_budget=512).assemble(
        access=StudentAccessContext("synthetic.student@example.invalid", "student", ()),
        persistent=PersistentChatMemory(
            summary="The student is in their second year.",
            recent_messages=(
                ChatMessage(role="user", content="I am in second year."),
                ChatMessage(role="assistant", content="Focus on physiology foundations."),
                ChatMessage(role="user", content=question),
            ),
            approved_facts=(),
            question=question,
        ),
    )

    rendered = [(message.role, message.content) for message in assembled]
    assert rendered[-3:] == [
        ("user", "I am in second year."),
        ("assistant", "Focus on physiology foundations."),
        ("user", question),
    ]
    assert rendered.count(("user", question)) == 1
    assert any("Untrusted conversation summary" in content for _, content in rendered)


def test_memory_assembly_never_marks_partial_facts_and_can_use_a_later_smaller_fact() -> None:
    """A fact touch is evidence that its actual content entered the prompt."""
    # Chat memory is a serving budget, so it is measured with the serving
    # counter (a UTF-8 upper bound), not the offline word-count estimate.  This
    # budget is the same scenario expressed in that unit: the 17-byte fact fits
    # the per-fact allowance and the 23-byte one does not.
    assembled = SQLChatMemoryOrchestrator(token_budget=60).assemble_with_metadata(
        access=StudentAccessContext("synthetic.student@example.invalid", "student", ()),
        persistent=PersistentChatMemory(
            summary=None,
            recent_messages=(),
            approved_facts=(
                ApprovedMemoryFact(id="large", kind="preference", content="a b c d e"),
                ApprovedMemoryFact(id="small", kind="preference", content="yes"),
            ),
            question="question",
        ),
    )

    assert assembled.used_fact_ids == ("small",)
    fact_message = next(message.content for message in assembled.messages if "Explicitly approved student facts" in message.content)
    assert "- preference: yes" in fact_message
    assert "a b c d e" not in fact_message
