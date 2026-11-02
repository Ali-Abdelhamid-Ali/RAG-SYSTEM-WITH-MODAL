"""The LangGraph flows of one answer.

* ``build_chat_stream_graph``: the one-node chat stream (every v9 answer and
  every streamed turn), unchanged.
* ``build_v10_answer_graph`` (plan P3, ``RAVEN_PROMPT_SYSTEM=v10``): ``plan``
  -> (``apply_plan`` when a plan came back) -> ``answer`` -> ``check``.  Each
  node wraps an existing step that the caller passes in (``V10AnswerSteps``):
  the plan call, the existing answer call, the plan-to-messages render and the
  code-only ``AnswerCheck``.  No checkpoint, no retry, no extra model call,
  and no LangChain tracing (the caller's M8.1 spans stay the record).
"""

from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Literal, TypedDict

from langchain_core.messages import AIMessage, BaseMessage

from scr.integrations.raven_question_plan import QuestionPlanOutcome, QuestionPlanStatus
from langgraph.config import get_stream_writer
from langsmith import tracing_context
from langgraph.graph import END, START, StateGraph

from scr.shared.answer_check import AnswerCheck
from scr.shared.prompts.plan import QuestionPlan

if TYPE_CHECKING:
    # Annotations only: the worker (``raven_job_service``) imports this module
    # at load time, and ``raven_chat_service`` imports the worker.
    from scr.integrations.raven_chat_service import ModelAnswer
    from scr.stores.llm.medmo_chat_model import MedMoChatModel

__all__ = [
    "ChatStreamState",
    "V10AnswerResult",
    "V10AnswerState",
    "V10AnswerSteps",
    "build_chat_stream_graph",
    "build_v10_answer_graph",
    "run_v10_answer_graph",
    "stream_chat_answer",
]

LOGGER = logging.getLogger("raven.job_service")


class ChatStreamState(TypedDict, total=False):
    messages: list[BaseMessage]
    answer: str


def build_chat_stream_graph(*, model: MedMoChatModel):
    """Compile a no-retry/no-checkpoint graph that forwards real answer deltas."""

    async def generate_answer(state: ChatStreamState) -> ChatStreamState:
        writer = get_stream_writer()
        pieces: list[str] = []
        async for chunk in model.astream(state["messages"]):
            if not isinstance(chunk.content, str) or not chunk.content:
                continue
            pieces.append(chunk.content)
            writer({"event": "delta", "delta": chunk.content})
        answer = "".join(pieces)
        if not answer.strip():
            raise RuntimeError("MedMo stream completed without answer text")
        return {"answer": answer, "messages": [*state["messages"], AIMessage(content=answer)]}

    workflow = StateGraph(ChatStreamState)
    workflow.add_node("generate_answer", generate_answer)
    workflow.add_edge(START, "generate_answer")
    workflow.add_edge("generate_answer", END)
    return workflow.compile()


async def stream_chat_answer(
    *,
    model: MedMoChatModel,
    messages: list[BaseMessage],
    on_delta: Callable[[str], Awaitable[None]],
) -> ModelAnswer:
    """Run the graph's actual custom stream and return its one completed answer.

    This is the worker-facing seam: it never persists data, creates a retry, or
    leaks LangChain chunks.  The supplied callback receives only ordered answer
    text from the graph's delta events.
    """

    graph = build_chat_stream_graph(model=model)
    # Never LangChain auto-tracing (CLAUDE.md): our M8.1 spans are the trace.
    with tracing_context(enabled=False):
        async for event in graph.astream({"messages": messages}, stream_mode="custom"):
            if event.get("event") != "delta":
                continue
            delta = event.get("delta")
            if isinstance(delta, str) and delta:
                await on_delta(delta)
    answer = model.last_answer
    if answer is None:
        raise RuntimeError("MedMo graph completed without a model answer")
    return answer


# --- v10: plan -> answer -> check -------------------------------------------


class V10AnswerState(TypedDict, total=False):
    """The state of one v10 answer run (in memory only, never checkpointed)."""

    #: The v10 answer messages without a plan (sent as-is when no plan came back).
    messages: list[Any]
    plan_status: QuestionPlanStatus
    plan: QuestionPlan | None
    #: The ``ModelAnswer`` of the answer call (``Any``: LangGraph resolves
    #: these hints at run time, and the type is imported for checking only).
    answer: Any
    check: AnswerCheck | None


@dataclass(frozen=True, slots=True)
class V10AnswerSteps:
    """The existing steps the v10 graph wraps; the caller owns each one."""

    #: The plan call (``run_question_plan``): any failure is a plan-less outcome.
    plan: Callable[[], Awaitable[QuestionPlanOutcome]]
    #: The answer messages with a plan inserted (``with_question_plan``).
    with_plan: Callable[[QuestionPlan], list[Any]]
    #: The existing answer call; its errors propagate unchanged.
    answer: Callable[[list[Any]], Awaitable[ModelAnswer]]
    #: Measure and record the answer (``check_answer`` + ``record_answer_check``).
    check: Callable[[ModelAnswer, QuestionPlan | None], AnswerCheck]


@dataclass(frozen=True, slots=True)
class V10AnswerResult:
    answer: ModelAnswer
    plan_status: QuestionPlanStatus
    plan: QuestionPlan | None
    check: AnswerCheck | None


def _after_plan(state: V10AnswerState) -> Literal["apply_plan", "answer"]:
    return "apply_plan" if state.get("plan") is not None else "answer"


def build_v10_answer_graph(steps: V10AnswerSteps):
    """Compile the v10 graph; a failed plan routes straight to the answer."""

    async def plan(state: V10AnswerState) -> V10AnswerState:
        outcome = await steps.plan()
        return {"plan_status": outcome.status, "plan": outcome.plan if outcome.status == "planned" else None}

    async def apply_plan(state: V10AnswerState) -> V10AnswerState:
        return {"messages": steps.with_plan(state["plan"])}

    async def answer(state: V10AnswerState) -> V10AnswerState:
        return {"answer": await steps.answer(state["messages"])}

    async def check(state: V10AnswerState) -> V10AnswerState:
        try:
            return {"check": steps.check(state["answer"], state.get("plan"))}
        except Exception as error:  # noqa: BLE001 - a measurement never fails the answer
            LOGGER.warning("raven_answer_check_failed error_class=%s", type(error).__name__)
            return {"check": None}

    workflow = StateGraph(V10AnswerState)
    workflow.add_node("plan", plan)
    workflow.add_node("apply_plan", apply_plan)
    workflow.add_node("answer", answer)
    workflow.add_node("check", check)
    workflow.add_edge(START, "plan")
    workflow.add_conditional_edges("plan", _after_plan, {"apply_plan": "apply_plan", "answer": "answer"})
    workflow.add_edge("apply_plan", "answer")
    workflow.add_edge("answer", "check")
    workflow.add_edge("check", END)
    return workflow.compile()


async def run_v10_answer_graph(*, steps: V10AnswerSteps, messages: list[Any]) -> V10AnswerResult:
    """Run the v10 graph once and return the answer, the plan outcome and the check."""

    # LangChain/LangGraph would trace this run to LangSmith on their own when
    # ``LANGSMITH_TRACING`` is set, around the redaction boundary; it is off
    # here explicitly, so only the M8.1 exporter records the answer.
    with tracing_context(enabled=False):
        final = await build_v10_answer_graph(steps).ainvoke({"messages": list(messages)})
    return V10AnswerResult(
        answer=final["answer"],
        plan_status=final["plan_status"],
        plan=final.get("plan"),
        check=final.get("check"),
    )
