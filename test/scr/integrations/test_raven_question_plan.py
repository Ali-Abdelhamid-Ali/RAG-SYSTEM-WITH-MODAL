"""v10 call 1, the question plan: a plan or a plan-less fallback, never a failure."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from scr.integrations.raven_question_plan import run_question_plan
from scr.shared.prompts import plan

GOOD = json.dumps({
    "sub_questions": [{"id": "q1", "text": "What is glaucoma?", "source_labels": ["S1", "S7"]}],
    "diagnosis": {"likely_gap": "pressure", "needs_background": False, "prerequisites": []},
    "strategy": "direct_explain",
    "grounding": "sufficient",
})


class _Client:
    def __init__(self, result=None, error: Exception | None = None, delay: float = 0.0) -> None:
        self.result, self.error, self.delay, self.calls = result, error, delay, []

    async def complete_question_plan(self, **kwargs):
        self.calls.append(kwargs)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=self.result)


def _run(client, *, timeout: float = 5.0):
    return asyncio.run(run_question_plan(
        client, messages=["system", "user"], sent_labels=("S1", "S2"), max_tokens=400, timeout_seconds=timeout,
    ))


def test_a_valid_plan_is_used_and_unsent_labels_are_dropped() -> None:
    client = _Client(GOOD)
    outcome = _run(client)
    assert outcome.status == "planned"
    assert outcome.plan.sub_questions[0].source_labels == ["S1"]
    [call] = client.calls
    assert call["max_tokens"] == 400 and call["response_format"] == plan.response_format()
    assert call["messages"] == ["system", "user"] and call["invocation"] is None


@pytest.mark.parametrize(("client", "status"), [
    (_Client("not json"), "invalid"),
    (_Client(json.dumps({"sub_questions": []})), "invalid"),
    (_Client(error=RuntimeError("gateway 503")), "failed"),
    (_Client(GOOD, delay=0.5), "timeout"),
    (object(), "unsupported"),
])
def test_every_plan_failure_is_a_plan_less_outcome(client, status: str) -> None:
    outcome = _run(client, timeout=0.05)
    assert (outcome.status, outcome.plan) == (status, None)


def test_cancellation_still_propagates() -> None:
    async def scenario():
        task = asyncio.ensure_future(run_question_plan(
            _Client(GOOD, delay=5), messages=[], sent_labels=(), max_tokens=400, timeout_seconds=10,
        ))
        await asyncio.sleep(0.01)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(scenario())


def _handler_with(client, settings):
    import scr.integrations.raven_job_service as jobs

    async def remaining(_job):
        return None

    return SimpleNamespace(
        _prompt_settings=settings,
        _chat=SimpleNamespace(_llm=client, _settings=SimpleNamespace(medmo_model="medmo-8b-fp8")),
        _native_library_remaining_or_fail=remaining,
    ), jobs


def _v10_prompt():
    from uuid import UUID

    from scr.stores.library.retrieval_context import (
        LibrarySelection, LibrarySource, RetrievalDecision, build_source_grounded_prompt,
    )
    source = LibrarySource(
        label="S1", resource_id=UUID(int=1), version_id=UUID(int=2), course_ref="course/a",
        chapter_ref="chapter/a", scope="public", owner_user_id=None, point_id=UUID(int=3),
        collection_name="university_materials", chunk_index=0, page=1, score=0.5,
        text="Glaucoma damages the optic nerve.",
    )
    decision = RetrievalDecision(selection=LibrarySelection("course/a", frozenset({"chapter/a"})),
                                 sources=(source,), threshold_status="not_configured", no_context=False)
    return build_source_grounded_prompt(question="What is glaucoma?", decision=decision, prompt_system="v10")


def _source():
    return SimpleNamespace(owner_user_id="student-a", site="raven.localhost", conversation_channel_id="thread-a",
                           message_id="q-1", source_revision=1)


@pytest.mark.parametrize("raw", [GOOD, "not json"])
def test_the_worker_inserts_a_valid_plan_and_otherwise_sends_the_v10_prompt_unchanged(raw: str, monkeypatch) -> None:
    """Plan P3: the worker's v10 graph (plan -> answer -> check) sends one answer call."""
    from functools import partial
    from uuid import uuid4

    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.shared.prompts.settings import PromptSystemSettings
    from scr.stores.access import StudentAccessContext

    client = _Client(raw)
    handler, jobs = _handler_with(client, PromptSystemSettings(system="v10", plan_max_tokens=300))
    handler._v10_question_plan = partial(jobs.NativeRavenJobGenerationHandler._v10_question_plan, handler)
    recorded = []
    handler._trace_sink = SimpleNamespace(record_answer_check=lambda job_id, check, run_id=None: recorded.append(check))
    answer_calls = []

    async def generate(llm, **arguments):
        answer_calls.append(arguments)
        return ModelAnswer(text="## What is glaucoma?\nOptic nerve damage [S1].", finish_reason="stop")

    monkeypatch.setattr(jobs, "_generate_with_telemetry", generate)
    prompt = _v10_prompt()
    access = StudentAccessContext("student-a", "student", ())
    run_id = uuid4()
    answer = asyncio.run(jobs.NativeRavenJobGenerationHandler._v10_answer(
        handler, job=SimpleNamespace(id=uuid4()), access=access,
        source=SimpleNamespace(**vars(_source()), content="What is glaucoma?"), prompt=prompt,
        generation_arguments={"user_id": "student-a", "chat_id": None, "messages": [], "invocation": None},
        run_id=run_id,
    ))
    [call] = client.calls
    assert call["max_tokens"] == 300
    assert call["invocation"].kind == "answer_plan" and call["invocation"].prompt_version == plan.VERSION
    assert [(message.role, message.content) for message in call["messages"]] == list(prompt.plan_messages)
    [sent_call] = answer_calls
    sent = [(message.role, message.content) for message in sent_call["messages"]]
    if raw == GOOD:
        assert "<plan_json>" in sent[1][1] and sent[1][1].endswith(prompt.question_tail)
    else:
        assert sent == list(prompt.messages)
    assert answer.text.startswith("## What is glaucoma?")
    [check] = recorded
    assert check.answer_section_count == 1 and check.section_citation_counts == (1,)
    assert check.plan_sub_question_count == (1 if raw == GOOD else 0)
    assert check.finish_reason == "stop" and check.script_matches
