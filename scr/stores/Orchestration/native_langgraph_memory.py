"""Durable native conversation memory, reconciled with fresh Raven authority.

Only this model-free graph is checkpointed. Approved facts and rendered prompts
live in the per-invocation runtime context, never in checkpoint channels.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, RemoveMessage
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.runtime import Runtime

from scr.stores.access import ChatMessage, StudentAccessContext
from scr.shared.prompts import memory as memory_prompts
from scr.stores.Orchestration.memory_store import ApprovedMemoryFact, AssembledChatMemory, MEMORY_FACTS_HEADER, MEMORY_POLICY, MEMORY_SUMMARY_HEADER, PersistentChatMemory, SQLChatMemoryOrchestrator
from scr.stores.Orchestration.native_checkpoint import memory_thread_id, memory_thread_prefix


class NativeMemoryState(TypedDict, total=False):
    messages: Annotated[list[BaseMessage], add_messages]
    summary: str | None
    summary_version: int
    summary_watermark: str | None


@dataclass
class NativeMemoryContext:
    # Authoritative request values are Runtime context, not serialized state.
    verified_messages: tuple[BaseMessage, ...]
    summary: str | None
    summary_version: int
    summary_watermark: str | None
    access: StudentAccessContext
    fact_namespace: tuple[str, ...]
    renderer: SQLChatMemoryOrchestrator
    system_byte_budget: int = 3000
    result: list["NativeMemoryResult"] = field(default_factory=list)


@dataclass(frozen=True)
class NativeMemoryResult:
    assembled: AssembledChatMemory
    prior_messages: tuple[tuple[str, str], ...]
    additional_system_instruction: str


def _signature(message: BaseMessage) -> tuple:
    return (message.id, message.type, message.content, message.additional_kwargs.get("source_revision"))


def _requires_purge(state: dict[str, Any], context: NativeMemoryContext) -> bool:
    fresh = {message.id: _signature(message) for message in context.verified_messages}
    if any(fresh.get(message.id) != _signature(message) for message in state.get("messages", ())):
        return True
    previous_ids = [message.id for message in state.get("messages", ())]
    if [message.id for message in context.verified_messages[:len(previous_ids)]] != previous_ids:
        return True
    # Replacing or invalidating a summary must also remove its historical copy.
    return any(state.get(key) != value for key, value in (
        ("summary", context.summary), ("summary_version", context.summary_version),
        ("summary_watermark", context.summary_watermark),
    )) and bool(state)


#: Opens the native memory system block (``scr/shared/prompts/memory.py``).
_NATIVE_MEMORY_HEADER = memory_prompts.NATIVE_HEADER


def _bounded_system_memory(assembled, facts, *, budget):
    header = _NATIVE_MEMORY_HEADER + "\n" + MEMORY_POLICY
    if type(budget) is not int or budget < len(header.encode()):
        raise ValueError("native memory system byte budget is too small")
    blocks = [header]
    remaining = budget - len(header.encode())
    summary = next((m.content for m in assembled.messages if m.role == "system" and m.content.startswith(MEMORY_SUMMARY_HEADER)), None)
    if summary:
        allowance = min(max(0, remaining // 2 - 2), len(summary.encode()))
        clipped = summary.encode()[:allowance].decode("utf-8", errors="ignore")
        if clipped and not clipped.endswith(MEMORY_SUMMARY_HEADER):
            blocks.append(clipped)
            remaining -= len(clipped.encode()) + 2
    fact_header = MEMORY_FACTS_HEADER
    fact_lines, used_ids = [], []
    remaining -= len(fact_header.encode()) + 2
    for fact in facts:
        if fact.id not in assembled.used_fact_ids:
            continue
        line = f"- {fact.kind}: {fact.content}"
        size = len(line.encode()) + 1
        if size <= remaining:
            fact_lines.append(line)
            used_ids.append(fact.id)
            remaining -= size
    if fact_lines:
        blocks.append(fact_header + "\n" + "\n".join(fact_lines))
    system = "\n\n".join(blocks)
    assert len(system.encode()) <= budget
    return system, tuple(used_ids)


def build_native_memory_graph(*, checkpointer, store):
    def reconcile(state: NativeMemoryState, runtime: Runtime[NativeMemoryContext]):
        context = runtime.context
        fresh = {message.id: message for message in context.verified_messages}
        previous = {message.id: message for message in state.get("messages", ())}
        changes: list[BaseMessage] = [RemoveMessage(id=key) for key in previous if key not in fresh]
        changes.extend(message for key, message in fresh.items() if key not in previous or _signature(previous[key]) != _signature(message))
        return {"messages": changes, "summary": context.summary, "summary_version": context.summary_version,
            "summary_watermark": context.summary_watermark}

    def render(state: NativeMemoryState, runtime: Runtime[NativeMemoryContext]):
        context = runtime.context
        messages = state.get("messages", [])
        # Checkpoint data never authorizes content. Compare the entire ordered
        # state to the fresh verified request before it can become a prompt.
        if [_signature(item) for item in messages] != [_signature(item) for item in context.verified_messages]:
            raise ValueError("native checkpoint messages failed reconciliation")
        if not messages or messages[-1].type != "human":
            raise ValueError("native memory needs the verified current question")
        items = runtime.store.search(context.fact_namespace, limit=24)
        facts = tuple(ApprovedMemoryFact(id=item.key, kind=item.value["kind"], content=item.value["content"]) for item in items)
        roles = {"human": "user", "ai": "assistant"}
        prior = tuple((roles[item.type], item.content) for item in messages[:-1])
        assembled = context.renderer.render_with_metadata(access=context.access, persistent=PersistentChatMemory(
            summary=state.get("summary"), recent_messages=tuple(ChatMessage(role=role, content=text) for role, text in prior),
            approved_facts=facts, question=messages[-1].content,
        ))
        system, used_ids = _bounded_system_memory(assembled, facts, budget=context.system_byte_budget)
        bounded = [item for item in assembled.messages if item.role in {"user", "assistant"}]
        rendered = AssembledChatMemory(messages=[ChatMessage(role="system", content=system), *bounded], used_fact_ids=used_ids)
        bounded_prior = tuple((item.role, item.content) for item in bounded[:-1])
        context.result.append(NativeMemoryResult(rendered, bounded_prior, system))
        return {}

    graph = StateGraph(NativeMemoryState, context_schema=NativeMemoryContext)
    graph.add_node("reconcile_verified_history", reconcile)
    graph.add_node("render_with_approved_facts", render)
    graph.add_edge(START, "reconcile_verified_history")
    graph.add_edge("reconcile_verified_history", "render_with_approved_facts")
    graph.add_edge("render_with_approved_facts", END)
    return graph.compile(checkpointer=checkpointer, store=store)


class NativeLangGraphMemory:
    def __init__(self, *, session_factory, checkpoints, renderer: SQLChatMemoryOrchestrator, fact_store_factory=None) -> None:
        self._session_factory = session_factory
        self._checkpoints = checkpoints
        self._renderer = renderer
        self._fact_store_factory = fact_store_factory

    def assemble(self, *, access: StudentAccessContext, site: str, channel_id: str, selection_epoch: int,
        sources: tuple[Any, ...], summary: str | None, summary_version: int, summary_watermark: str | None,
        system_byte_budget: int = 3000) -> NativeMemoryResult:
        from scr.integrations.raven_native_source import VerifiedRavenSource
        from scr.stores.Orchestration.langgraph_fact_store import NativeApprovedFactStore
        if not sources or any(not isinstance(item, VerifiedRavenSource) or item.owner_user_id != access.user_id
            or item.site != site or item.conversation_channel_id != channel_id or item.role not in {"user", "assistant"} for item in sources):
            raise ValueError("native checkpoint input is not verified for its scope")
        messages = tuple((HumanMessage if item.role == "user" else AIMessage)(content=item.content,
            id=item.message_id, additional_kwargs={"source_revision": item.source_revision}) for item in sources)
        store_factory = self._fact_store_factory or NativeApprovedFactStore
        store = store_factory(self._session_factory, access=access, site=site, channel_id=channel_id)
        context = NativeMemoryContext(messages, summary, summary_version, summary_watermark, access, store.namespace, self._renderer, system_byte_budget)
        thread = memory_thread_id(owner_user_id=access.user_id, site=site, channel_id=channel_id, selection_epoch=selection_epoch, identity_epoch=access.identity_epoch)
        config = {"configurable": {"thread_id": thread}}
        if access.identity_epoch is not None:
            from scr.stores.Orchestration.checkpoint_ownership import commit_checkpoint_scope
            commit_checkpoint_scope(self._session_factory, owner_user_id=access.user_id,
                identity_epoch=access.identity_epoch, site=site, channel_id=channel_id)
        with self._checkpoints.open() as saver:
            self._checkpoints.purge_other_epochs(saver, prefix=memory_thread_prefix(owner_user_id=access.user_id, site=site, channel_id=channel_id, identity_epoch=access.identity_epoch), current_thread=thread)
            graph = build_native_memory_graph(checkpointer=saver, store=store)
            previous = graph.get_state(config).values
            if _requires_purge(previous, context):
                saver.delete_thread(thread)
            # A fresh empty input executes only the memory graph. Never resume
            # suspended work; no node in this graph may invoke a provider.
            graph.invoke({}, config=config, context=context, durability="sync")
        if len(context.result) != 1:
            raise ValueError("native memory graph did not produce one result")
        return context.result[0]

    def purge(self, *, access: StudentAccessContext, site: str, channel_id: str, selection_epoch: int) -> None:
        thread = memory_thread_id(owner_user_id=access.user_id, site=site, channel_id=channel_id, selection_epoch=selection_epoch, identity_epoch=access.identity_epoch)
        with self._checkpoints.open() as saver:
            saver.delete_thread(thread)
