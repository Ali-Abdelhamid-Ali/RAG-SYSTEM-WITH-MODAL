from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore

from scr.integrations.raven_native_source import VerifiedRavenSource
from scr.stores.access.backend_client import StudentAccessContext
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator
from scr.stores.Orchestration.native_checkpoint import memory_thread_id
from scr.stores.Orchestration.native_langgraph_memory import NativeLangGraphMemory


class Checkpoints:
    def __init__(self):
        self.saver = InMemorySaver()
        self.purged = []
    @contextmanager
    def open(self): yield self.saver
    def purge_other_epochs(self, saver, *, prefix, current_thread):
        for thread in tuple(saver.storage):
            if thread.startswith(prefix) and int(thread.removeprefix(prefix)) < int(current_thread.removeprefix(prefix)):
                saver.delete_thread(thread)
                self.purged.append(thread)


class Facts(InMemoryStore):
    def __init__(self, *, owner="student-a", site="raven.localhost"):
        super().__init__()
        self.namespace = ("raven", "approved-facts", site.replace(".", "-"), owner)


def source(message_id="q1", *, content="First question", role="user", revision=1, owner="student-a", site="raven.localhost", channel="thread-a", seconds=0):
    now = datetime(2026, 10, 5, tzinfo=UTC)
    return VerifiedRavenSource(owner_user_id=owner, assigned_bot_id="bot-a", site=site,
        conversation_channel_id=channel, message_channel_id=channel, source_title=None,
        channel_created_at=now, channel_last_activity_at=now, last_activity_is_creation_fallback=False,
        message_id=message_id, content=content, message_created_at=now + timedelta(seconds=seconds), role=role,
        source_key="a" * 64, source_revision=revision)


def service(resources, facts):
    return NativeLangGraphMemory(session_factory=None, checkpoints=resources,
        renderer=SQLChatMemoryOrchestrator(token_budget=6000), fact_store_factory=lambda *args, **kwargs: facts)


def invoke(memory, sources, *, epoch=1, summary=None, summary_version=0, summary_watermark=None):
    final = sources[-1]
    return memory.assemble(access=StudentAccessContext(final.owner_user_id, "student", ()), site=final.site,
        channel_id=final.conversation_channel_id, selection_epoch=epoch, sources=tuple(sources),
        summary=summary, summary_version=summary_version, summary_watermark=summary_watermark)


def thread_of(item, epoch=1):
    return memory_thread_id(owner_user_id=item.owner_user_id, site=item.site, channel_id=item.conversation_channel_id, selection_epoch=epoch)


def state(resources, item, epoch=1):
    checkpoint = resources.saver.get({"configurable": {"thread_id": thread_of(item, epoch)}})
    return checkpoint["channel_values"] if checkpoint else {}


def test_real_checkpoint_reopened_by_new_orchestrator_retains_turns_and_deduplicates_ids():
    resources, facts = Checkpoints(), Facts()
    question = source()
    invoke(service(resources, facts), [question])
    assert [m.id for m in state(resources, question)["messages"]] == ["q1"]
    # Only the later trusted delivered Raven reply enters durable memory.
    reply = source("a1", role="assistant", content="Accepted answer", seconds=1)
    followup = source("q2", content="Follow up", seconds=2)
    output = invoke(service(resources, facts), [question, reply, followup])
    assert output.prior_messages == (("user", "First question"), ("assistant", "Accepted answer"))
    invoke(service(resources, facts), [question, reply, followup])
    assert [m.id for m in state(resources, question)["messages"]] == ["q1", "a1", "q2"]
    values = state(resources, question)
    assert "access" not in values and "persistent" not in values and "result" not in values
    assert "approved_facts" not in values and "rendered_prompt" not in values


@pytest.mark.parametrize("change", ["edit", "delete", "summary"])
def test_authoritative_invalidation_purges_historical_checkpoint_copies(change):
    resources, facts = Checkpoints(), Facts()
    question = source(content="Old sensitive text")
    followup = source("q2", seconds=1)
    invoke(service(resources, facts), [question, followup], summary="Old summary", summary_version=1, summary_watermark="a0")
    if change == "edit":
        fresh = [replace(question, content="Corrected text", source_revision=2), followup]
    elif change == "delete": fresh = [followup]
    else: fresh = [question, followup]
    invoke(service(resources, facts), fresh, summary=None)
    checkpoints = list(resources.saver.list({"configurable": {"thread_id": thread_of(question)}}))
    assert checkpoints
    for checkpoint in checkpoints:
        values = checkpoint.checkpoint["channel_values"]
        assert values.get("summary") != "Old summary"
        if change != "summary":
            assert all(m.content != "Old sensitive text" for m in values.get("messages", ()))


def test_scope_epoch_isolation_purges_only_same_owner_site_channel():
    resources, facts = Checkpoints(), Facts()
    original = source()
    others = [source(owner="student-b"), source(site="other.test"), source(channel="other-thread")]
    for item in [original, *others]: invoke(service(resources, facts), [item])
    fresh = source("new-epoch", content="New material")
    invoke(service(resources, facts), [fresh], epoch=2)
    assert not state(resources, original, 1)
    assert [m.id for m in state(resources, fresh, 2)["messages"]] == ["new-epoch"]
    assert all(state(resources, item) for item in others)


