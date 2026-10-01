from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

import scr.integrations.local_chat_orchestration as local
from scr.integrations.raven_chat_service import ModelAnswer
from scr.stores.access.backend_client import ChatMessage


class _Session:
    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    @contextmanager
    def begin(self):
        yield self


async def _inline(callable_, *args, **kwargs):
    return callable_(*args, **kwargs)


def _orchestrator(**settings: object) -> local.LocalChatOrchestrator:
    return local.LocalChatOrchestrator(
        session_factory=_Session,
        llm=object(),
        model_name="test-model",
        settings=local.LocalMemorySettings(**settings),
    )


def test_render_context_keeps_current_question_and_uses_only_fitting_approved_facts() -> None:
    first_fact, second_fact = uuid4(), uuid4()
    memory = SimpleNamespace(
        summary="prior summary",
        facts=(
            SimpleNamespace(id=first_fact, content="second-year medical student"),
            SimpleNamespace(id=second_fact, content="this fact cannot fit"),
        ),
        recent_messages=(
            ChatMessage(role="user", content="older context"),
            ChatMessage(role="assistant", content="older answer"),
            ChatMessage(role="user", content="current question must remain whole"),
        ),
    )

    messages, fact_ids = local._render_context(memory, char_budget=160)

    assert messages[-1] == ChatMessage(role="user", content="current question must remain whole")
    assert fact_ids == (first_fact,)
    assert all("this fact cannot fit" not in message.content for message in messages)
    assert all(message.content != "older context" for message in messages)


def test_prompt_messages_reads_context_and_marks_only_rendered_facts(monkeypatch) -> None:
    fact_id = uuid4()
    owner, chat_id, through_id = object(), uuid4(), uuid4()
    calls: dict[str, object] = {}
    memory = SimpleNamespace(
        summary=None,
        facts=(SimpleNamespace(id=fact_id, content="approved preference"),),
        recent_messages=(ChatMessage(role="user", content="question"),),
    )

    class _MemoryRepository:
        def __init__(self, _session) -> None:
            pass

        def get_context(self, **kwargs):
            calls["context"] = kwargs
            return memory

        def touch_facts_used_in_prompt(self, **kwargs):
            calls["touch"] = kwargs

    import scr.DB.crud.memory as memory_module

    monkeypatch.setattr(memory_module, "ChatMemoryRepository", _MemoryRepository)
    monkeypatch.setattr(local.anyio.to_thread, "run_sync", _inline)
    orchestrator = _orchestrator()

    rendered = asyncio.run(orchestrator.prompt_messages(owner=owner, chat_id=chat_id, through_message_id=through_id))
    asyncio.run(orchestrator.mark_rendered_facts_used(owner=owner, fact_ids=rendered.rendered_fact_ids))

    assert calls["context"] == {
        "access": owner,
        "chat_id": chat_id,
        "recent_limit": 20,
        "through_message_id": through_id,
    }
    assert rendered.rendered_fact_ids == (fact_id,)
    assert calls["touch"] == {"access": owner, "fact_ids": (fact_id,)}


def test_after_reply_isolates_title_and_summary_failures(monkeypatch) -> None:
    calls: list[str] = []
    orchestrator = _orchestrator()

    async def broken_title(**_kwargs) -> None:
        calls.append("title")
        raise RuntimeError("metadata unavailable")

    async def broken_summary(**_kwargs) -> None:
        calls.append("summary")
        raise TimeoutError

    monkeypatch.setattr(orchestrator, "_generate_title_if_needed", broken_title)
    monkeypatch.setattr(orchestrator, "_refresh_summary_if_needed", broken_summary)

    asyncio.run(
        orchestrator.after_reply(
            owner=object(),
            chat_id=uuid4(),
            question_message_id=uuid4(),
            question="Explain acute anemia causes",
            logical_request_id=uuid4(),
        )
    )

    assert calls == ["title", "summary"]


