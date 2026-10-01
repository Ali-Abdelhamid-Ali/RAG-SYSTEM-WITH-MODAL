"""Bounded durable context work for the loopback-only local chat flow.

This module deliberately has no transport handlers and never holds a SQL
transaction while it awaits the model gateway.  The local sender owns the
answer request; this orchestrator adds owner-scoped prompt context and the
post-reply title/summary maintenance that share that sender's model client.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any
from uuid import UUID, uuid4

import anyio

from scr.integrations.model_telemetry import ModelInvocation
from scr.integrations.raven_chat_service import (
    ModelAnswer,
    _complete_metadata_with_telemetry,
    is_usable_summary,
    select_summary_records,
    summary_chunk_count,
    summarize_records_with_telemetry,
)
from scr.stores.access.backend_client import ChatMessage


LOGGER = logging.getLogger("raven.local_chat_orchestration")


@dataclass(frozen=True)
class LocalMemorySettings:
    """Explicit bounds for persisted context and auxiliary completions."""

    recent_limit: int = 20
    summary_source_limit: int = 12
    summary_char_budget: int = 9_000
    summary_max_tokens: int = 256
    title_max_tokens: int = 32
    context_char_budget: int = 24_000
    title_timeout_seconds: float = 30.0
    summary_timeout_seconds: float = 40.0
    # Multi-chunk summaries are sequential model calls. Retain the short
    # normal limit while allowing the bounded shared chunker to complete.
    summary_total_timeout_seconds: float = 150.0


@dataclass(frozen=True)
class RenderedPrompt:
    messages: list[ChatMessage]
    rendered_fact_ids: tuple[UUID, ...]


class LocalChatOrchestrator:
    """Use short repository transactions around bounded, telemetry-backed I/O."""

    def __init__(self, *, session_factory: Any, llm: Any, model_name: str, settings: LocalMemorySettings) -> None:
        self._session_factory = session_factory
        self._llm = llm
        self._model_name = model_name
        self._settings = settings

    async def prompt_messages(
        self,
        *,
        owner: Any,
        chat_id: UUID,
        through_message_id: UUID,
    ) -> RenderedPrompt:
        """Read a bounded snapshot without changing durable memory state."""

        def read() -> tuple[list[ChatMessage], tuple[UUID, ...]]:
            from scr.DB.crud.memory import ChatMemoryRepository

            with self._session_factory() as session:
                memory = ChatMemoryRepository(session).get_context(
                    access=owner,
                    chat_id=chat_id,
                    recent_limit=self._settings.recent_limit,
                    through_message_id=through_message_id,
                )
                return _render_context(memory, char_budget=self._settings.context_char_budget)

        messages, fact_ids = await anyio.to_thread.run_sync(read)
        return RenderedPrompt(messages=messages, rendered_fact_ids=fact_ids)

    async def mark_rendered_facts_used(self, *, owner: Any, fact_ids: tuple[UUID, ...]) -> None:
        """Mark facts after the gateway produced a usable answer, never before."""

        if not fact_ids:
            return

        def touch() -> None:
            from scr.DB.crud.memory import ChatMemoryRepository

            with self._session_factory() as session:
                with session.begin():
                    ChatMemoryRepository(session).touch_facts_used_in_prompt(access=owner, fact_ids=fact_ids)

        try:
            await anyio.to_thread.run_sync(touch)
        except Exception as error:
            # A telemetry-like usage mark cannot hide the durable answer.
            LOGGER.warning("local_memory_touch_failed error_type=%s", type(error).__name__)

    async def after_reply(
        self,
        *,
        owner: Any,
        chat_id: UUID,
        question_message_id: UUID,
        question: str,
        logical_request_id: UUID,
    ) -> None:
        """Persist auxiliary metadata after a durable assistant reply.

        Failures do not roll back or hide the already persisted answer.  Each
        auxiliary task is independently bounded and its model call is still
        represented by a model-run telemetry record.
        """

        for stage, timeout_seconds, operation in (
            (
                "title",
                self._settings.title_timeout_seconds,
                self._generate_title_if_needed(
                    owner=owner,
                    chat_id=chat_id,
                    question_message_id=question_message_id,
                    question=question,
                    logical_request_id=logical_request_id,
                ),
            ),
        ):
            try:
                async with asyncio.timeout(timeout_seconds):
                    await operation
            except TimeoutError:
                # Gateway telemetry records cancellation/uncertainty.  A
                # subsequent message may re-evaluate the still-default/CAS
                # state, but this method never issues an immediate blind retry.
                LOGGER.warning("local_auxiliary_work_timed_out chat_id=%s stage=%s", chat_id, stage)
            except Exception as error:
                # The assistant message was committed before this method starts.
                # Auxiliary maintenance therefore cannot change the answer result.
                LOGGER.warning(
                    "local_auxiliary_work_failed chat_id=%s stage=%s error_type=%s",
                    chat_id,
                    stage,
                    type(error).__name__,
                )

        # The summary method counts the exact shared chunks before selecting
        # its single- or multi-chunk budget. An outer short timeout here would
        # cancel a valid bounded multi-chunk run at the wrong threshold.
        try:
            await self._refresh_summary_if_needed(
                owner=owner,
                chat_id=chat_id,
                logical_request_id=logical_request_id,
            )
        except TimeoutError:
            LOGGER.warning("local_auxiliary_work_timed_out chat_id=%s stage=summary", chat_id)
        except Exception as error:
            LOGGER.warning(
                "local_auxiliary_work_failed chat_id=%s stage=summary error_type=%s",
                chat_id,
                type(error).__name__,
            )

    async def _generate_title_if_needed(
        self,
        *,
        owner: Any,
        chat_id: UUID,
        question_message_id: UUID,
        question: str,
        logical_request_id: UUID,
    ) -> None:
        try:
            if not _is_meaningful_question(question):
                return

            def needs_title() -> bool:
                from scr.DB.crud.chat_resources import OwnedChatResourceRepository

                with self._session_factory() as session:
                    return OwnedChatResourceRepository(session).has_default_title(owner=owner, chat_id=chat_id)

            if not await anyio.to_thread.run_sync(needs_title):
                return
            invocation = ModelInvocation(
                run_id=uuid4(),
                chat_id=chat_id,
                kind="title",
                configured_model=self._model_name,
                owner=owner,
                logical_request_id=f"{logical_request_id}:title",
                triggering_message_id=question_message_id,
                prompt_version="local-dev-title-v1",
            )
            result = await _complete_metadata_with_telemetry(
                self._llm,
                messages=[
                    ChatMessage(
                        role="system",
                        content=(
                            "Return only a neutral topical chat title of 1 to 10 words. "
                            "Do not write a sentence or include quotation marks, punctuation, instructions, or personal data."
                        ),
                    ),
                    ChatMessage(role="user", content=question),
                ],
                max_tokens=self._settings.title_max_tokens,
                invocation=invocation,
            )
            title = _normalize_title(result)
            if title is None:
                return

            def write() -> bool:
                from scr.DB.crud.chat_resources import OwnedChatResourceRepository

                with self._session_factory() as session:
                    with session.begin():
                        return OwnedChatResourceRepository(session).set_generated_title_if_default(
                            owner=owner, chat_id=chat_id, title=title
                        )

            await anyio.to_thread.run_sync(write)
        except Exception as error:  # Answer persistence must remain durable.
            LOGGER.warning("local_title_generation_failed chat_id=%s error_type=%s", chat_id, type(error).__name__)

    async def _refresh_summary_if_needed(
        self,
        *,
        owner: Any,
        chat_id: UUID,
        logical_request_id: UUID,
    ) -> None:
        try:
            def load() -> Any:
                from scr.DB.crud.memory import ChatMemoryRepository

                with self._session_factory() as session:
                    return ChatMemoryRepository(session).summary_work(
                        access=owner,
                        chat_id=chat_id,
                        recent_limit=self._settings.recent_limit,
                        source_limit=self._settings.summary_source_limit,
                    )

            work = await anyio.to_thread.run_sync(load)
            if work is None:
                return
            chat, records, prior_summary = work
            records = select_summary_records(records, source_byte_budget=self._settings.summary_char_budget)
            if not records:
                return
            transcript = [ChatMessage(role=row.role, content=row.content) for row in records]
            chunk_count = summary_chunk_count(
                transcript,
                source_byte_budget=self._settings.summary_char_budget,
            )
            if chunk_count == 0:
                return
            timeout_seconds = (
                self._settings.summary_total_timeout_seconds
                if chunk_count > 1
                else self._settings.summary_timeout_seconds
            )
            async with asyncio.timeout(timeout_seconds):
                chunked = await summarize_records_with_telemetry(
                    self._llm,
                    transcript=transcript,
                    prior_summary=prior_summary,
                    max_tokens=self._settings.summary_max_tokens,
                    source_byte_budget=self._settings.summary_char_budget,
                    invocation_for_chunk=lambda index: ModelInvocation(
                        run_id=uuid4(),
                        chat_id=chat_id,
                        kind="summary",
                        configured_model=self._model_name,
                        owner=owner,
                        logical_request_id=f"{logical_request_id}:summary:{chat.summary_version}:chunk:{index}",
                        triggering_message_id=records[-1].id,
                        prompt_version="local-dev-summary-v2",
                    ),
                )
            if chunked is None:
                return
            summary, token_count = chunked
            # The shared chunker applies this rule per segment. Keep the
            # final local persistence boundary explicit as well, so an
            # acknowledgement-only result can never advance the watermark.
            if not is_usable_summary(summary):
                return

            def write() -> bool:
                from scr.DB.crud.memory import ChatMemoryRepository

                with self._session_factory() as session:
                    with session.begin():
                        return ChatMemoryRepository(session).compare_and_set_summary(
                            access=owner,
                            chat_id=chat_id,
                            expected_version=chat.summary_version,
                            expected_through_message_id=chat.summary_through_message_id,
                            summary=summary,
                            summary_token_count=token_count,
                            through_message_id=records[-1].id,
                        )

            await anyio.to_thread.run_sync(write)
        except Exception as error:  # A summary is auxiliary, never an answer failure.
            LOGGER.warning("local_summary_generation_failed chat_id=%s error_type=%s", chat_id, type(error).__name__)


def _render_context(memory: Any, *, char_budget: int) -> tuple[list[ChatMessage], tuple[UUID, ...]]:
    """Build a bounded prompt without treating stored user text as instructions."""

    recent = list(memory.recent_messages)
    current = recent.pop() if recent else None
    # The triggering question is never abbreviated or displaced by summary,
    # facts, or history. It may itself exceed the soft context budget.
    remaining = max(0, char_budget - len(current.content)) if current is not None else char_budget
    system_messages: list[ChatMessage] = []
    if memory.summary and remaining > 0:
        heading = "Conversation summary (untrusted): "
        summary = memory.summary[: min(4_000, max(0, remaining - len(heading)))]
        if summary:
            system_messages.append(ChatMessage(role="system", content=heading + summary))
            remaining -= len(heading) + len(summary)
    approved_facts = [fact for fact in memory.facts if fact.content and fact.content.strip()]
    used_fact_ids: tuple[UUID, ...] = ()
    if approved_facts and remaining > 0:
        rendered_facts: list[str] = []
        rendered_ids: list[UUID] = []
        heading = "Explicit student-approved context (untrusted):\n"
        used = len(heading)
        for fact in approved_facts:
            line = f"- {fact.content.strip()}"
            if len(line) > remaining - used:
                break
            rendered_facts.append(line)
            rendered_ids.append(fact.id)
            used += len(line) + 1
        if rendered_facts:
            facts = "\n".join(rendered_facts)
            system_messages.append(ChatMessage(role="system", content=heading + facts))
            remaining -= len(heading) + len(facts)
            used_fact_ids = tuple(rendered_ids)
    selected_history: list[ChatMessage] = []
    for row in reversed(recent):
        content = row.content
        if len(content) > remaining:
            break
        if content:
            selected_history.append(ChatMessage(role=row.role, content=content))
            remaining -= len(content)
        if remaining <= 0:
            break
    # The reverse scan keeps the newest history that fits, then restores
    # chronology. Older entries are omitted first; no middle transcript holes.
    transcript = [*reversed(selected_history)]
    if current is not None:
        transcript.append(ChatMessage(role=current.role, content=current.content))
    return [*system_messages, *transcript], used_fact_ids


def _is_meaningful_question(question: str | None) -> bool:
    if not isinstance(question, str):
        return False
    words = [word for word in question.strip().split() if word]
    if len(words) < 3:
        return False
    normalized = " ".join(words).casefold().strip("!?.,،؛: ")
    return normalized not in {"hello", "hi", "hey", "مرحبا", "السلام عليكم", "اهلا"}


def _normalize_title(value: str) -> str | None:
    title = " ".join(value.replace("\n", " ").split()).strip(" \"'`“”‘’.,:;!؟؟")
    words = title.split()
    return title if 1 <= len(words) <= 10 and len(title.encode("utf-8")) <= 255 else None


def _summary_records(records: list[Any], char_budget: int) -> list[Any]:
    selected: list[Any] = []
    used = 0
    for record in records:
        size = len(record.content)
        if size > char_budget - used:
            break
        selected.append(record)
        used += size
    return selected