def test_approved_preference_crosses_threads_but_never_checkpointed_and_deletion_is_immediate():
    resources, facts = Checkpoints(), Facts()
    fact_id = "5f549be8-8e92-4c9b-b3d2-5a2e65007dbf"
    facts.put(facts.namespace, fact_id, {"kind": "preference", "content": "Use concise explanations"})
    first = invoke(service(resources, facts), [source()])
    second_source = source(channel="thread-b")
    second = invoke(service(resources, facts), [second_source])
    assert "Use concise explanations" in first.additional_system_instruction
    assert "Use concise explanations" in second.additional_system_instruction
    assert "not document evidence or a citation source" in second.additional_system_instruction
    assert second.assembled.used_fact_ids == (fact_id,)
    for checkpoint in resources.saver.list(None):
        assert "Use concise explanations" not in repr(checkpoint.checkpoint)
    facts.delete(facts.namespace, fact_id)
    after = invoke(service(resources, facts), [second_source])
    assert "Use concise explanations" not in after.additional_system_instruction
    assert after.assembled.used_fact_ids == ()


def test_rejects_unverified_or_wrong_scope_before_checkpoint_write():
    resources, facts = Checkpoints(), Facts()
    with pytest.raises(ValueError, match="not verified"):
        service(resources, facts).assemble(access=StudentAccessContext("student-b", "student", ()),
            site="raven.localhost", channel_id="thread-a", selection_epoch=1, sources=(source(),),
            summary=None, summary_version=0, summary_watermark=None)
    assert not resources.saver.storage


def test_insertion_order_is_reconciled_and_delayed_epoch_never_purges_future():
    resources, facts = Checkpoints(), Facts()
    later = source("later", seconds=1)
    earlier = source("earlier")
    invoke(service(resources, facts), [later])
    invoke(service(resources, facts), [earlier, later])
    assert [m.id for m in state(resources, later)["messages"]] == ["earlier", "later"]
    invoke(service(resources, facts), [later], epoch=3)
    invoke(service(resources, facts), [earlier], epoch=1)
    assert state(resources, later, epoch=3)


def test_unicode_memory_respects_all_schema_headers_and_only_reports_whole_facts():
    from uuid import uuid4
    from scr.integrations.raven_job_service import _native_library_additional_instruction
    resources, facts = Checkpoints(), Facts()
    fact_contents = {}
    for _ in range(24):
        key, content = str(uuid4()), "اشرح باختصار وبالعربية " * 12
        fact_contents[key] = content
        facts.put(facts.namespace, key, {"kind": "preference", "content": content})
    question = source(content="السؤال الحالي لا يتم اختصاره " * 15)
    headers = [(_native_library_additional_instruction(structured=structured, has_image=image) or "")
        for structured in (False, True) for image in (False, True)]
    budget = 4000 - 2 - max(len(value.encode()) for value in headers)
    result = service(resources, facts).assemble(access=StudentAccessContext("student-a", "student", ()),
        site=question.site, channel_id=question.conversation_channel_id, selection_epoch=1, sources=(question,),
        summary="ملخص سابق موثوق المصدر " * 400, summary_version=1, summary_watermark="prior-reply", system_byte_budget=budget)
    assert result.assembled.messages[-1].content == question.content
    for header in headers:
        assert len((header + "\n\n" + result.additional_system_instruction).encode()) <= 4000
    assert result.assembled.used_fact_ids
    for key in result.assembled.used_fact_ids:
        assert fact_contents[key] in result.additional_system_instruction
    assert len(result.assembled.used_fact_ids) < 24


def test_framework_memory_reaches_budgeted_grounded_prompt_without_becoming_evidence():
    from uuid import uuid4
    from scr.stores.library.retrieval_context import build_source_grounded_prompt, LibrarySource, LibrarySelection, RetrievalDecision
    from scr.stores.library.contracts import LibraryConflict
    resources, facts = Checkpoints(), Facts()
    facts.put(facts.namespace, str(uuid4()), {"kind": "preference", "content": "Prefer brief explanations"})
    question = source(content="What does the retina detect?")
    memory = invoke(service(resources, facts), [question], summary="A complete short summary.", summary_version=1, summary_watermark="prior")
    assert "A complete short summary." in memory.additional_system_instruction
    course = "course/" + "a" * 64
    evidence = LibrarySource(label="S1", resource_id=uuid4(), version_id=uuid4(), course_ref=course, chapter_ref=None,
        scope="public", owner_user_id=None, point_id=uuid4(), collection_name="university_materials",
        chunk_index=0, page=0, score=0.9, text="The retina detects light.")
    decision = RetrievalDecision(LibrarySelection(course), (evidence,), "not_configured", False)
    class Counter:
        seen = []
        def count(self, text): return len(text.encode())
        def count_messages(self, messages):
            self.seen.append(messages)
            return sum(len(role.encode()) + len(content.encode()) + 4 for role, content in messages)
    counter = Counter()
    prompt = build_source_grounded_prompt(question=question.content, decision=decision, max_answer_tokens=512,
        serving_context_tokens=12000, token_counter=counter, prior_messages=memory.prior_messages,
        additional_system_instruction=memory.additional_system_instruction)
    assert "Prefer brief explanations" in prompt.messages[0][1]
    assert "A complete short summary." in prompt.messages[0][1]
    assert prompt.sources == (evidence,)
    assert counter.count_messages(prompt.messages) + 512 <= 12000
    with pytest.raises(LibraryConflict, match="no-context"):
        build_source_grounded_prompt(question=question.content, decision=replace(decision, sources=(), no_context=True),
            additional_system_instruction=memory.additional_system_instruction)
