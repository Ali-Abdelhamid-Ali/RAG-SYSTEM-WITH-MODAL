"""Bounded LangGraph assembly for SQL-backed Raven chat memory.

Production state is loaded by SQL repositories before this graph runs. The
graph is stateless, so a process restart cannot lose or cross student memory.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langgraph.graph import END, START, StateGraph

from scr.shared.prompts import memory as memory_prompts
from scr.prompt_budget import CONSERVATIVE_TOKEN_COUNTER, truncate_to_token_budget
from scr.stores.access import ChatMessage, StudentAccessContext


MEMORY_POLICY = memory_prompts.POLICY
#: Headers that open each untrusted memory block (``scr/shared/prompts/memory.py``).
MEMORY_SUMMARY_HEADER = memory_prompts.SUMMARY_HEADER
MEMORY_FACTS_HEADER = memory_prompts.FACTS_HEADER


@dataclass(frozen=True)
class ApprovedMemoryFact:
    id: str
    kind: str
    content: str


@dataclass(frozen=True)
class PersistentChatMemory:
    summary: str | None
    recent_messages: tuple[ChatMessage, ...]
    approved_facts: tuple[ApprovedMemoryFact, ...]
    question: str


@dataclass(frozen=True)
class AssembledChatMemory:
    """Bounded prompt plus only the approved-fact IDs actually sent to the model."""

    messages: list[ChatMessage]
    used_fact_ids: tuple[str, ...]


class ChatMemoryState(TypedDict, total=False):
    access: StudentAccessContext
    persistent: PersistentChatMemory
    messages: list[BaseMessage]
    used_fact_ids: tuple[str, ...]


# Chat memory is a *serving* budget, not offline chunk sizing: everything
# measured here is copied into a prompt that a real model request carries.  It
# therefore uses the serving counter from ``scr.prompt_budget``.  The previous
# word/punctuation estimate underestimated a real Arabic BPE prompt, so an
# Arabic conversation could be admitted and then overflow the server; the UTF-8
# upper bound errs toward admitting less, which is the only safe direction.
_COUNTER = CONSERVATIVE_TOKEN_COUNTER


def count_tokens(text: str) -> int:
    """Serving-safe token upper bound for chat-memory budgeting."""
    return _COUNTER.count(text)


# Bound to the single sanctioned implementation; never reimplemented here.
_truncate_tokens = partial(truncate_to_token_budget, counter=_COUNTER)


class SQLChatMemoryOrchestrator:
    """Build LangChain messages from already-authorized SQL memory rows."""

    def __init__(
        self,
        *,
        token_budget: int,
    ) -> None:
        if token_budget <= 0:
            raise ValueError("memory token budget must be positive")
        self._token_budget = token_budget
        self._graph = self._build_graph()

    def assemble(
        self,
        *,
        access: StudentAccessContext,
        persistent: PersistentChatMemory,
    ) -> list[ChatMessage]:
        return self.assemble_with_metadata(access=access, persistent=persistent).messages

    def assemble_with_metadata(
        self,
        *,
        access: StudentAccessContext,
        persistent: PersistentChatMemory,
    ) -> AssembledChatMemory:
        state = self._graph.invoke({"access": access, "persistent": persistent})
        roles = {"ai": "assistant", "human": "user", "system": "system"}
        rendered: list[ChatMessage] = []
        for item in state["messages"]:
            role = roles.get(item.type)
            if role is None:
                raise ValueError(f"unsupported LangChain memory message type: {item.type}")
            rendered.append(ChatMessage(role=role, content=_message_text(item)))
        return AssembledChatMemory(
            messages=rendered,
            used_fact_ids=tuple(state.get("used_fact_ids", ())),
        )

    def render_with_metadata(self, *, access: StudentAccessContext, persistent: PersistentChatMemory) -> AssembledChatMemory:
        """Pure bounded render node for an already-running durable memory graph."""
        state = self._render_state({"access": access, "persistent": persistent})
        roles = {"ai": "assistant", "human": "user", "system": "system"}
        return AssembledChatMemory(
            messages=[ChatMessage(role=roles[item.type], content=_message_text(item)) for item in state["messages"]],
            used_fact_ids=tuple(state.get("used_fact_ids", ())),
        )

    def _render_state(self, state: ChatMemoryState) -> dict[str, Any]:
        persistent = state["persistent"]
        question = persistent.question
        # The question is never truncated or dropped. If it alone exceeds
        # the soft memory budget, the optional context is omitted.
        remaining = max(0, self._token_budget - count_tokens(question))
        messages: list[BaseMessage] = [SystemMessage(content=MEMORY_POLICY)]

        if persistent.summary and remaining:
            allowance = min(768, remaining // 3)
            summary = _truncate_tokens(persistent.summary, allowance)
            if summary:
                messages.append(SystemMessage(content=MEMORY_SUMMARY_HEADER + "\n" + summary))
                remaining -= count_tokens(summary)

        if persistent.approved_facts and remaining:
            allowance = min(768, remaining // 3)
            facts: list[str] = []
            used_fact_ids: list[str] = []
            used = 0
            for fact in persistent.approved_facts:
                rendered = f"- {fact.kind}: {fact.content}"
                # An identifier is later touched as "used in prompt".
                # Never mark a fact whose content was clipped away: that
                # would fabricate a memory-use signal and can leave a
                # misleading label-only entry in the model context.
                rendered_tokens = count_tokens(rendered)
                if rendered_tokens > allowance - used:
                    # Facts are independently useful. Preserve the
                    # bounded budget while allowing a later, smaller fact
                    # to provide context when an earlier entry is too
                    # large to include whole.
                    continue
                facts.append(rendered)
                used_fact_ids.append(fact.id)
                used += rendered_tokens
                if used >= allowance:
                    break
            if facts:
                messages.append(SystemMessage(content=MEMORY_FACTS_HEADER + "\n" + "\n".join(facts)))
                remaining -= used
        else:
            used_fact_ids = []

        selected: list[BaseMessage] = []
        newest = True
        for record in reversed(persistent.recent_messages):
            if newest and record.content == question and record.role == "user":
                newest = False
                continue
            newest = False
            rendered = _truncate_tokens(record.content, remaining)
            if not rendered:
                continue
            selected.append(_as_langchain_message(record.role, rendered))
            remaining -= count_tokens(rendered)
            if remaining <= 0:
                break
        messages.extend(reversed(selected))
        messages.append(HumanMessage(content=question))
        return {"messages": messages, "used_fact_ids": tuple(used_fact_ids)}


    def _build_graph(self):
        def load_persistent(_: ChatMemoryState) -> dict[str, Any]:
            return {}

        def render(state: ChatMemoryState) -> dict[str, Any]:
            return self._render_state(state)

        workflow = StateGraph(ChatMemoryState)
        workflow.add_node("load_persistent", load_persistent)
        workflow.add_node("render", render)
        workflow.add_edge(START, "load_persistent")
        # The unused server-retrieval node and its header were removed
        # (owner, 2026-11-02); library retrieval is the native assembler's.
        workflow.add_edge("load_persistent", "render")
        workflow.add_edge("render", END)
        # This renderer can run inside the durable native memory graph. It
        # must not inherit that graph's saver: transient facts/prompts are not
        # checkpoint channels or a second durable source of approved facts.
        return workflow.compile(checkpointer=False)


def _as_langchain_message(role: str, content: str) -> BaseMessage:
    if role == "assistant":
        return AIMessage(content=content)
    return HumanMessage(content=content)


def _message_text(message: BaseMessage) -> str:
    return message.content if isinstance(message.content, str) else str(message.content)
