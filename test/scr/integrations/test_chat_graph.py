from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.errors import NodeCancelledError

from scr.integrations.chat_graph import stream_chat_answer
from scr.integrations.raven_chat_service import ModelAnswer


class _DeterministicFakeModel:
    """A deterministic graph seam; it never contacts MedMo or a gateway."""

    def __init__(self, chunks: tuple[str, ...], *, error: BaseException | None = None) -> None:
        self.chunks = chunks
        self.error = error
        self.seen_messages = []
        self._last_answer = None

    @property
    def last_answer(self):
        return self._last_answer

    async def astream(self, messages):
        self.seen_messages = list(messages)
        try:
            for value in self.chunks:
                yield SimpleNamespace(content=value)
            if self.error is not None:
                raise self.error
            self._last_answer = ModelAnswer(text="".join(self.chunks))
        finally:
            self.closed = True


def test_graph_stream_forwards_ordered_nonempty_chunks_and_returns_one_answer() -> None:
    async def scenario() -> None:
        model = _DeterministicFakeModel(("أولاً", "، ", "ثانياً"))
        received: list[str] = []

        async def on_delta(value: str) -> None:
            received.append(value)

        answer = await stream_chat_answer(
            model=model,
            messages=[SystemMessage(content="safe"), HumanMessage(content="question")],
            on_delta=on_delta,
        )
        assert received == ["أولاً", "، ", "ثانياً"]
        assert answer.text == "أولاً، ثانياً"
        assert [message.content for message in model.seen_messages] == ["safe", "question"]
        assert model.closed is True

    asyncio.run(scenario())


def test_graph_propagates_provider_error_without_fabricating_an_answer() -> None:
    async def scenario() -> None:
        model = _DeterministicFakeModel(("partial",), error=RuntimeError("transport"))
        received: list[str] = []

        async def on_delta(value: str) -> None:
            received.append(value)

        with pytest.raises(RuntimeError, match="transport"):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=on_delta)
        assert received == ["partial"]
        assert model.last_answer is None
        assert model.closed is True

    asyncio.run(scenario())


def test_graph_propagates_cancellation_and_rejects_empty_completed_stream() -> None:
    async def cancelled() -> None:
        model = _DeterministicFakeModel((), error=asyncio.CancelledError())
        # LangGraph represents a user-raised node cancellation as its explicit
        # graph cancellation error; it must not become a successful answer.
        with pytest.raises(NodeCancelledError):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=lambda _value: asyncio.sleep(0))
        assert model.closed is True

    async def empty() -> None:
        model = _DeterministicFakeModel(("",))
        with pytest.raises(RuntimeError, match="without answer text"):
            await stream_chat_answer(model=model, messages=[HumanMessage(content="question")], on_delta=lambda _value: asyncio.sleep(0))
        assert model.closed is True

    asyncio.run(cancelled())
    asyncio.run(empty())


# --- v10: plan -> answer -> check (plan P3) ----------------------------------

import json  # noqa: E402

from scr.integrations.chat_graph import V10AnswerSteps, build_v10_answer_graph, run_v10_answer_graph  # noqa: E402
from scr.integrations.raven_question_plan import QuestionPlanOutcome  # noqa: E402
from scr.shared.answer_check import check_answer  # noqa: E402
from scr.shared.prompts import plan as plan_prompts  # noqa: E402

_PLAN = plan_prompts.parse_question_plan(json.dumps({
    "sub_questions": [{"id": "q1", "text": "a", "source_labels": ["S1"]}, {"id": "q2", "text": "b", "source_labels": []}],
    "diagnosis": {"likely_gap": "", "needs_background": False, "prerequisites": []},
    "strategy": "direct_explain", "grounding": "partial",
}), sent_labels=("S1",))


def _steps(outcome: QuestionPlanOutcome, calls: list, *, answer_error: BaseException | None = None,
           check_error: BaseException | None = None) -> V10AnswerSteps:
    async def plan():
        calls.append("plan")
        return outcome

    def with_plan(plan):
        calls.append(("with_plan", plan))
        return ["system", "planned user"]

    async def answer(messages):
        calls.append(("answer", list(messages)))
        if answer_error is not None:
            raise answer_error
        return ModelAnswer(text="## a\nx [S1]\n## b\ny", finish_reason="stop")

    def check(answer, plan):
        calls.append(("check", plan))
        if check_error is not None:
            raise check_error
        return check_answer(answer=answer.text, question="q", plan=plan, finish_reason=answer.finish_reason)

    return V10AnswerSteps(plan=plan, with_plan=with_plan, answer=answer, check=check)


def test_v10_graph_shape_is_plan_then_answer_then_check() -> None:
    graph = build_v10_answer_graph(_steps(QuestionPlanOutcome(status="failed"), []))
    nodes = set(graph.get_graph().nodes)
    assert {"plan", "apply_plan", "answer", "check"} <= nodes


def test_v10_graph_a_plan_goes_into_the_answer_and_the_check_sees_it() -> None:
    calls: list = []
    result = asyncio.run(run_v10_answer_graph(
        steps=_steps(QuestionPlanOutcome(status="planned", plan=_PLAN), calls), messages=["system", "user"],
    ))
    assert calls == ["plan", ("with_plan", _PLAN), ("answer", ["system", "planned user"]), ("check", _PLAN)]
    assert result.plan_status == "planned" and result.plan is _PLAN
    assert result.answer.text.startswith("## a")
    assert result.check.sections_match_plan is True and result.check.section_citation_counts == (1, 0)


@pytest.mark.parametrize("status", ["failed", "timeout", "invalid", "unsupported"])
def test_v10_graph_a_failed_plan_routes_straight_to_the_answer_without_a_plan(status: str) -> None:
    calls: list = []
    result = asyncio.run(run_v10_answer_graph(
        steps=_steps(QuestionPlanOutcome(status=status), calls), messages=["system", "user"],
    ))
    assert calls == ["plan", ("answer", ["system", "user"]), ("check", None)]
    assert (result.plan_status, result.plan) == (status, None)
    assert result.check.planned is False and result.check.finish_reason == "stop"


def test_v10_graph_an_answer_error_propagates_and_no_check_runs() -> None:
    calls: list = []
    with pytest.raises(RuntimeError, match="gateway down"):
        asyncio.run(run_v10_answer_graph(
            steps=_steps(QuestionPlanOutcome(status="failed"), calls, answer_error=RuntimeError("gateway down")),
            messages=["m"],
        ))
    assert calls == ["plan", ("answer", ["m"])]


def test_v10_graph_a_failing_check_never_fails_the_answer() -> None:
    calls: list = []
    result = asyncio.run(run_v10_answer_graph(
        steps=_steps(QuestionPlanOutcome(status="failed"), calls, check_error=ValueError("bad")), messages=["m"],
    ))
    assert result.check is None and result.answer.text.startswith("## a")


def test_v10_graph_disables_langsmith_ambient_tracing(monkeypatch) -> None:
    from langsmith import utils

    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    seen: list[bool] = []

    async def plan():
        seen.append(utils.tracing_is_enabled())
        return QuestionPlanOutcome(status="failed")

    steps = _steps(QuestionPlanOutcome(status="failed"), [])
    steps = V10AnswerSteps(plan=plan, with_plan=steps.with_plan, answer=steps.answer, check=steps.check)
    asyncio.run(run_v10_answer_graph(steps=steps, messages=["m"]))
    assert seen == [False]