def test_title_generation_uses_cas_only_for_meaningful_default_title(monkeypatch) -> None:
    calls: dict[str, object] = {}

    class _Titles:
        def __init__(self, _session) -> None:
            pass

        def has_default_title(self, **kwargs) -> bool:
            calls["needs"] = kwargs
            return True

        def set_generated_title_if_default(self, **kwargs) -> bool:
            calls["write"] = kwargs
            return True

    async def complete(_llm, **kwargs) -> str:
        calls["completion"] = kwargs
        return "Acute anemia review"

    import scr.DB.crud.chat_resources as resource_module

    monkeypatch.setattr(resource_module, "OwnedChatResourceRepository", _Titles)
    monkeypatch.setattr(local.anyio.to_thread, "run_sync", _inline)
    monkeypatch.setattr(local, "_complete_metadata_with_telemetry", complete)
    orchestrator = _orchestrator()
    owner, chat_id, source_id, request_id = object(), uuid4(), uuid4(), uuid4()

    asyncio.run(
        orchestrator._generate_title_if_needed(
            owner=owner,
            chat_id=chat_id,
            question_message_id=source_id,
            question="Explain acute anemia causes",
            logical_request_id=request_id,
        )
    )

    assert calls["completion"]["max_tokens"] == 32
    assert calls["completion"]["invocation"].kind == "title"
    assert calls["write"] == {"owner": owner, "chat_id": chat_id, "title": "Acute anemia review"}

    calls.clear()
    asyncio.run(
        orchestrator._generate_title_if_needed(
            owner=owner,
            chat_id=chat_id,
            question_message_id=source_id,
            question="hello",
            logical_request_id=request_id,
        )
    )
    assert calls == {}


def test_summary_persists_only_usable_result_with_compare_and_set(monkeypatch) -> None:
    chat_id, first_id, second_id = uuid4(), uuid4(), uuid4()
    chat = SimpleNamespace(summary_version=4, summary_through_message_id=first_id)
    records = [
        SimpleNamespace(id=first_id, role="user", content="first medical fact"),
        SimpleNamespace(id=second_id, role="assistant", content="second medical fact"),
    ]
    calls: dict[str, object] = {}

    class _MemoryRepository:
        def __init__(self, _session) -> None:
            pass

        def summary_work(self, **kwargs):
            calls["load"] = kwargs
            return chat, records, "old summary"

        def compare_and_set_summary(self, **kwargs):
            calls["write"] = kwargs
            return True

    async def summarize(*_args, **kwargs):
        calls["summarize"] = kwargs
        return "Student is in second year and reviewing anemia.", 14

    import scr.DB.crud.memory as memory_module

    monkeypatch.setattr(memory_module, "ChatMemoryRepository", _MemoryRepository)
    monkeypatch.setattr(local.anyio.to_thread, "run_sync", _inline)
    monkeypatch.setattr(local, "select_summary_records", lambda rows, **_kwargs: rows)
    monkeypatch.setattr(local, "summary_chunk_count", lambda *_args, **_kwargs: 1)
    monkeypatch.setattr(local, "summarize_records_with_telemetry", summarize)
    monkeypatch.setattr(local, "is_usable_summary", lambda value: value.startswith("Student"))
    orchestrator = _orchestrator()

    asyncio.run(orchestrator._refresh_summary_if_needed(owner=object(), chat_id=chat_id, logical_request_id=uuid4()))

    assert calls["summarize"]["max_tokens"] == 256
    assert calls["write"]["expected_version"] == 4
    assert calls["write"]["through_message_id"] == second_id
    assert calls["write"]["summary_token_count"] == 14


@pytest.mark.parametrize(
    ("question", "expected"),
    [("hello", False), ("مرحبا", False), ("Explain renal anemia", True), (None, False)],
)
def test_meaningful_question_policy(question, expected) -> None:
    assert local._is_meaningful_question(question) is expected
