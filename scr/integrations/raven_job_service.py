"""Durable Raven job acceptance and a separately-run, fenced dispatcher.

The FastAPI request path only records a verified bridge event.  The dispatcher
is intentionally started as its own process; no request-scoped background task
can be mistaken for durable work after an API restart.
"""

from __future__ import annotations

from scr.shared import job_attempt_memo
from scr.shared.job_attempt_memo import JobAttemptMemoSettings, job_attempt_scope
from scr.DB.connection_pin import ConnectionPinSettings, PinnableSessionFactory
from scr.shared import local_gpu_gate
from scr.shared.env_flags import strict_boolean
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.course_outline import CourseOutline, CourseOutlineChapter
from scr.shared.answer_quality import (
    AnswerQualitySettings, condense_to_words, degenerate_answer, degenerate_history_answer, incomplete_answer,
    merge_citation_runs, remove_presentation_marks,
    repetition_rate, trim_trailing_echo, truncate_loop,
)
from scr.shared.answer_check import AnswerCheck, check_answer, record_answer_check
from scr.shared.answer_style import STYLE_INSTRUCTION, without_emoji
from scr.shared.citation_support import (
    CitationAttributionSettings, CitationSupportRecord, CitationSupportSettings, answer_sentences,
)
from scr.integrations.raven_answer_pivot import AnswerPivotSettings, pivot_messages, run_answer_pivot
from scr.shared.prompts import attachment as attachment_prompts
from scr.shared.prompts import pivot as pivot_prompts
from scr.shared.language import (
    LANGUAGE_RULE_HEADER, image_language_rule, language_rule, latin_search_text, question_language, with_language_rule,
)


from scr.stores.documents.pdf_quality_policy import pdf_extraction_quality_policy_evidence
from scr.shared.lms_access import LMS_ACCESS_CONTRACT, lms_groups_from_sources, lms_groups_payload
from scr.shared.prompts import (
    answer as answer_prompts,
    image as image_prompts,
    plan as plan_prompts,
    social as social_prompts,
    style as style_prompts,
    summary as summary_prompts,
    render,
    turn as turn_prompts,
)
from scr.shared.prompts.settings import PromptSystemSettings, TurnAnalysisSettings, TurnSearchSettings

from enum import Enum
import asyncio
import signal
from contextlib import contextmanager, nullcontext, suppress, AsyncExitStack
import copy
from dataclasses import dataclass, is_dataclass, replace as _dataclass_replace
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
import math
import os
from pathlib import Path
import random
import re
import time
from functools import partial
from typing import Any, Awaitable, Callable, Iterator, Literal, Mapping, Sequence
from uuid import UUID, uuid4

import anyio
import httpx

from scr.integrations.raven_job_contract import (
    DeliveryPort,
    RavenBridgeDeliveryClient,
    RavenDeliveryCallback,
    RavenDeliveryError,
    RavenDeliverySettings,
    RavenDeliveryStaleSource,
    RavenDeliveryTerminal,
    RavenJobAccepted,
    GatewayAdmissionRejected,
    canonical_question_digest,
    deterministic_generation_job_id,
    deterministic_job_id,
    deterministic_reply_id,
    failure_notice_text,
)
from scr.integrations.model_gateway_readiness import ModelGatewayReadiness, ready_cache_seconds_from_environment
from scr.DB.transient_errors import transient_db_errno
from scr.integrations.gpu_scale import BacklogScaleController, GatewayGpuScaler, GpuScaleSettings, run_scale_loop
from scr.integrations.leader_lease import RedisLeaderLease
from scr.shared.service_auth import ServicePurpose, sign_service_request
from scr.integrations.job_done_notify import (
    JOB_DONE_STATES,
    JobDoneNotifySettings,
    JobDonePublisher,
    RedisJobDonePublisher,
    redis_client,
)
# Same slice (``answering``): the durable answer queue's one deadline and its
# backoff (the owner's decision, 2026-11-01).
from scr.integrations.answer_queue_wait import (
    RETIRED_QUEUE_WAIT_ENVS,
    AnswerQueueWaitSettings,
    next_wait,
    queue_deadline,
)
# Same slice (``answering``): the dispatcher's capacity knobs (capacity plan 2026-11-09).
from scr.integrations.raven_job_capacity import (
    MAX_DISPATCH_CONCURRENCY,
    CachedReadinessGate,
    ColdStartClaimPause,
    DispatcherCapacitySettings,
    DispatcherThreadLimiters,
)
from scr.shared.env_flags import (
    library_hybrid_enabled_from_environment,
    library_runtime_enabled_from_environment,
)
# Same slice (``answering``): the student's course commands (M13 T15).
from scr.integrations.assistant_commands import (
    IMAGE_NEEDS_COURSE,
    MATERIAL_UNRESOLVED,
    LessonLine,
    OwnFileLine,
    execute_material_command,
    needs_material,
    LIBRARY_UNAVAILABLE,
    SELECTION_UNRESOLVED,
    AssistantTurn,
    book_refs_to_check,
    book_scope,
    execute_assistant_command,
    needs_books,
    parse_assistant_command,
    unavailable_selection_turn,
    untitled_course_refs,
)
from scr.integrations.model_telemetry import (
    InputAttachmentSnapshot,
    ModelInvocation,
    TraceModelRunRecorder,
)
# Same slice (``answering``): v10 call 1, the question plan (2026-11-02).
from scr.integrations.raven_question_plan import run_question_plan
from scr.integrations.raven_turn_analysis import TurnAnalysisOutcome, run_turn_analysis
from scr.integrations.raven_attachment_reference import AttachmentReferenceOutcome, run_attachment_reference
from scr.integrations.chat_graph import V10AnswerSteps, run_v10_answer_graph
from scr.integrations.raven_native_source import (
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
    VerifiedRavenSource,
    deterministic_native_conversation_state_id,
)
# Same slice (``answering``): durable retrieval provenance of an answer run.
import scr.DB.crud.native_answer_evidence as native_answer_evidence
from scr.DB.schemas.raven_provenance import RavenMessageRef
from scr.stores.access import ChatMessage, StudentAccessContext
from scr.integrations.streaming import (
    RavenStreamEvent,
    RavenStreamPublisher,
    RavenStreamSettings,
    RedisRavenStreamEventStore,
)
from scr.observability import SafeStageTimer, operational_stages_enabled, sql_job_summary, current_correlation_context, log_metric, start_observability_span
from scr.prompt_budget import (
    CONSERVATIVE_TOKEN_COUNTER,
    MAX_ANSWER_TOKENS,
    SERVING_CONTEXT_TOKENS,
    TEMPLATE_OVERHEAD_TOKENS,
    PromptBudgetExceeded,
    check_prompt_fits_serving_window,
)
from scr.trace_export import (
    NULL_JOB_TRACE_SINK,
    JobTraceSink,
    job_trace_sink_from_settings,
    require_trace_ports,
    running_job_trace_sink,
)
from scr.trace_redaction import FULL as TRACE_FULL_TEXT_MODE, TraceExportSettings, capture_prompt_context
from scr.stores.library.contracts import (
    LibraryAccessDenied,
    LibraryActor,
    LibraryConflict,
    LibrarySearchDeadlineExceeded,
    canonical_lms_course_ref,
)
from scr.stores.library.retrieval_context import (
    AuthorizedLibraryRetrievalService,
    BoundedRetrievalPostProcessor,
    LibraryRetrievalUnavailable,
    MIN_RERANK_RELEVANCE_VERSION,
    NEIGHBOR_CONTEXT_POLICY,
    NativeLibraryContextAssembler,
    RERANK_QUERY_CONSTRUCTION,
    RetrievalPolicy,
    RetrievalPostProcessingPolicy,
    SOURCE_GROUNDED_PROMPT_VERSION,
    apply_cited_sources_block,
    encode_untrusted_text,
    normalize_citation_markers,
    prompt_contract_evidence,
    strip_cited_sources_block,
    strip_outside_sources_declarations,
    strip_unknown_citations,
    validate_answer_citations,
    with_question_plan,
)
from scr.stores.library.answer_contract import (
    AnswerContractError,
    educational_image_material_section,
    IMAGE_EDUCATIONAL_HEADINGS,
    StructuredAnswerTextStreamDecoder,
    parse_structured_answer,
    canonicalize_validated_citation_markers,
    structured_answer_json_schema,
)
from scr.DB.schemas.native_library import (
    IMAGE_EDUCATIONAL_DECLARATIONS,
    MATERIAL_NO_MATCH_LEADS,
    NativeAnswerDecision,
    NativeLibrarySelection,
    history_answer_text,
    widen_selection_with_files,
)
from scr.stores.library.literal_grounding import (
    strip_unsupported_citation_groups,
    validate_cited_literals, insufficient_literal_response,
)
from scr.DB.crud.jobs import (
    ASSISTANT_TURN_IMAGE_REASON,
    ASSISTANT_TURN_REASONS,
    MODEL_CAPACITY_FAILURE_KIND,
    MODEL_COLD_START_FAILURE_KIND,
    MODEL_WAIT_FAILURE_KINDS,
    ModelWaitFailureKind,
    PreDispatchRescheduleResult,
    RagChatJobNativeStore,
    RagChatJobRepository,
    StudentQuestionQuota,
    StudentQuestionQuotaExceeded,
)
from scr.DB.schemas.pending_files import (
    FILE_STAGING_FAILED_FAILURE_KIND,
    FILE_STAGING_FAILURE_KIND,
    decode_pending_file_keys,
)
# Same slice (``answering``): the answer that waits for its files (B9).
from scr.integrations.pending_file_wait import (
    PendingFileState,
    PendingFileStates,
    pending_files_decision,
)


LOGGER = logging.getLogger("raven.job_service")
# A summary covers the older transcript, but the immediate preceding turn is
# retained verbatim for follow-up fidelity. Token assembly remains the final
# bound on this four-message context window.
NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES = 4
# A selected-library attempt has not reached MedMo when a query-embedding or
# Qdrant transport fails.  Reuse the durable pre-dispatch budget, but leave a
# short gap for a cold isolated dependency to become reachable.
NATIVE_LIBRARY_TRANSIENT_RETRY_DELAY_SECONDS = 2.0
# A retrieval refused by a cold or busy model upstream used to be requeued at
# most twice (``MAX_COLD_UPSTREAM_DEFERRALS``, M13 B4).  The owner's decision
# of 2026-11-01 replaced that count with the one durable deadline of the
# answer queue (``answer_queue_wait``): the deadline and the doubling backoff
# are now the bound, so a question is never failed only because the GPU slept.

# M13 T15: a course-command reply is model-free, like a clarification.  Its
# decision records the plain-chat prompt version: no library prompt was built.
#: Sourced from ``scr/shared/prompts/style.py`` (the gateway prompt that held
#: it was removed on 2026-11-02; the label is unchanged).
ASSISTANT_TURN_PROMPT_VERSION = style_prompts.VERSION
# This is deliberately a fixed profile contract.  The deadline is derived
# from the durable acceptance timestamp, never from a worker claim or retry.
NATIVE_LIBRARY_END_TO_END_SECONDS = 600.0


def _structured_answer_profile_enabled() -> bool:
    """Read the image structured-output gate without treating it as proof.

    Since 2026-11-02 it gates only the v3 educational image contract: the
    structured *text* answer mode (v1/v2 schemas) was removed.  The second
    switch is a deployment acknowledgement only; it cannot prove that the
    installed SGLang build constrains output.
    """

    enabled = _environment_bool("RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED", False)
    verified_transport = _environment_bool("RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED", False)
    if enabled and not verified_transport:
        raise NativeRavenGenerationError(
            "structured answer output requires an explicit transport capability gate"
        )
    return enabled


#: The provider envelope name of the v3 educational image contract.
IMAGE_EDUCATIONAL_RESPONSE_FORMAT_NAME = "raven_library_image_educational_v3"


def _structured_answer_response_format(*, image_only: bool = False) -> dict[str, object]:
    """The v3 educational image ``json_schema`` response format."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": IMAGE_EDUCATIONAL_RESPONSE_FORMAT_NAME,
            "strict": True,
            "schema": structured_answer_json_schema(image_only=image_only),
        },
    }


def _structured_answer_instruction(*, image_only: bool = False) -> str:
    """The v3 educational image JSON contract (``scr/shared/prompts/image.py``)."""
    suffix = image_prompts.IMAGE_V3_IMAGE_ONLY if image_only else image_prompts.IMAGE_V3_MIXED
    return image_prompts.IMAGE_V3_COMMON + suffix


_NATIVE_IMAGE_INSTRUCTION = image_prompts.SOURCE
#: Historical bytes of the retired visual-observation-only instruction (never
#: sent since the v3 image contract).  They stay only as a member of the image
#: contract digest below, so the digest is unchanged by its removal from the
#: prompts package (2026-11-02).
_RETIRED_IMAGE_VISUAL_ONLY_DIGEST_MEMBER = (
    "Describe only visible image observations. Do not provide medical interpretation, "
    "diagnosis, or citations because selected textual sources are insufficient."
)

NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION = image_prompts.EDUCATIONAL_VERSION
#: The image + selected-material path (``image.SOURCE``).
NATIVE_IMAGE_MIXED_PROMPT_VERSION = image_prompts.SOURCE_VERSION
#: v4 (2026-11-03): the image answer is free text (no JSON schema).
NATIVE_IMAGE_FREE_EDUCATIONAL_PROMPT_VERSION = image_prompts.EDUCATIONAL_FREE_VERSION
#: Student-modes plan 2026-11-09: the image and the text only, as the model card shows.
NATIVE_IMAGE_DIRECT_PROMPT_VERSION = image_prompts.DIRECT_VERSION
NATIVE_IMAGE_FREE_MIXED_PROMPT_VERSION = image_prompts.SOURCE_FREE_VERSION

_NATIVE_IMAGE_EDUCATIONAL_INSTRUCTION = image_prompts.EDUCATIONAL
SUMMARY_PROMPT_VERSION = summary_prompts.VERSION
#: The historical structured-JSON allowance (bytes) that text-only memory has
#: always been budgeted against.  The structured text answer it measured was
#: removed on 2026-11-02; the number stays so text-only memory is unchanged.
_TEXT_ONLY_MEMORY_POLICY_RESERVE_BYTES = 1037
#: The system-instruction bytes the memory block and its reserves share.
_MEMORY_POLICY_TOTAL_BYTES = 4000


def native_image_prompt_contract_evidence() -> dict[str, str]:
    """Return a text-free identity for the verified-image prompt contract."""
    from scr.integrations.vision_context_policy import (
        MEDMO_QWEN_MAX_PIXELS,
        MEDMO_QWEN_PATCH_SIZE,
        MEDMO_QWEN_MERGE_SIZE,
        MEDMO_QWEN_VISUAL_FRAMING_TOKENS,
        MEDMO_QWEN_VISUAL_CONTEXT_RESERVE,
        MedMoVisionContextPolicy,
    )

    canonical = json.dumps(
        {
            # v4 (2026-11-03): free-text image answers, no response format.
            "source_prompt_instruction": image_prompts.SOURCE_FREE,
            "source_system": image_prompts.SOURCE_FREE_SYSTEM,
            "educational_instruction": image_prompts.EDUCATIONAL_FREE,
            "image_first": True,
            "educational_prompt_version": NATIVE_IMAGE_FREE_EDUCATIONAL_PROMPT_VERSION,
            "mixed_prompt_version": NATIVE_IMAGE_FREE_MIXED_PROMPT_VERSION,
            "response_format": None,
            "media_types": ["image/jpeg", "image/png", "image/webp"],
            "max_image_bytes": MedMoVisionContextPolicy().max_image_bytes,
            "max_pixels": MEDMO_QWEN_MAX_PIXELS,
            "patch_size": MEDMO_QWEN_PATCH_SIZE,
            "merge_size": MEDMO_QWEN_MERGE_SIZE,
            "framing_tokens": MEDMO_QWEN_VISUAL_FRAMING_TOKENS,
            "visual_context_reserve": MEDMO_QWEN_VISUAL_CONTEXT_RESERVE,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return {"contract_sha256": sha256(canonical.encode("utf-8")).hexdigest()}


def _native_library_additional_instruction(*, has_image: bool) -> str | None:
    """The image contract added to a library prompt (none for a text question)."""
    if not has_image:
        return None
    return image_prompts.SOURCE_FREE


def _native_memory_policy_byte_budget(selection_json: str | None) -> int:
    """Preserve text-only memory bytes; reserve the actual new image policy.

    This cap concerns the separate memory instruction bytes. Final context is
    still measured by the configured tokenizer over the complete messages.
    Invalid selection input reserves conservatively and is rejected later at
    the existing canonical selection boundary.
    """
    try:
        payload = json.loads(selection_json) if selection_json is not None else {}
        has_image = not isinstance(payload, dict) or bool(payload.get("images"))
    except (TypeError, ValueError):
        has_image = True
    if not has_image:
        return _MEMORY_POLICY_TOTAL_BYTES - 2 - _TEXT_ONLY_MEMORY_POLICY_RESERVE_BYTES
    reserve = max(
        len((_native_library_additional_instruction(has_image=True) or "").encode("utf-8")),
        len(image_prompts.EDUCATIONAL_FREE.encode("utf-8")),
    )
    return _MEMORY_POLICY_TOTAL_BYTES - 2 - reserve


def _validate_native_image_prompt_budget(
    messages, *, serving_context_tokens: int, answer_tokens: int, token_counter=None,
) -> None:
    """Guard final text plus a separately conservative verified-image reserve."""
    from scr.integrations.vision_context_policy import isolated_medmo_vision_context_policy

    images = [image for message in messages for image in message.images]
    if not 1 <= len(images) <= MAX_QUESTION_IMAGES:
        raise LibraryRetrievalUnavailable("native image context budget is unavailable")
    # One full visual reserve per image (2026-11-03: up to MAX_QUESTION_IMAGES).
    policy = isolated_medmo_vision_context_policy()
    reserve = sum(policy.reserve_visual_context(image.reference) for image in images)
    counter = token_counter or CONSERVATIVE_TOKEN_COUNTER
    # Owner, 2026-11-02: only the exact MedMo counter may refuse a prompt; the
    # byte bound over-counts several-fold, so its overflow is recorded instead.
    try:
        check = check_prompt_fits_serving_window(
            tuple((message.role, message.content) for message in messages),
            counter=counter,
            serving_context_tokens=serving_context_tokens,
            max_answer_tokens=answer_tokens,
            template_overhead_tokens=TEMPLATE_OVERHEAD_TOKENS,
            image_reserve_tokens=reserve,
        )
    except PromptBudgetExceeded as error:
        raise LibraryRetrievalUnavailable("native image prompt exceeds the context budget") from error
    if not check.fits:
        log_metric(
            "prompt_window_estimate_exceeded", stage="native_image_prompt",
            counter="conservative_utf8", prompt_tokens=check.tokens,
        )


# Bounded backoff (about 0.8 s in total, jittered) while a native acceptance
# finds the zero-wait advisory quota lock held by a concurrent acceptance.
_NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS = (0.02, 0.05, 0.1, 0.2, 0.4)


class RavenJobServiceError(RuntimeError):
    """A safe, route-mappable failure while accepting a durable job."""


class RavenJobQueueFull(RavenJobServiceError):
    """The durable queue has reached an explicit administrator-set bound."""


class NativeRavenGenerationError(RavenJobServiceError):
    """A verified native context was unavailable before a Gateway request."""


class NativeRavenSourceStale(NativeRavenGenerationError):
    """The accepted source no longer matches authoritative Raven evidence."""


class NativeRavenHistoryUnavailable(NativeRavenGenerationError):
    """A transient trusted-history port outage before any provider dispatch."""


class NativeLibraryDeadlineExceeded(NativeRavenGenerationError):
    """The immutable selected-library end-to-end window elapsed."""


class NativeRavenSummaryCoverageDeferred(NativeRavenGenerationError):
    """A bounded history page cannot honestly advance a summary watermark."""


def _native_library_accepted_deadline(job: Any) -> datetime | None:
    """Return the fixed local-query deadline from immutable acceptance.

    A selected-library snapshot always uses the local query path.  The explicit
    local-query runtime profile applies the same window to native image-only
    and no-selection questions.  Legacy Raven work retains its established
    lifecycle when that profile is disabled.
    """

    local_profile = _environment_bool("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", False)
    if getattr(job, "rag_library_selection_json", None) is None and not local_profile:
        return None
    accepted_at = getattr(job, "accepted_at", None)
    # ClaimedRagChatJob always has a non-null UTC acceptance timestamp.  A few
    # narrow unit fakes predate that field; they model neither durable timing
    # nor a production dispatch and retain their legacy behavior.
    if accepted_at is None:
        return None
    if not isinstance(accepted_at, datetime) or accepted_at.tzinfo is None:
        raise NativeRavenGenerationError("native library acceptance timestamp is invalid")
    return accepted_at.astimezone(timezone.utc) + timedelta(seconds=NATIVE_LIBRARY_END_TO_END_SECONDS)


def _native_library_remaining_seconds(job: Any, *, now: datetime | None = None) -> float | None:
    deadline = _native_library_accepted_deadline(job)
    if deadline is None:
        return None
    current = datetime.now(timezone.utc) if now is None else now
    if not isinstance(current, datetime) or current.tzinfo is None:
        raise NativeRavenGenerationError("native library deadline clock is invalid")
    return (deadline - current.astimezone(timezone.utc)).total_seconds()


class _PreviewDeltaBuffer:
    """Coalesce relay deltas without ever back-pressuring paid generation."""

    _MAX_QUEUE = 32
    _MAX_BATCH_BYTES = 8_000
    _FLUSH_SECONDS = 0.05

    def __init__(self, dispatcher: "RavenJobDispatcher", job: Any) -> None:
        self._dispatcher = dispatcher
        self._job = job
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=self._MAX_QUEUE)
        self._task: asyncio.Task[None] | None = None
        self._stopped = False
        self._unavailable = False
        self._dropped = False

    def start(self) -> None:
        self._task = asyncio.create_task(self._drain())

    async def push(self, text: str) -> None:
        if self._stopped or self._unavailable or not isinstance(text, str) or not text:
            return
        try:
            self._queue.put_nowait(text)
        except asyncio.QueueFull:
            if not self._dropped:
                self._dropped = True
                LOGGER.warning("raven_stream_preview_dropped job_id=%s", self._job.id)

    async def close(self) -> None:
        self._stopped = True
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task

    async def _drain(self) -> None:
        carry: str | None = None
        try:
            while not self._stopped:
                if carry is None:
                    try:
                        first = await asyncio.wait_for(self._queue.get(), timeout=self._FLUSH_SECONDS)
                    except TimeoutError:
                        continue
                else:
                    first, carry = carry, None
                pieces = [first]
                size = len(first.encode("utf-8"))
                while not self._queue.empty():
                    candidate = self._queue.get_nowait()
                    candidate_size = len(candidate.encode("utf-8"))
                    if size + candidate_size > self._MAX_BATCH_BYTES and pieces:
                        # Keep carry ahead of later queued pieces. Re-enqueueing
                        # would reorder text under a full producer queue.
                        carry = candidate
                        break
                    pieces.append(candidate)
                    size += candidate_size
                published = await self._dispatcher._publish_job_preview(
                    self._job, "delta", text="".join(pieces), state="generating"
                )
                if not published:
                    self._unavailable = True
        except asyncio.CancelledError:
            raise


GENERATION_MIN_REMAINING_MAX_SECONDS = 300.0


def _bounded_generation_reserve(value: object) -> float:
    """``RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS``: a number from 0 to 300."""

    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        raise ValueError("RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS must be a number from 0 to 300") from None
    if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number <= GENERATION_MIN_REMAINING_MAX_SECONDS:
        raise ValueError("RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS must be a number from 0 to 300")
    return number


@dataclass(frozen=True)
class RavenJobRuntimeSettings:
    """Bounds for the worker process, deliberately below the gateway's limits."""

    generation_lease_seconds: float = 460.0
    delivery_lease_seconds: float = 45.0
    polling_seconds: float = 0.25
    concurrency: int = 2
    known_rejection_delay_seconds: float = 2.0
    max_provider_rejections: int = 3
    max_pre_dispatch_elapsed_seconds: float = 900.0
    #: The least time an answer must have left of its 600 s window before its
    #: paid generation starts (``RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS``,
    #: 0..300).  The 2026-11-29 burst started 63 generations 0-3 s before the
    #: deadline; each was cut off and left ``uncertain`` (the student saw ⏳
    #: forever) instead of a clean failure notice.  Measured service p95 was
    #: 12-23 s, so 30 s leaves a started answer time to finish.
    generation_min_remaining_seconds: float = 30.0
    delivery_retry_delay_seconds: float = 2.0
    delivery_retry_max_seconds: float = 300.0
    delivery_retry_jitter_fraction: float = 0.2
    global_queue_limit: int = 120
    owner_queue_limit: int = 8
    #: The durable answer queue (2026-11-01): one deadline from acceptance
    #: (``RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS``, default 480 s) within which an
    #: answer waits for a cold or busy model, and the backoff between looks.
    #: Applies only when the dispatcher is given a readiness probe; a max
    #: wait of 0 disables it.
    queue_wait: AnswerQueueWaitSettings = AnswerQueueWaitSettings()
    #: Delay between two failure-notice callback attempts.
    failure_notice_retry_delay_seconds: float = 10.0
    #: The prompt system (``RAVEN_PROMPT_SYSTEM``, v9 by default) and the
    #: bounds of the v10 plan call (2026-11-02).
    prompt: PromptSystemSettings = PromptSystemSettings()
    #: Loop limits for history, summaries and answers (plan W1/W3, 2026-11-05).
    answer_quality: AnswerQualitySettings = AnswerQualitySettings()
    #: The turn analysis before retrieval (``RAVEN_TURN_ANALYSIS_*``, plan C1).
    turn_analysis: TurnAnalysisSettings = TurnAnalysisSettings()
    #: The record-only citation-support check (``RAVEN_CITATION_SUPPORT_*``, plan 2026-11-08 A6).
    citation_support: CitationSupportSettings = CitationSupportSettings()
    #: Plan 2026-11-19 (4.5): a reference for an uncited sentence (``RAVEN_CITATION_ATTRIBUTION_*``), off.
    citation_attribution: CitationAttributionSettings = CitationAttributionSettings()
    #: How the turn analysis shapes the library search (``RAVEN_LIBRARY_SEARCH_QUERY_SOURCE``,
    #: ``RAVEN_LIBRARY_DECOMPOSITION_*``, plan 2026-11-08 A7); off by default.
    turn_search: TurnSearchSettings = TurnSearchSettings()
    #: "English then Arabic" (``RAVEN_ANSWER_PIVOT_*``, plan 2026-11-08 A8); off by default.
    answer_pivot: AnswerPivotSettings = AnswerPivotSettings()
    #: Delivery, thread, gate-cache and acceptance-wait knobs (capacity plan
    #: 2026-11-09, ``raven_job_capacity``).
    capacity: DispatcherCapacitySettings = DispatcherCapacitySettings()

    def __post_init__(self) -> None:
        _bounded_generation_reserve(self.generation_min_remaining_seconds)
        if (not math.isfinite(self.delivery_retry_max_seconds) or self.delivery_retry_max_seconds <= 0
                or not 0 <= self.delivery_retry_jitter_fraction <= 1):
            raise ValueError("invalid delivery retry bounds")

    @classmethod
    def from_environment(cls) -> "RavenJobRuntimeSettings":
        active = cls(
            generation_lease_seconds=_positive_float("RAVEN_JOB_GENERATION_LEASE_SECONDS", "460"),
            delivery_lease_seconds=_positive_float("RAVEN_JOB_DELIVERY_LEASE_SECONDS", "45"),
            polling_seconds=_positive_float("RAVEN_JOB_POLLING_SECONDS", "0.25"),
            concurrency=_positive_int("RAVEN_JOB_DISPATCH_CONCURRENCY", "2"),
            known_rejection_delay_seconds=_positive_float("RAVEN_JOB_KNOWN_REJECTION_DELAY_SECONDS", "2"),
            max_provider_rejections=_positive_int("RAVEN_JOB_MAX_PROVIDER_REJECTIONS", "3"),
            max_pre_dispatch_elapsed_seconds=_positive_float(
                "RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS", "900"
            ),
            generation_min_remaining_seconds=_bounded_generation_reserve(
                os.getenv("RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS", "30")
            ),
            delivery_retry_delay_seconds=_positive_float("RAVEN_JOB_DELIVERY_RETRY_DELAY_SECONDS", "2"),
            delivery_retry_max_seconds=_positive_float("RAVEN_JOB_DELIVERY_RETRY_MAX_SECONDS", "300"),
            delivery_retry_jitter_fraction=float(os.getenv("RAVEN_JOB_DELIVERY_RETRY_JITTER_FRACTION", "0.2")),
            global_queue_limit=_positive_int("RAVEN_JOB_GLOBAL_QUEUE_LIMIT", "120"),
            owner_queue_limit=_positive_int("RAVEN_JOB_OWNER_QUEUE_LIMIT", "8"),
            queue_wait=AnswerQueueWaitSettings.from_environment(),
            prompt=PromptSystemSettings.from_environment(),
            answer_quality=AnswerQualitySettings.from_environment(),
            turn_analysis=TurnAnalysisSettings.from_environment(),
            citation_support=CitationSupportSettings.from_environment(),
            citation_attribution=CitationAttributionSettings.from_environment(),
            turn_search=TurnSearchSettings.from_environment(),
            answer_pivot=AnswerPivotSettings.from_environment(),
            capacity=DispatcherCapacitySettings.from_environment(),
        )
        for retired in RETIRED_QUEUE_WAIT_ENVS:
            if os.getenv(retired, "").strip():
                LOGGER.warning(
                    "raven_job_retired_setting_ignored name=%s replacement=RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS",
                    retired,
                )
        # Capacity plan 2026-11-09: was a hard 2; the GPU's own queue, not
        # this number, is the bound (``raven_job_capacity``).
        if not 1 <= active.concurrency <= MAX_DISPATCH_CONCURRENCY:
            raise ValueError(f"RAVEN_JOB_DISPATCH_CONCURRENCY must be between 1 and {MAX_DISPATCH_CONCURRENCY}")
        if not 5 < active.generation_lease_seconds <= 3_600:
            raise ValueError("RAVEN_JOB_GENERATION_LEASE_SECONDS must be greater than 5 and at most 3600")
        if active.max_provider_rejections > 10:
            raise ValueError("RAVEN_JOB_MAX_PROVIDER_REJECTIONS must not exceed 10")
        if not 30 <= active.max_pre_dispatch_elapsed_seconds <= 3_600:
            raise ValueError("RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS must be between 30 and 3600")
        # A model wait is pre-dispatch time.  The pre-dispatch budget (from
        # the first claim, never earlier than acceptance) must outlast the
        # queue deadline (from acceptance) by enough for the answer to start
        # at all, so it can never cut the queue short.
        if active.queue_wait.max_wait_seconds > max(0.0, active.max_pre_dispatch_elapsed_seconds - 60):
            raise ValueError(
                "RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS must leave at least 60 seconds of "
                "RAVEN_JOB_MAX_PRE_DISPATCH_ELAPSED_SECONDS"
            )
        return active


class RavenJobService:
    """Accept bridge-authorized work in one short SQL transaction."""

    def __init__(
        self,
        *,
        session_factory: Any,
        adapter: Any,
        global_queue_limit: int,
        owner_queue_limit: int,
        native_acceptor_factory: Callable[[], Any] | None = None,
        native_state_store_factory: Callable[[], Any] | None = None,
        stream_publisher: RavenStreamPublisher | None = None,
        accept_lock_wait_seconds: float = 0.0,
    ) -> None:
        if global_queue_limit <= 0 or owner_queue_limit <= 0:
            raise ValueError("durable job queue limits must be positive")
        if isinstance(accept_lock_wait_seconds, bool) or not 0 <= float(accept_lock_wait_seconds) <= 120:
            raise ValueError("RAVEN_JOB_ACCEPT_LOCK_WAIT_SECONDS must be between 0 and 120")
        # Capacity plan 2026-11-09: above 0 the acceptor waits for the quota
        # locks in MariaDB itself (``GET_LOCK`` with this timeout), so a burst
        # queues instead of answering a false "queue full"; 0 keeps the
        # zero-wait lock and the short client backoff below.
        self._accept_lock_wait_seconds = float(accept_lock_wait_seconds)
        self._session_factory = session_factory
        self._adapter = adapter
        self._global_queue_limit = global_queue_limit
        self._owner_queue_limit = owner_queue_limit
        self._native_acceptor_factory = native_acceptor_factory
        self._native_state_store_factory = native_state_store_factory
        self._stream_publisher = stream_publisher

    async def accept_verified_raven_source(
        self,
        source: Any,
        *,
        library_selection: "NativeLibrarySelection | None" = None,
        assistant_turn: bool = False,
        image_needs_course: bool = False,
        pending_file_keys: tuple[str, ...] = (),
        question_quota: StudentQuestionQuota | None = None,
    ) -> RavenJobAccepted:
        """Accept only a source already proven by the native Raven adapter.

        This is intentionally unavailable until an explicitly injected native
        ledger store is present. It must never silently recreate the legacy
        Chat/Message projection from a native source.  ``assistant_turn``
        (M13 T15) accepts a message the dispatcher answers itself, with no
        selection and no change to the conversation's material binding;
        ``image_needs_course`` marks one whose image arrived before any course
        was chosen.  The acceptor stores the decision on the job.
        """

        if not isinstance(source, VerifiedRavenSource):
            raise RavenJobServiceError("invalid_native_source")
        if source.site != self._adapter.site or source.role != "user":
            raise RavenJobServiceError("native_source_denied")
        if library_selection is not None and not isinstance(library_selection, NativeLibrarySelection):
            raise RavenJobServiceError("native_library_selection_invalid")
        if not isinstance(assistant_turn, bool) or (assistant_turn and library_selection is not None):
            raise RavenJobServiceError("native_library_selection_invalid")
        # Passed only when set, so an acceptor without the keyword keeps
        # accepting every ordinary message unchanged.
        if not isinstance(image_needs_course, bool) or (image_needs_course and not assistant_turn):
            raise RavenJobServiceError("native_library_selection_invalid")
        turn_arguments: dict[str, Any] = {"assistant_turn": True} if assistant_turn else {}
        if question_quota is not None:
            turn_arguments["question_quota"] = question_quota
        if image_needs_course:
            turn_arguments["image_needs_course"] = True
        if pending_file_keys:
            # B9: the files the answer waits for; one chosen course only (422 otherwise).
            if library_selection is None or len(library_selection.course_entries) != 1:
                raise ValueError("a question waiting for files needs exactly one chosen course")
            turn_arguments["pending_file_keys"] = tuple(pending_file_keys)
        if self._accept_lock_wait_seconds > 0:
            # Passed only when set, like the turn arguments above.
            turn_arguments["lock_wait_seconds"] = self._accept_lock_wait_seconds
        if self._native_acceptor_factory is None:
            raise RavenJobServiceError("native_source_not_enabled")
        job_id = deterministic_job_id(
            source.site, source.conversation_channel_id, source.message_id, source.source_revision
        )
        reply_intent = deterministic_reply_id(
            source.site, source.conversation_channel_id, source.message_id, source.source_revision
        )
        access = StudentAccessContext(user_id=source.owner_user_id, role="student", course_offering_ids=())
        ambient = current_correlation_context()
        request_id = _server_request_id(ambient.get("request_id"))

        def accept_native() -> Any:
            try:
                return accept_native_once()
            except Exception as error:
                # The opaque queue-full mapping the route depends on.  Matching the persistence error by name keeps the DB layer out
                # of this module's import graph; the route turns this into the
                # documented 503 ``job_queue_full`` with ``Retry-After``.
                if type(error).__name__ == "JobQueueFull":
                    raise RavenJobQueueFull("job_queue_full") from error
                raise

        def accept_native_once() -> Any:
            self._native_state_store().ensure_state(source=source)
            return self._native_acceptor_factory().accept_native_answer(
                access=access,
                job_id=job_id,
                site=source.site,
                channel_id=source.conversation_channel_id,
                question_message_id=source.message_id,
                source_revision=source.source_revision,
                question=source.content,
                question_digest=source.question_digest,
                # This remains NULL until Raven's callback has committed a
                # real Message.name. `reply_intent` is transport-only.
                raven_reply_message_id=None,
                global_queue_limit=self._global_queue_limit,
                owner_queue_limit=self._owner_queue_limit,
                request_id=request_id,
                trace_id=acceptance_span.trace_id,
                traceparent=acceptance_span.traceparent,
                library_selection=library_selection,
                **turn_arguments,
            )

        # The accepted child span, rather than a caller-provided header, is
        # the durable remote parent for dispatcher attempts after a restart.
        with start_observability_span(
            "job_accept",
            traceparent=ambient.get("traceparent"),
            request_id=request_id,
            job_id=str(job_id),
        ) as acceptance_span:
            with SafeStageTimer.begin("job_accept", job_id=str(job_id)) if operational_stages_enabled() else nullcontext():
                accepted = await self._accept_through_contention(accept_native)
        if getattr(accepted, "id", None) != job_id or not isinstance(getattr(accepted, "state", None), str):
            raise RavenJobServiceError("native_acceptance_invalid")
        await self._publish_preview(
            RavenStreamEvent(
                type="snapshot",
                seq=0,
                job_id=job_id,
                site=source.site,
                owner_user_id=access.user_id,
                channel_id=source.conversation_channel_id,
                question_message_id=source.message_id,
                source_revision=source.source_revision,
                question_digest=source.question_digest,
                # This is a requested idempotent insert name only.  The
                # durable native receipt remains null until bridge callback.
                reply_message_id=reply_intent,
                state=accepted.state,
            )
        )
        return RavenJobAccepted(
            job_id=job_id, reply_message_id=reply_intent, status=accepted.state,
            source_revision=source.source_revision,
        )

    async def _accept_through_contention(self, accept: Callable[[], Any]) -> Any:
        """Run one native acceptance, retrying briefly while its quota lock is busy.

        Acceptance takes the global and per-owner advisory locks with a zero
        wait, so a simultaneous submission -- most often the *same* question
        delivered twice by the bridge -- finds them held for the few
        milliseconds the winner needs to commit.  Retrying after a short
        backoff lets an identical racer reach the idempotent replay path and
        receive the winner's job; a queue that is genuinely full stays full
        and still ends as ``RavenJobQueueFull`` (503 with ``Retry-After``).
        Every retry repeats an idempotent, deterministic-ID acceptance.

        With ``accept_lock_wait_seconds`` set the acceptor already waited that
        long for the locks inside MariaDB, so one attempt is the whole budget.
        """

        if self._accept_lock_wait_seconds > 0:
            return await anyio.to_thread.run_sync(accept)
        for delay in (*_NATIVE_ACCEPT_CONTENTION_BACKOFF_SECONDS, None):
            try:
                return await anyio.to_thread.run_sync(accept)
            except RavenJobQueueFull:
                if delay is None:
                    raise
            await anyio.sleep(delay * (0.5 + random.random()))
        raise AssertionError("unreachable")  # pragma: no cover

    def _native_state_store(self) -> Any:
        if self._native_state_store_factory is not None:
            return self._native_state_store_factory()
        return NativeRavenConversationStateStore(self._session_factory)

    async def _publish_preview(self, event: RavenStreamEvent) -> None:
        if self._stream_publisher is None:
            return
        try:
            await self._stream_publisher.publish(event)
        except Exception as error:
            LOGGER.warning("raven_stream_preview_unavailable stage=accept error_type=%s", type(error).__name__)


class NativeRavenConversationStateStore:
    """Short-transaction initialization of the typed state row for a native conversation."""

    def __init__(self, session_factory: Any) -> None:
        self._session_factory = session_factory

    def ensure_state(self, *, source: Any) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        access = StudentAccessContext(user_id=source.owner_user_id, role="student", course_offering_ids=())
        with self._session_factory() as session:
            with session.begin():
                ChatMemoryRepository(session).ensure_native_conversation_state(
                    access=access,
                    state_id=deterministic_native_conversation_state_id(source.site, source.conversation_channel_id),
                    site=source.site,
                    channel_id=source.conversation_channel_id,
                    # AI threads have no native display title.  A real Raven
                    # title stays authoritative outside this state record.
                    enable_default_title=source.source_title is None,
                )


def load_native_course_selection(
    session_factory: Any, *, owner_user_id: str, site: str, channel_id: str,
) -> Any:
    """The courses one conversation chose by chat command (M13 T15).

    Read by acceptance (``POST /v1/raven/jobs``) to rebuild the selection of a
    question the bridge sent without one.  Returns the empty state for a
    conversation that chose nothing.
    """

    return RagChatJobNativeStore(session_factory).load_course_selection(
        access=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=()),
        site=site,
        channel_id=channel_id,
    )


#: ``job_phase`` values the metric policy accepts (``scr.observability``).
_METRIC_JOB_PHASES = frozenset({"native_history", "native_memory_load", "native_memory_assemble", "native_model_call", "native_persist"})


def _stale_reason_code(error: BaseException) -> str:
    """A log-safe code of a stale/denied source error (plan W5, 2026-11-05).

    These exceptions carry fixed sentences written in this module and its
    providers ("native image source changed"), never student data, so their
    slug is a stable, searchable code the production log keeps.
    """

    slug = re.sub(r"[^a-z0-9]+", "_", str(error).lower()).strip("_")[:96]
    return "stale_" + (slug or "unspecified")


#: Where a turn goes after its analysis (2026-11-05, plan C1).  ``answer``
#: is the path every turn took before the analysis existed.
TurnRoute = Literal["answer", "social", "clarify"]


def _reply_language(text: str) -> Literal["ar", "en"]:
    """The language of a fixed reply: Arabic when the message is written in Arabic script."""

    return question_language(text)


def _image_question_text(content: str, settings: Any) -> str:
    """The text after the images: the student's own words, or for an image sent with none (B1) the language line.

    MedMO's card is images then text; with no text it answers in English, so
    the one structural fact it gets is the reply language
    (``RAVEN_IMAGE_ONLY_LANGUAGE``).  Never a question written for the student.
    """

    if content:
        if getattr(settings, "image_language_line", False):
            # Wave 4.4: the labelled line just before the student's words (L2).
            return LANGUAGE_RULE_HEADER + image_language_rule(question_language(content)) + "\n" + content
        return content
    language = getattr(settings, "image_only_language", "ar")
    # Wave 4.4 fix: the image rule, never "(No image was sent ...)" beside an image.
    return LANGUAGE_RULE_HEADER + image_language_rule("en" if language == "en" else "ar")


def _question_file_count(job: Any) -> int:
    """How many files the student sent with this question (B9 ``pending_file_keys_json``); 0 when none or unreadable.

    Read before ``_await_pending_files``, which clears the column once the
    files are ready (plan 2026-11-10 C1).
    """

    raw = getattr(job, "pending_file_keys_json", None)
    if raw is None:
        return 0
    try:
        return len(decode_pending_file_keys(raw))
    except (TypeError, ValueError):
        return 0


def _turn_facts(selection_json: Any, *, files_attached: int = 0) -> turn_prompts.TurnFacts:
    """The structural facts of a turn, read from its durable selection and job (never from its words).

    ``files_attached``: the files sent with this question (``_question_file_count``).
    """

    if not selection_json:
        return turn_prompts.TurnFacts(images_attached=0, files_attached=files_attached, material="none")
    try:
        selection = NativeLibrarySelection.from_canonical_json(selection_json)
    except ValueError:
        # The dispatcher fails this snapshot closed below; the analysis only
        # needs a neutral fact here.
        return turn_prompts.TurnFacts(images_attached=0, files_attached=files_attached, material="none")
    entries = selection.course_entries
    if not any(entry.course_ref for entry in entries):
        material: turn_prompts.Material = "none"
    elif any(getattr(entry, "lesson_refs", ()) for entry in entries):
        material = "lessons"
    elif any(entry.private_resource_ids or getattr(entry, "public_resource_ids", ()) for entry in entries):
        material = "files"
    else:
        material = "course"
    # Files a student sends with a question are library uploads the answer
    # waits for (B9); their count is a fact the model and the routes see.
    return turn_prompts.TurnFacts(
        images_attached=len(selection.images), files_attached=files_attached, material=material,
    )


def _turn_route(
    analysis: turn_prompts.TurnAnalysis | None, facts: turn_prompts.TurnFacts, *,
    earlier_turns: int | None = None, follow_up_needs_history: bool = True,
) -> TurnRoute:
    """The one routing table of the turn analysis.

    A turn with an image is always answered: the image is the question.  No
    analysis (off, failed, slow or invalid) is ``answer``.
    """

    if analysis is None or facts.images_attached:
        return "answer"
    if (
        analysis.refers_to_attachment and not facts.files_attached
        and not _about_chosen_material(analysis, facts)
    ):
        # Harness² round 1 (2026-11-10): a message about an image or file the
        # student says they sent is answered with the missing-attachment fact,
        # whatever its turn type -- never a clarifying question or small talk.
        return "answer"
    # Student-modes plan 2026-11-09 (owner): no fixed "no image arrived" reply.
    # A text turn's language rule already tells the model no image was sent,
    # so it answers that itself, in the student's words and language.
    if analysis.turn_type == "social":
        return "social"
    if analysis.turn_type == "unclear":
        return "clarify"
    if follow_up_needs_history and analysis.turn_type == "follow_up" and earlier_turns == 0:
        # 2026-11-19: nothing earlier to follow up on (a structural fact, not a word).
        return "clarify"
    return "answer"


def _about_chosen_material(analysis: turn_prompts.TurnAnalysis, facts: turn_prompts.TurnFacts) -> bool:
    """A material is chosen and the analysis says the message is about it (or a whole document of it)."""

    return facts.material != "none" and (
        analysis.refers_to_selected_material or analysis.question_scope != "passage"
    )


def _turn_analysis_metric_fields(analysis: turn_prompts.TurnAnalysis | None) -> dict[str, Any]:
    """The analysis's flags for the turn-analysis metric (plan 2026-11-08 A2); none without an analysis."""

    if analysis is None:
        return {}
    return {
        "refers_to_attachment": analysis.refers_to_attachment,
        "refers_to_selected_material": analysis.refers_to_selected_material,
        # A7: the scope and how many parts the question has (counts and enums only).
        "question_scope": analysis.question_scope,
        "sub_question_count": len(analysis.sub_questions),
    }


def _short_route_messages(
    system: str, *, history: Sequence[Any], question: str, history_mode: str,
) -> list[ChatMessage]:
    """The messages of a social or clarify reply (plan 2026-11-08 A4).

    ``none``: the route's system and the current message.  ``last_student``:
    also the student's last message before it.  No assistant answer and no
    memory ever enters these prompts.
    """

    messages = [ChatMessage(role="system", content=system)]
    if history_mode == "last_student":
        earlier = next((item for item in reversed(history) if getattr(item, "role", None) == "user"), None)
        if earlier is not None and getattr(earlier, "content", ""):
            messages.append(ChatMessage(role="user", content=earlier.content))
    messages.append(ChatMessage(role="user", content=question))
    return messages


def _course_outline_messages(outlines: Sequence[Any], *, question: str) -> list[ChatMessage]:
    """The messages of a whole-course answer (plan 2026-11-08 A7/G7b): the outline as data, then the question."""

    data = json.dumps([
        {"course": outline.course_title,
         "chapters": [{"chapter": chapter.title, "lessons": list(chapter.lessons)} for chapter in outline.chapters]}
        for outline in outlines
    ], ensure_ascii=False)
    # Titles are untrusted data: they may not close the block.
    data = data.replace("<", "\\u003c").replace(">", "\\u003e")
    user = (
        render(answer_prompts.COURSE_OUTLINE_DATA, outline_json=data)
        + "\n\nCURRENT QUESTION (answer only this request):\n" + json.dumps(question.strip(), ensure_ascii=False)
    )
    return [ChatMessage(role="system", content=answer_prompts.COURSE_OUTLINE_SYSTEM), ChatMessage(role="user", content=user)]


def _pivot_planned(
    settings: AnswerPivotSettings, *, question: str, turn_route: TurnRoute, images_attached: int, outline: bool,
    v10: bool, remaining: float | None,
) -> bool:
    """Whether this turn is drafted in English and translated (plan 2026-11-08 A8).

    Only with ``RAVEN_ANSWER_PIVOT_LANGUAGE=en``, for an Arabic study answer
    with no image, no course outline and the v9 prompts, and only when the
    job's window holds the translation twice over (the draft comes first).
    """

    return (
        settings.enabled and question_language(question) == "ar" and turn_route == "answer"
        and images_attached == 0 and not outline and not v10
        and (remaining is None or remaining >= 2 * settings.timeout_seconds)
    )


def _turn_search_arguments(
    analysis: turn_prompts.TurnAnalysis | None, search: TurnSearchSettings, limits: TurnAnalysisSettings,
) -> dict[str, Any]:
    """The ``prepare`` arguments the turn analysis adds to a search (plan 2026-11-08 A7).

    None with the defaults (``question``, no decomposition), so the search is
    exactly the one before A7.  The English query is used only when it is
    usable (``latin_search_text``); the sub-questions only when enabled and
    there are at least two.
    """

    if analysis is None:
        return {}
    arguments: dict[str, Any] = {}
    if search.search_query_source != "question":
        arguments["search_query_source"] = search.search_query_source
        arguments["search_query"] = latin_search_text(analysis.search_query_en, max_chars=limits.search_query_max_chars)
    if analysis.question_scope == "whole_document" and search.whole_document_page_kinds:
        # L7 (2026-11-10): "what does this book cover" also reads its table of contents.
        arguments["include_page_kinds"] = search.whole_document_page_kinds
    if analysis.question_scope == "whole_document" and search.document_overview_sources:
        # L7 root fix (2026-11-19): one chosen file's own chunks, spread over it.
        arguments["document_overview_sources"] = search.document_overview_sources
    parts = tuple(analysis.sub_questions[:limits.sub_questions_max])
    if search.decomposition_enabled and len(parts) >= 2:
        arguments.update(
            sub_queries=parts, sub_question_keep=search.sub_question_keep,
            decomposed_keep_max=search.decomposed_keep_max,
        )
    return arguments


def _close_with_language_rule(
    messages: Sequence[ChatMessage], *, question: str, language: Literal["ar", "en"] | None = None,
) -> list[ChatMessage]:
    """``messages`` with their last user turn closed by the question's language rule (plan 2026-11-08 A5).

    The 8B model follows the user turn more than the system prompt, so the
    rule (language, medical terms in English) is the last line it reads.
    """

    result = list(messages)
    for index in range(len(result) - 1, -1, -1):
        message = result[index]
        if message.role == "user":
            result[index] = _dataclass_replace(
                message, content=with_language_rule(message.content, question=question, language=language),
            )
            break
    return result


def _with_fact_before_question(messages: Sequence[ChatMessage], *, fact: str, question: str) -> list[ChatMessage]:
    """``messages`` with ``fact`` as its own line just before the question in the last user turn.

    A structural fact the model must act on (Harness² L2: a labelled line just
    before the question is followed and never echoed).

    The library prompts carry the question JSON-encoded (``encode_untrusted_text``),
    so that form is looked for first: the raw text would be found *inside* its
    quotes and the fact would land in the middle of the question (plan
    2026-11-19, 4.2).  The raw text is the fallback for a plain chat turn.
    """

    result = list(messages)
    for index in range(len(result) - 1, -1, -1):
        message = result[index]
        if message.role == "user":
            content = message.content.rstrip()
            at = -1
            for needle in (encode_untrusted_text(question.strip()), question.strip()):
                at = content.rfind(needle) if needle else -1
                if at >= 0:
                    break
            line = fact + "\n"
            result[index] = _dataclass_replace(
                message, content=content[:at] + line + content[at:] if at >= 0 else line + content,
            )
            break
    return result


def _turn_calls_need_ready_model(settings: TurnAnalysisSettings, llm: object, facts: turn_prompts.TurnFacts) -> bool:
    """Whether a text turn will call the model before retrieval: the turn analysis or the attachment question.

    Such a turn waits in the durable queue while the model is cold, as its
    answer would, so no call reaches a sleeping GPU (2026-11-10: the yes/no
    attachment question runs even with the analysis off).
    """

    if facts.images_attached:
        return False
    analysis = settings.enabled and callable(getattr(llm, "complete_turn_analysis", None))
    attachment = settings.attachment_reference_enabled and callable(getattr(llm, "complete_attachment_reference", None))
    return bool(analysis or attachment)


#: The turn kinds whose answer is a study answer (plan 2026-11-08 A1).
_STUDY_TURN_TYPES = frozenset({"study_question", "follow_up"})


def _study_answer_min_tokens(
    *, configured: int, turn_route: TurnRoute, turn_type: str, has_image: bool, structured: bool,
    missing_attachment: bool = False,
) -> int | None:
    """The ``min_tokens`` of this answer call, or ``None`` when none is sent.

    Plan 2026-11-08 A1 (G1): the floor stops a study answer ending after its
    opening line; it lengthened a greeting, so it applies to the ``answer``
    route of a study question or follow-up only (a failed analysis is a study
    question), never to an image answer or a structured call.

    2026-11-10: nor to a reply told that the student's image or file did not
    arrive -- that reply is one or two sentences, and the floor made the model
    write on past it, echoing the question and the prompt (8 of 8 measured).
    """

    if (
        not configured or turn_route != "answer" or turn_type not in _STUDY_TURN_TYPES
        or has_image or structured or missing_attachment
    ):
        return None
    return configured


def _without_cited_sources_blocks(items: Sequence[Any], quality: AnswerQualitySettings | None = None) -> Any:
    """History with the server's «📚 المصادر» block and outside-sources declaration removed from each reply.

    M13 T20: the block is part of the delivered text, but it is the service's
    rendering of metadata, not conversation content -- like a course-command
    reply it is never fed back to a later prompt, query rewrite or summary.
    The same holds for the fixed outside-sources declaration (M5.3) that opens
    an uncited reply: fed back, MedMo copied it as its whole next answer
    (39 tokens, nothing else), which is refused as ``invalid_model_answer``
    and leaves the student with no reply (T17).  Items with neither are kept
    as the same objects.
    """

    limits = quality if quality is not None else AnswerQualitySettings()
    stripped = []
    question: str | None = None
    # Phase 7 (2026-11-10): the newest earlier answer keeps more of its words.
    last_answer_index = max(
        (index for index, item in enumerate(items) if getattr(item, "role", None) == "assistant"), default=-1,
    )
    for index, item in enumerate(items):
        content = getattr(item, "content", None)
        if isinstance(content, str):
            if getattr(item, "role", None) == "assistant":
                # 2026-11-05: Raven's plain ``content`` collapses line breaks
                # and keeps the bidi marks, so the strict strips missed the
                # sources line and the model copied it; a looping answer is
                # cut so the next answer does not continue the loop.
                generated = history_answer_text(content)
                # 2026-11-08 (production job 2304dd01): a short repetitive
                # answer sat twice in the history and greedy decoding copied
                # it word for word (self-reinforcement, Xu et al. 2022).  An
                # earlier answer that is empty, repetitive or an echo of its
                # question never re-enters a prompt; the question stays.  It
                # is judged as generated: the prefix of a degenerate answer
                # is degraded too, not only its repeated tail.
                reason = degenerate_history_answer(generated, question=question, settings=limits)
                if reason is not None:
                    log_metric(
                        "stage_end", stage="job_generation", outcome="success", duration_ms=0,
                        error_code=f"history_answer_dropped_{reason}",
                    )
                    question = None
                    continue
                cleaned, _ = truncate_loop(
                    generated, ngram_words=limits.loop_ngram_words, min_repeats=limits.loop_min_repeats,
                )
                body = condense_to_words(
                    cleaned,
                    # 2026-11-05: a small model copies a long earlier answer
                    # verbatim ("المياه البيضاء" answered with the lens text);
                    # the student's turns stay whole.  The newest answer has
                    # its own, larger bound (phase 7) so a follow-up keeps it.
                    max_words=(
                        limits.history_last_answer_max_words
                        if index == last_answer_index and limits.history_last_answer_max_words
                        else limits.history_assistant_max_words
                    ),
                )
                question = None
            else:
                body = remove_presentation_marks(content)
                if getattr(item, "role", None) == "user":
                    question = body
            if body != content and body.strip():
                item = _dataclass_replace(item, content=body)
        stripped.append(item)
    return list(stripped) if isinstance(items, list) else tuple(stripped)


def inherit_native_course_selection(
    session_factory: Any,
    *,
    owner_user_id: str,
    site: str,
    channel_id: str,
    parent_channel_id: str,
    clear_parent: bool = False,
) -> Any:
    """The thread's chosen courses, seeded from its parent DM (M13 T16).

    Acceptance calls this instead of :func:`load_native_course_selection` for
    the root message of an AI thread (the one message whose verified source
    channel is the parent DM).  A course the LMS button chose for the DM is
    copied into a thread on its first acceptance only; ``clear_parent`` (the
    root is ``/الغاء``) also empties the DM's choice.  See
    ``RagChatJobRepository.inherit_course_selection``.
    """

    return RagChatJobNativeStore(session_factory).inherit_course_selection(
        access=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=()),
        site=site,
        channel_id=channel_id,
        parent_channel_id=parent_channel_id,
        clear_parent=clear_parent,
    )


def clear_preselected_native_course(
    session_factory: Any, *, owner_user_id: str, site: str, channel_id: str,
) -> Any:
    """Forget the LMS button's course for a conversation (M13 T16).

    The button sends this when it is pressed on a page that is not a course
    the student may pick, so the DM stops seeding new threads with an old
    course.  See ``RagChatJobRepository.clear_preselected_course``.
    """

    return RagChatJobNativeStore(session_factory).clear_preselected_course(
        access=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=()),
        site=site,
        channel_id=channel_id,
    )


def preselect_native_course(
    session_factory: Any, *, owner_user_id: str, site: str, channel_id: str, course_key: str,
) -> Any:
    """Store one chosen course for a conversation (M13 T16, the LMS button).

    ``course_key`` must already be proven selectable for the owner
    (``library_api.resolve_lms_course_preselection``).
    """

    return RagChatJobNativeStore(session_factory).preselect_course(
        access=StudentAccessContext(user_id=owner_user_id, role="student", course_offering_ids=()),
        site=site,
        channel_id=channel_id,
        course_key=course_key,
    )


def _native_history_for_selection_epoch(
    sources: tuple[Any, ...], *, current_source: Any, epoch_message_ids: frozenset[str],
) -> tuple[Any, ...]:
    """Keep only display rows durably bound to the current material epoch."""
    if not isinstance(epoch_message_ids, frozenset) or not all(isinstance(value, str) for value in epoch_message_ids):
        raise ValueError("native library epoch message identifiers are invalid")
    return tuple(
        item for item in sources
        if item is current_source or getattr(item, "message_id", None) in epoch_message_ids
    )


#: E25: messages that may reach the channel between a question and its reply
#: (one more question and its answer), added to the over-estimate.
SUMMARY_PRECHECK_MARGIN_MESSAGES = 2


def _summary_may_be_due(
    page: Sequence[Any], *, answer: str, source_revision: int, memory_token_budget: int, history_limit: int,
) -> bool:
    """Whether a summary could be due after this answer (plan 2026-11-23, E25).

    An over-estimate of what the summary job would read: every message of the
    page this answer fetched (never fewer than the summary keeps after its
    watermark), the answer itself, and ``SUMMARY_PRECHECK_MARGIN_MESSAGES``
    more.  ``native_summary_compaction_needed`` only grows with more messages,
    so ``False`` here proves the summary would skip.  An edited question
    rebuilds its summary from raw history, so it always counts as due.
    """

    if source_revision > 1:
        return True
    filler = SimpleNamespace(content="")
    estimate = [*page, SimpleNamespace(content=answer), *([filler] * SUMMARY_PRECHECK_MARGIN_MESSAGES)]
    return native_summary_compaction_needed(
        estimate, memory_token_budget=memory_token_budget, history_limit=history_limit,
    )


def native_summary_compaction_needed(
    records: Sequence[Any], *, memory_token_budget: int, history_limit: int,
) -> bool:
    """Whether the unsummarized history needs a (paid) summary now.

    Before 2026-10-11 every delivered answer enqueued a summary call, so each
    question cost a second full-price model call.  A summary is only useful
    once the verbatim history stops fitting, so it now runs when either bound
    of the existing prompt budget is reached:

    * **tokens** -- the unsummarized messages, counted with the same
      conservative UTF-8 counter the memory renderer budgets with
      (``scr/stores/Orchestration/memory_store.py``), exceed half of
      ``RAVEN_CHAT_MEMORY_TOKEN_BUDGET``.  Past that point the renderer, which
      also has to fit the question, summary and facts, starts truncating the
      oldest turns; or
    * **messages** -- they fill the bounded history page
      (``RAVEN_CHAT_HISTORY_LIMIT``) up to the verbatim window the prompt keeps
      after a watermark (``NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES``).  A summary
      must run before the page overflows: once the conversation prefix falls
      off the page, coverage can no longer be proven and the summary is
      deferred for good.
    """

    if type(memory_token_budget) is not int or memory_token_budget < 1:
        raise ValueError("memory token budget is invalid")
    if type(history_limit) is not int or history_limit < 1:
        raise ValueError("history limit is invalid")
    if len(records) >= max(2, history_limit - NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES):
        return True
    tokens = sum(CONSERVATIVE_TOKEN_COUNTER.count(str(getattr(item, "content", "") or "")) for item in records)
    return tokens > memory_token_budget // 2


def _native_recent_history_after_summary_watermark(
    history: tuple[Any, ...], *, watermark_index: int, recent_limit: int
) -> tuple[Any, ...]:
    """Keep a bounded verified turn window when a summary covers its prefix.

    The current question is intentionally excluded by the caller.  The
    watermark itself is an assistant reply, so retaining records through it
    preserves the immediately preceding user/assistant turn for a follow-up.
    """

    if not isinstance(watermark_index, int) or not isinstance(recent_limit, int) or recent_limit < 1:
        raise ValueError("native summary history bounds are invalid")
    if not 0 <= watermark_index < len(history):
        raise ValueError("native summary watermark is outside history")
    return history[max(0, watermark_index + 1 - recent_limit) :]


class NativeRavenJobGenerationHandler:
    """Generate a native-only answer from resolver-proven Raven history.

    This is composed only into the explicitly native dispatcher.  It has no
    projection UUID fallback: the Raven history port proves the exact source
    message before an audit row or Gateway request, and the native job store
    owns the fenced answer write afterwards.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        chat_service: Any,
        history_provider: Any,
        native_store_factory: Callable[[], Any],
        repository_factory: Callable[[Any], Any] | None = None,
        on_delta: Callable[[Any, str], Awaitable[None]] | None = None,
        library_context_assembler: Any | None = None,
        image_resolver: Any | None = None,
        native_answer_evidence_factory: Callable[[Any], Any] | None = None,
        native_memory: Any | None = None,
        max_provider_rejections: int = 3,
        max_pre_dispatch_elapsed_seconds: float = 900.0,
        trace_sink: JobTraceSink | None = None,
        course_catalog: Any | None = None,
        prompt_settings: PromptSystemSettings | None = None,
        answer_quality: AnswerQualitySettings | None = None,
        turn_analysis: TurnAnalysisSettings | None = None,
        citation_support: CitationSupportSettings | None = None,
        turn_search: TurnSearchSettings | None = None,
        answer_pivot: AnswerPivotSettings | None = None,
        pending_files: PendingFileStates | None = None,
        citation_attribution: CitationAttributionSettings | None = None,
        thread_limiters: DispatcherThreadLimiters | None = None,
        summary_precheck: bool = False,
        generation_min_remaining_seconds: float = 0.0,
    ) -> None:
        self._session_factory = session_factory
        # ``RAVEN_JOB_GENERATION_MIN_REMAINING_SECONDS`` (2026-11-29): no paid
        # generation starts this close to the answer's fixed deadline.
        self._generation_min_remaining_seconds = _bounded_generation_reserve(generation_min_remaining_seconds)
        # Plan 2026-11-23, E25 (``RAVEN_SUMMARY_PRECHECK_ENABLED``): the answer
        # decides whether its conversation may need a summary at all.
        self._summary_precheck = bool(summary_precheck)
        # Capacity plan 2026-11-09: retrieval and direct Frappe reads run on
        # their own thread budgets, so they never take the threads the short
        # database calls need.  ``None`` (tests, one-off tools) uses anyio's
        # default limiter for everything, as before.
        self._thread_limiters = thread_limiters
        # B9: the library's state of the files a question waits for.  ``None``
        # (no library runtime) fails such a question instead of waiting.
        self._pending_files = pending_files
        # ``RAVEN_ANSWER_PIVOT_*`` (plan 2026-11-08 A8), read once at the edge.
        self._answer_pivot = answer_pivot if answer_pivot is not None else AnswerPivotSettings()
        # ``RAVEN_LIBRARY_SEARCH_QUERY_SOURCE`` / ``_DECOMPOSITION_*`` (plan 2026-11-08 A7).
        self._turn_search = turn_search if turn_search is not None else TurnSearchSettings()
        # ``RAVEN_CITATION_SUPPORT_*`` (plan 2026-11-08 A6), read once at the edge.
        self._citation_support = citation_support if citation_support is not None else CitationSupportSettings()
        # ``RAVEN_CITATION_ATTRIBUTION_*`` (plan 2026-11-19, 4.5), read once at the edge.
        self._citation_attribution = (
            citation_attribution if citation_attribution is not None else CitationAttributionSettings()
        )
        # ``RAVEN_TURN_ANALYSIS_*`` (2026-11-05, plan C1), read once at the edge.
        self._turn_analysis = turn_analysis if turn_analysis is not None else TurnAnalysisSettings()
        self._chat = chat_service
        # ``RAVEN_ANSWER_LOOP_*`` (2026-11-05), read once at the edge.
        self._answer_quality = answer_quality if answer_quality is not None else AnswerQualitySettings()
        # ``RAVEN_PROMPT_SYSTEM`` (2026-11-02), read once at the edge.
        self._prompt_settings = prompt_settings if prompt_settings is not None else PromptSystemSettings()
        # M13 T15: the student's selectable courses, for the course commands.
        # ``None`` (no library runtime) answers a command with a fixed
        # "unavailable" line instead of guessing.
        self._course_catalog = course_catalog
        # M8.1: the search query is stored nowhere, so the trace sink keeps it
        # in process.  The null sink (tracing disabled) records nothing.
        self._trace_sink: JobTraceSink = trace_sink if trace_sink is not None else NULL_JOB_TRACE_SINK
        self._history = history_provider
        self._native_store_factory = native_store_factory
        self._repository_factory = repository_factory
        self._on_delta = on_delta
        # A selected job without this explicitly composed port fails closed
        # before provider work rather than falling back to an ungrounded answer.
        self._library_context_assembler = library_context_assembler
        self._image_resolver = image_resolver
        self._native_answer_evidence_factory = native_answer_evidence_factory
        self._native_memory = native_memory
        if type(max_provider_rejections) is not int or not 1 <= max_provider_rejections <= 10:
            raise ValueError("max_provider_rejections must be an integer from 1 through 10")
        if not isinstance(max_pre_dispatch_elapsed_seconds, (int, float)) or not 30 <= max_pre_dispatch_elapsed_seconds <= 3_600:
            raise ValueError("max_pre_dispatch_elapsed_seconds must be between 30 and 3600")
        self._max_provider_rejections = max_provider_rejections
        self._max_pre_dispatch_elapsed_seconds = float(max_pre_dispatch_elapsed_seconds)
        self._preview_dispatcher: RavenJobDispatcher | None = None

    def _retrieval_limiter(self) -> anyio.CapacityLimiter | None:
        return None if self._thread_limiters is None else self._thread_limiters.retrieval

    def _raven_limiter(self) -> anyio.CapacityLimiter | None:
        return None if self._thread_limiters is None else self._thread_limiters.raven

    def _record_trace_retrieval_query(self, job: Any, library_context: Any) -> None:
        """Hand the search query this job used to the trace sink (M8.1).

        One in-memory store under a lock: it cannot block generation, and any
        failure is swallowed because a lost trace detail is acceptable.
        """

        try:
            recorder = getattr(self._trace_sink, "record_retrieval_query", None)
            if callable(recorder):
                recorder(
                    job.id,
                    search_query=getattr(library_context, "query", None),
                    query_rewrite_status=getattr(library_context, "query_rewrite_status", None),
                )
        except Exception:
            pass
        # Tracing coverage (2026-11-01): the search candidates before and
        # after rerank, a read-only projection the retrieval already built.
        try:
            candidates = getattr(getattr(library_context, "decision", None), "trace_facts", None)
            recorder = getattr(self._trace_sink, "record_retrieval_candidates", None)
            if candidates is not None and callable(recorder):
                recorder(job.id, candidates)
        except Exception:
            pass

    def _record_trace_request_entry(self, job: Any, source: Any) -> None:
        """Hand the student's message creation time to the trace sink.

        The time comes from the source this handler just proved (Raven's
        message ``creation``, or the mobile ask time); nothing is read for it.
        One in-memory store; a failure is swallowed.
        """

        try:
            recorder = getattr(self._trace_sink, "record_request_entry", None)
            if callable(recorder):
                recorder(job.id, message_created_at=getattr(source, "message_created_at", None))
        except Exception:
            pass

    def attach_preview_dispatcher(self, dispatcher: "RavenJobDispatcher") -> None:
        """Attach bounded preview publication to an explicitly native worker.

        The handler remains useful in isolated tests without Redis.  Runtime
        composition attaches exactly its owning dispatcher, whose coalescer
        keeps token callbacks off the Gateway critical path.
        """

        if self._preview_dispatcher is not None and self._preview_dispatcher is not dispatcher:
            raise ValueError("native preview handler is already attached")
        self._preview_dispatcher = dispatcher

    async def _wait_for_model(
        self, job: Any, failure_kind: ModelWaitFailureKind, *, generation_started: bool = False,
    ) -> bool:
        """Hand a cold or busy model upstream to the owning dispatcher.

        The dispatcher owns the queue deadline and the readiness probe; a
        handler with no dispatcher attached (isolated tests) never waits.
        """

        if self._preview_dispatcher is None:
            return False
        return await self._preview_dispatcher.wait_for_model(
            job, failure_kind=failure_kind, generation_started=generation_started,
        )

    def _preview(
        self,
        job: Any,
        event_type: str,
        *,
        text: str | None = None,
        state: str | None = None,
        answer_outcome: str | None = None,
        finish_reason: str | None = None,
        fallback_status: str | None = None,
        observation_kind: str | None = None,
    ) -> None:
        if self._preview_dispatcher is not None:
            self._preview_dispatcher._schedule_job_preview(
                job,
                event_type,
                text=text,
                state=state,
                answer_outcome=answer_outcome,
                finish_reason=finish_reason,
                fallback_status=fallback_status,
                observation_kind=observation_kind,
            )

    async def __call__(self, job: Any) -> None:
        if job.chat_id is not None:
            raise NativeRavenGenerationError("invalid native answer job")
        if job.kind == "answer":
            await self._generate_answer(job)
            return
        if job.kind in {"title", "summary"}:
            await self._generate_auxiliary(job)
            return
        raise NativeRavenGenerationError("invalid native generation job")

    async def _generate_answer(self, job: Any) -> None:
        trace_token = _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "token", lease_fence=job.lease_fence)
        # B1 (2026-11-10): an image sent with no text is accepted with empty
        # question text (only with its images), so the text must exist, not
        # be non-empty.  "Not job.question" failed such a job and stopped the
        # answer worker (found by the job-done session's api_flow run).
        if not isinstance(job.question, str) or not job.question_digest:
            raise NativeRavenGenerationError("invalid native answer job")
        from scr.integrations.raven_chat_service import (
            AnalyticsCaptureUnavailable,
            GatewaySigningUnavailable,
            ModelOutputIncompleteError,
            ModelRequestRejectedError,
        )
        from scr.stores.Orchestration.memory_store import ApprovedMemoryFact, PersistentChatMemory

        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        stage = "native_reconcile"
        stage_started = time.monotonic()
        run_id: UUID | None = None
        # Plan 2026-11-23, Part 3 (أ): the reconcile read and the deadline check, on one connection.
        async with _db_stretch(getattr(self, "_session_factory", None)):
            reconciled = await self._native_call(
                "reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence)
            if not reconciled:
                try:
                    await self._native_library_remaining_or_fail(job)
                    deadline_exhausted = False
                except NativeLibraryDeadlineExceeded:
                    deadline_exhausted = True
        if reconciled:
            _stage_timing(job.id, stage, stage_started, outcome="reconciled")
            return
        # Establish the durable local-query wall before history or image work.
        # Later checkpoints fence any long local operation before it can reach
        # the model boundary.  The claim checked the same deadline a moment
        # ago, but under a burst the window between the two closes (cold run
        # 2026-11-10): handled here like every later checkpoint, never raised
        # to the claim loop, whose task group would end the whole dispatcher.
        if deadline_exhausted:
            _stage_timing(job.id, stage, stage_started, outcome="deadline_exhausted")
            self._preview(job, "failed", state="failed")
            return
        # B9 (release 2026-11-08): a question that waits for a file of its own
        # message batch is held right here, before the channel lease: requeued
        # (``file_staging``, the same 480 s queue deadline) while a file is
        # indexing, failed (``file_staging_failed``) when one was refused, and
        # continued with its fenced, widened selection once all are ready.
        # Nothing above this line may assume the selection is final.
        question_file_count = _question_file_count(job)
        job = await self._await_pending_files(job)
        if job is None:
            return
        lease = await self._acquire_channel_lease(
            job,
            lease_seconds=self._chat._settings.request_timeout_seconds + 10
            # v10 runs the bounded plan call first under the same channel lease.
            + (self._prompt_settings.plan_timeout_seconds if self._prompt_settings.plans_questions else 0)
            # Plan C1: the bounded turn analysis runs under the same lease.
            + (self._turn_analysis.timeout_seconds if self._turn_analysis.enabled else 0),
        )
        if lease is _LEASE_STORE_DOWN:
            return
        if lease is None:
            await self._reschedule_pre_dispatch(
                job,
                delay_seconds=1,
                failure_kind="channel_busy",
            )
            return
        generation_started = False
        delta_buffer: _PreviewDeltaBuffer | None = None
        try:
            stage = "native_history"
            stage_started = time.monotonic()
            sources = await anyio.to_thread.run_sync(
                partial(
                    self._history.history_through_source,
                    access=access,
                    channel_id=job.channel_id,
                    message_id=job.question_message_id,
                    limit=self._chat._settings.history_limit,
                    expected_final_role="user",
                ),
                limiter=self._raven_limiter(),
            )
            source = self._validate_native_history(
                sources,
                access=access,
                job=job,
                expected_message_id=job.question_message_id,
                expected_role="user",
                expected_content=job.question,
                expected_digest=job.question_digest,
                expected_source_revision=getattr(job, "source_revision", 0),
            )
            self._record_trace_request_entry(job, source)
            # M13 T15: a course command, or a question whose chosen courses
            # changed, is answered here with a fixed reply -- before memory,
            # retrieval or any model call -- once the source is re-proven.
            assistant_turn = await self._assistant_turn(job=job, access=access, source=source)
            if assistant_turn is not None:
                await self._persist_assistant_turn(job=job, access=access, lease=lease, turn=assistant_turn, trace_token=trace_token)
                return
            # Plan 2026-11-23, Part 3 (أ): ledger and memory reads only, on one connection.
            async with self._db_stretch():
                superseded_reply_ids = await self._superseded_native_reply_message_ids(
                    access=access,
                    job=job,
                ) | await self._history_excluded_message_ids(access=access, job=job)
                if superseded_reply_ids:
                    # Keep the current source intact and preserve old Raven rows
                    # for history/reload.  Only exclude replies known to belong to
                    # older revisions of this exact edited source from this new
                    # model prompt.
                    sources = tuple(
                        item
                        for item in sources
                        if item is source or item.message_id not in superseded_reply_ids
                    )
                # E25: the whole fetched page, before any epoch narrowing.
                summary_probe_page = sources
                selection_json_for_history = getattr(job, "rag_library_selection_json", None)
                unnarrowed_count = len(sources)
                if selection_json_for_history is not None:
                    epoch_ids = await self._native_selection_epoch_message_ids(access=access, job=job)
                    if epoch_ids is not None:
                        # The current source is accepted in this same durable job;
                        # retain it even if a compatibility store has not exposed
                        # the just-inserted row to this read path yet.
                        sources = _native_history_for_selection_epoch(
                            sources, current_source=source, epoch_message_ids=epoch_ids,
                        )
                    else:
                        # v2 must never inherit Raven display history when the
                        # durable association query is unavailable. Older v1 test
                        # adapters retain their established compatibility path.
                        snapshot = NativeLibrarySelection.from_canonical_json(selection_json_for_history)
                        if snapshot.course_selections:
                            sources = (source,)
                # 2026-11-05: turns of an earlier selection epoch were left out of
                # this prompt; a summary written over them belongs to them too.
                history_narrowed_by_epoch = len(sources) < unnarrowed_count
                _stage_timing(job.id, stage, stage_started)
                stage = "native_memory_load"
                stage_started = time.monotonic()
                memory = await anyio.to_thread.run_sync(
                    partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
                )
            memory = await self._invalidate_derived_summary_for_revised_source(
                access=access,
                job=job,
                source=source,
                memory=memory,
                lease=lease,
            )
            _stage_timing(job.id, stage, stage_started)
            stage = "native_memory_assemble"
            stage_started = time.monotonic()
            summary = memory.summary
            history = sources[:-1]
            # Every earlier turn of the conversation, before any summary trims the history.
            earlier_turn_count = len(history)
            if summary is not None:
                if memory.summary_watermark_message_id is None:
                    raise NativeRavenSourceStale("native summary has no verified watermark")
                watermark = await self._resolve_native_watermark(
                    access=access,
                    channel_id=job.channel_id,
                    message_id=memory.summary_watermark_message_id,
                    source=source,
                )
                watermark_index = next((index for index, item in enumerate(history) if item.message_id == watermark.message_id), None)
                if watermark_index is not None:
                    history = _native_recent_history_after_summary_watermark(
                        history,
                        watermark_index=watermark_index,
                        recent_limit=NATIVE_SUMMARY_RECENT_HISTORY_MESSAGES,
                    )
                elif history and watermark.message_created_at < history[0].message_created_at:
                    # The verified watermark predates this bounded page, so
                    # every returned row is newer and remains prompt context.
                    pass
                elif history_narrowed_by_epoch:
                    # Production 2026-11-05 (mobile, a lesson question right
                    # after a whole-course one): the new selection epoch left
                    # out the turns the summary covers, so the summary is left
                    # out with them instead of failing the question as stale.
                    summary = None
                else:
                    raise NativeRavenSourceStale("native summary watermark is not in verified history")
            # M13 T20: a reply's «📚 المصادر» block never returns to the model.
            history = _without_cited_sources_blocks(history, self._answer_quality)
            persistent = PersistentChatMemory(
                summary=summary,
                # The final trusted user source becomes ``question`` below;
                # including it in recent history would duplicate it.
                recent_messages=tuple(ChatMessage(role=item.role, content=item.content) for item in history),
                approved_facts=tuple(ApprovedMemoryFact(id=str(item.id), kind=item.kind, content=item.content) for item in memory.facts),
                question=source.content,
            )
            native_memory_result = None
            if self._native_memory is not None:
                await lease.assert_held()
                native_memory_result = await anyio.to_thread.run_sync(partial(
                    self._native_memory.assemble, access=access, site=job.site, channel_id=job.channel_id,
                    selection_epoch=getattr(job, "rag_library_selection_version", None) or 0,
                    sources=(*history, source), summary=summary,
                    summary_version=getattr(memory, "summary_version", 0) or 0,
                    summary_watermark=memory.summary_watermark_message_id if summary is not None else None,
                    system_byte_budget=_native_memory_policy_byte_budget(
                        getattr(job, "rag_library_selection_json", None)),
                ))
                assembled = native_memory_result.assembled
            else:
                assembled = self._chat._memory.assemble_with_metadata(access=access, persistent=persistent)
            _stage_timing(job.id, stage, stage_started)
            # Plan C1 (2026-11-05): what kind of message this is decides the
            # route, read by the model from the message and the last turns
            # with the structural facts the code knows -- never a word list.
            turn_facts = _turn_facts(
                getattr(job, "rag_library_selection_json", None), files_attached=question_file_count,
            )
            # A cold model would only time the analysis out: the turn waits in
            # the durable queue first, as it would before its answer call.
            defer_for_cold_model = getattr(self._preview_dispatcher, "_defer_for_cold_model", None)
            if (
                _turn_calls_need_ready_model(self._turn_analysis, self._chat._llm, turn_facts)
                and defer_for_cold_model is not None
                and await defer_for_cold_model(job)
            ):
                return
            turn_outcome = await self._analyze_turn(
                job=job, access=access, source=source, history=history, facts=turn_facts,
            )
            turn_route = _turn_route(
                turn_outcome.analysis, turn_facts, earlier_turns=earlier_turn_count,
                follow_up_needs_history=self._turn_analysis.follow_up_needs_history,
            )
            # 2026-11-10: whether a text message points to an image or file of the
            # student's own -- the turn analysis's flag, or the separate yes/no
            # question scored by its logprobs (the flag alone caught 40%).
            attachment_referenced = await self._attachment_referenced(
                job=job, access=access, source=source, facts=turn_facts,
                turn_outcome=turn_outcome, turn_route=turn_route,
            )
            library_context = None
            model_messages = assembled.messages
            prompt_version = ASSISTANT_TURN_PROMPT_VERSION
            structured_answer_enabled = False
            structured_response_format: dict[str, object] | None = None
            # True only when retrieval found no context for a text question and
            # the v5 general-knowledge prompt is the one sent (M5.3).
            used_general_prompt = False
            # v10 (plan P3): the sourced text prompt whose answer runs through
            # the ``plan -> answer -> check`` graph; ``None`` for every other turn.
            v10_prompt = None
            selection_json = getattr(job, "rag_library_selection_json", None)
            selected_image = None
            selected_images: tuple[Any, ...] = ()
            if turn_route in ("social", "clarify"):
                # Nothing to search: a remark, or a message to ask back about.
                selection_json = None
            # Plan 2026-11-08 A7 (G7b): "what does the whole course cover" is
            # answered from the chosen courses' chapter and lesson titles, not
            # from a few searched passages; no outline falls back to the search.
            course_outlines: tuple[Any, ...] = ()
            if (
                selection_json is not None and turn_route == "answer" and turn_facts.images_attached == 0
                and turn_outcome.analysis is not None and turn_outcome.analysis.question_scope == "whole_course"
            ):
                course_outlines = await self._course_outlines(job=job, selection_json=selection_json)
                if course_outlines:
                    selection_json = None
            # Plan 2026-11-08 A8 (off by default): an Arabic study question is
            # drafted in English (never streamed), then translated.
            pivot_planned = _pivot_planned(
                self._answer_pivot, question=source.content, turn_route=turn_route,
                images_attached=turn_facts.images_attached, outline=bool(course_outlines),
                v10=self._prompt_settings.plans_questions, remaining=_native_library_remaining_seconds(job),
            )
            if selection_json is not None:
                try:
                    selection = NativeLibrarySelection.from_canonical_json(selection_json)
                except ValueError as error:
                    # This is a persisted, supposedly canonical snapshot.  A
                    # malformed value is an invariant failure, never a reason
                    # to keep requeueing the same immutable selection.
                    raise LibraryRetrievalUnavailable("native library selection is invalid") from error
                image_references = tuple(selection.images)
                image_reference = image_references[0] if image_references else None
                # v4 (2026-11-03): an image question answers in free text like
                # every other answer; the v3 JSON contract is no longer sent.
                structured_answer_enabled = False
                if image_references and (
                    self._image_resolver is None
                    or any(
                        reference.source_message_id != source.message_id
                        or reference.source_revision != source.source_revision
                        for reference in image_references
                    )
                ):
                    raise LibraryRetrievalUnavailable("native image binding is unavailable")
                if self._library_context_assembler is None:
                    raise LibraryRetrievalUnavailable("library retrieval is not composed")
                # Selected work proves current authority/availability before readiness.
                # An empty text selection is answered from general knowledge, so it
                # waits for a cold model like any other answer.
                # An image question reads no material (student-modes plan
                # 2026-11-09), so there is nothing to prove before readiness.
                available = True if (self._preview_dispatcher is None or image_references) else await anyio.to_thread.run_sync(partial(
                    self._library_context_assembler.preflight,
                    owner_user_id=job.owner_user_id, site=job.site, channel_id=job.channel_id,
                    selection_json=selection_json,
                    selection_digest=getattr(job, "rag_library_selection_digest", None),
                    selection_version=getattr(job, "rag_library_selection_version", None)))
                if image_references and self._preview_dispatcher is not None:
                    # Re-prove every image's metadata before a cold wait can wake
                    # a model.  Bytes remain deferred until the pre-model read below.
                    for reference in image_references:
                        current_image = await anyio.to_thread.run_sync(partial(
                            self._image_resolver.resolve_image_reference,
                            access=access, channel_id=job.channel_id,
                            question_message_id=source.message_id,
                            question_source_revision=source.source_revision,
                            attachment_id=reference.attachment_id), limiter=self._raven_limiter())
                        if current_image != reference:
                            raise NativeRavenSourceStale("native image source changed")
                if ((available or image_reference is None) and self._preview_dispatcher is not None
                        and await self._preview_dispatcher._defer_for_cold_model(job)):
                    return
                # v5 (2026-11-03): an image question is read on its own unless
                # ``RAVEN_IMAGE_QUESTION_HISTORY_ENABLED``; an earlier answer
                # about another image was otherwise copied word for word.
                image_memory = native_memory_result if (
                    image_reference is None or self._prompt_settings.image_history
                ) else None
                prior_messages = (
                    () if image_reference is not None and image_memory is None
                    else native_memory_result.prior_messages if native_memory_result is not None
                    else tuple((item.role, item.content) for item in history)
                )
                additional_instruction = _native_library_additional_instruction(
                    has_image=image_reference is not None
                )
                if not self._prompt_settings.plans_questions and image_reference is None:
                    # v9 keeps the presentation rules appended; the v10 system
                    # prompt already holds them, and an image question's
                    # system is replaced below (v5).
                    additional_instruction = (additional_instruction or "") + "\n" + STYLE_INSTRUCTION
                if image_memory is not None:
                    additional_instruction = (additional_instruction or "") + "\n\n" + native_memory_result.additional_system_instruction
                if image_references:
                    # Student-modes plan 2026-11-09 (owner): an image goes to
                    # MedMO exactly as its model card shows -- the images, then
                    # the student's text, in one user message; no system prompt,
                    # no search, no material and no memory.  The call is sampled
                    # with ``image_sampling`` (the card's 0.7 / 0.8 / 20).
                    await self._native_library_remaining_or_fail(job)
                    selected_images = tuple([
                        await anyio.to_thread.run_sync(
                            partial(
                                self._image_resolver.read_verified_image,
                                access=access, channel_id=job.channel_id, reference=reference,
                            ),
                            limiter=self._raven_limiter(),
                        )
                        for reference in image_references
                    ])
                    selected_image = selected_images[0]
                    model_messages = [ChatMessage(
                        role="user", content=_image_question_text(source.content, self._chat._settings),
                        images=selected_images,
                    )]
                    prompt_version = NATIVE_IMAGE_DIRECT_PROMPT_VERSION
                    _validate_native_image_prompt_budget(
                        model_messages,
                        serving_context_tokens=getattr(
                            self._library_context_assembler, "_serving_context_tokens", SERVING_CONTEXT_TOKENS,
                        ),
                        answer_tokens=max(
                            getattr(self._library_context_assembler, "_max_answer_tokens", MAX_ANSWER_TOKENS),
                            getattr(self._chat._settings, "max_new_tokens", MAX_ANSWER_TOKENS),
                        ),
                        token_counter=getattr(self._library_context_assembler, "prompt_token_counter", None),
                    )
                else:
                    try:
                        remaining = await self._native_library_remaining_or_fail(job)
                        library_context = await self._run_before_native_library_dispatch(
                            job,
                            anyio.to_thread.run_sync(
                                partial(
                                    self._library_context_assembler.prepare,
                                    owner_user_id=job.owner_user_id,
                                    site=job.site,
                                    channel_id=job.channel_id,
                                    selection_json=selection_json,
                                    selection_digest=getattr(job, "rag_library_selection_digest", None),
                                    selection_version=getattr(job, "rag_library_selection_version", None),
                                    question=source.content,
                                    prior_messages=prior_messages,
                                    additional_system_instruction=additional_instruction,
                                    # Plan C1: the analysis, not a phrase list, says
                                    # whether the search also names the last topic.
                                    follow_up=turn_outcome.turn_type == "follow_up",
                                    # Plan 2026-11-08 A7: the English query and the
                                    # sub-questions, only when their settings use them.
                                    **_turn_search_arguments(
                                        turn_outcome.analysis, self._turn_search, self._turn_analysis,
                                    ),
                                    **({"answer_language": "en"} if pivot_planned else {}),
                                    search_deadline_seconds=(
                                        min(remaining, self._library_context_assembler.search_deadline_seconds)
                                        if remaining is not None else None
                                    ),
                                ),
                                limiter=self._retrieval_limiter(),
                            ),
                        )
                    except ValueError as error:
                        # Context contracts (canonical selection, policy, and
                        # provenance) are deterministic.  Preserve their
                        # fail-closed behavior instead of treating them as a
                        # temporary provider outage.
                        raise LibraryRetrievalUnavailable("native library context is invalid") from error
                    self._record_trace_retrieval_query(job, library_context)
                    if image_reference is not None and (available or library_context.general_prompt is not None):
                        # Resolve library authority first, then re-read the image
                        # immediately before the model boundary.  The bridge
                        # re-proves same owner/thread/batch and byte digest.
                        selected_images = tuple([
                            await anyio.to_thread.run_sync(
                                partial(
                                    self._image_resolver.read_verified_image,
                                    access=access, channel_id=job.channel_id, reference=reference,
                                ),
                                limiter=self._raven_limiter(),
                            )
                            for reference in image_references
                        ])
                        selected_image = selected_images[0]
                    # Student-modes plan 2026-11-09 (owner): a question the chosen
                    # material does not answer -- about that material or not, and an
                    # unresolved reference too -- is answered by the model whenever a
                    # general prompt exists (it opens with one sentence saying the
                    # material does not cover it); only a library with no general
                    # prompt at all keeps the service's no-context text.
                    if (
                        library_context.no_context_answer is not None
                        and selected_image is None
                        and library_context.general_prompt is None
                        and (not available or getattr(library_context, "terminal_outcome", "no_context") == "clarification")
                    ):
                        await self._native_library_remaining_or_fail(job)
                        await lease.assert_held()
                        stage = "native_persist"
                        stage_started = time.monotonic()
                        no_context_text = library_context.no_context_answer
                        answer_decision = _native_answer_decision(
                            outcome=getattr(library_context, "terminal_outcome", "no_context"),
                            prompt_version=SOURCE_GROUNDED_PROMPT_VERSION,
                            library_context=library_context, citation_valid_count=0, citation_unknown_count=0,
                            finish_reason=None,
                        )
                        # Capture the generation choice before persistence can become
                        # visible to delivery; this is not proof of a durable commit.
                        _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "no_answer", token=trace_token, reason="clarification")
                        await self._native_call(
                            "persist_native_no_context_answer_if_fenced",
                            job_id=job.id,
                            lease_fence=job.lease_fence,
                            access=access,
                            content=no_context_text,
                            answer_decision=answer_decision,
                        )
                        _stage_timing(job.id, stage, stage_started, outcome=answer_decision.outcome)
                        self._preview(
                            job,
                            "generation_finished",
                            text=no_context_text,
                            state="answered",
                            answer_outcome=answer_decision.outcome,
                            finish_reason=answer_decision.finish_reason,
                            fallback_status=answer_decision.fallback_status,
                        )
                        return
                    if library_context.no_context_answer is not None and selected_image is not None:
                        # Image education uses the base v1 schema and no PDF citations.
                        # The historical observation v2 contract remains replayable.
                        visual_only_instruction = image_prompts.EDUCATIONAL_FREE
                        model_messages = [
                            ChatMessage(role="system", content=visual_only_instruction),
                        ]
                        if image_memory is not None:
                            model_messages.append(ChatMessage(role="system", content=image_memory.additional_system_instruction))
                            model_messages.extend(ChatMessage(role=role, content=content)
                                for role, content in image_memory.prior_messages)
                        prompt_version = NATIVE_IMAGE_FREE_EDUCATIONAL_PROMPT_VERSION
                    elif library_context.no_context_answer is not None:
                        # No excerpt matched (M5.3, decision ق-ت): one answer call
                        # from general knowledge, with no source in the prompt, and
                        # the service declares the result outside the sources.
                        general_prompt = getattr(library_context, "general_prompt", None)
                        if general_prompt is None:
                            raise LibraryRetrievalUnavailable("library retrieval returned no prompt")
                        model_messages = [ChatMessage(role=role, content=content) for role, content in general_prompt.messages]
                        prompt_version = getattr(general_prompt, "prompt_version", SOURCE_GROUNDED_PROMPT_VERSION)
                        used_general_prompt = True
                    elif library_context.prompt is not None:
                        model_messages = [ChatMessage(role=role, content=content) for role, content in library_context.prompt.messages]
                        prompt_version = getattr(library_context.prompt, "prompt_version", SOURCE_GROUNDED_PROMPT_VERSION)
                    else:
                        raise LibraryRetrievalUnavailable("library retrieval returned no prompt")
                    if selected_image is not None:
                        if library_context.prompt is not None:
                            prompt_version = NATIVE_IMAGE_FREE_MIXED_PROMPT_VERSION
                        if library_context.prompt is None:
                            # The visual-only branch has no selected text source.
                            model_messages.append(ChatMessage(role="user", content=source.content, images=selected_images))
                        else:
                            # Preserve the already-budgeted, source-grounded user
                            # message and attach the verified image to it.  A
                            # second user turn would duplicate the question and
                            # bypass the prompt budget computed by the assembler.
                            if not model_messages or model_messages[-1].role != "user":
                                raise LibraryRetrievalUnavailable("library prompt image boundary is invalid")
                            first = model_messages[0]
                            if first.role != "system":
                                raise LibraryRetrievalUnavailable("library prompt policy boundary is invalid")
                            # v5: one short English system for the image and its
                            # excerpts, not the library contract plus style rules.
                            system = image_prompts.SOURCE_FREE_SYSTEM
                            if image_memory is not None:
                                system += "\n\n" + image_memory.additional_system_instruction
                            model_messages[0] = ChatMessage(role="system", content=system)
                            final_user = model_messages[-1]
                            model_messages[-1] = ChatMessage(
                                role="user", content=final_user.content, images=selected_images
                            )
                        _validate_native_image_prompt_budget(
                            model_messages,
                            serving_context_tokens=getattr(
                                self._library_context_assembler,
                                "_serving_context_tokens",
                                SERVING_CONTEXT_TOKENS,
                            ),
                            answer_tokens=max(
                                getattr(
                                    self._library_context_assembler,
                                    "_max_answer_tokens",
                                    MAX_ANSWER_TOKENS,
                                ),
                                getattr(self._chat._settings, "max_new_tokens", MAX_ANSWER_TOKENS),
                            ),
                            token_counter=getattr(
                                self._library_context_assembler, "prompt_token_counter", None
                            ),
                        )
            if library_context is None and course_outlines:
                model_messages = _close_with_language_rule(
                    _course_outline_messages(course_outlines, question=source.content), question=source.content,
                )
                prompt_version = answer_prompts.COURSE_OUTLINE_VERSION
            elif library_context is None and turn_route in ("social", "clarify"):
                # Plan C1: a short reply to a remark, or one question back.
                route_system, prompt_version = (
                    (social_prompts.SOCIAL, social_prompts.SOCIAL_VERSION) if turn_route == "social"
                    else (social_prompts.CLARIFY, social_prompts.CLARIFY_VERSION)
                )
                # Plan 2026-11-08 A4: the reply sees the message (and, for a
                # clarification, the student's message before it), never an
                # earlier answer: "ok" copied a cut answer from it (148bf2a7).
                model_messages = _close_with_language_rule(_short_route_messages(
                    route_system, history=history, question=source.content,
                    history_mode=(
                        self._turn_analysis.social_history if turn_route == "social"
                        else self._turn_analysis.clarify_history
                    ),
                ), question=source.content)
            elif library_context is None and selected_image is None:
                if self._prompt_settings.plans_questions:
                    # v10: one English chat system prompt for a social or
                    # plain-chat turn (no "ignore the excerpts" rule to clash).
                    model_messages = [ChatMessage(role="system", content=answer_prompts.CHAT_V10), *model_messages]
                    prompt_version = answer_prompts.CHAT_V10_VERSION
                else:
                    # 2026-11-05: a full plain-chat system prompt, not the style rules alone.
                    # Plan 2026-11-08 A5 (v3): the user turn closes with the language rule.
                    model_messages = _close_with_language_rule(
                        [ChatMessage(role="system", content=style_prompts.PLAIN_SYSTEM), *model_messages],
                        question=source.content, language="en" if pivot_planned else None,
                    )
            elif (
                selected_image is None
                and library_context.prompt is not None
                and getattr(library_context.prompt, "plan_messages", None) is not None
            ):
                # v10: the question plan, the answer and the answer check run
                # as one graph at the model call below.  A failed, invalid or
                # slow plan never fails the student: the answer goes on with
                # these plan-less messages.
                v10_prompt = library_context.prompt
            missing_attachment = (
                selected_image is None and turn_route == "answer"
                and attachment_referenced and turn_facts.images_attached == 0
                # C1 (2026-11-10): a file sent with the question did arrive.
                and turn_facts.files_attached == 0
            )
            if missing_attachment:
                # Student-modes plan 2026-11-09: the fact, not a fixed reply --
                # the model says itself that nothing arrived.
                if self._prompt_settings.missing_attachment_minimal:
                    # The fact, the language rule and the question alone.
                    model_messages = _close_with_language_rule(
                        [ChatMessage(role="user", content=style_prompts.MISSING_ATTACHMENT_FACT + "\n" + source.content)],
                        question=source.content,
                    )
                else:
                    model_messages = _with_fact_before_question(
                        model_messages, fact=style_prompts.MISSING_ATTACHMENT_FACT, question=source.content,
                    )
            elif used_general_prompt and self._prompt_settings.no_match_fact and selected_image is None:
                # L14 (owner 2026-11-10): a chosen material with no matching
                # excerpt -- the fact before the question; the model writes it.
                model_messages = _with_fact_before_question(
                    model_messages, fact=style_prompts.MATERIAL_NO_MATCH_FACT, question=source.content,
                )
            invocation = ModelInvocation(
                run_id=uuid4(),
                chat_id=None,
                native_ref=RavenMessageRef(
                    owner_user_id=source.owner_user_id,
                    site=source.site,
                    channel_id=source.conversation_channel_id,
                    message_id=source.message_id,
                ),
                native_source_revision=source.source_revision,
                kind="answer",
                configured_model=self._chat._settings.medmo_model,
                owner=access,
                logical_request_id=str(job.id),
                prompt_version=prompt_version,
                verification_token=trace_token,
                prompt_context=_trace_prompt_context(trace_token, library_context),
                # The telemetry snapshot never records the image bytes, data
                # URI, Frappe handle, or attachment ID.  It retains only the
                # fixed safe metadata needed to prove a verified image crossed
                # the model boundary.
                input_attachment=(
                    InputAttachmentSnapshot(
                        content_type=selected_image.reference.media_type,
                        name="verified-native-image",
                        byte_count=sum(image.reference.byte_size for image in selected_images),
                    )
                    if selected_image is not None
                    else None
                ),
            )
            run_id = invocation.run_id
            _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "plan", token=trace_token, run_id=run_id)
            await self._native_library_remaining_or_fail(
                job, minimum_seconds=getattr(self, "_generation_min_remaining_seconds", 0.0),
            )
            await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
            generation_started = True
            if self._preview_dispatcher is not None and self._preview_dispatcher._stream_publisher is not None:
                self._preview(job, "started", state="generating")
                delta_buffer = _PreviewDeltaBuffer(self._preview_dispatcher, job)
                delta_buffer.start()
            started = time.monotonic()
            stage = "native_model_call"
            stage_started = started
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="started")
            callback = (
                delta_buffer.push
                if delta_buffer is not None
                else partial(self._on_delta, job)
                if self._on_delta is not None
                else None
            )
            if (
                selected_image is not None or (library_context is not None and library_context.prompt is not None)
                or pivot_planned
            ):
                # Image sections and cited claims are not safe to show until the terminal literal
                # evidence gate has run. Status events remain available.  An
                # English draft (A8) is never shown: its translation is.
                callback = None
            first_delta_observed = False
            structured_stream_decoder = StructuredAnswerTextStreamDecoder() if structured_answer_enabled else None

            async def timed_delta(text: str) -> None:
                nonlocal first_delta_observed
                if not first_delta_observed:
                    first_delta_observed = True
                    _stage_timing(job.id, "native_first_delta", stage_started, run_id=run_id, outcome="observed")
                visible = (
                    structured_stream_decoder.feed(text)
                    if structured_stream_decoder is not None
                    else (text,)
                )
                if callback is not None:
                    for fragment in visible:
                        if fragment:
                            await callback(without_emoji(fragment))

            generation_arguments: dict[str, Any] = {
                "user_id": access.user_id,
                "chat_id": None,
                "messages": model_messages,
                "invocation": invocation,
                "on_delta": timed_delta if callback is not None else None,
            }
            if structured_response_format is not None:
                generation_arguments["response_format"] = structured_response_format
            answer_min_tokens = _study_answer_min_tokens(
                configured=getattr(self._chat._settings, "answer_min_tokens", 0),
                turn_route=turn_route, turn_type=turn_outcome.turn_type,
                has_image=selected_image is not None, structured=structured_response_format is not None,
                missing_attachment=missing_attachment,
            )
            if selected_image is not None and prompt_version == NATIVE_IMAGE_DIRECT_PROMPT_VERSION:
                # No floor by default (owner 2026-11-16: the model's own
                # recommended decoding); ``RAVEN_IMAGE_MIN_TOKENS`` sets one.
                image_floor = int(getattr(self._chat._settings, "image_min_tokens", 0) or 0)
                answer_min_tokens = image_floor if image_floor > 0 else None
            if answer_min_tokens is not None:
                # The regeneration and the v10 answer reuse these arguments,
                # so they inherit it; the analysis/plan/summary calls never do.
                generation_arguments["min_tokens"] = answer_min_tokens
            if v10_prompt is not None:
                outcome = await self._run_native_library_generation(
                    job,
                    self._v10_answer(
                        job=job, access=access, source=source, prompt=v10_prompt,
                        generation_arguments=generation_arguments, run_id=run_id,
                    ),
                )
            else:
                outcome = await self._run_native_library_generation(
                    job,
                    _generate_with_telemetry(self._chat._llm, **generation_arguments),
                )
            _stage_timing(job.id, stage, stage_started, run_id=run_id)
            answer, _ = _answer_fields(outcome)
            # Plan 2026-11-08 (phase 3): an answer that is empty, repetitive or
            # an echo of the question, judged as generated, is regenerated
            # once with the retry sampling profile; the student always gets
            # the better of the two.  Text answers of the normal route only.
            regeneration_reason: str | None = None
            if (
                self._answer_quality.regeneration_enabled and not structured_answer_enabled
                and selected_image is None and v10_prompt is None and turn_route == "answer"
            ):
                regenerated = await self._regenerate_degenerate_answer(
                    job=job, trace_token=trace_token, invocation=invocation, outcome=outcome, answer=answer,
                    question=source.content, generation_arguments=generation_arguments, call_started=started,
                )
                if regenerated is not None:
                    outcome, answer, invocation, regeneration_reason = regenerated
                    run_id = invocation.run_id
            # Plan 2026-11-08 A3/A4: whether the kept study answer is still one
            # the model stopped too early; such an answer never re-enters a
            # later prompt (``incomplete_answer_reply_message_ids``).
            answer_incomplete = _study_answer_incomplete(
                outcome, self._answer_quality,
                applies=not structured_answer_enabled and selected_image is None and turn_route == "answer",
            )
            # Plan 2026-11-08 A8: after the regeneration and before the loop
            # cut and the citation checks, the English draft is translated;
            # the draft is kept when the translation fails its check.
            pivot_status: str | None = None
            if pivot_planned and selected_image is None and v10_prompt is None and not structured_answer_enabled:
                answer, pivot_status = await self._pivot_answer(
                    job=job, access=access, source=source, draft=answer, trace_token=trace_token,
                )
            if not structured_answer_enabled:
                # Plan W3 (2026-11-05): a looping answer ("الجسم النقطي" twenty
                # times, finish_reason=length) is cut before its first
                # repeated sentence, before any footer or declaration is added.
                cut, looped = truncate_loop(
                    answer,
                    ngram_words=self._answer_quality.loop_ngram_words,
                    min_repeats=self._answer_quality.loop_min_repeats,
                )
                if looped and cut.strip():
                    answer = cut
                    log_metric(
                        "stage_end", stage="generation", job_id=str(job.id), outcome="success",
                        duration_ms=0, error_code="answer_loop_truncated",
                        finish_reason=getattr(outcome, "finish_reason", None) or "unknown",
                    )
                # Plan 2026-11-11 wave 4.2: settings, off until Harness² measures them.
                if self._answer_quality.merge_citation_runs:
                    answer, merged = merge_citation_runs(answer)
                    if merged:
                        log_metric("stage_end", stage="generation", job_id=str(job.id), outcome="success",
                                   duration_ms=0, error_code="answer_citation_runs_merged", count=merged)
                if self._answer_quality.trim_trailing_echo and source.content:
                    answer, trimmed = trim_trailing_echo(answer, source.content)
                    if trimmed:
                        log_metric("stage_end", stage="generation", job_id=str(job.id), outcome="success",
                                   duration_ms=0, error_code="answer_trailing_echo_trimmed")
            observation_kind: str | None = None
            response_kind: str | None = None
            literal_grounding_rejected = False
            material_section = None
            # B1: an image sent with no text answers in the configured language.
            image_language = (
                question_language(source.content) if source.content
                else getattr(self._chat._settings, "image_only_language", "ar")
            )
            if structured_answer_enabled:
                try:
                    if structured_stream_decoder is not None and callback is not None:
                        structured_stream_decoder.finish()
                    structured = parse_structured_answer(
                        answer,
                        sent_source_labels=(
                            tuple(item.label for item in library_context.prompt.sources)
                            if library_context.prompt is not None else ()
                        ),
                        image_only=(selected_image is not None and library_context.prompt is None),
                    )
                    if selected_image is not None:
                        material_section = educational_image_material_section(
                            structured, language=image_language, has_sources=library_context.prompt is not None,
                        )
                    if strip_cited_sources_block(structured.text) != structured.text:
                        # M13 T20: a copy of the server's «📚 المصادر» block
                        # closing the text.  The parser counted its ``[S#]``
                        # lines as inline markers, and the structured text is
                        # never rewritten (streamed and stored text stay
                        # byte-identical), so the output breaks the contract.
                        raise AnswerContractError("structured answer text closes with a cited-sources block")
                except AnswerContractError:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._repo_call(
                        "fail_generation_terminal", job_id=job.id, lease_fence=job.lease_fence,
                        failure_kind="invalid_structured_answer_output",
                    )
                    self._preview(job, "failed", state="failed")
                    return
                answer = structured.text
                if selected_image is not None:
                    response_kind = structured.kind
            if library_context is not None and (library_context.prompt is not None or used_general_prompt):
                # M5.3: only the service declares an answer outside the
                # sources.  The declaration returns to the model through the
                # history, so a copy it wrote (in either language, or before
                # an answer that does cite) is removed before the rule below;
                # a reply that is nothing but a copy is an empty answer.
                # M13 T20: likewise a copy of the server's «📚 المصادر» block
                # closing a free-text reply; its ``[S#]`` lines must never
                # count as citations, and the service appends its own block
                # below.  (A structured text closing with one has already
                # failed above, so this is a no-op for it.)
                answer = strip_outside_sources_declarations(strip_cited_sources_block(answer))
            if not answer.strip():
                # The provider finished and nothing usable is left: conclusive,
                # like the empty citation outputs below.  ``uncertain`` would
                # block every later question of the thread with no reply and no
                # failure notice (T17: a copied declaration did exactly that).
                if delta_buffer is not None:
                    await delta_buffer.close()
                await self._repo_call(
                    "fail_generation_terminal", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="invalid_model_answer",
                )
                self._preview(job, "failed", state="failed")
                return
            if len(answer.encode("utf-8")) > 60_000:
                if delta_buffer is not None:
                    await delta_buffer.close()
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_model_answer"
                )
                self._preview(job, "uncertain", state="uncertain")
                return
            citation_valid_count = 0
            citation_valid_labels: tuple[str, ...] = ()
            citation_unknown_count = 0
            citation_unknown_overflow = False
            if library_context is not None and library_context.prompt is not None:
                if structured_answer_enabled:
                    # Parser validation already rejects unprompted or
                    # undeclared labels, in canonical and grouped inline
                    # markers alike, and never mutates model output.
                    # Displayed = cited: a declared label counts as cited only
                    # when the delivered text also marks it inline, and the
                    # durable decision counts that same set, so the audit, the
                    # ``cited`` flags and the displayed sources never disagree.
                    # The text is never rewritten here (streamed and durable
                    # text must stay byte-identical).
                    inline_labels = frozenset(structured.inline_citation_labels)
                    displayed_cited_labels = tuple(
                        label for label in structured.citation_labels if label in inline_labels
                    )
                    citation_valid_labels = displayed_cited_labels
                    citation_valid_count = len(displayed_cited_labels)
                else:
                    # A grouped list such as ``[S1, S2]`` whose labels were all
                    # sent is rewritten to ``[S1][S2]`` in the delivered text
                    # first, so the labels counted below are exactly the
                    # markers shown.  Ranges and lists naming an unsent label
                    # stay as written and count as nothing (``S2-S4`` is also
                    # medical notation).
                    answer = normalize_citation_markers(
                        answer, sent_labels=(item.label for item in library_context.prompt.sources),
                    )
                    answer = await self._attributed_answer(job=job, answer=answer, library_context=library_context)
                    citation_validation = validate_answer_citations(answer, library_context.prompt.sources)
                    citation_valid_count = len(citation_validation.cited_labels)
                    citation_valid_labels = tuple(citation_validation.cited_labels)
                    displayed_cited_labels = citation_valid_labels
                    raw_unknown_count = len(citation_validation.unknown_labels)
                    citation_unknown_overflow = raw_unknown_count > 20
                    citation_unknown_count = min(raw_unknown_count, 20)
                    answer = strip_unknown_citations(
                        answer,
                        citation_validation,
                    )
                    # A copied declaration behind an unknown marker (``[S9]
                    # <declaration>``) opens the text only now; remove it here
                    # too, so a reply that is nothing else fails as empty
                    # citation output instead of reaching the declaration.
                    answer = strip_outside_sources_declarations(answer)
                    if not answer.strip():
                        if delta_buffer is not None:
                            await delta_buffer.close()
                        await self._repo_call(
                            "fail_generation_terminal", job_id=job.id, lease_fence=job.lease_fence,
                            failure_kind="invalid_library_citation_output",
                        )
                        self._preview(job, "failed", state="failed")
                        return
                # ``displayed_cited_labels`` was derived just above from these
                # same prompt sources and from the delivered text (free text:
                # after fully sent grouped lists were normalized and unknown
                # labels stripped; structured: the declared labels the text
                # marks inline), so it is exactly the set of labels the
                # delivered answer cites.
                if citation_valid_count:
                    grounding = validate_cited_literals(material_section if material_section is not None else answer, {
                        item.label: item.text for item in library_context.prompt.sources
                    })
                    if not grounding.supported and selected_image is None and not structured_answer_enabled:
                        # Student-modes plan 2026-11-09 (owner): the answer is
                        # never replaced by a fixed refusal.  Only the citation
                        # markers of a claim whose values its excerpts do not
                        # state are removed; the words stay, and the cited set
                        # is recounted from the delivered text.
                        answer, stripped_groups = strip_unsupported_citation_groups(answer, {
                            item.label: item.text for item in library_context.prompt.sources
                        })
                        citation_validation = validate_answer_citations(answer, library_context.prompt.sources)
                        citation_valid_labels = tuple(citation_validation.cited_labels)
                        displayed_cited_labels = citation_valid_labels
                        citation_valid_count = len(citation_valid_labels)
                        log_metric("library_audit", audit_action="literal_citation_stripped",
                            job_id=str(job.id), run_id=str(run_id), count=stripped_groups)
                    elif not grounding.supported:
                        # Remove unsupported material without borrowing question/history
                        # evidence or spending another model call. The separately
                        # validated image interpretation remains educational content.
                        literal_grounding_rejected = True
                        answer = (
                            structured.text.split(IMAGE_EDUCATIONAL_HEADINGS[image_language][1])[0].split("\n", 1)[1].strip()
                            if selected_image is not None and material_section is not None
                            else insufficient_literal_response(library_context.prompt.language)
                        )
                        displayed_cited_labels = citation_valid_labels = ()
                        citation_valid_count = 0
                    if not grounding.supported:
                        log_metric("library_audit", audit_action=grounding.reason,
                            job_id=str(job.id), run_id=str(run_id))
                await self._record_native_library_retrieval(
                    job=job, source=source, run_id=run_id, sources=library_context.prompt.sources,
                    cited_labels=displayed_cited_labels,
                )
            elif not structured_answer_enabled and (
                used_general_prompt or (selected_image is not None and library_context is not None)
            ):
                # No source was sent (a general answer, or an image with no
                # selected material, v4), so a ``[S#]`` the model wrote anyway
                # names nothing and would show a marker with no source under it.
                answer = strip_unknown_citations(answer, validate_answer_citations(answer, ()))
                # Same as the sourced branch: a copy behind a stripped marker.
                answer = strip_outside_sources_declarations(answer)
                if not answer.strip():
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._repo_call(
                        "fail_generation_terminal", job_id=job.id, lease_fence=job.lease_fence,
                        failure_kind="invalid_library_citation_output",
                    )
                    self._preview(job, "failed", state="failed")
                    return
            # M5.3 (decision ق-ت): a library answer whose delivered text
            # displays no citation is declared outside the selected sources.
            # The rule is the server's, from M5.8's displayed citations, never
            # the model's; the fixed declaration is part of the stored and
            # delivered text.  Sentences are counted on the model's own text.
            model_text = answer
            outside_sources = (
                library_context is not None
                and (library_context.prompt is not None or used_general_prompt)
                and citation_valid_count == 0
            )
            if (
                not outside_sources
                and library_context is not None
                and library_context.prompt is not None
                and citation_valid_count > 0
            ):
                # M13 T20 (decision ق-G): the server appends «📚 المصادر» with
                # one line per *displayed* cited label (M5.8), book, lesson and
                # page or slide from the source metadata -- the model never
                # writes a page number.  Part of the stored and delivered text;
                # stripped again before it can be history.
                display_answer = canonicalize_validated_citation_markers(
                    answer, cited_labels=displayed_cited_labels,
                ) if structured_answer_enabled else answer
                answer = apply_cited_sources_block(
                    display_answer, sources=library_context.prompt.sources, cited_labels=displayed_cited_labels,
                    exact_pages=self._answer_quality.citation_exact_page,
                )
                if len(answer.encode("utf-8")) > 60_000:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._repo_call(
                        "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                        failure_kind="invalid_model_answer",
                    )
                    self._preview(job, "uncertain", state="uncertain")
                    return
            if (outside_sources and not literal_grounding_rejected) or selected_image is not None:
                if citation_valid_count == 0:
                    answer = apply_cited_sources_block(answer, sources=(), cited_labels=())
                if observation_kind is not None:
                    raise NativeRavenGenerationError("outside-sources answer cannot be a visual observation")
                if selected_image is not None and prompt_version != NATIVE_IMAGE_DIRECT_PROMPT_VERSION:
                    # The image interpretation is always outside PDF evidence,
                    # even when a separate material section is grounded.
                    answer = IMAGE_EDUCATIONAL_DECLARATIONS[image_language] + "\n\n" + answer
                else:
                    # Student-modes plan 2026-11-09 (owner): no fixed line is
                    # added.  When nothing in the chosen material matched, the
                    # model itself opens with one short sentence saying so (the
                    # general prompt, ``prompts/outside.py``); a copy of an old
                    # fixed declaration the model echoed is removed.
                    answer = strip_outside_sources_declarations(answer)
                    if used_general_prompt and self._prompt_settings.no_match_lead_line:
                        # Owner decision 2026-11-19: a chosen material with no
                        # matching excerpt opens with one fixed line (the model
                        # alone wrote it in 3 of 27 measured cases).
                        answer = MATERIAL_NO_MATCH_LEADS[
                            "ar" if question_language(source.content) == "ar" else "en"
                        ] + "\n\n" + answer
                if len(answer.encode("utf-8")) > 60_000:
                    if delta_buffer is not None:
                        await delta_buffer.close()
                    await self._repo_call(
                        "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                        failure_kind="invalid_model_answer",
                    )
                    self._preview(job, "uncertain", state="uncertain")
                    return
            answer = without_emoji(answer).rstrip()
            if library_context is None:
                answer = strip_unknown_citations(answer, validate_answer_citations(answer, ()))
            # Student-modes plan 2026-11-09 (owner): an answer with no cited
            # source carries no fixed footer at all -- with no material it is
            # simply the model's answer.
            if delta_buffer is not None:
                # No late unvalidated delta may arrive after the corrected
                # terminal answer snapshot below.
                await delta_buffer.close()
            # Plan 2026-11-08 A6: score the cited sentences against their
            # sources -- recorded only, never a change to the answer.
            citation_support = await self._citation_support_record(
                job=job, answer=model_text, library_context=library_context,
                cited_labels=citation_valid_labels, citation_valid_count=citation_valid_count,
            )
            await lease.assert_held()
            stage = "native_persist"
            stage_started = time.monotonic()
            answer_decision = _native_answer_decision(
                outcome="outside_sources" if outside_sources else "model",
                prompt_version=prompt_version, library_context=library_context,
                citation_valid_count=citation_valid_count,
                citation_unknown_count=citation_unknown_count,
                citation_unknown_overflow=citation_unknown_overflow,
                citation_valid_labels=citation_valid_labels,
                answer_text=model_text,
                finish_reason=_native_finish_reason(getattr(outcome, "finish_reason", None)),
                observation_kind=observation_kind, response_kind=response_kind,
                service_grounding_outcome="material_rejected" if selected_image is not None and literal_grounding_rejected else None,
                regeneration_reason=regeneration_reason,
                answer_incomplete=answer_incomplete,
                citation_support=citation_support,
                pivot_status=pivot_status,
            )
            if getattr(self, "_summary_precheck", False):
                answer_decision = _dataclass_replace(answer_decision, summary_due=_summary_may_be_due(
                    summary_probe_page, answer=answer, source_revision=getattr(job, "source_revision", 0),
                    memory_token_budget=self._chat._settings.memory_token_budget,
                    history_limit=self._chat._settings.history_limit,
                ))
            # Delivery can observe persistence before this coroutine resumes.
            # Bind the chosen generation now; durable/readback gates stay separate.
            _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "bind", token=trace_token, run_id=run_id)
            await self._native_call(
                "persist_native_answer_if_fenced",
                job_id=job.id,
                lease_fence=job.lease_fence,
                access=access,
                content=answer,
                answer_reason="model",
                answer_decision=answer_decision,
            )
            _stage_timing(job.id, stage, stage_started, run_id=run_id)
            if delta_buffer is not None:
                await delta_buffer.close()
            self._preview(
                job,
                "generation_finished",
                text=answer,
                state="answered",
                answer_outcome=answer_decision.outcome,
                finish_reason=answer_decision.finish_reason,
                fallback_status=answer_decision.fallback_status,
                observation_kind=answer_decision.observation_kind,
            )
            if assembled.used_fact_ids and library_context is None:
                await anyio.to_thread.run_sync(
                    partial(self._touch_native_facts, access=access, fact_ids=assembled.used_fact_ids)
                )
        except NativeLibraryDeadlineExceeded:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="deadline_exhausted")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                # The single provider request may have started; its terminal
                # state is intentionally uncertain and never auto-retried.
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_library_e2e_deadline_after_dispatch",
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                self._preview(job, "failed", state="failed")
        except GatewayAdmissionRejected as rejection:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            # The gateway proved the generation never reached the model
            # (``429``/``503`` marked ``not-dispatched``), so waiting for the
            # model is safe.  An unmarked failure never comes here.
            waited = await self._wait_for_model(
                job, _model_wait_kind_for_admission_rejection(rejection), generation_started=generation_started,
            )
            if not waited:
                exhausted = await self._reschedule_known_rejection(
                    job,
                    delay_seconds=1,
                    failure_kind="gateway_admission_rejected",
                    counts_as_provider_rejection=True,
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except GatewaySigningUnavailable:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            # The client records this class only before it enters the HTTP
            # stream.  Reuse the fenced, bounded pre-dispatch budget; generic
            # analytics failures remain quarantined below.
            exhausted = await self._reschedule_known_rejection(
                job,
                delay_seconds=1,
                failure_kind="gateway_signing_unavailable",
                counts_as_provider_rejection=False,
            )
            if not exhausted:
                self._preview(job, "snapshot", state="pending")
        except AnalyticsCaptureUnavailable:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                # Analytics can also fail while recording selected provenance
                # after a real provider return.  That outcome is post-dispatch
                # and must never requeue a second paid generation.
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="analytics_unavailable",
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_known_rejection(
                    job,
                    delay_seconds=1,
                    failure_kind="analytics_unavailable",
                    counts_as_provider_rejection=False,
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except AnswerContractError:
            # A decoder may reject provisional JSON during streaming, before
            # the terminal parser. This known contract failure is not an
            # uncertain transport outcome and must never trigger repair.
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            await self._repo_call(
                "fail_generation_terminal", job_id=job.id, lease_fence=job.lease_fence,
                failure_kind="invalid_structured_answer_output",
            )
            self._preview(job, "failed", state="failed")
        except ModelOutputIncompleteError:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            await self._repo_call(
                "fail_generation_terminal",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind="incomplete_provider_output",
            )
            self._preview(job, "failed", state="failed")
        except ModelRequestRejectedError:
            # The model service refused this exact request (for example a
            # prompt longer than its window).  The same request would be
            # refused again, so the job fails now with the student's normal
            # failure notice: no wait, no retry, no uncertain state.
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            await self._repo_call(
                "fail_generation_terminal",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind="provider_request_rejected",
            )
            self._preview(job, "failed", state="failed")
        except RavenNativeSourceUnavailable as error:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=error.retry_after_seconds,
                    failure_kind="native_history_unavailable",
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except (NativeRavenSourceStale, RavenNativeSourceDenied) as error:
            # Plan W5 (2026-11-05): the reason was recorded nowhere, so a
            # stale image question on production could not be explained.  The
            # message is a fixed, data-free sentence from this module.
            log_metric(
                "stage_failure", stage="job_generation", job_phase=stage if stage in _METRIC_JOB_PHASES else None,
                job_id=str(job.id), outcome="failure", error_class=type(error).__name__,
                error_code=_stale_reason_code(error),
            )
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            await self._purge_native_checkpoint(job=job, access=access, lease=lease)
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_source_stale"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence, failure_kind="native_source_stale"
                )
                self._preview(job, "failed", state="stale")
        except LibraryAccessDenied:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            await self._purge_native_checkpoint(job=job, access=access, lease=lease)
            if delta_buffer is not None:
                await delta_buffer.close()
            # Access validation precedes provider work. Retrying would silently
            # revisit a student-selected scope after a revocation.
            if generation_started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_failure",
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_unavailable",
                )
                self._preview(job, "failed", state="failed")
        except LibrarySearchDeadlineExceeded:
            # Plan 2026-11-23, E16: a search that ran out of its own time is a
            # slow Qdrant or embedding call, not a broken invariant.  Before any
            # model call it waits for the next attempt, inside the question's
            # deadline and the no-model retry budget, instead of failing.
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_failure",
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=NATIVE_LIBRARY_TRANSIENT_RETRY_DELAY_SECONDS,
                    failure_kind="library_context_transient",
                    counts_as_provider_rejection=True,
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except LibraryConflict:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            # Fenced SQL, selection, policy, or provenance invariants are
            # deterministic for this accepted revision.  Do not retry them.
            if generation_started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_invalid",
                )
                self._preview(job, "uncertain", state="uncertain")
            elif await self._failed_at_native_deadline(job):
                # Retrieval stopped because the answer's window ended (2026-11-29:
                # 48 such jobs were labelled ``library_context_invalid``).
                self._preview(job, "failed", state="failed")
            else:
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_invalid",
                )
                self._preview(job, "failed", state="failed")
        except LibraryRetrievalUnavailable as error:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_failure",
                )
                self._preview(job, "uncertain", state="uncertain")
            elif (
                (wait_kind := _model_wait_kind_for_upstream_failure(error)) is not None
                and await self._wait_for_model(job, wait_kind)
            ):
                # The model upstream is starting or busy: the answer waits in
                # the durable queue, within its one deadline, instead of
                # failing (or fails there with the usual notice).
                pass
            elif await self._failed_at_native_deadline(job):
                self._preview(job, "failed", state="failed")
            elif _is_transient_library_transport_failure(error):
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=NATIVE_LIBRARY_TRANSIENT_RETRY_DELAY_SECONDS,
                    failure_kind="library_context_transient",
                    counts_as_provider_rejection=True,
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
            else:
                # Selection digest, policy, configuration, and returned
                # provenance failures are terminal.  Only a proven transport
                # cause may use the no-MedMo retry budget above.
                await self._repo_call(
                    "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="library_context_unavailable",
                )
                self._preview(job, "failed", state="failed")
        except NativeRavenHistoryUnavailable:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=1,
                    failure_kind="native_history_unavailable",
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        except asyncio.CancelledError:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="cancelled")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                with suppress(Exception):
                    await self._repo_call(
                        "mark_ambiguous_failure",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        failure_kind="cancelled",
                    )
                    self._preview(job, "uncertain", state="uncertain")
            raise
        except Exception as error:
            _stage_timing(job.id, stage, stage_started, run_id=run_id, outcome="failed")
            if delta_buffer is not None:
                await delta_buffer.close()
            if generation_started:
                with suppress(Exception):
                    if await self._native_call("reconcile_native_persisted_answer", job_id=job.id, lease_fence=job.lease_fence):
                        return
                await self._repo_call(
                    "mark_ambiguous_failure",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_kind=_safe_failure_kind(error),
                )
                self._preview(job, "uncertain", state="uncertain")
            else:
                exhausted = await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=1,
                    failure_kind=_safe_failure_kind(error),
                )
                if not exhausted:
                    self._preview(job, "snapshot", state="pending")
        finally:
            if delta_buffer is not None:
                with suppress(Exception):
                    await delta_buffer.close()
            try:
                await lease.release()
            except Exception as error:  # The lease expires by TTL if Redis is unavailable.
                log_metric("stage_failure", stage="lease_release", error_class=type(error).__name__)

    async def _pivot_answer(
        self, *, job: Any, access: StudentAccessContext, source: Any, draft: Any, trace_token: Any,
    ) -> tuple[Any, str | None]:
        """Translate the English draft (plan 2026-11-08 A8); ``(text, status)``, the draft when it fails."""

        if not isinstance(draft, str) or not draft.strip():
            return draft, None
        settings = self._answer_pivot
        remaining = _native_library_remaining_seconds(job)
        timeout = settings.timeout_seconds if remaining is None else min(settings.timeout_seconds, remaining)
        invocation = ModelInvocation(
            run_id=uuid4(), chat_id=None,
            native_ref=RavenMessageRef(
                owner_user_id=source.owner_user_id, site=source.site,
                channel_id=source.conversation_channel_id, message_id=source.message_id,
            ),
            native_source_revision=source.source_revision, kind="answer_plan",
            configured_model=self._chat._settings.medmo_model, owner=access, logical_request_id=str(job.id),
            prompt_version=pivot_prompts.VERSION,
        )
        started = time.monotonic()

        async def generate(*, messages: list[Any], invocation: ModelInvocation) -> Any:
            return await _generate_with_telemetry(
                self._chat._llm, user_id=access.user_id, chat_id=None,
                messages=[ChatMessage(role=role, content=content) for role, content in messages],
                invocation=invocation, max_tokens=settings.max_tokens,
            )

        outcome = await run_answer_pivot(
            generate, draft=draft, messages=pivot_messages(draft), timeout_seconds=max(timeout, 0.001),
            quality=self._answer_quality, invocation=invocation,
        )
        log_metric(
            "stage_end", stage="generation", job_id=str(job.id), outcome="success",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)), error_code=f"answer_pivot_{outcome.status}",
        )
        return outcome.text, outcome.status

    async def _course_outlines(self, *, job: Any, selection_json: str) -> tuple[Any, ...]:
        """The outlines of the selection's courses (plan 2026-11-08 A7/G7b); ``()`` falls back to the search.

        Read through the composed ``CourseOutlinePort`` (the course catalog),
        in a worker thread; a missing port or any failure is ``()``.
        """

        port = self._course_catalog
        outline = getattr(port, "course_outline", None)
        if not callable(outline):
            return ()
        try:
            selection = NativeLibrarySelection.from_canonical_json(selection_json)
            course_refs = tuple(dict.fromkeys(entry.course_ref for entry in selection.course_entries if entry.course_ref))
            if not course_refs:
                return ()
            result = await anyio.to_thread.run_sync(
                partial(outline, owner_user_id=job.owner_user_id, course_refs=course_refs)
            )
        except Exception as error:  # noqa: BLE001 - the search answers instead
            LOGGER.info("raven_course_outline status=unavailable error_class=%s", type(error).__name__)
            return ()
        outlines = tuple(item for item in (result or ()) if any(chapter.lessons for chapter in item.chapters))
        log_metric("stage_end", stage="library_retrieval", job_id=str(job.id), outcome="success", duration_ms=0,
                   error_code="course_outline_used" if outlines else "course_outline_empty")
        return outlines

    async def _citation_support_record(
        self, *, job: Any, answer: str, library_context: Any, cited_labels: Sequence[str], citation_valid_count: int,
    ) -> CitationSupportRecord | None:
        """The record-only citation-support check (plan 2026-11-08 A6); ``None`` when it is off.

        It runs only for a sourced answer that displays citations, in a
        worker thread under its own timeout; any failure is ``unavailable``.
        """

        settings = self._citation_support
        if not settings.enabled:
            return None
        prompt = getattr(library_context, "prompt", None)
        if prompt is None or citation_valid_count <= 0:
            return CitationSupportRecord(status="off")
        scorer = getattr(self._library_context_assembler, "score_citation_support", None)
        remaining = _native_library_remaining_seconds(job)
        timeout = settings.timeout_seconds if remaining is None else min(settings.timeout_seconds, remaining)
        started = time.monotonic()
        record = CitationSupportRecord(status="unavailable")
        if callable(scorer) and timeout > 0:
            try:
                with anyio.fail_after(timeout):
                    result = await anyio.to_thread.run_sync(partial(
                        scorer, answer=answer, sources=tuple(prompt.sources), cited_labels=tuple(cited_labels),
                        min_score=settings.min_score, max_sentences=settings.max_sentences,
                    ), abandon_on_cancel=True, limiter=self._retrieval_limiter())
                if isinstance(result, CitationSupportRecord):
                    record = result
            except Exception as error:  # noqa: BLE001 - record only; cancellation still propagates
                LOGGER.info("raven_citation_support status=unavailable error_class=%s", type(error).__name__)
        log_metric(
            "stage_end", stage="rerank", job_id=str(job.id), outcome="success",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)), error_code="citation_support",
            **record.metric_fields(),
        )
        return record

    async def _attributed_answer(self, *, job: Any, answer: str, library_context: Any) -> str:
        """``answer`` with a reference added to each uncited sentence a source supports (plan 2026-11-19, 4.5).

        Off by default (``RAVEN_CITATION_ATTRIBUTION_ENABLED``).  One reranker
        call per checked sentence, in a worker thread under its own timeout;
        any failure keeps the answer exactly as the model wrote it.
        """

        settings = self._citation_attribution
        prompt = getattr(library_context, "prompt", None)
        attribute = getattr(self._library_context_assembler, "attribute_citations", None)
        if not settings.enabled or prompt is None or not prompt.sources or not callable(attribute):
            return answer
        remaining = _native_library_remaining_seconds(job)
        timeout = settings.timeout_seconds if remaining is None else min(settings.timeout_seconds, remaining)
        if timeout <= 0:
            return answer
        started = time.monotonic()
        try:
            with anyio.fail_after(timeout):
                attributed, added = await anyio.to_thread.run_sync(partial(
                    attribute, answer=answer, sources=tuple(prompt.sources),
                    min_score=settings.min_score, max_sentences=settings.max_sentences,
                ), abandon_on_cancel=True, limiter=self._retrieval_limiter())
        except Exception as error:  # noqa: BLE001 - the model's answer stands; cancellation still propagates
            LOGGER.info("raven_citation_attribution status=unavailable error_class=%s", type(error).__name__)
            return answer
        log_metric(
            "stage_end", stage="rerank", job_id=str(job.id), outcome="success",
            duration_ms=max(0, int((time.monotonic() - started) * 1000)), error_code="citation_attribution",
            selected=int(added),
        )
        return attributed if isinstance(attributed, str) and attributed.strip() else answer

    async def _regenerate_degenerate_answer(
        self, *, job: Any, trace_token: Any, invocation: ModelInvocation, outcome: Any, answer: Any,
        question: str, generation_arguments: Mapping[str, Any], call_started: float,
    ) -> tuple[Any, Any, ModelInvocation, str] | None:
        """One regeneration of a degenerate answer; ``None`` when the first answer stands.

        Returns ``(outcome, answer, invocation, reason)`` of the answer to keep
        (the first one when the second is not better).  The second call never
        streams, starts only when both calls fit within one model call's time
        (so every existing lease still covers it), and its failure keeps the
        first answer: the student is never failed because of it.
        """

        quality = self._answer_quality
        first_text = strip_outside_sources_declarations(answer) if isinstance(answer, str) else ""
        first_finish, first_tokens = _call_facts(outcome)
        # Plan 2026-11-08 A3: the call's own facts also say whether the model
        # stopped this study answer too early (``incomplete``).
        reason = degenerate_answer(
            first_text, question=question, settings=quality, finish_reason=first_finish, output_tokens=first_tokens,
        )
        if reason is None:
            return None
        sampling = getattr(self._chat._settings, "retry_sampling", None)
        budget = float(getattr(self._chat._settings, "request_timeout_seconds", 0) or 0) - (time.monotonic() - call_started)
        remaining = _native_library_remaining_seconds(job)
        if remaining is not None:
            budget = min(budget, remaining)
        if sampling is None or budget < quality.regeneration_timeout_seconds:
            log_metric("stage_end", stage="generation", job_id=str(job.id), outcome="success", duration_ms=0,
                       error_code=f"answer_regeneration_skipped_{reason}")
            return None
        sink = getattr(self, "_trace_sink", None)
        # The first run is recorded as rejected, the second becomes the
        # expected final one (the LangSmith verifier accepts a rejected run).
        _trace_verification_event(sink, job.id, "reject", token=trace_token, run_id=invocation.run_id)
        retry_invocation = _dataclass_replace(invocation, run_id=uuid4())
        _trace_verification_event(sink, job.id, "plan", token=trace_token, run_id=retry_invocation.run_id)
        arguments = {**generation_arguments, "invocation": retry_invocation, "on_delta": None, "sampling": sampling}
        started = time.monotonic()
        try:
            with anyio.fail_after(min(budget, quality.regeneration_timeout_seconds)):
                retry_outcome = await _generate_with_telemetry(self._chat._llm, **arguments)
        except Exception as error:  # noqa: BLE001 - the second attempt is optional; cancellation still propagates
            _trace_verification_event(sink, job.id, "plan", token=trace_token, run_id=invocation.run_id)
            log_metric("stage_failure", stage="generation", job_id=str(job.id), outcome="failure",
                       duration_ms=max(0, int((time.monotonic() - started) * 1000)),
                       error_class=type(error).__name__, error_code=f"answer_regeneration_failed_{reason}")
            return outcome, answer, invocation, reason
        retry_answer, _ = _answer_fields(retry_outcome)
        retry_text = strip_outside_sources_declarations(retry_answer) if isinstance(retry_answer, str) else ""
        retry_finish, retry_tokens = _call_facts(retry_outcome)
        retry_reason = degenerate_answer(
            retry_text, question=question, settings=quality, finish_reason=retry_finish, output_tokens=retry_tokens,
        )
        ngram = quality.history_repetition_ngram_words
        if reason == "foreign_script":
            # Harness² L10: the second is better only when it holds no third script.
            second_is_better = retry_reason is None
        elif reason == "incomplete":
            # A3: the second is better when it is complete, or when both
            # stopped early and it went further.
            second_is_better = retry_reason is None or (
                retry_reason == "incomplete" and (retry_tokens or 0) > (first_tokens or 0)
            )
        else:
            second_is_better = retry_reason is None or (
                retry_reason != "empty"
                and (reason == "empty" or repetition_rate(retry_text, ngram_words=ngram) < repetition_rate(first_text, ngram_words=ngram))
            )
        duration_ms = max(0, int((time.monotonic() - started) * 1000))
        if second_is_better:
            log_metric("stage_end", stage="generation", job_id=str(job.id), outcome="success",
                       duration_ms=duration_ms, error_code=f"answer_regenerated_{reason}")
            return retry_outcome, retry_answer, retry_invocation, reason
        # Both degenerate and the first is no worse: keep it; the second run
        # is recorded as rejected and the first becomes final again.
        _trace_verification_event(sink, job.id, "reject", token=trace_token, run_id=retry_invocation.run_id)
        _trace_verification_event(sink, job.id, "plan", token=trace_token, run_id=invocation.run_id)
        log_metric("stage_end", stage="generation", job_id=str(job.id), outcome="success",
                   duration_ms=duration_ms, error_code=f"answer_regeneration_kept_first_{reason}")
        return outcome, answer, invocation, reason

    async def _v10_answer(
        self, *, job: Any, access: StudentAccessContext, source: Any, prompt: Any,
        generation_arguments: dict[str, Any], run_id: UUID,
    ) -> Any:
        """The v10 graph (plan P3): plan, answer (the one existing call), check.

        The check is measured in code and recorded (metric + trace span); it
        never changes the answer, its status or its delivery.
        """
        def check(answer: Any, plan: Any) -> AnswerCheck:
            result = check_answer(
                answer=getattr(answer, "text", ""), question=source.content, plan=plan,
                finish_reason=getattr(answer, "finish_reason", None),
            )
            record_answer_check(result, job_id=job.id, run_id=run_id, trace_sink=getattr(self, "_trace_sink", None))
            return result

        result = await run_v10_answer_graph(
            steps=V10AnswerSteps(
                plan=partial(self._v10_question_plan, job=job, access=access, source=source, prompt=prompt),
                with_plan=partial(_v10_answer_messages, prompt),
                answer=lambda messages: _generate_with_telemetry(
                    self._chat._llm, **{**generation_arguments, "messages": messages}
                ),
                check=check,
            ),
            messages=_v10_answer_messages(prompt, None),
        )
        return result.answer

    async def _v10_question_plan(
        self, *, job: Any, access: StudentAccessContext, source: Any, prompt: Any,
    ) -> Any:
        """v10 call 1: plan the question (the graph's ``plan`` node).

        The plan is its own model run (kind ``answer_plan``, version
        ``plan.VERSION``), traced under the job.  Without a valid plan the v10
        answer prompt is sent unchanged; the outcome is logged either way.
        """
        settings = self._prompt_settings
        remaining = await self._native_library_remaining_or_fail(job)
        timeout_seconds = settings.plan_timeout_seconds if remaining is None else min(settings.plan_timeout_seconds, remaining)
        invocation = ModelInvocation(
            run_id=uuid4(),
            chat_id=None,
            native_ref=RavenMessageRef(
                owner_user_id=source.owner_user_id,
                site=source.site,
                channel_id=source.conversation_channel_id,
                message_id=source.message_id,
            ),
            native_source_revision=source.source_revision,
            kind="answer_plan",
            configured_model=self._chat._settings.medmo_model,
            owner=access,
            logical_request_id=str(job.id),
            prompt_version=plan_prompts.VERSION,
        )
        started = time.monotonic()
        outcome = await run_question_plan(
            self._chat._llm,
            messages=[ChatMessage(role=role, content=content) for role, content in prompt.plan_messages],
            sent_labels=tuple(item.label for item in prompt.sources),
            max_tokens=settings.plan_max_tokens,
            timeout_seconds=timeout_seconds,
            invocation=invocation,
        )
        _stage_timing(
            job.id, "native_question_plan", started, run_id=invocation.run_id,
            outcome="completed" if outcome.plan is not None else "fallback",
        )
        LOGGER.info("raven_question_plan job_id=%s status=%s", job.id, outcome.status)
        return outcome

    async def _attachment_referenced(
        self, *, job: Any, access: StudentAccessContext, source: Any, facts: turn_prompts.TurnFacts,
        turn_outcome: TurnAnalysisOutcome, turn_route: TurnRoute,
    ) -> bool:
        """Whether this text message points to an image or file of the student's own (2026-11-10).

        True when the turn analysis says so; otherwise, for an ``answer`` route
        of a study question or follow-up, the separate yes/no question decides
        by P(yes) against ``attachment_reference_threshold``. It runs after the
        analysis, not beside it, so one question never holds two model slots.
        No score (off, failed, slow) keeps the analysis's answer.
        """

        analysis = turn_outcome.analysis
        if facts.images_attached or facts.files_attached or turn_route != "answer":
            return False
        if analysis is not None and _about_chosen_material(analysis, facts):
            # Harness² rounds 0-1 (2026-11-10): "summarize this file" with a file
            # chosen was told no file arrived.  A message the analysis says is
            # about the chosen material (or a whole document of it) speaks of
            # that material, not of a sent attachment -- whichever flag it set.
            return False
        if analysis is not None and analysis.refers_to_attachment:
            return True
        if turn_outcome.turn_type not in _STUDY_TURN_TYPES:
            return False
        settings = self._turn_analysis
        if not settings.attachment_reference_enabled:
            return False
        outcome = await self._score_attachment_reference(job=job, access=access, source=source)
        return outcome.refers(settings.attachment_reference_threshold)

    async def _score_attachment_reference(
        self, *, job: Any, access: StudentAccessContext, source: Any,
    ) -> AttachmentReferenceOutcome:
        settings = self._turn_analysis
        remaining = await self._native_library_remaining_or_fail(job)
        timeout_seconds = (
            settings.attachment_reference_timeout_seconds if remaining is None
            else min(settings.attachment_reference_timeout_seconds, remaining)
        )
        invocation = ModelInvocation(
            run_id=uuid4(),
            chat_id=None,
            native_ref=RavenMessageRef(
                owner_user_id=source.owner_user_id,
                site=source.site,
                channel_id=source.conversation_channel_id,
                message_id=source.message_id,
            ),
            native_source_revision=source.source_revision,
            kind="answer_plan",
            configured_model=self._chat._settings.medmo_model,
            owner=access,
            logical_request_id=str(job.id),
            prompt_version=attachment_prompts.VERSION,
        )
        started = time.monotonic()
        outcome = await run_attachment_reference(
            self._chat._llm,
            question=source.content,
            message_factory=ChatMessage,
            top_logprobs=settings.attachment_reference_top_logprobs,
            timeout_seconds=timeout_seconds,
            invocation=invocation,
        )
        _stage_timing(job.id, "native_attachment_reference", started, run_id=invocation.run_id, outcome=outcome.status)
        log_metric(
            "stage_end", stage="attachment_reference", job_id=str(job.id),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            # A closed status and a number, never student text.
            outcome="success", error_code=f"attachment_reference_{outcome.status}",
            **(
                {"attachment_probability_permille": int(round(outcome.probability * 1000))}
                if outcome.probability is not None else {}
            ),
        )
        return outcome

    async def _analyze_turn(
        self, *, job: Any, access: StudentAccessContext, source: Any, history: Sequence[Any],
        facts: turn_prompts.TurnFacts,
    ) -> TurnAnalysisOutcome:
        """The turn analysis (plan C1): never fails the turn, ``study_question`` on any problem."""

        settings = self._turn_analysis
        if not settings.enabled or facts.images_attached:
            # An image question is answered as one; nothing to classify.
            return TurnAnalysisOutcome(status="disabled")
        remaining = await self._native_library_remaining_or_fail(job)
        timeout_seconds = settings.timeout_seconds if remaining is None else min(settings.timeout_seconds, remaining)
        recent = [
            (item.role, item.content) for item in history if item.role in ("user", "assistant")
        ][-settings.recent_turns:] if settings.recent_turns else []
        invocation = ModelInvocation(
            run_id=uuid4(),
            chat_id=None,
            native_ref=RavenMessageRef(
                owner_user_id=source.owner_user_id,
                site=source.site,
                channel_id=source.conversation_channel_id,
                message_id=source.message_id,
            ),
            native_source_revision=source.source_revision,
            kind="answer_plan",
            configured_model=self._chat._settings.medmo_model,
            owner=access,
            logical_request_id=str(job.id),
            prompt_version=turn_prompts.VERSION,
        )
        started = time.monotonic()
        outcome = await run_turn_analysis(
            self._chat._llm,
            messages=[
                ChatMessage(role="system", content=turn_prompts.INSTRUCTION),
                ChatMessage(role="user", content=turn_prompts.user_message(
                    question=source.content, recent_turns=recent, facts=facts,
                )),
            ],
            max_tokens=settings.max_tokens,
            timeout_seconds=timeout_seconds,
            invocation=invocation,
        )
        _stage_timing(
            job.id, "native_turn_analysis", started, run_id=invocation.run_id,
            outcome="completed" if outcome.analysis is not None else "fallback",
        )
        log_metric(
            "stage_end", stage="turn_analysis", job_id=str(job.id),
            duration_ms=max(0, int((time.monotonic() - started) * 1000)),
            # The status and routed kind are closed enum values, never student text.
            outcome="success", error_code=f"turn_{outcome.status}_{outcome.turn_type}",
            # Plan 2026-11-08 A2: the two flags were not recorded, so a missed
            # unsent-image reference (65672de0) could not be seen in the logs.
            **_turn_analysis_metric_fields(outcome.analysis),
        )
        return outcome

    async def _await_pending_files(self, job: Any) -> Any | None:
        """B9: hold an answer until the files sent with its question are indexed.

        Returns the job to continue with -- itself when it waits for nothing,
        or a copy carrying the widened selection -- or ``None`` when it was
        requeued or failed here.  No channel lease, model readiness probe or
        model call happens before this decides.
        """

        raw = getattr(job, "pending_file_keys_json", None)
        if raw is None:
            return job
        try:
            keys = decode_pending_file_keys(raw)
            selection = NativeLibrarySelection.from_canonical_json(getattr(job, "rag_library_selection_json", None))
        except (TypeError, ValueError) as error:
            # A persisted, supposedly canonical value: an invariant failure,
            # never a reason to keep requeueing the same row.
            raise NativeRavenGenerationError("native pending files are invalid") from error
        if self._pending_files is None:
            LOGGER.warning("raven_pending_files_unavailable job_id=%s", job.id)
            await self._repo_call(
                "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence, failure_kind=FILE_STAGING_FAILURE_KIND,
            )
            self._preview(job, "failed", state="failed")
            return None
        states = [await self._pending_file_state(job, key) for key in keys]
        decision = pending_files_decision(states)
        log_metric(
            "pending_files", job_id=str(job.id), outcome=decision.outcome,
            file_count=len(keys), ready_count=sum(1 for state in states if state is not None and state.status == "ready"),
        )
        if decision.outcome == "failed":
            await self._repo_call(
                "fail_pre_dispatch", job_id=job.id, lease_fence=job.lease_fence,
                failure_kind=FILE_STAGING_FAILED_FAILURE_KIND,
            )
            self._preview(job, "failed", state="failed")
            return None
        if decision.outcome == "wait":
            if self._preview_dispatcher is None:
                raise NativeRavenGenerationError("a waiting answer needs the dispatcher's queue")
            await self._preview_dispatcher.wait_in_queue(job, failure_kind=FILE_STAGING_FAILURE_KIND)
            return None
        widened = widen_selection_with_files(selection, decision.resource_ids)
        # The acceptance digest of the wider choice, written under this
        # claim's fence; the retrieval re-checks json against digest.
        await self._repo_call(
            "widen_pending_file_selection_if_fenced", job_id=job.id, lease_fence=job.lease_fence,
            expected_selection_digest=getattr(job, "rag_library_selection_digest", None), selection=widened,
        )
        return _job_with(
            job, rag_library_selection_json=widened.canonical_json,
            rag_library_selection_digest=widened.digest, pending_file_keys_json=None,
        )

    async def _pending_file_state(self, job: Any, key: str) -> PendingFileState | None:
        """One file's state; an unreadable state (an outage) reads as not ready yet."""

        assert self._pending_files is not None
        try:
            state = await anyio.to_thread.run_sync(partial(
                self._pending_files.pending_file_state, owner_user_id=job.owner_user_id, idempotency_key=key,
            ))
        except Exception as error:
            LOGGER.warning("raven_pending_file_state_unavailable job_id=%s error_type=%s", job.id, type(error).__name__)
            return None
        return state if isinstance(state, PendingFileState) else None

    async def _native_library_remaining_or_fail(self, job: Any, *, minimum_seconds: float = 0.0) -> float | None:
        """Return this attempt's remaining durable window or fence it terminal.

        Claimed rows always carry ``accepted_at`` in production.  The ``None``
        compatibility branch only supports small legacy/unit fakes that do not
        model a selected-library acceptance timestamp.
        """

        remaining = _native_library_remaining_seconds(job)
        if remaining is None:
            return None
        if remaining > max(0.0, minimum_seconds):
            return remaining
        deadline = _native_library_accepted_deadline(job)
        assert deadline is not None
        # With a reserve, the job is failed while its window still holds less
        # than ``minimum_seconds``: provably before any provider dispatch.
        expired = await self._native_call(
            "fail_native_library_pre_dispatch_if_deadline_exhausted",
            job_id=job.id, lease_fence=job.lease_fence,
            accepted_deadline=deadline - timedelta(seconds=max(0.0, minimum_seconds)),
        )
        if expired:
            raise NativeLibraryDeadlineExceeded("native library end-to-end deadline elapsed")
        # A fence winner changed this row after the local wall-clock check.
        # Never continue toward a provider boundary on that ambiguity.
        raise NativeLibraryDeadlineExceeded("native library deadline state changed")

    async def _failed_at_native_deadline(self, job: Any) -> bool:
        """Fail a pre-dispatch job whose fixed window has ended, with the deadline's own kind.

        Returns ``False`` while time remains (the caller keeps its own label)
        or when a fence winner already changed the row.
        """

        remaining = _native_library_remaining_seconds(job)
        if remaining is None or remaining > 0:
            return False
        deadline = _native_library_accepted_deadline(job)
        assert deadline is not None
        return bool(await self._native_call(
            "fail_native_library_pre_dispatch_if_deadline_exhausted",
            job_id=job.id, lease_fence=job.lease_fence, accepted_deadline=deadline,
        ))

    async def _run_before_native_library_dispatch(
        self, job: Any, operation: Awaitable[Any]
    ) -> Any:
        """Bound pre-dispatch work by the immutable selected-library window."""

        remaining = await self._native_library_remaining_or_fail(job)
        if remaining is None:
            return await operation
        try:
            with anyio.fail_after(remaining):
                return await operation
        except TimeoutError as error:
            # Context/rewrite/image reads happen before MedMo.  Fence the job
            # terminal rather than giving a retry/restart another 600 seconds.
            await self._native_library_remaining_or_fail(job)
            raise NativeLibraryDeadlineExceeded("native library pre-dispatch deadline elapsed") from error

    async def _run_native_library_generation(
        self, job: Any, operation: Awaitable[Any]
    ) -> Any:
        """Bound the one paid dispatch without ever scheduling a replacement."""

        remaining = await self._native_library_remaining_or_fail(job)
        if remaining is None:
            return await operation
        with anyio.fail_after(remaining):
            return await operation

    async def _record_native_library_retrieval(
        self, *, job: Any, source: Any, run_id: UUID, sources: tuple[Any, ...],
        cited_labels: tuple[str, ...],
    ) -> None:
        """Store source/version/page provenance after an actual model run.

        Every prompt source is recorded for audit; ``cited_labels`` marks the
        ones the delivered answer cited, and only those are ever displayed.
        It is required with no default so a caller cannot forget it.

        This is intentionally after the model call returned and before the
        Raven answer fence.  If audit persistence fails, the existing
        post-dispatch ambiguity policy applies; the worker never regenerates.
        """
        if not sources:
            return
        def record() -> None:
            with self._session_factory() as session:
                with session.begin():
                    repository = (
                        self._native_answer_evidence_factory(session)
                        if self._native_answer_evidence_factory is not None
                        else native_answer_evidence.NativeAnswerEvidenceRepository(session)
                    )
                    repository.record_native_library_retrieval_results(
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        question=source,
                        generation_run_id=run_id,
                        sources=sources,
                        cited_labels=cited_labels,
                    )
        await anyio.to_thread.run_sync(record)

    async def _native_call(self, method: str, **kwargs: Any) -> Any:
        operation = getattr(self._native_store_factory(), method, None)
        if not callable(operation):
            raise NativeRavenGenerationError("native job store operation is unavailable")
        result = await anyio.to_thread.run_sync(partial(operation, **kwargs))
        _submit_trace_after_transition(getattr(self, "_trace_sink", None), method, kwargs, result)
        return result

    async def _acquire_channel_lease(self, job: Any, *, lease_seconds: float) -> Any:
        """The channel lease, ``None`` when another job holds it, ``_LEASE_STORE_DOWN`` when Redis failed.

        Plan 2026-11-23, E14: a lease-store error used to escape the handler and
        end the dispatcher's claim loop with every job in it.  Now the job goes
        back to the queue (``channel_lease_unavailable``, one second, the same
        pre-dispatch budget as a busy channel) and the dispatcher keeps running.
        """

        try:
            return await self._chat._leases.acquire(
                key=f"raven-chat:{job.site}:{job.channel_id}", lease_seconds=lease_seconds,
            )
        except Exception as error:
            log_metric("stage_failure", stage="claimed", job_id=str(job.id), error_class=type(error).__name__,
                       error_code="channel_lease_unavailable")
            await self._reschedule_pre_dispatch(job, delay_seconds=1, failure_kind="channel_lease_unavailable")
            return _LEASE_STORE_DOWN

    def _db_stretch(self) -> Any:
        """One pinned connection for consecutive database-only calls (plan 2026-11-23, Part 3 (أ)).

        Only database work may run inside: no gateway, Frappe, Qdrant or Redis
        call.  A factory without pinning (tests, older composition) makes this a
        no-op.
        """

        return _db_stretch(getattr(self, "_session_factory", None))

    async def _superseded_native_reply_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Use the native ledger when available; compatibility fakes omit it."""

        operation = getattr(self._native_store_factory(), "superseded_native_reply_message_ids", None)
        if not callable(operation):
            return frozenset()
        result = await anyio.to_thread.run_sync(
            partial(
                operation,
                access=access,
                site=job.site,
                channel_id=job.channel_id,
                question_message_id=job.question_message_id,
                source_revision=getattr(job, "source_revision", 0),
            )
        )
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native revised-source binding is invalid")
        return result

    async def _history_excluded_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Failure notices, assistant turns and incomplete answers: never prompt or summary input.

        Capacity review 2026-11-09 (D1): a store that offers the combined
        lookup answers all three in one session (one pool checkout and one
        thread hop instead of three); any other store gets the three lookups.
        """

        combined = getattr(self._native_store_factory(), "history_excluded_reply_message_ids", None)
        if not callable(combined):
            return (
                await self._failure_notice_reply_message_ids(access=access, job=job)
                | await self._assistant_turn_message_ids(access=access, job=job)
                | await self._incomplete_answer_reply_message_ids(access=access, job=job)
            )
        result = await anyio.to_thread.run_sync(partial(
            combined, access=access, site=job.site, channel_id=job.channel_id,
            incomplete_limit=int(getattr(self._chat._settings, "history_limit", 20)),
        ))
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native history-exclusion binding is invalid")
        return result

    async def _failure_notice_reply_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Raven replies that are failure notices; never prompt or summary input.

        A failed answer's notice is a bot message in the thread (first-question
        fixes, 2026-10-11).  It is not an answer, so it is excluded exactly
        like a superseded reply.  Compatibility fakes without the query omit it.
        """

        operation = getattr(self._native_store_factory(), "failure_notice_reply_message_ids", None)
        if not callable(operation):
            return frozenset()
        result = await anyio.to_thread.run_sync(
            partial(operation, access=access, site=job.site, channel_id=job.channel_id)
        )
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native failure-notice binding is invalid")
        return result

    async def _incomplete_answer_reply_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Answers stored incomplete (plan 2026-11-08 A3/A4); never prompt or summary input.

        Bounded to the channel's last ``history_limit`` answers.  Compatibility
        fakes without the query omit it.
        """

        operation = getattr(self._native_store_factory(), "incomplete_answer_reply_message_ids", None)
        if not callable(operation):
            return frozenset()
        result = await anyio.to_thread.run_sync(partial(
            operation, access=access, site=job.site, channel_id=job.channel_id,
            limit=int(getattr(self._chat._settings, "history_limit", 20)),
        ))
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native incomplete-answer binding is invalid")
        return result

    async def _assistant_turn_message_ids(
        self, *, access: StudentAccessContext, job: Any
    ) -> frozenset[str]:
        """Course commands and their fixed replies; never prompt or summary input.

        M13 T15: ``/مواد`` and its numbered list stay visible in Raven but are
        not conversation content.  Compatibility fakes without the query omit it.
        """

        operation = getattr(self._native_store_factory(), "assistant_turn_message_ids", None)
        if not callable(operation):
            return frozenset()
        result = await anyio.to_thread.run_sync(
            partial(operation, access=access, site=job.site, channel_id=job.channel_id)
        )
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native assistant-turn binding is invalid")
        return result

    async def _assistant_turn(
        self, *, job: Any, access: StudentAccessContext, source: Any
    ) -> AssistantTurn | None:
        """The fixed reply this message gets instead of an answer, if any (M13 T15).

        Acceptance decides, and stores the decision on the job as its
        ``answer_reason`` marker (``ASSISTANT_TURN_REASONS``).  A marked job is
        *always* answered here with a fixed reply, never by the model: the
        dispatcher runs in another process with another environment, so it
        never re-derives "is the choice fine after all?" into a plain answer.

        * A course command (``/مواد``, ``/مادة 2``, ``/مادتي``, ``/الغاء``) is
          answered here.  Bare numbers count as ``/مادة`` only when the job
          carries no bridge selection and the conversation has a menu.
        * A marked question: the image needed a course and none is chosen,
          a chosen course was withdrawn, the choice outgrew one selection, or
          the choice could not be scoped at all.  The student is told which.
        * An unmarked question returns ``None`` and keeps the scope it was
          accepted with -- including plain chat when the course was chosen
          only after this question was accepted.
        """

        marked = getattr(job, "answer_reason", None) in ASSISTANT_TURN_REASONS
        selection_json = getattr(job, "rag_library_selection_json", None)
        command = parse_assistant_command(source.content)
        if not marked and (command is None or (selection_json is not None and command.bare)):
            return None
        load = getattr(self._native_store_factory(), "load_course_selection", None)
        if not callable(load):
            return AssistantTurn(LIBRARY_UNAVAILABLE) if marked else None
        state = await anyio.to_thread.run_sync(
            partial(load, access=access, site=job.site, channel_id=job.channel_id)
        )
        material = needs_material(command, state) if command is not None else None
        if material is not None:
            # 2026-11-05: ``/دروس``, ``/درس``, ``/ملفاتي``, ``/ملف``, ``/امسح``.
            read = getattr(self._course_catalog, "course_lessons" if material == "lessons" else "own_files", None)
            if not callable(read):
                return AssistantTurn(LIBRARY_UNAVAILABLE)
            lines = await anyio.to_thread.run_sync(
                partial(read, owner_user_id=job.owner_user_id, course_keys=tuple(state.selected))
            ) if state.selected else ()
            return execute_material_command(
                command, state, **({"lessons": lines} if material == "lessons" else {"files": lines}),
            )
        if command is not None and (marked or not command.bare or state.has_menu):
            if self._course_catalog is None:
                return AssistantTurn(LIBRARY_UNAVAILABLE)
            offered = await anyio.to_thread.run_sync(
                partial(self._course_catalog.selectable_courses, owner_user_id=job.owner_user_id)
            )
            books = None
            still_available: tuple[Any, ...] = ()
            if needs_books(command, state):
                # M13 T20: ``/كتب``, a book choice, ``/مادتي`` -- the books
                # of the chosen (or every offered) course, read fresh.
                list_books = getattr(self._course_catalog, "selectable_books", None)
                plan_books = getattr(self._course_catalog, "plan_book_selection", None)
                if not callable(list_books) or not callable(plan_books):
                    return AssistantTurn(LIBRARY_UNAVAILABLE)
                books = await anyio.to_thread.run_sync(partial(
                    list_books, owner_user_id=job.owner_user_id, course_keys=book_scope(state, offered),
                ))
                # The menu is cut to fifty lines; whether a chosen (or
                # previously listed) book is still available is read without
                # that cut, so a newly published book never pushes a chosen
                # one out of the choice.
                check = book_refs_to_check(state)
                if check:
                    plan = await anyio.to_thread.run_sync(partial(
                        plan_books, owner_user_id=job.owner_user_id, book_refs=check,
                    ))
                    still_available = tuple(plan.kept)
            offered_refs = {course.ref for course in offered}
            known_titles = await self._course_menu_titles(
                tuple(ref for ref in untitled_course_refs(state) if ref not in offered_refs)
            )
            return execute_assistant_command(
                command, state, offered, books, still_available, known_titles=known_titles,
            )
        if not marked:
            return None
        if state.lessons or state.files:
            # 2026-11-05: chosen lessons or own files acceptance could not scope.
            return AssistantTurn(MATERIAL_UNRESOLVED)
        if state.books:
            # M13 T20: a question for chosen books acceptance could not scope.
            plan_books = getattr(self._course_catalog, "plan_book_selection", None)
            if not callable(plan_books):
                return AssistantTurn(LIBRARY_UNAVAILABLE)
            plan = await anyio.to_thread.run_sync(partial(
                plan_books, owner_user_id=job.owner_user_id, book_refs=state.books,
            ))
            if plan.dropped_refs or plan.over_limit:
                return unavailable_selection_turn(
                    state, dropped_refs=(), over_limit=plan.over_limit, dropped_books=plan.dropped_refs,
                    known_titles=await self._course_menu_titles(untitled_course_refs(state)),
                )
            return AssistantTurn(SELECTION_UNRESOLVED)
        if not state.selected:
            if getattr(job, "answer_reason", None) == ASSISTANT_TURN_IMAGE_REASON:
                return AssistantTurn(IMAGE_NEEDS_COURSE)
            # The choice was cleared after this question was accepted: the
            # question was meant for courses, so it is not answered without.
            return unavailable_selection_turn(state, dropped_refs=(), over_limit=False)
        if self._course_catalog is None:
            return AssistantTurn(LIBRARY_UNAVAILABLE)
        plan = await anyio.to_thread.run_sync(partial(
            self._course_catalog.plan_course_selection,
            owner_user_id=job.owner_user_id, course_keys=state.selected,
        ))
        if plan.dropped_refs or plan.over_limit:
            offered_titles = {course.ref: course.title for course in plan.kept}
            return unavailable_selection_turn(
                state, dropped_refs=plan.dropped_refs, over_limit=plan.over_limit,
                offered_titles=offered_titles,
                known_titles=await self._course_menu_titles(
                    tuple(ref for ref in untitled_course_refs(state) if ref not in offered_titles)
                ),
            )
        return AssistantTurn(SELECTION_UNRESOLVED)

    async def _course_menu_titles(self, course_keys: tuple[str, ...]) -> dict[str, str]:
        """Titles of chosen courses the menu snapshot cannot name (T17 §9-ز).

        Only the LMS button chooses a course with no snapshot, so most turns
        ask for nothing and read nothing.  A catalogue without the read (an
        older composition) names them «مادة», as before.
        """

        read = getattr(self._course_catalog, "course_menu_titles", None)
        if not course_keys or not callable(read):
            return {}
        return await anyio.to_thread.run_sync(partial(read, course_keys=course_keys))

    async def _persist_assistant_turn(
        self, *, job: Any, access: StudentAccessContext, lease: Any, turn: AssistantTurn, trace_token: UUID | None = None
    ) -> None:
        """Store the fixed reply and its course choice; no model, no retrieval."""

        if turn.delete_file is not None:
            # ``/امسح`` (2026-11-05): delete first; a refused delete keeps the
            # file and says so instead of claiming it is gone.
            delete = getattr(self._course_catalog, "delete_own_file", None)
            deleted = callable(delete) and await anyio.to_thread.run_sync(
                partial(delete, owner_user_id=job.owner_user_id, file_id=turn.delete_file)
            )
            if not deleted:
                turn = AssistantTurn(LIBRARY_UNAVAILABLE)
        await lease.assert_held()
        stage_started = time.monotonic()
        answer_decision = _native_answer_decision(
            outcome="clarification", prompt_version=ASSISTANT_TURN_PROMPT_VERSION, library_context=None,
            citation_valid_count=0, citation_unknown_count=0, finish_reason=None,
        )
        # This records the model-free choice, not successful persistence.
        _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "no_answer", token=trace_token, reason="course_choice")
        await self._native_call(
            "persist_native_assistant_answer_if_fenced",
            job_id=job.id,
            lease_fence=job.lease_fence,
            access=access,
            content=turn.text,
            answer_decision=answer_decision,
            course_selection=turn.state,
            clear_library_binding=turn.clear_library_binding,
        )
        _stage_timing(job.id, "native_persist", stage_started, outcome=answer_decision.outcome)
        self._preview(
            job,
            "generation_finished",
            text=turn.text,
            state="answered",
            answer_outcome=answer_decision.outcome,
            finish_reason=answer_decision.finish_reason,
            fallback_status=answer_decision.fallback_status,
        )

    async def _native_selection_epoch_message_ids(
        self, *, access: StudentAccessContext, job: Any,
    ) -> frozenset[str] | None:
        """Read scope-associated Raven message IDs, or signal old-store absence."""
        operation = getattr(self._native_store_factory(), "native_selection_epoch_message_ids", None)
        if not callable(operation):
            return None
        result = await anyio.to_thread.run_sync(partial(
            operation, access=access, site=job.site, channel_id=job.channel_id,
            selection_version=getattr(job, "rag_library_selection_version", None),
        ))
        if not isinstance(result, frozenset) or not all(isinstance(value, str) for value in result):
            raise NativeRavenGenerationError("native library epoch binding is invalid")
        return result

    async def _invalidate_derived_summary_for_revised_source(
        self,
        *,
        access: StudentAccessContext,
        job: Any,
        source: Any,
        memory: Any,
        lease: Any,
    ) -> Any:
        """Clear only derived state before using a mutable source revision.

        Raven keeps a message's original timestamp when the student edits its
        text.  A legitimate assistant watermark from an earlier revision can
        therefore be newer than the current source.  That derived summary is
        unsafe for the new prompt, while immutable history, facts, and title
        state remain valid and must be preserved.
        """

        if getattr(source, "source_revision", 0) <= 1:
            return memory
        if memory.summary is None and memory.summary_watermark_message_id is None:
            return memory

        # Source/digest validation has already succeeded and this lease
        # serializes native generation for the conversation.  The DB fence
        # still prevents an older worker from erasing a newer summary.
        await lease.assert_held()
        cleared = await self._native_call(
            "invalidate_native_summary_if_fenced",
            access=access,
            site=job.site,
            channel_id=job.channel_id,
            expected_version=getattr(memory, "summary_version", 0) or 0,
            expected_watermark_message_id=memory.summary_watermark_message_id,
        )
        refreshed = await anyio.to_thread.run_sync(
            partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
        )
        if not cleared and (
            refreshed.summary is not None
            or refreshed.summary_watermark_message_id is not None
        ):
            # A writer won the fence.  Reloading avoids a destructive retry;
            # refusing this prompt avoids consuming unverified derived state.
            raise NativeRavenSourceStale("native derived summary changed during source revision")
        return refreshed

    async def _reschedule_pre_dispatch(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool = False,
    ) -> bool:
        """Return whether a bounded pre-dispatch retry became terminal."""


        result = await self._repo_call(
            "reschedule_pre_dispatch",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._preview(job, "failed", state="failed")
            return True
        return False

    async def _reschedule_known_rejection(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
    ) -> bool:
        """Record a definite no-dispatch outcome without retrying past policy."""


        result = await self._repo_call(
            "reschedule_known_rejection",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._preview(job, "failed", state="failed")
            return True
        return False

    async def _generate_auxiliary(self, job: Any) -> None:
        """Run native summary work under the same native-only fence.

        Summary work is accepted only after delivery receipt, so its terminal
        Raven assistant message is authoritative.  These calls never touch a
        projection Chat or Message row.
        """
        from scr.integrations.raven_chat_service import (
            DEFAULT_SUMMARY_MIN_WORDS,
            select_summary_records,
            summarize_records_with_telemetry,
        )

        access = StudentAccessContext(user_id=job.owner_user_id, role="student", course_offering_ids=())
        lease = await self._acquire_channel_lease(
            job, lease_seconds=self._chat._settings.request_timeout_seconds + 10,
        )
        if lease is _LEASE_STORE_DOWN:
            return
        if lease is None:
            await self._reschedule_pre_dispatch(
                job, delay_seconds=1, failure_kind="channel_busy"
            )
            return
        started = False
        try:
            # Title jobs are no longer created or claimed (owner, 2026-11-02:
            # no REST consumer shows a title); only a summary runs here.
            if job.kind != "summary":
                raise NativeRavenGenerationError("invalid native auxiliary job")
            answer_job_id = deterministic_job_id(
                job.site,
                job.channel_id,
                job.question_message_id,
                getattr(job, "source_revision", 0),
            )
            context = await self._native_call("load_native_answer_context", job_id=answer_job_id)
            if context is None:
                raise NativeRavenSourceStale("native summary lacks a delivered answer receipt")
            # The summary intent belongs to the answered question revision.
            # Its callback-confirmed assistant reply is a separate native row
            # and normally carries revision zero, so compare revision here
            # through the durable answer context rather than against that
            # assistant message.
            if (
                context.owner_user_id != access.user_id
                or context.site != job.site
                or context.channel_id != job.channel_id
                or context.question_message_id != job.question_message_id
                or context.source_revision != getattr(job, "source_revision", 0)
            ):
                raise NativeRavenSourceStale("native summary answer context does not bind this source revision")
            # Re-resolve the triggering user source before starting a paid
            # summary.  A revision can advance after the answer callback but
            # before this auxiliary job is claimed; summarizing that old
            # answer beside the edited question would create misleading state.
            current_source = await self._assert_current_native_question(
                access=access,
                job=job,
                expected_content=context.question,
                expected_digest=getattr(job, "question_digest", None),
            )
            terminal = await self._history_source(
                access=access, job=job, message_id=context.raven_reply_message_id, expected_role="assistant"
            )
            sources = await anyio.to_thread.run_sync(
                partial(self._history.history_through_source, access=access, channel_id=job.channel_id,
                        message_id=terminal.message_id, limit=self._chat._settings.history_limit,
                        expected_final_role="assistant"),
                limiter=self._raven_limiter(),
            )
            self._validate_native_history(
                sources,
                access=access,
                job=job,
                expected_message_id=terminal.message_id,
                expected_role="assistant",
            )
            memory = await anyio.to_thread.run_sync(
                partial(self._load_native_memory, access=access, site=job.site, channel_id=job.channel_id)
            )
            records = list(sources)
            has_more_before = bool(getattr(sources, "has_more_before", False))
            # Plan 2026-11-23, Part 3 (أ): four ledger reads, on one connection.
            async with _db_stretch(getattr(self, "_session_factory", None)):
                superseded_reply_ids = await self._superseded_native_reply_message_ids(
                    access=access,
                    job=job,
                ) | await self._failure_notice_reply_message_ids(
                    access=access, job=job,
                ) | await self._assistant_turn_message_ids(
                    access=access, job=job,
                ) | await self._incomplete_answer_reply_message_ids(access=access, job=job)
            if superseded_reply_ids:
                # The old reply remains durable Raven history, but is not
                # evidence for a summary of this edited source revision.
                # Keep the callback-confirmed terminal reply defensively.
                records = [
                    item
                    for item in records
                    if item is terminal or item.message_id not in superseded_reply_ids
                ]
            rebuild_from_raw_history = current_source.source_revision > 1
            if rebuild_from_raw_history:
                if memory.summary_watermark_message_id is not None:
                    watermark = await self._history_source(
                        access=access,
                        job=job,
                        message_id=memory.summary_watermark_message_id,
                        expected_role="assistant",
                    )
                    if watermark.assigned_bot_id != terminal.assigned_bot_id:
                        raise NativeRavenSourceStale("native summary watermark is not an owned assistant reply")
                    if watermark.message_created_at > terminal.message_created_at:
                        # An older auxiliary job must never replace a newer
                        # derived state.  It can be superseded safely because
                        # the later answer owns the current summary frontier.
                        raise NativeRavenSummaryCoverageDeferred(
                            "native summary state is newer than this source revision"
                        )
                if has_more_before:
                    # With no usable prior summary, a bounded page cannot
                    # prove that its omitted prefix is represented.
                    raise NativeRavenSummaryCoverageDeferred(
                        "native revised summary range may omit the conversation prefix"
                    )
            elif memory.summary_watermark_message_id is not None:
                watermark = await self._resolve_native_watermark(access=access, channel_id=job.channel_id, message_id=memory.summary_watermark_message_id, source=terminal)
                index = next((i for i, item in enumerate(records) if item.message_id == watermark.message_id), None)
                if index is not None:
                    records = records[index + 1 :]
                else:
                    # A bounded newest page cannot prove that the omitted gap
                    # was summarized.  Do not advance the watermark across it.
                    raise NativeRavenSummaryCoverageDeferred("native summary range is incomplete after its watermark")
            elif has_more_before:
                # With no existing watermark, a full bounded page may omit
                # the conversation prefix.  Summary capture is deliberately
                # deferred rather than claiming complete coverage.
                raise NativeRavenSummaryCoverageDeferred("native summary range may omit the conversation prefix")
            # M13 T20: a reply's «📚 المصادر» block is not summarized either.
            records = _without_cited_sources_blocks(records, self._answer_quality)
            if not native_summary_compaction_needed(
                records,
                memory_token_budget=self._chat._settings.memory_token_budget,
                history_limit=self._chat._settings.history_limit,
            ):
                # Nothing to compact yet: the next prompt still carries every
                # unsummarized message verbatim.  Resolve the intent with no
                # model call and no reservation (first-question fixes).
                await lease.assert_held()
                await self._native_call(
                    "skip_native_summary_if_fenced", job_id=job.id, lease_fence=job.lease_fence,
                    access=access, expected_coalesce_version=job.summary_coalesce_version,
                )
                return
            try:
                selected = _native_summary_prefix(
                    records,
                    source_byte_budget=self._chat._settings.summary_char_budget,
                    select_records=select_summary_records,
                )
            except NativeRavenHistoryUnavailable as error:
                raise NativeRavenSummaryCoverageDeferred(str(error)) from error
            await self._repo_call("mark_generation_started", job_id=job.id, lease_fence=job.lease_fence)
            started = True
            result = await summarize_records_with_telemetry(
                self._chat._llm,
                transcript=[ChatMessage(role=item.role, content=item.content) for item in selected],
                prior_summary=None if rebuild_from_raw_history else memory.summary,
                max_tokens=self._chat._settings.summary_max_tokens,
                source_byte_budget=self._chat._settings.summary_char_budget,
                min_words=getattr(self._chat._settings, "summary_min_words", DEFAULT_SUMMARY_MIN_WORDS),
                invocation_for_chunk=lambda index: ModelInvocation(
                    run_id=uuid4(), chat_id=None,
                    native_ref=RavenMessageRef(owner_user_id=terminal.owner_user_id, site=terminal.site, channel_id=terminal.conversation_channel_id, message_id=terminal.message_id),
                    native_source_revision=getattr(job, "source_revision", 0),
                    kind="summary", configured_model=self._chat._settings.medmo_model, owner=access,
                    # The job id, so every chunk's run is filed under the
                    # summary job's trace (a ``<job>:chunk:<n>`` key was not a
                    # UUID and its facts were dropped).  Chunks are ordered
                    # by their start time in the trace.
                    logical_request_id=str(job.id), prompt_version=SUMMARY_PROMPT_VERSION,
                ),
            )
            if result is None:
                raise NativeRavenHistoryUnavailable("native summary model output was unusable")
            summary, output_tokens = result
            await self._assert_current_native_question(
                access=access,
                job=job,
                expected_content=context.question,
                expected_digest=getattr(job, "question_digest", None),
            )
            await lease.assert_held()
            await self._native_call(
                "complete_native_summary_if_fenced", job_id=job.id, lease_fence=job.lease_fence,
                access=access, expected_coalesce_version=job.summary_coalesce_version,
                expected_version=getattr(memory, "summary_version", None) or 0,
                expected_selection_version=getattr(memory, "rag_library_selection_version", None),
                expected_watermark_message_id=memory.summary_watermark_message_id,
                summary=summary, summary_token_count=output_tokens, watermark_message_id=selected[-1].message_id,
            )
        except GatewayAdmissionRejected:
            await self._reschedule_known_rejection(
                job,
                delay_seconds=1,
                failure_kind="gateway_admission_rejected",
                counts_as_provider_rejection=True,
            )
        except RavenNativeSourceUnavailable as error:
            if started:
                await self._repo_call(
                    "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence,
                    failure_kind="native_history_unavailable"
                )
            else:
                await self._reschedule_pre_dispatch(
                    job,
                    delay_seconds=error.retry_after_seconds,
                    failure_kind="native_history_unavailable",
                )
        except (NativeRavenSourceStale, RavenNativeSourceDenied) as error:
            log_metric(
                "stage_failure", stage="job_generation", job_id=str(job.id), outcome="failure",
                kind="summary", error_class=type(error).__name__, error_code=_stale_reason_code(error),
            )
            await self._repo_call("fail_pre_dispatch" if not started else "mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind="native_source_stale")
        except NativeRavenSummaryCoverageDeferred:
            # This is deterministic for the currently exposed bounded range;
            # polling it would burn worker capacity without making coverage
            # more complete. A future trusted contiguous-range port may
            # explicitly enqueue a new summary intent.
            await self._repo_call(
                "fail_pre_dispatch",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind="native_summary_coverage_deferred",
            )
        except Exception as error:
            if started:
                await self._repo_call("mark_ambiguous_failure", job_id=job.id, lease_fence=job.lease_fence, failure_kind=_safe_failure_kind(error))
            else:
                await self._reschedule_pre_dispatch(
                    job, delay_seconds=1, failure_kind=_safe_failure_kind(error)
                )
        finally:
            try:
                await lease.release()
            except Exception as error:  # The lease expires by TTL if Redis is unavailable.
                log_metric("stage_failure", stage="lease_release", error_class=type(error).__name__)

    async def _purge_native_checkpoint(self, *, job: Any, access: StudentAccessContext, lease: Any) -> None:
        if self._native_memory is None:
            return
        # Scope comes only from this accepted native ledger row and the held
        # owner/channel lease. Never erase Raven history or approved facts.
        await lease.assert_held()
        await anyio.to_thread.run_sync(partial(self._native_memory.purge, access=access,
            site=job.site, channel_id=job.channel_id,
            selection_epoch=getattr(job, "rag_library_selection_version", None) or 0))

    async def _history_source(self, *, access: StudentAccessContext, job: Any, message_id: str, expected_role: str) -> Any:
        resolve = getattr(self._history, "resolve_verified_message", None)
        if not callable(resolve):
            raise NativeRavenHistoryUnavailable("native history resolver is unavailable")
        source = await anyio.to_thread.run_sync(
            partial(resolve, access=access, channel_id=job.channel_id, message_id=message_id, expected_role=expected_role),
            limiter=self._raven_limiter(),
        )

        if (
            not isinstance(source, VerifiedRavenSource) or source.owner_user_id != access.user_id
            or source.site != job.site or source.conversation_channel_id != job.channel_id
            or source.role != expected_role or source.message_id != message_id
            # Title work resolves its triggering user message directly and
            # must reject a source edit that raced after acceptance. Summary
            # work resolves an assistant receipt and verifies revision via its
            # delivered answer context instead.
            or (expected_role == "user" and source.source_revision != getattr(job, "source_revision", 0))
        ):
            raise NativeRavenSourceStale("native auxiliary source is not authorized")
        return source

    async def _assert_current_native_question(
        self,
        *,
        access: StudentAccessContext,
        job: Any,
        expected_content: str | None,
        expected_digest: str | None,
    ) -> Any:
        """Resolve the current user revision before derived metadata writes."""

        # B1 (2026-11-10): an image sent with no text has empty question text;
        # its source is still re-read and compared below.
        if not isinstance(expected_content, str):
            raise NativeRavenSourceStale("native auxiliary question is unavailable")
        source = await self._history_source(
            access=access,
            job=job,
            message_id=job.question_message_id,
            expected_role="user",
        )
        if (
            source.content != expected_content
            or source.question_digest != canonical_question_digest(expected_content)
            or (isinstance(expected_digest, str) and source.question_digest != expected_digest)
        ):
            raise NativeRavenSourceStale("native derived work no longer matches its triggering question")
        return source

    def _validate_native_history(
        self,
        sources: Any,
        *,
        access: StudentAccessContext,
        job: Any,
        expected_message_id: str,
        expected_role: str,
        expected_content: str | None = None,
        expected_digest: str | None = None,
        expected_source_revision: int | None = None,
    ) -> Any:
        """Accept only one contiguous, resolver-proven channel transcript."""


        if not isinstance(sources, tuple) or not sources:
            raise NativeRavenHistoryUnavailable("native history is unavailable")
        terminal = sources[-1]
        if (
            not isinstance(terminal, VerifiedRavenSource)
            or terminal.owner_user_id != access.user_id
            or terminal.site != job.site
            or terminal.conversation_channel_id != job.channel_id
            or terminal.message_id != expected_message_id
            or (
                expected_source_revision is not None
                and terminal.source_revision != expected_source_revision
            )
            or terminal.role != expected_role
            or (expected_content is not None and terminal.content != expected_content)
            or (expected_digest is not None and terminal.question_digest != expected_digest)
        ):
            raise NativeRavenSourceStale("native source changed or is not authorized")
        if any(
            not isinstance(item, VerifiedRavenSource)
            or item.owner_user_id != access.user_id
            or item.site != job.site
            or item.conversation_channel_id != job.channel_id
            or item.assigned_bot_id != terminal.assigned_bot_id
            or item.role not in {"user", "assistant"}
            for item in sources
        ):
            raise NativeRavenSourceStale("native history contains an unverified record")
        if any(
            (later.message_created_at, later.message_id) <= (earlier.message_created_at, earlier.message_id)
            for earlier, later in zip(sources, sources[1:])
        ):
            raise NativeRavenSourceStale("native history order is not trustworthy")
        return terminal

    async def _resolve_native_watermark(
        self, *, access: StudentAccessContext, channel_id: str, message_id: str, source: Any
    ) -> Any:

        resolve = getattr(self._history, "resolve_verified_message", None)
        if not callable(resolve):
            raise NativeRavenHistoryUnavailable("native history cannot verify a summary watermark")
        watermark = await anyio.to_thread.run_sync(
            partial(
                resolve,
                access=access,
                channel_id=channel_id,
                message_id=message_id,
                expected_role="assistant",
            ),
            limiter=self._raven_limiter(),
        )
        if (
            not isinstance(watermark, VerifiedRavenSource)
            or watermark.owner_user_id != access.user_id
            or watermark.site != source.site
            or watermark.conversation_channel_id != channel_id
            or watermark.assigned_bot_id != source.assigned_bot_id
            or watermark.role != "assistant"
            or watermark.message_id != message_id
            or watermark.message_created_at > source.message_created_at
        ):
            raise NativeRavenSourceStale("native summary watermark is not an owned prior assistant reply")
        return watermark

    async def _repo_call(self, method: str, **kwargs: Any) -> Any:
        def invoke() -> Any:
            with self._session_factory() as session:
                with session.begin():
                    if self._repository_factory is not None:
                        repository = self._repository_factory(session)
                    else:

                        repository = RagChatJobRepository(session)
                    return getattr(repository, method)(**kwargs)

        result = await _with_conflict_retry(method, invoke)
        _submit_trace_after_transition(getattr(self, "_trace_sink", None), method, kwargs, result)
        _log_job_transition(method, kwargs, result)
        return result

    def _load_native_memory(self, *, access: StudentAccessContext, site: str, channel_id: str) -> Any:
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            memory = ChatMemoryRepository(session)
            return memory.load_native_conversation_memory(
                access=access, site=site, channel_id=channel_id, fact_limit=24
            )

    def _touch_native_facts(self, *, access: StudentAccessContext, fact_ids: tuple[str, ...]) -> None:
        from scr.DB.crud.memory import ChatMemoryRepository

        with self._session_factory() as session:
            with session.begin():
                ChatMemoryRepository(session).touch_facts_used_in_prompt(access=access, fact_ids=[UUID(value) for value in fact_ids])


def _receipt_confirms_reply(delivery: Any, receipt: Any, requested_reply_id: UUID) -> bool:
    """Whether a delivery receipt names the reply this attempt requested.

    The bridge named the Raven reply after the deterministic reply id, so the
    receipt must carry exactly that name.  A client that declares
    ``assigns_reply_names`` (WS2, the Frappe REST delivery: Raven names a new
    message itself) instead echoes the requested id as
    ``requested_reply_message_id`` and returns Frappe's name, which must be a
    plain Raven identifier; that name is what the receipt records.
    """

    actual = getattr(receipt, "raven_reply_message_id", None)
    if not isinstance(actual, str):
        return False
    if getattr(delivery, "assigns_reply_names", False) is not True:
        return actual == str(requested_reply_id)
    return (
        getattr(receipt, "requested_reply_message_id", None) == str(requested_reply_id)
        and 0 < len(actual.encode("utf-8")) <= 255
        and actual == actual.strip()
        and not any(ord(character) < 32 or ord(character) == 127 for character in actual)
    )


#: The preview states that report a committed final job state: the ledger's
#: own (``JOB_DONE_STATES``) plus ``stale``, the preview's name for a delivery
#: that ``fail_delivery_terminal`` committed as ``failed``.
_JOB_DONE_PREVIEW_STATES: frozenset[str] = JOB_DONE_STATES | {"stale"}


class RavenJobDispatcher:
    """Processes ledger work with fenced short SQL operations around all I/O.

    It never retries an ambiguous model request.  A durable reply is reconciled
    before generation and after a crash window, then delivery is retried using
    the same answer and callback identifiers.
    """

    def __init__(
        self,
        *,
        session_factory: Any,
        chat_service: Any,
        delivery_client: DeliveryPort,
        settings: RavenJobRuntimeSettings,
        repository_factory: Callable[[Any], Any] | None = None,
        native_worker_store_factory: Callable[[], Any] | None = None,
        native_generation_handler: Callable[[Any], Awaitable[None]] | None = None,
        native_only: bool = True,
        stream_publisher: RavenStreamPublisher | None = None,
        trace_sink: JobTraceSink | None = None,
        model_readiness: ModelGatewayReadiness | None = None,
        gpu_gate: CachedReadinessGate | None = None,
        job_done_publisher: JobDonePublisher | None = None,
    ) -> None:
        self._session_factory = session_factory
        # Capacity review B2/B10 (2026-11-10): "job <id> ended", published
        # after the final state is committed, wakes a held mobile wait early.
        # ``None`` keeps the waiters on their polling alone.
        self._job_done_publisher = job_done_publisher
        self._chat = chat_service
        # Capacity plan 2026-11-09: the local ``gpu-control`` answer is reused
        # for ``RAVEN_JOB_GPU_GATE_CACHE_SECONDS`` instead of a blocking call
        # before every claim.
        self._gpu_gate = gpu_gate if gpu_gate is not None else CachedReadinessGate(
            local_gpu_gate.local_gpu_ready, cache_seconds=settings.capacity.gpu_gate_cache_seconds,
        )
        # Ledger-free ``/readyz`` probe for the cold-start wait.  ``None``
        # (every test double and any composition without a gateway URL)
        # keeps the previous behaviour exactly.
        self._model_readiness = model_readiness
        self._cold_pause = ColdStartClaimPause(margin_seconds=settings.capacity.cold_start_pause_margin_seconds)
        if not isinstance(settings.queue_wait, AnswerQueueWaitSettings):
            raise ValueError("the answer queue wait settings are required")
        # Jobs this process has already shown the one ``starting`` snapshot
        # for.  Only the snapshot is deduplicated here; "has this job waited"
        # is the durable ``failure_kind`` (``MODEL_WAIT_FAILURE_KINDS``).
        self._cold_start_announced: set[UUID] = set()
        # P11: the job-completion hand-off to the trace exporter seam.  The
        # default is the null sink, which queues and constructs nothing.
        self._trace_sink: JobTraceSink = trace_sink if trace_sink is not None else NULL_JOB_TRACE_SINK
        self._delivery = delivery_client
        self._settings = settings
        self._repository_factory = repository_factory
        # The legacy projection dispatcher (``native_only=False``: claim
        # ``chat_id IS NOT NULL`` work and generate into ``chats``/``messages``)
        # was retired with the non-native persistence mode.  The keyword stays
        # so an old composition is refused by name rather than silently
        # promoted to a native worker it never configured.
        if native_only is not True:
            raise ValueError("the legacy projection dispatcher was retired; only native_only=True is supported")
        # The store is injected only by the explicit native worker
        # composition; its absence is a construction error, never a fallback.
        self._native_worker_store_factory = native_worker_store_factory
        if native_worker_store_factory is None or native_generation_handler is None:
            raise ValueError("native dispatcher requires explicit native worker stores and generation handler")
        self._native_generation_handler = native_generation_handler
        self._native_only = True
        self._stream_publisher = stream_publisher
        self._stop = asyncio.Event()
        self._active_owners: set[str] = set()
        self._owner_guard = asyncio.Lock()
        self._preview_tasks: set[asyncio.Task[None]] = set()

    async def run_forever(self) -> None:
        """Run in the dedicated dispatcher process until it receives cancellation."""

        # Delivery gets its own loop, so a sustained answer backlog cannot
        # starve already-persisted replies.  Each loop claims work for up to
        # its own number of concurrent workers (capacity plan 2026-11-09):
        # ``RAVEN_JOB_DISPATCH_CONCURRENCY`` answers and
        # ``RAVEN_JOB_DELIVERY_CONCURRENCY`` deliveries.  One claimer per kind,
        # not one polling loop per slot, so an idle dispatcher of 300 slots
        # still asks the job table only once per polling interval.
        try:
            async with asyncio.TaskGroup() as group:
                group.create_task(self._generation_loop())
                group.create_task(self._delivery_loop())
        finally:
            await self._drain_preview_tasks()

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self) -> bool:
        """Claim one generation or delivery task. Useful for controlled workers/tests."""

        await self._quarantine_expired_generations()
        generation = await self._repo_call(
            "claim_next_generation",
            lease_seconds=self._settings.generation_lease_seconds,
            native_only=self._native_only,
        )
        if generation is not None:
            await self._run_claimed_generation(generation)
            return True
        delivery = await self._repo_call(
            "claim_next_delivery", lease_seconds=self._settings.delivery_lease_seconds, native_only=self._native_only
        )
        if delivery is not None:
            await self._run_claimed_delivery(delivery)
            return True
        notice = await self._claim_failure_notice()
        if notice is not None:
            await self._run_claimed_failure_notice(notice)
            return True
        return False

    async def _bounded_claim_loop(
        self, slots: int, claim: Callable[[], Awaitable[Callable[[], Awaitable[None]] | None]],
    ) -> None:
        """Keep up to ``slots`` claimed tasks running until ``stop``, then let them finish.

        ``claim`` returns the coroutine function that works one claimed task,
        or ``None`` when there is nothing to claim now (the loop then sleeps
        one polling interval).  A free slot is taken *before* claiming, so a
        claimed lease never waits for a worker. Expected source outages are isolated
        from other tasks; unexpected programming failures still stop the dispatcher.
        """

        free = asyncio.Semaphore(slots)

        async def work(run: Callable[[], Awaitable[None]]) -> None:
            try:
                await run()
            except (RavenNativeSourceUnavailable, NativeRavenHistoryUnavailable) as error:
                log_metric("stage_failure", stage="claimed_worker", error_class=type(error).__name__)
            finally:
                free.release()

        async with asyncio.TaskGroup() as running:
            while not self._stop.is_set():
                await free.acquire()
                try:
                    run = None if self._stop.is_set() else await claim()
                except Exception as error:
                    free.release()
                    if _transient_db_errno(error) is None:
                        raise
                    # Retries exhausted on a serialization conflict: the claim
                    # is tried again at the next poll; the dispatcher keeps running.
                    log_metric("stage_failure", stage="claimed", error_class=type(error).__name__,
                               error_code=f"db_conflict_{_transient_db_errno(error)}")
                    await asyncio.sleep(self._settings.polling_seconds)
                    continue
                except BaseException:
                    free.release()
                    raise
                if run is None:
                    free.release()
                    if not self._stop.is_set():
                        await asyncio.sleep(self._settings.polling_seconds)
                    continue
                running.create_task(work(run))

    async def _generation_loop(self) -> None:
        async def claim() -> Callable[[], Awaitable[None]] | None:
            await self._quarantine_expired_generations()
            if not await self._gpu_gate.ready():
                await asyncio.sleep(self._settings.capacity.gpu_gate_retry_seconds)
                return None
            if self._model_readiness is not None and self._cold_pause.active():
                # Wave 2.4: one probe instead of claiming and requeuing every
                # waiting question while the model starts.
                if await self._model_readiness.state(require_verified=True) == "starting":
                    await asyncio.sleep(self._settings.capacity.gpu_gate_retry_seconds)
                    return None
                self._cold_pause.resume()
            job = await self._repo_call(
                "claim_next_generation",
                lease_seconds=self._settings.generation_lease_seconds,
                native_only=self._native_only,
            )
            return None if job is None else partial(self._run_claimed_generation, job)

        await self._bounded_claim_loop(self._settings.concurrency, claim)

    async def _delivery_loop(self) -> None:
        async def claim() -> Callable[[], Awaitable[None]] | None:
            # Plan 2026-11-23, Part 3 (أ): both claims, on one connection.
            async with _db_stretch(getattr(self, "_session_factory", None)):
                job = await self._repo_call(
                    "claim_next_delivery", lease_seconds=self._settings.delivery_lease_seconds,
                    native_only=self._native_only,
                )
                if job is not None:
                    return partial(self._run_claimed_delivery, job)
                # Answers first; a failure notice is claimed only when no
                # persisted answer is waiting, so notices never delay a reply.
                notice = await self._claim_failure_notice()
            return None if notice is None else partial(self._run_claimed_failure_notice, notice)

        await self._bounded_claim_loop(self._settings.capacity.delivery_concurrency, claim)

    async def _claim_failure_notice(self) -> Any:
        """Claim one undelivered failure notice; repositories without it opt out."""

        def invoke() -> Any:
            with self._session_factory() as session:
                with session.begin():
                    claim = getattr(self._repository(session), "claim_next_failure_notice", None)
                    if not callable(claim):
                        return None
                    return claim(lease_seconds=self._settings.delivery_lease_seconds)

        return await anyio.to_thread.run_sync(invoke)

    async def _run_claimed_failure_notice(self, job: Any) -> None:
        """Deliver the closed failure notice for one terminally failed answer.

        Same signed callback, same deterministic reply name and the same wire
        shape as a delivered answer, so the bridge needs no change: it checks
        the source digest, inserts the bot message once and marks the handoff
        settled.  The text comes from ``failure_notice_text`` and carries no
        internal detail and no student text.  The job stays ``failed``.
        """

        with self._job_execution_span(job, "job_delivery"):
            started = time.monotonic()
            try:
                if job.kind != "answer" or job.chat_id is not None or not job.question_digest:
                    await self._repo_call("abandon_failure_notice", job_id=job.id, lease_fence=job.lease_fence)
                    return
                requested_reply_id = deterministic_reply_id(
                    job.site, job.channel_id, job.question_message_id, getattr(job, "source_revision", 0)
                )
                payload = RavenDeliveryCallback(
                    job_id=job.id,
                    owner_user_id=job.owner_user_id,
                    channel_id=job.channel_id,
                    question_message_id=job.question_message_id,
                    source_revision=getattr(job, "source_revision", 0),
                    reply_message_id=requested_reply_id,
                    question_digest=job.question_digest,
                    reply=failure_notice_text(getattr(job, "failure_kind", None)),
                    lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=[],
                )
                try:
                    receipt = await self._delivery.deliver(payload)
                except RavenDeliveryTerminal:
                    _stage_timing(job.id, "delivery_callback", started, outcome="failed")
                    await self._repo_call("abandon_failure_notice", job_id=job.id, lease_fence=job.lease_fence)
                    return
                except RavenDeliveryError as error:
                    _stage_timing(job.id, "delivery_callback", started, outcome="failed")
                    await self._repo_call(
                        "reschedule_failure_notice", job_id=job.id, lease_fence=job.lease_fence,
                        delay_seconds=self._delivery_retry_seconds(
                            job, error.retry_after_seconds, base_seconds=self._settings.failure_notice_retry_delay_seconds,
                        ),
                    )
                    return
                actual_name = getattr(receipt, "raven_reply_message_id", None)
                if not _receipt_confirms_reply(self._delivery, receipt, requested_reply_id):
                    await self._repo_call(
                        "reschedule_failure_notice", job_id=job.id, lease_fence=job.lease_fence,
                        delay_seconds=self._delivery_retry_seconds(
                            job, base_seconds=self._settings.failure_notice_retry_delay_seconds,
                        ),
                    )
                    return
                await self._repo_call(
                    "record_failure_notice_receipt", job_id=job.id, lease_fence=job.lease_fence,
                    raven_reply_message_id=actual_name,
                )
                _stage_timing(job.id, "delivery_callback", started)
            except Exception as error:
                if type(error).__name__ == "JobLeaseLost":
                    LOGGER.warning("raven_failure_notice_lease_lost job_id=%s", job.id)
                    return
                LOGGER.warning("raven_failure_notice_failed job_id=%s error_type=%s", job.id, type(error).__name__)

    async def _run_claimed_generation(self, job: Any) -> None:
        """Restore the accepted native trace before one worker attempt."""

        # Plan 2026-11-23, Part 3 (ب)2: the preflight and the preparation of this
        # attempt share their repeated reads (``RAVEN_JOB_ATTEMPT_MEMO_SECONDS``).
        with self._job_execution_span(job, "job_generation"), job_attempt_scope():
            await self._run_claimed_generation_in_span(job)

    async def _run_claimed_generation_in_span(self, job: Any) -> None:
        if getattr(job, "kind", None) == "answer":
            _trace_verification_event(getattr(self, "_trace_sink", None), job.id, "claim",
                attempts=getattr(job, "attempts", None), lease_fence=getattr(job, "lease_fence", None))
        claim_started = time.monotonic()
        # Plan 2026-11-23, Part 3 (أ): the two deadline checks after a claim, on one connection.
        async with _db_stretch(getattr(self, "_session_factory", None)):
            accepted_deadline = _native_library_accepted_deadline(job)
            if accepted_deadline is not None:
                expired = await self._repo_call(
                    "fail_native_library_pre_dispatch_if_deadline_exhausted",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    accepted_deadline=accepted_deadline,
                )
                if expired:
                    _stage_timing(job.id, "claim", claim_started, outcome="native_library_e2e_deadline_exceeded")
                    self._schedule_job_preview(job, "failed", state="failed")
                    return
            exhausted = await self._repo_call(
                "fail_pre_dispatch_if_budget_exhausted",
                job_id=job.id,
                lease_fence=job.lease_fence,
                max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
            )
        if exhausted:
            _stage_timing(job.id, "claim", claim_started, outcome="pre_dispatch_retry_exhausted")
            self._schedule_job_preview(job, "failed", state="failed")
            return
        # M13 T15: an assistant turn (marked at acceptance) never calls a
        # model, so it never waits for a cold one.  The wait itself is B4's.
        if (getattr(job, "rag_library_selection_json", None) is None
                and getattr(job, "answer_reason", None) not in ASSISTANT_TURN_REASONS
                and await self._defer_for_cold_model(job)):
            _stage_timing(job.id, "claim", claim_started, outcome="deferred")
            return
        if not await self._enter_owner(job.owner_user_id):
            _stage_timing(job.id, "claim", claim_started, outcome="deferred", accepted_to_claim_ms=_accepted_to_claim_ms(job))
            await self._reschedule_pre_dispatch(
                job,
                delay_seconds=self._settings.polling_seconds,
                failure_kind="owner_serialization",
            )
            return
        _stage_timing(job.id, "claim", claim_started, outcome="claimed", accepted_to_claim_ms=_accepted_to_claim_ms(job))
        try:
            if job.chat_id is not None:
                # Claims are filtered to ``chat_id IS NULL``, so this is
                # unreachable from the polling loops.  Keep the guard so a
                # hand-constructed or administrative legacy-projection job is
                # refused rather than handed to the native handler.
                raise RavenJobServiceError("legacy_projection_job_retired")
            await self._native_generation_handler(job)
        finally:
            await self._leave_owner(job.owner_user_id)

    def _model_wait_enabled(self, job: Any) -> bool:
        return (
            self._model_readiness is not None
            and self._settings.queue_wait.enabled
            and getattr(job, "kind", None) == "answer"
        )

    async def _defer_for_cold_model(self, job: Any) -> bool:
        """Wait out a starting model instead of failing the question.

        Asked once per claim, before any history, retrieval or model work:
        when the gateway reports its model upstream *starting*, the answer job
        waits in the durable queue (``wait_for_model``): it is rescheduled, no
        worker, owner slot or channel lease is held while it waits, and the
        student's stream gets one ``starting`` snapshot.  Any other readiness
        answer -- ready, unknown, unreachable, circuit open -- proceeds at
        once; a model that then refuses the work is waited for by the caller
        that saw the refusal.

        Once a job has waited (its durable ``failure_kind`` is a model wait,
        ``MODEL_WAIT_FAILURE_KINDS``, kept across claims by
        ``claim_next_generation``), the readiness is asked with
        ``require_verified``: a 200 that does not prove the upstream serving
        is then ``starting`` and the job keeps waiting, because the first
        question after idle once went on to a gateway 502 that way (M13 T4,
        2026-10-12).  The durable kind, not this process's memory, is the
        proof, so a restart or a second dispatcher keeps the guarantee.
        """

        if not self._model_wait_enabled(job):
            return False
        waited_before = (
            job.id in self._cold_start_announced
            or getattr(job, "failure_kind", None) in MODEL_WAIT_FAILURE_KINDS
        )
        state = await self._model_readiness.state(require_verified=waited_before)
        if state != "starting":
            return False
        return await self.wait_for_model(job, failure_kind=MODEL_COLD_START_FAILURE_KIND)

    async def wait_for_model(
        self,
        job: Any,
        *,
        failure_kind: ModelWaitFailureKind,
        generation_started: bool = False,
    ) -> bool:
        """Keep an answer in the durable queue until the model can take it.

        The one deadline is ``queue_wait.max_wait_seconds`` from the job's
        durable acceptance (``accepted_at``); no claim, retry or restart grants
        a second window.  Within it the job is rescheduled with the doubling
        backoff of ``answer_queue_wait.next_wait`` and ``failure_kind``
        recorded (``model_cold_start`` or ``model_capacity``); it counts as no
        provider rejection.  Past it the job fails with that same kind, which
        the failure notice path turns into the ordinary student-facing notice.

        ``generation_started`` is for a generation the gateway refused
        provably before dispatch (the job is ``generating``); only such a
        refusal may come here -- an unmarked generation failure may have
        reached the model and is never requeued.

        Returns ``False`` only when waiting does not apply (no readiness
        probe, a max wait of 0, or not an answer job); the caller then keeps
        its own failure path.  ``True`` means the job was requeued or failed.
        """

        if not self._model_wait_enabled(job):
            return False
        return await self.wait_in_queue(
            job, failure_kind=failure_kind, generation_started=generation_started, announce_cold_start=True,
        )

    async def wait_in_queue(
        self,
        job: Any,
        *,
        failure_kind: str,
        generation_started: bool = False,
        announce_cold_start: bool = False,
    ) -> bool:
        """Requeue an answer within the one queue deadline, or fail it at the deadline.

        The shared mechanics of every queue wait: a model wait
        (``wait_for_model``) and, B9, an answer waiting for its files
        (``file_staging``), which never asks for the model's readiness.  The
        deadline is ``queue_wait.max_wait_seconds`` from acceptance (0: no
        waiting, the job fails at once with ``failure_kind``).  Always
        ``True``: the job was requeued or failed.
        """

        decision = next_wait(
            accepted_at=getattr(job, "accepted_at", None),
            first_claimed_at=getattr(job, "first_pre_dispatch_at", None),
            now=datetime.now(timezone.utc),
            settings=self._settings.queue_wait,
        )
        if decision.expired:
            LOGGER.warning("raven_queue_wait_deadline_exceeded job_id=%s failure_kind=%s", job.id, failure_kind)
            await self._repo_call(
                "fail_generation_terminal" if generation_started else "fail_pre_dispatch",
                job_id=job.id,
                lease_fence=job.lease_fence,
                failure_kind=failure_kind,
            )
            self._schedule_job_preview(job, "failed", state="failed")
            return True
        reschedule = self._reschedule_known_rejection if generation_started else self._reschedule_pre_dispatch
        exhausted = await reschedule(
            job,
            delay_seconds=decision.delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=False,
        )
        if not exhausted and failure_kind == MODEL_COLD_START_FAILURE_KIND:
            now = datetime.now(timezone.utc)
            deadline = queue_deadline(
                accepted_at=getattr(job, "accepted_at", None),
                first_claimed_at=getattr(job, "first_pre_dispatch_at", None),
                now=now, settings=self._settings.queue_wait,
            )
            self._cold_pause.note_wait(seconds_to_deadline=(deadline - now).total_seconds())
        if announce_cold_start and not exhausted and job.id not in self._cold_start_announced:
            if len(self._cold_start_announced) >= 1_024:
                self._cold_start_announced.clear()
            self._cold_start_announced.add(job.id)
            self._schedule_job_preview(job, "snapshot", state="starting")
        return True

    async def _reschedule_pre_dispatch(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool = False,
    ) -> bool:
        """Requeue a definite no-dispatch failure within the durable budget."""


        result = await self._repo_call(
            "reschedule_pre_dispatch",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._settings.max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._schedule_job_preview(job, "failed", state="failed")
            return True
        return False

    async def _reschedule_known_rejection(
        self,
        job: Any,
        *,
        delay_seconds: float,
        failure_kind: str,
        counts_as_provider_rejection: bool,
    ) -> bool:
        """Requeue a known pre-provider rejection without exceeding policy."""


        result = await self._repo_call(
            "reschedule_known_rejection",
            job_id=job.id,
            lease_fence=job.lease_fence,
            delay_seconds=delay_seconds,
            failure_kind=failure_kind,
            counts_as_provider_rejection=counts_as_provider_rejection,
            max_provider_rejections=self._settings.max_provider_rejections,
            max_pre_dispatch_elapsed_seconds=self._settings.max_pre_dispatch_elapsed_seconds,
        )
        if result is PreDispatchRescheduleResult.EXHAUSTED:
            self._schedule_job_preview(job, "failed", state="failed")
            return True
        return False

    def _delivery_retry_seconds(self, job: Any, retry_after_seconds: float = 0, *, base_seconds: float | None = None) -> float:
        attempt = min(max(getattr(job, "attempts", 1) - 1, 0), 20)
        jitter = random.uniform(0, self._settings.delivery_retry_jitter_fraction) if attempt else 0
        base = self._settings.delivery_retry_delay_seconds if base_seconds is None else base_seconds
        backoff = base * 2 ** attempt * (1 + jitter)
        # An upstream minimum may exceed our local backoff cap.
        return max(retry_after_seconds, min(self._settings.delivery_retry_max_seconds, backoff))

    async def _run_claimed_delivery(self, job: Any) -> None:
        """Restore the accepted native trace before one delivery attempt."""

        with self._job_execution_span(job, "job_delivery"):
            await self._run_claimed_delivery_in_span(job)

    async def _run_claimed_delivery_in_span(self, job: Any) -> None:
        claim_started = time.monotonic()
        _stage_timing(job.id, "delivery_claim", claim_started, outcome="claimed")
        try:
            # Claims are filtered to native (``chat_id IS NULL``) jobs.  A
            # legacy-projection row can never be delivered: it would need the
            # retired ``messages`` table to read its stored reply.
            native_job = job.chat_id is None
            if (
                job.kind != "answer"
                or not isinstance(job.question, str)  # B1: an image question has empty text
                or not job.question_digest
                or not native_job
            ):
                await self._repo_call(
                    "fail_delivery_terminal", job_id=job.id, lease_fence=job.lease_fence, failure_kind="invalid_delivery"
                )
                self._schedule_job_preview(job, "failed", state="failed")
                return
            # Plan 2026-11-23, Part 3 (أ): the stored answer and its provenance, on one connection.
            async with _db_stretch(getattr(self, "_session_factory", None)):
                answer = await self._load_answer_for_delivery(job)
                if answer is None:
                    await self._repo_call(
                        "fail_delivery_terminal", job_id=job.id, lease_fence=job.lease_fence, failure_kind="missing_persisted_answer"
                    )
                    self._schedule_job_preview(job, "failed", state="failed")
                    return
                # Native jobs do not retain a projection reply UUID.  This value
                # is only a deterministic request name for Raven's existing
                # idempotent Message insert; it is never persisted as evidence.
                requested_reply_id = deterministic_reply_id(
                    job.site, job.channel_id, job.question_message_id, getattr(job, "source_revision", 0)
                )
                provenance = await self._native_worker_call(
                    "load_native_answer_lms_provenance_for_delivery", job_id=job.id, lease_fence=job.lease_fence)
            if provenance is None:
                await self._repo_call("fail_delivery_terminal", job_id=job.id, lease_fence=job.lease_fence,
                                      failure_kind="missing_lms_provenance")
                self._schedule_job_preview(job, "failed", state="failed")
                return
            payload = RavenDeliveryCallback(
                job_id=job.id,
                owner_user_id=job.owner_user_id,
                channel_id=job.channel_id,
                question_message_id=job.question_message_id,
                source_revision=getattr(job, "source_revision", 0),
                reply_message_id=requested_reply_id,
                question_digest=job.question_digest,
                reply=answer,
                lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=lms_groups_payload(provenance),
            )
            try:
                stage_started = time.monotonic()
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="started")
                receipt = await self._delivery.deliver(payload)
                _stage_timing(job.id, "delivery_callback", stage_started)
            except RavenDeliveryTerminal as error:
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="failed")
                await self._repo_call(
                    "fail_delivery_terminal",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    failure_kind="stale_source" if isinstance(error, RavenDeliveryStaleSource) else "delivery_source_gone",
                )
                self._schedule_job_preview(
                    job,
                    "failed",
                    state="stale" if isinstance(error, RavenDeliveryStaleSource) else "failed",
                )
            except RavenDeliveryError as error:
                _stage_timing(job.id, "delivery_callback", stage_started, outcome="failed")
                await self._repo_call(
                    "reschedule_delivery",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    delay_seconds=self._delivery_retry_seconds(job, error.retry_after_seconds),
                    failure_kind=_safe_failure_kind(error),
                )
            else:
                receipt_started = time.monotonic()
                _stage_timing(job.id, "delivery_receipt", receipt_started, outcome="started")
                actual_name = getattr(receipt, "raven_reply_message_id", None)
                if not _receipt_confirms_reply(self._delivery, receipt, requested_reply_id):
                    # A 2xx callback without the committed native
                    # Message.name cannot safely establish delivery.
                    await self._repo_call(
                        "reschedule_delivery",
                        job_id=job.id,
                        lease_fence=job.lease_fence,
                        delay_seconds=self._delivery_retry_seconds(job),
                        failure_kind="invalid_delivery_receipt",
                    )
                    return
                await self._native_worker_call(
                    "record_native_delivery_receipt_and_enqueue_followups",
                    job_id=job.id,
                    lease_fence=job.lease_fence,
                    access=StudentAccessContext(
                        user_id=job.owner_user_id, role="student", course_offering_ids=()
                    ),
                    actual_raven_reply_message_id=actual_name,
                    summary_job_id=deterministic_generation_job_id(
                        "summary", job.site, job.channel_id, job.question_message_id, getattr(job, "source_revision", 0)
                    ),
                )
                _stage_timing(job.id, "delivery_receipt", receipt_started)
                self._schedule_job_preview(job, "committed", state="delivered")
                self._submit_job_trace(job)
        except Exception as error:
            _stage_timing(job.id, "delivery", claim_started, outcome="failed")
            if type(error).__name__ == "JobLeaseLost":
                LOGGER.warning("raven_job_delivery_lease_lost job_id=%s", job.id)
                return
            LOGGER.warning("raven_job_delivery_failed job_id=%s error_type=%s", job.id, type(error).__name__)

    def _submit_job_trace(self, job: Any) -> None:
        """Hand one delivered job to the trace sink (P11).

        One synchronous ``put_nowait``: it cannot block delivery, and a sink
        failure is swallowed because a lost trace is acceptable and a failed
        delivery bookkeeping step is not.  The delivered receipt is the
        completion point of a delivered answer; every other terminal
        transition (a failed or uncertain job, a finished title or summary)
        is submitted by ``_submit_trace_after_transition`` (M8.2).
        """

        try:
            self._trace_sink.submit_job_completed(job.id)
        except Exception:
            pass

    async def _load_answer_for_delivery(self, job: Any) -> str | None:
        """Read only the deterministic stored native answer under the delivery fence."""

        return await self._native_worker_call(
            "load_native_answer_for_delivery", job_id=job.id, lease_fence=job.lease_fence
        )

    async def _native_worker_call(self, method: str, **kwargs: Any) -> Any:
        if self._native_worker_store_factory is None:
            raise RavenJobServiceError("native_worker_not_enabled")
        store = self._native_worker_store_factory()
        operation = getattr(store, method, None)
        if not callable(operation):
            raise RavenJobServiceError("native_worker_operation_unavailable")
        # Each store method is one fenced transaction; a serialization refusal
        # (MariaDB 1020/1213/1205) rolled it back whole, so it is retried
        # (found by the 2026-11-10 suite in delivery, ``select_rag_chat_jobs``).
        return await _with_conflict_retry(method, partial(operation, **kwargs))

    async def _repo_call(self, method: str, **kwargs: Any) -> Any:
        def invoke() -> Any:
            with self._session_factory() as session:
                with session.begin():
                    return getattr(self._repository(session), method)(**kwargs)

        result = await _with_conflict_retry(method, invoke)
        _submit_trace_after_transition(getattr(self, "_trace_sink", None), method, kwargs, result)
        _log_job_transition(method, kwargs, result)
        return result

    @contextmanager
    def _job_execution_span(self, job: Any, name: str) -> Iterator[None]:
        """Create an attempt child from durable lineage without blocking work.

        Legacy rows have no stored context.  They remain executable and get a
        local server UUID/root span for this attempt; no historical row is
        rewritten merely for observability.
        """

        request_id = _server_request_id(getattr(job, "request_id", None))
        span = None
        try:
            span = start_observability_span(
                name,
                traceparent=getattr(job, "traceparent", None),
                request_id=request_id,
                job_id=str(job.id),
            )
        except Exception:
            # Observability is additive: an SDK/exporter setup failure cannot
            # prevent a durable worker attempt from progressing.
            span = None
        try:
            # Plan 2026-11-10 (phase 1): one SQL summary line per attempt.
            with sql_job_summary(job_id=str(job.id), request_id=request_id):
                yield
        except BaseException as error:
            if span is not None:
                try:
                    span.end(error)
                except Exception:
                    pass
            raise
        else:
            if span is not None:
                try:
                    span.end()
                except Exception:
                    pass

    def _repository(self, session: Any) -> Any:
        if self._repository_factory is not None:
            return self._repository_factory(session)

        return RagChatJobRepository(session)

    async def _quarantine_expired_generations(self) -> None:
        # Plan 2026-11-23, Part 3: at most once per ``RAVEN_JOB_QUARANTINE_INTERVAL_SECONDS``.
        capacity = getattr(getattr(self, "_settings", None), "capacity", None)
        interval = getattr(capacity, "quarantine_interval_seconds", 0.0)
        now = time.monotonic()
        last = getattr(self, "_quarantine_swept_at", None)
        if interval > 0 and last is not None and now - last < interval:
            return
        self._quarantine_swept_at = now
        await self._repo_call("quarantine_expired_generations")

    def _schedule_job_preview(
        self,
        job: Any,
        event_type: str,
        *,
        text: str | None = None,
        state: str | None = None,
        answer_outcome: str | None = None,
        finish_reason: str | None = None,
        fallback_status: str | None = None,
        observation_kind: str | None = None,
    ) -> None:
        """Preview is never on the model/callback critical path.

        Every caller runs right after the durable transition it reports, so a
        final ``state`` here is already committed: the job-done hint goes out
        from this one place (``_announce_job_done``).
        """
        self._announce_job_done(job, state)
        task = asyncio.create_task(
            self._publish_job_preview(
                job,
                event_type,
                text=text,
                state=state,
                answer_outcome=answer_outcome,
                finish_reason=finish_reason,
                fallback_status=fallback_status,
                observation_kind=observation_kind,
            )
        )
        self._preview_tasks.add(task)
        task.add_done_callback(self._preview_tasks.discard)

    def _announce_job_done(self, job: Any, state: str | None) -> None:
        """Publish ``job_done:<id>`` for a committed final state; best effort, off the critical path."""

        if self._job_done_publisher is None or state not in _JOB_DONE_PREVIEW_STATES:
            return
        task = asyncio.create_task(self._job_done_publisher.publish(job.id))
        self._preview_tasks.add(task)
        task.add_done_callback(self._preview_tasks.discard)

    async def _drain_preview_tasks(self) -> None:
        """Observe finite preview tasks on worker shutdown without delaying it."""
        if not self._preview_tasks:
            return
        pending = tuple(self._preview_tasks)
        try:
            await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=0.5)
        except TimeoutError:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    async def _publish_job_preview(
        self,
        job: Any,
        event_type: str,
        *,
        text: str | None = None,
        state: str | None = None,
        answer_outcome: str | None = None,
        finish_reason: str | None = None,
        fallback_status: str | None = None,
        observation_kind: str | None = None,
    ) -> bool:
        """Best-effort fan-out after a durable transition; never changes recovery."""
        if self._stream_publisher is None or getattr(job, "kind", "answer") != "answer":
            return False
        started = time.monotonic()
        try:
            await self._stream_publisher.publish(
                RavenStreamEvent(
                    type=event_type,
                    seq=0,
                    job_id=job.id,
                    site=job.site,
                    owner_user_id=job.owner_user_id,
                    channel_id=job.channel_id,
                    question_message_id=job.question_message_id,
                    source_revision=getattr(job, "source_revision", 0),
                    question_digest=job.question_digest,
                    # Native jobs deliberately keep the callback-confirmed
                    # Raven name out of the ledger until delivery.  Preview
                    # events still carry the deterministic request name so a
                    # relay can correlate the same native handoff.
                    reply_message_id=(
                        job.reply_message_id
                        if job.reply_message_id is not None
                        else deterministic_reply_id(
                            job.site,
                            job.channel_id,
                            job.question_message_id,
                            getattr(job, "source_revision", 0),
                        )
                    ),
                    state=state,
                    text=text,
                    answer_outcome=answer_outcome,
                    finish_reason=finish_reason,
                    fallback_status=fallback_status,
                    observation_kind=observation_kind,
                )
            )
            if event_type != "delta":
                _stage_timing(job.id, f"preview_{event_type}_publish", started)
            return True
        except Exception as error:
            if event_type != "delta":
                _stage_timing(job.id, f"preview_{event_type}_publish", started, outcome="failed")
            LOGGER.warning("raven_stream_preview_unavailable job_id=%s error_type=%s", job.id, type(error).__name__)
            return False

    async def _enter_owner(self, owner_user_id: str) -> bool:
        async with self._owner_guard:
            if owner_user_id in self._active_owners:
                return False
            self._active_owners.add(owner_user_id)
            return True

    async def _leave_owner(self, owner_user_id: str) -> None:
        async with self._owner_guard:
            self._active_owners.discard(owner_user_id)


def create_native_raven_dispatcher(
    *,
    session_factory: Any,
    chat_service: Any,
    delivery_client: DeliveryPort,
    settings: RavenJobRuntimeSettings,
    history_provider: Any,
    stream_publisher: RavenStreamPublisher | None = None,
    repository_factory: Callable[[Any], Any] | None = None,
    native_store_factory: Callable[[], Any] | None = None,
    library_context_assembler: Any | None = None,
    image_resolver: Any | None = None,
    native_answer_evidence_factory: Callable[[Any], Any] | None = None,
    native_memory: Any | None = None,
    trace_sink: JobTraceSink | None = None,
    model_readiness: ModelGatewayReadiness | None = None,
    course_catalog: Any | None = None,
    pending_files: PendingFileStates | None = None,
    thread_limiters: DispatcherThreadLimiters | None = None,
    job_done_publisher: JobDonePublisher | None = None,
) -> RavenJobDispatcher:
    """Compose the native-only worker from explicit trusted ports.

    No environment fallback attempts to read Raven directly.  A deployment
    must inject its site-bound verified history provider; otherwise native
    mode stays unavailable rather than reverting to the old projection path.
    """

    if history_provider is None:
        raise ValueError("native dispatcher requires a verified Raven history provider")
    if native_store_factory is None:

        native_store_factory = lambda: RagChatJobNativeStore(session_factory)
    handler = NativeRavenJobGenerationHandler(
        session_factory=session_factory,
        chat_service=chat_service,
        history_provider=history_provider,
        native_store_factory=native_store_factory,
        repository_factory=repository_factory,
        library_context_assembler=library_context_assembler,
        image_resolver=image_resolver,
        native_answer_evidence_factory=native_answer_evidence_factory,
        native_memory=native_memory,
        max_provider_rejections=settings.max_provider_rejections,
        max_pre_dispatch_elapsed_seconds=settings.max_pre_dispatch_elapsed_seconds,
        trace_sink=trace_sink,
        course_catalog=course_catalog,
        prompt_settings=getattr(settings, "prompt", None),
        answer_quality=getattr(settings, "answer_quality", None),
        turn_analysis=getattr(settings, "turn_analysis", None),
        summary_precheck=_environment_bool("RAVEN_SUMMARY_PRECHECK_ENABLED", False),
        generation_min_remaining_seconds=settings.generation_min_remaining_seconds,
        citation_support=getattr(settings, "citation_support", None),
        citation_attribution=getattr(settings, "citation_attribution", None),
        turn_search=getattr(settings, "turn_search", None),
        answer_pivot=getattr(settings, "answer_pivot", None),
        pending_files=pending_files,
        thread_limiters=thread_limiters,
    )
    dispatcher = RavenJobDispatcher(
        session_factory=session_factory,
        chat_service=chat_service,
        delivery_client=delivery_client,
        settings=settings,
        repository_factory=repository_factory,
        native_worker_store_factory=native_store_factory,
        native_generation_handler=handler,
        native_only=True,
        stream_publisher=stream_publisher,
        trace_sink=trace_sink,
        model_readiness=model_readiness,
        job_done_publisher=job_done_publisher,
    )
    handler.attach_preview_dispatcher(dispatcher)
    return dispatcher


def _answer_fields(value: Any) -> tuple[str, int | None]:
    if isinstance(value, str):
        return value, None
    text = getattr(value, "text", None)
    output_tokens = getattr(value, "output_tokens", None)
    if not isinstance(text, str):
        raise ValueError("invalid_model_answer")
    return text, output_tokens if type(output_tokens) is int and output_tokens >= 0 else None


def _study_answer_incomplete(outcome: Any, quality: AnswerQualitySettings, *, applies: bool) -> bool | None:
    """Whether a kept study answer is incomplete (plan 2026-11-08 A3); ``None`` when unknown or not applicable."""

    if not applies:
        return None
    finish_reason, output_tokens = _call_facts(outcome)
    if output_tokens is None:
        return None
    return incomplete_answer(finish_reason, output_tokens, quality) is not None


def _call_facts(outcome: Any) -> tuple[str | None, int | None]:
    """The finish reason and output-token count a model call reported (``None`` when unknown)."""

    if isinstance(outcome, str):
        return None, None
    _, output_tokens = _answer_fields(outcome)
    return _native_finish_reason(getattr(outcome, "finish_reason", None)), output_tokens


def _native_finish_reason(value: object) -> str | None:
    """Collapse provider output to the durable, UI-safe finite vocabulary."""
    if value is None:
        return "unknown"
    if not isinstance(value, str):
        return "unknown"
    normalized = value.strip().lower()
    if normalized in {"stop", "length", "content_filter"}:
        return normalized
    return "unknown"


def _native_answer_decision(
    *,
    outcome: str,
    prompt_version: str,
    library_context: Any | None,
    citation_valid_count: int,
    citation_unknown_count: int,
    finish_reason: str | None,
    citation_unknown_overflow: bool = False,
    citation_valid_labels: tuple[str, ...] = (),
    answer_text: str | None = None,
    observation_kind: str | None = None,
    response_kind: str | None = None,
    service_grounding_outcome: str | None = None,
    regeneration_reason: str | None = None,
    answer_incomplete: bool | None = None,
    citation_support: Any | None = None,
    pivot_status: str | None = None,
):
    """Build a bounded terminal snapshot from server-derived worker state.

    ``citation_support`` is the record-only ``CitationSupportRecord`` of plan
    2026-11-08 A6 (``None`` when the check is off).
    """
    optional = {
        "regeneration_reason": regeneration_reason,
        "answer_incomplete": answer_incomplete,
        **(citation_support.decision_fields() if citation_support is not None else {}),
        "pivot_status": pivot_status,
    }

    if outcome in {"no_context", "clarification"}:
        decision = getattr(library_context, "decision", None)
        return NativeAnswerDecision(
            outcome=outcome, finish_reason=None, citation_status="not_applicable",
            valid_citation_count=0, unknown_citation_count=0, source_count=0,
            threshold_status=_decision_threshold_status(getattr(decision, "threshold_status", None)),
            post_processing_status=_decision_post_processing_status(getattr(decision, "post_processing_status", None)),
            query_status=_decision_query_status(getattr(library_context, "query_rewrite_status", None)),
            fallback_status=outcome, prompt_version=prompt_version,
            cited_sentence_count=0, answer_sentence_count=0, sentence_count_overflow=False,
            lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=(),
        )
    decision = getattr(library_context, "decision", None)
    # The prompt may have trimmed retrieved context to fit the real serving
    # budget.  Terminal counts and citation validation must describe only the
    # sources actually sent to the model, never the wider retrieval result.
    prompt = getattr(library_context, "prompt", None)
    sources = tuple(getattr(prompt, "sources", ()) or ())
    threshold = _decision_threshold_status(getattr(decision, "threshold_status", None))
    post = _decision_post_processing_status(getattr(decision, "post_processing_status", None))
    query = _decision_query_status(getattr(library_context, "query_rewrite_status", None))
    fallback = (
        "reranker_fallback" if post in {"reranker_fallback", "reranker_fallback_neighbors", "reranker_fallback_neighbor_fallback"}
        else "rewrite_fallback" if query in {"rewrite_unavailable_fallback", "rewrite_fallback"}
        else "none"
    )
    if outcome == "outside_sources":
        # M5.3: a completed model answer that displays no citation.  With no
        # source sent it is the general-knowledge answer to a no-context
        # question; otherwise none of the sent sources was cited.
        _, answer_sentence_count, sentence_count_overflow = _citation_sentence_coverage(answer_text, ())
        return NativeAnswerDecision(
            outcome="outside_sources", finish_reason=finish_reason or "unknown",
            lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=lms_groups_from_sources(sources),
            citation_status=(
                "unknown_stripped_overflow" if citation_unknown_overflow
                else "unknown_stripped" if citation_unknown_count
                else "missing" if sources
                else "not_applicable"
            ),
            valid_citation_count=0,
            unknown_citation_count=citation_unknown_count, source_count=len(sources),
            threshold_status=threshold, post_processing_status=post, query_status=query,
            fallback_status=fallback if sources else "no_context", prompt_version=prompt_version,
            cited_sentence_count=0,
            answer_sentence_count=answer_sentence_count,
            sentence_count_overflow=sentence_count_overflow,
            observation_kind=None, response_kind=response_kind, service_grounding_outcome=service_grounding_outcome,
            **optional,
        )
    cited_sentence_count, answer_sentence_count, sentence_count_overflow = _citation_sentence_coverage(
        answer_text, citation_valid_labels,
    )
    return NativeAnswerDecision(
        outcome="model", finish_reason=finish_reason or "unknown",
        lms_access_contract=LMS_ACCESS_CONTRACT, lms_source_lessons=lms_groups_from_sources(sources),
        citation_status=(
            "unknown_stripped_overflow" if citation_unknown_overflow
            else "unknown_stripped" if citation_unknown_count
            else "valid" if citation_valid_count
            else "missing" if sources
            else "not_applicable"
        ),
        valid_citation_count=citation_valid_count,
        unknown_citation_count=citation_unknown_count, source_count=len(sources),
        threshold_status=threshold, post_processing_status=post, query_status=query,
        fallback_status=fallback, prompt_version=prompt_version,
        cited_sentence_count=cited_sentence_count,
        answer_sentence_count=answer_sentence_count,
        sentence_count_overflow=sentence_count_overflow,
        observation_kind=observation_kind, response_kind=response_kind,
        **optional,
    )


def _citation_sentence_coverage(answer: str | None, valid_labels: tuple[str, ...]) -> tuple[int, int, bool]:
    """Count sentence-level valid-citation coverage without grading claims.

    The result is a bounded mechanical indicator only.  It does not establish
    whether a cited sentence is medically accurate or supported by its source.
    """

    if not isinstance(answer, str) or not answer.strip():
        return 0, 0, False
    labels = {item for item in valid_labels if isinstance(item, str) and re.fullmatch(r"S[1-9][0-9]*", item)}
    # Providers conventionally append [S1] after a sentence terminator; the one
    # splitter (``scr.shared.citation_support``, plan 2026-11-08 A6) moves it
    # before the terminator so it still belongs to the factual sentence.
    sentences = answer_sentences(answer)
    raw_total = len(sentences)
    raw_cited = sum(
        1 for sentence in sentences
        if any(f"[{label}]" in sentence for label in labels)
    )
    overflow = raw_total > 255 or raw_cited > 255
    return min(raw_cited, 255), min(raw_total, 255), overflow


def _decision_threshold_status(value: object) -> str:
    if value == "not_configured":
        return "not_configured"
    if value == "configured":
        return "configured"
    if isinstance(value, str) and value.startswith("evaluated:"):
        return "evaluated"
    return "not_applicable"


def _decision_post_processing_status(value: object) -> str:
    valid = {
        "vector_baseline", "reranked", "reranker_fallback", "vector_neighbors", "reranker_fallback_neighbors",
        "neighbor_fallback", "reranked_neighbor_fallback", "reranker_fallback_neighbor_fallback",
    }
    return value if value in valid else "not_applicable"


def _decision_query_status(value: object) -> str:
    valid = {"deterministic_baseline", "rewrite_used", "rewrite_unavailable_fallback", "rewrite_fallback"}
    return value if value in valid else "not_applicable"


def _native_summary_prefix(
    records: list[Any], *, source_byte_budget: int, select_records: Callable[..., list[Any]]
) -> list[Any]:
    """Return only a complete, assistant-terminated native summary prefix."""

    selected = select_records(records, source_byte_budget=source_byte_budget)
    if not selected:
        raise NativeRavenHistoryUnavailable("native summary has no bounded source records")
    # A state watermark names an assistant Raven message.  Never advance it
    # to a user-only suffix that the model has not paired with a response.
    last_assistant = max((index for index, item in enumerate(selected) if item.role == "assistant"), default=-1)
    if last_assistant < 0:
        raise NativeRavenHistoryUnavailable("native summary has no complete assistant boundary")
    return selected[: last_assistant + 1]


def _v10_answer_messages(prompt: Any, plan: Any) -> list[ChatMessage]:
    """The v10 answer messages, with the plan inserted when there is one."""
    planned = with_question_plan(prompt, plan) if plan is not None else prompt
    return [ChatMessage(role=role, content=content) for role, content in planned.messages]


async def _generate_with_telemetry(
    llm: Any,
    *,
    user_id: str,
    chat_id: UUID,
    messages: list[ChatMessage],
    invocation: ModelInvocation,
    on_delta: Callable[[str], Any] | None = None,
    response_format: dict[str, Any] | None = None,
    sampling: Any | None = None,
    min_tokens: int | None = None,
    max_tokens: int | None = None,
) -> Any:
    arguments: dict[str, Any] = {
        "user_id": user_id, "chat_id": chat_id, "messages": messages, "invocation": invocation,
    }
    if response_format is not None:
        arguments["response_format"] = response_format
    if min_tokens:
        # Plan 2026-11-08 A1: the study-answer floor, set by the caller only
        # for a study route (``_study_answer_min_tokens``).
        arguments["min_tokens"] = min_tokens
    if max_tokens:
        # Plan 2026-11-08 A8: the translation call's own ceiling.
        arguments["max_tokens"] = max_tokens
    if sampling is not None:
        # The one regeneration never streams (plan 2026-11-08).
        arguments["sampling"] = sampling
    if on_delta is not None:
        # The chat-only LangGraph adapter owns the streaming transport shape;
        # the durable worker remains responsible only for fences and storage.
        from scr.integrations.raven_chat_service import stream_chat_answer

        return await stream_chat_answer(
            llm,
            **arguments,
            on_delta=on_delta,
        )
    from scr.integrations.raven_chat_service import _generate_with_telemetry as generate_answer
    return await generate_answer(llm, **arguments)


#: Job transitions after which no model call and no delivery follows for that
#: job (M8.2 review).  ``model_runs`` used to keep every call, whatever its
#: outcome; the in-process facts are exported only when the job is handed to
#: the trace sink, and before this only a delivered answer was.  Each of these
#: is submitted once, right after its transaction commits, so a failed or
#: uncertain answer and every title or summary call reach the trace too.
#: ``skip_native_summary_if_fenced`` (no model call) and the bulk
#: ``quarantine_expired_generations`` (no job id) are deliberately absent.
_TRACE_TERMINAL_TRANSITIONS = frozenset({
    "mark_ambiguous_failure",
    "fail_generation_terminal",
    "fail_pre_dispatch",
    "fail_delivery_terminal",
    "complete_native_summary_if_fenced",
})
#: Requeues that end the job when the durable pre-dispatch budget is spent.
_TRACE_TERMINAL_WHEN_EXHAUSTED = frozenset({"reschedule_pre_dispatch", "reschedule_known_rejection"})
#: Budget/deadline checks that fail the job when they return ``True``.
_TRACE_TERMINAL_WHEN_TRUE = frozenset({
    "fail_pre_dispatch_if_budget_exhausted",
    "fail_native_library_pre_dispatch_if_deadline_exhausted",
})


def _trace_verification_event(sink, job_id, event, **values):
    try:
        if getattr(sink, "captures_full_text", False) is not True:
            return None
        record = getattr(sink, "record_verification_event", None)
        return record(job_id, event, **values) if callable(record) else None
    except Exception:
        return None


def _trace_prompt_context(token, library_context):
    if type(token) is not UUID:
        return None
    try:
        prompt = None if library_context is None else library_context.prompt
        return capture_prompt_context(() if prompt is None else prompt.sources)
    except Exception:
        return capture_prompt_context(None)


def _submit_trace_after_transition(sink: Any, method: str, kwargs: Mapping[str, Any], result: Any) -> None:
    """Hand a job that just reached a terminal state to the trace sink.

    One ``put_nowait`` (``JobTraceSink.submit_job_completed``): it never
    blocks or raises.  With tracing disabled the null sink drops it.
    """

    try:
        terminal = (
            method in _TRACE_TERMINAL_TRANSITIONS
            or (method in _TRACE_TERMINAL_WHEN_EXHAUSTED and result is PreDispatchRescheduleResult.EXHAUSTED)
            or (method in _TRACE_TERMINAL_WHEN_TRUE and result is True)
        )
        job_id = kwargs.get("job_id")
        if method in _TRACE_TERMINAL_WHEN_EXHAUSTED and result is PreDispatchRescheduleResult.REQUEUED:
            _trace_verification_event(sink, job_id, "requeue", lease_fence=kwargs.get("lease_fence"))
            # Tracing coverage (2026-11-01): each requeue and its delay, so a
            # model wait (cold start or capacity) shows as ``model_cold_start_wait``.
            record_requeue = getattr(sink, "record_requeue", None)
            if callable(record_requeue):
                record_requeue(
                    job_id, failure_kind=kwargs.get("failure_kind"), delay_seconds=kwargs.get("delay_seconds"),
                )
        if terminal and job_id is not None:
            sink.submit_job_completed(job_id)
    except Exception:
        pass


#: MariaDB's transient refusals (1020/1205/1213) are defined once in
#: ``scr.DB.transient_errors``; each repository call is one whole transaction
#: that was rolled back, so a retry is safe (plan 2026-11-10).
_CONFLICT_RETRIES = 3
_CONFLICT_BACKOFF_SECONDS = 0.05
_transient_db_errno = transient_db_errno


#: ``_acquire_channel_lease``: the lease store failed and the job was requeued.
_LEASE_STORE_DOWN = object()


def _db_stretch(session_factory: Any) -> Any:
    """One pinned connection for consecutive database-only calls (plan 2026-11-23, Part 3 (أ))."""

    pinned = getattr(session_factory, "pinned_async", None)
    return pinned() if callable(pinned) else nullcontext()


async def _with_conflict_retry(method: str, invoke: Callable[[], Any]) -> Any:
    """Run one repository transaction, retrying a transient serialization refusal."""

    for attempt in range(_CONFLICT_RETRIES + 1):
        try:
            return await anyio.to_thread.run_sync(invoke)
        except Exception as error:
            errno = _transient_db_errno(error)
            if errno is None or attempt == _CONFLICT_RETRIES:
                raise
            log_metric(
                "stage_failure", stage="retry", error_class=type(error).__name__,
                error_code=f"db_conflict_{errno}", attempts=attempt + 1, transition=method,
            )
            await anyio.sleep(_CONFLICT_BACKOFF_SECONDS * (2 ** attempt) * (0.5 + random.random()))
    raise AssertionError("unreachable")


_TRANSITION_PREFIXES = ("accept", "claim", "mark_", "fail", "complete", "reschedule", "requeue", "deliver", "record_delivery", "cancel", "supersede", "release")


def _log_job_transition(method: str, kwargs: Mapping[str, Any], result: Any) -> None:
    """One ``job_transition`` line per durable state change (plan 2026-11-10, phase 1).

    Only code identifiers leave: the repository method, the job id, the stored
    failure kind and a result label.  Reads are not transitions and are skipped.
    """

    try:
        if not method.startswith(_TRANSITION_PREFIXES):
            return
        if result is None and method.startswith("claim"):
            # An idle poll that claimed nothing is not a transition; logging
            # it wrote two lines every 0.25 s with no work at all.
            return
        job_id = kwargs.get("job_id") or getattr(result, "id", None) or getattr(getattr(result, "job", None), "id", None)
        fields: dict[str, Any] = {"transition": method}
        if job_id is not None:
            fields["job_id"] = str(job_id)
        failure_kind = kwargs.get("failure_kind")
        if isinstance(failure_kind, str):
            fields["transition_failure_kind"] = failure_kind.lower()
        if isinstance(result, Enum):
            fields["transition_result"] = str(result.name).lower()
        elif isinstance(result, bool):
            fields["transition_result"] = "applied" if result else "not_applied"
        elif result is None:
            fields["transition_result"] = "none"
        status = getattr(result, "status", None)
        if isinstance(status, str):
            fields["status"] = status
        attempts = getattr(result, "attempts", None)
        if isinstance(attempts, int):
            fields["attempts"] = attempts
        log_metric("job_transition", **fields)
    except Exception:
        pass


def _job_with(job: Any, **values: Any) -> Any:
    """A copy of a claimed job with ``values`` replaced (the claim DTO is frozen)."""

    if is_dataclass(job) and not isinstance(job, type):
        return _dataclass_replace(job, **values)
    copied = copy.copy(job)
    for name, value in values.items():
        setattr(copied, name, value)
    return copied


def _safe_failure_kind(error: BaseException) -> str:
    # Database validation bounds this field. Never use exception text, which
    # can contain student content or an upstream address.
    name = type(error).__name__.lower()
    return (name[:60] or "runtime_failure")


#: The ``failure_kind`` values a model wait writes (``scr.DB.crud.jobs``).
#: ``COLD_MODEL_FAILURE_KIND`` keeps its earlier name for its readers.
COLD_MODEL_FAILURE_KIND = MODEL_COLD_START_FAILURE_KIND
CAPACITY_MODEL_FAILURE_KIND = MODEL_CAPACITY_FAILURE_KIND
#: Gateway answers that mean its model upstream is not serving yet: 502
#: unreachable, 503 not ready (or its pool's circuit open), 504 not ready
#: before the gateway's retry deadline (``scr/gpu_modal/gateway/app.py``
#: ``_failure_reason``).  A 503 is taken marked ``not-dispatched`` or not,
#: because the gateway relays an upstream 503 unmarked once its own short
#: cold-start retries run out (``_post_with_cold_start_retry``), which is
#: exactly the cold case.  Retrieval is never irreversible, so repeating it
#: within the queue deadline is safe; the deadline bounds the repeats.
COLD_MODEL_GATEWAY_STATUSES = frozenset({502, 503, 504})
#: A gateway refusal for capacity (pool full, rate limit).  Only a refusal
#: marked ``not-dispatched`` counts; any other 429 keeps its failure path.
CAPACITY_MODEL_GATEWAY_STATUSES = frozenset({429})
#: ``scr.stores.embeddings.gateway_admission.GATEWAY_STATUS_ATTRIBUTE`` and
#: ``GATEWAY_NOT_DISPATCHED_ATTRIBUTE``, read by name: ``answering`` may not
#: import the gateway clients' module.
_GATEWAY_STATUS_ATTRIBUTE = "gateway_status_code"
_GATEWAY_NOT_DISPATCHED_ATTRIBUTE = "gateway_not_dispatched"


def _model_wait_kind_for_upstream_failure(error: LibraryRetrievalUnavailable) -> ModelWaitFailureKind | None:
    """Which model wait a retrieval failure calls for, or ``None`` for none.

    Only a gateway answer qualifies, which the embedding and rerank clients
    record on their error (``gateway_status_code``, and
    ``gateway_not_dispatched`` for a marked refusal): 502/503/504 is a cold
    or unavailable upstream (``model_cold_start``); a marked 429 is a busy one
    (``model_capacity``).  The gateway turns its own failure to reach the
    upstream into a 502, so an ``httpx.ConnectError`` seen *here* means this
    process could not reach the gateway, Qdrant or another service: that is
    not the model, and it keeps the bounded transient path.  The chain is
    followed through ``__cause__`` and, where a wrapper raised ``from None``
    (the reranker), through the suppressed ``__context__``.  Anything else --
    a malformed response, a configuration or provenance error, a transport
    failure -- keeps its existing path.
    """

    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        status = getattr(current, _GATEWAY_STATUS_ATTRIBUTE, None)
        if status in COLD_MODEL_GATEWAY_STATUSES:
            return MODEL_COLD_START_FAILURE_KIND
        if status in CAPACITY_MODEL_GATEWAY_STATUSES and getattr(current, _GATEWAY_NOT_DISPATCHED_ATTRIBUTE, False) is True:
            return MODEL_CAPACITY_FAILURE_KIND
        if current.__cause__ is not None:
            current = current.__cause__
        elif current.__suppress_context__:
            current = current.__context__
        else:
            current = None
    return None


def _model_wait_kind_for_admission_rejection(error: GatewayAdmissionRejected) -> ModelWaitFailureKind:
    """A marked generation refusal: ``429`` is capacity, anything else a cold model."""

    if getattr(error, "status_code", None) in CAPACITY_MODEL_GATEWAY_STATUSES:
        return MODEL_CAPACITY_FAILURE_KIND
    return MODEL_COLD_START_FAILURE_KIND


def _is_transient_library_transport_failure(error: LibraryRetrievalUnavailable) -> bool:
    """Return true only for a causal HTTP transport failure.

    ``LibraryRetrievalUnavailable`` deliberately hides source/configuration and
    provenance details from callers.  Its explicit cause still preserves the
    local provider/Qdrant transport error.  Retrying every unavailable error
    would repeat malformed snapshots, revoked grants, bad gateway
    configuration, or invalid vector provenance.  In particular,
    ``UnsupportedProtocol`` and ``LocalProtocolError`` also inherit
    ``httpx.TransportError`` but are deterministic local configuration errors.
    Only network, remote-protocol, and timeout causes are retryable.
    """

    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)):
            return True
        # qdrant-client wraps its transport error as ``ResponseHandlingException(e)``
        # without ``from``: the cause is its ``source`` (a parse error there stays
        # terminal, because only the httpx types above are retryable).
        source = getattr(current, "source", None)
        cause = current.__cause__ if current.__cause__ is not None else source
        current = cause if isinstance(cause, BaseException) else None
    return False


def _stage_timing(
    job_id: UUID,
    stage: str,
    started: float,
    *,
    run_id: UUID | None = None,
    outcome: str = "completed",
    accepted_to_claim_ms: int | None = None,
) -> None:
    """Emit one content-free worker timing event from a monotonic local clock.

    ``native_first_delta`` means the worker received its first answer delta;
    it is not GPU time-to-first-token.  Accepted-to-claim elapsed time is
    omitted unless the claimed ledger snapshot carries a trusted acceptance
    timestamp; retries are not first-attempt queue wait.
    """

    phase = stage if stage in _SAFE_JOB_PHASES else "unknown"
    if phase == "accept":
        safe_stage = "job_accept"
    elif phase.startswith("delivery"):
        safe_stage = "job_delivery"
    elif phase.startswith("preview") or phase == "native_first_delta":
        safe_stage = "stream"
    else:
        safe_stage = "job_generation"
    # Plan 2026-11-10 phase 1: every ending that is not a completion is a
    # failure (an expired deadline used to be logged as success), and the
    # exact ending travels as ``error_code`` so a log search finds it.
    safe_outcome = "cancelled" if outcome == "cancelled" else (
        "failure" if outcome in _FAILED_STAGE_OUTCOMES or outcome.endswith(_FAILED_STAGE_SUFFIXES) else "success"
    )
    status = {
        "claimed": "claimed",
        "deferred": "pending",
        "failed": "failed",
        "pre_dispatch_retry_exhausted": "failed",
        "cancelled": "cancelled",
    }.get(outcome)
    fields: dict[str, Any] = {
        "stage": safe_stage,
        "job_phase": phase,
        "job_id": str(job_id),
        "outcome": safe_outcome,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
    }
    if status is not None:
        fields["status"] = status
    if run_id is not None:
        fields["run_id"] = str(run_id)
    if accepted_to_claim_ms is not None:
        fields["queue_delay_ms"] = accepted_to_claim_ms
    if safe_outcome != "success":
        fields["error_code"] = outcome
    log_metric("stage_end", **fields)


_FAILED_STAGE_OUTCOMES = frozenset({"failed", "pre_dispatch_retry_exhausted"})
_FAILED_STAGE_SUFFIXES = ("_failed", "_exceeded", "_exhausted")


_SAFE_JOB_PHASES = frozenset(
    {
        "accept",
        "claim",
        "prepare",
        "memory",
        "gateway",
        "persist",
        "native_history",
        "native_memory_load",
        "native_memory_assemble",
        "native_model_call",
        "native_question_plan",
        "native_turn_analysis",
        "native_attachment_reference",
        "native_persist",
        "native_first_delta",
        "delivery_claim",
        "delivery_callback",
        "delivery_receipt",
        "delivery",
        "preview_snapshot_publish",
        "preview_started_publish",
        "preview_delta_publish",
        "preview_generation_finished_publish",
        "preview_committed_publish",
        "preview_failed_publish",
        "preview_uncertain_publish",
    }
)


def _server_request_id(value: Any) -> str:
    """Return a server-owned UUID, never a browser-selected correlation ID."""

    if isinstance(value, str):
        try:
            if str(UUID(value)) == value:
                return value
        except (TypeError, ValueError, AttributeError):
            pass
    return str(uuid4())


def _accepted_to_claim_ms(job: Any, *, now: datetime | None = None) -> int | None:
    """Return accepted-to-claim elapsed time only from an aware ledger timestamp."""

    accepted_at = getattr(job, "accepted_at", None)
    if not isinstance(accepted_at, datetime) or accepted_at.tzinfo is None:
        return None
    reference = now if now is not None else datetime.now(timezone.utc)
    if reference.tzinfo is None:
        return None
    elapsed = (reference.astimezone(timezone.utc) - accepted_at.astimezone(timezone.utc)).total_seconds() * 1000
    return max(0, int(elapsed))


def _summary_text_and_output_tokens(result: Any) -> tuple[str, int | None]:
    """Keep non-telemetry test clients compatible without fabricating usage."""

    text = getattr(result, "text", result)
    output_tokens = getattr(result, "output_tokens", None)
    return str(text), output_tokens if type(output_tokens) is int and output_tokens >= 0 else None


def _positive_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be numeric") from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


def _positive_int(name: str, default: str) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


# Retained for the stage toggles below, which are ordinary on/off feature
# flags.  Index-profile and library-mount gates deliberately do NOT use it:
# they go through the strict ``scr.shared.env_flags`` seam instead.
def _environment_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean")


def _local_query_model_settings() -> tuple[Any, str] | None:
    """Return the explicit local query profile without affecting indexing.

    The local query service is an authenticated model boundary only.  It never
    receives an actor, lease, Qdrant filter, or persistence handle; those stay
    in this process.  Keep the legacy Gateway path untouched unless the
    explicit feature gate is enabled.
    """

    if not _environment_bool("RAVEN_LIBRARY_LOCAL_QUERY_ENABLED", False):
        return None
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    gateway_url = os.getenv("RAVEN_LIBRARY_QUERY_MODEL_URL", "").strip().rstrip("/")
    if not gateway_url:
        raise ValueError("RAVEN_LIBRARY_QUERY_MODEL_URL is required when local query serving is enabled")
    return QueryPathSettings.from_env(), gateway_url


def _require_local_query_hybrid_parity_receipt() -> None:
    """Validate the deployment-produced hybrid parity proof without probing.

    The query service and backend use the same pure receipt validator.  This
    avoids accepting a merely finite score in one process while the serving
    boundary correctly refuses a non-identical dense/sparse result.
    """

    path_value = os.getenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_RECEIPT_PATH", "").strip()
    expected_digest = os.getenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256", "").strip().lower()
    if not path_value or len(expected_digest) != 64 or any(char not in "0123456789abcdef" for char in expected_digest):
        raise ValueError("local hybrid query serving requires a verified parity receipt")
    path = Path(path_value)
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise ValueError("local hybrid parity receipt is unavailable") from error
    if not 2 <= len(raw) <= 16_384:
        raise ValueError("local hybrid parity receipt is invalid")
    try:
        payload = json.loads(raw)
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as error:
        raise ValueError("local hybrid parity receipt is invalid") from error
    if sha256(canonical).hexdigest() != expected_digest or not isinstance(payload, dict):
        raise ValueError("local hybrid parity receipt digest is invalid")
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings
    from scr.gpu_modal.query_path_inference.runtime import validate_hybrid_parity_receipt

    if not validate_hybrid_parity_receipt(QueryPathSettings.from_env(), payload):
        raise ValueError("local hybrid parity receipt is invalid")


def _worker_model_client(chat_settings: Any, service_auth_settings: Any, trace_sink: Any = None):
    """Build the worker client with the same signed Gateway policy as the API.

    Every model call is captured in process for the job trace (M8.2); with
    tracing disabled the sink is the null sink and nothing is kept.
    """

    from scr.integrations.raven_chat_service import MedMoHttpChatClient

    return MedMoHttpChatClient(
        chat_settings,
        model_run_recorder=TraceModelRunRecorder(trace_sink),
        service_auth_settings=service_auth_settings,
    )


async def run_dispatcher_from_environment(
    *,
    trace_loader_factory: Callable[..., Any] | None = None,
    trace_exporter_factory: Callable[[TraceExportSettings], Any] | None = None,
    feedback_maintenance: Callable[..., Any] | None = None,
    raven_integration: Any | None = None,
) -> None:
    """Process entrypoint for the durable worker; it is never mounted in FastAPI.

    The composition root (``scr/integrations/raven_job_dispatcher.py``) passes
    the trace loader and exporter (M8.1); both stay unused unless
    ``RAG_TRACE_EXPORT_ENABLED=true``.

    Compose or the service supervisor runs this module separately from the API.
    Both processes share only MariaDB/Redis/Gateway configuration, not an
    in-memory queue or request task.

    Native persistence is the only mode, so this is the native dispatcher.
    The legacy projection dispatcher that used to run here when
    ``RAVEN_NATIVE_PERSISTENCE_ENABLED`` was false could not serve any Alembic
    revision and was retired; a ``false`` value is now refused at startup by
    ``require_native_persistence_mode`` instead of selecting it.
    """

    from scr.observability import configure_observability_identity, configure_safe_namespace_logging

    configure_observability_identity(
        service_name="rag-chat-dispatcher",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("raven.job_service")

    from scr.integrations.raven_persistence import require_native_persistence_mode

    require_native_persistence_mode()
    await run_native_dispatcher_from_environment(
        trace_loader_factory=trace_loader_factory, trace_exporter_factory=trace_exporter_factory,
        feedback_maintenance=feedback_maintenance, raven_integration=raven_integration,
    )


_STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT)


def _stop_on_signals(loop: asyncio.AbstractEventLoop, stop: Callable[[], None]) -> Callable[[], None]:
    """Make SIGTERM/SIGINT a graceful stop: no new claims, claimed jobs finish (2026-11-10).

    The dispatcher runs as PID 1 in its container, and the kernel never applies
    a default signal action to PID 1, so without a handler ``docker stop``'s
    SIGTERM was ignored and every restart waited the whole 660 s grace before
    the kill (measured 2026-11-10: "failed to exit within 11m0s of signal 15").
    Returns the function that removes the handlers.
    """

    installed: list[signal.Signals] = []
    for signum in _STOP_SIGNALS:
        with suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(signum, stop)
            installed.append(signum)

    def remove() -> None:
        for signum in installed:
            with suppress(Exception):
                loop.remove_signal_handler(signum)

    return remove


def _gpu_scale_loop(*, session_factory: Any, chat_settings: Any, service_auth_settings: Any) -> Any:
    """The backlog-driven scale-out loop, or ``None`` when it is off (plan 2026-11-10).

    Composition-root wiring only: the controller and its port live in
    ``scr/integrations/gpu_scale.py``; this binds them to the job table and to
    the gateway with the dispatcher's own signed credentials.
    """

    settings = GpuScaleSettings.from_environment(os.environ)
    if not settings.enabled:
        return None

    def headers_for(body: bytes, url: str) -> dict[str, str]:
        if service_auth_settings is None or service_auth_settings.mode != "signed":
            return {}
        return sign_service_request(
            settings=service_auth_settings, purpose=ServicePurpose.GATEWAY, site=chat_settings.site,
            method="POST", transport_url=url, body=body, owner_user_id=None, channel_id=None,
            key_id=chat_settings.gateway_key_id or None,
        )

    def count() -> int:
        with session_factory() as session:
            return RagChatJobRepository(session).count_open_jobs()

    controller = BacklogScaleController(
        settings=settings,
        scaler=GatewayGpuScaler(
            gateway_url=chat_settings.model_gateway_url, headers_for=headers_for,
            timeout_seconds=settings.request_timeout_seconds,
        ),
    )
    is_leader = None
    if settings.leader_lease_seconds > 0:
        import redis.asyncio as redis_asyncio

        is_leader = RedisLeaderLease(
            client=redis_asyncio.from_url(chat_settings.redis_url), key="raven:gpu-scale:leader:v1",
            ttl_seconds=settings.leader_lease_seconds,
        ).is_leader
    return run_scale_loop(
        controller, backlog=lambda: anyio.to_thread.run_sync(count), tick_seconds=settings.tick_seconds,
        is_leader=is_leader,
    )


async def run_native_dispatcher_from_environment(
    *,
    trace_loader_factory: Callable[..., Any] | None = None,
    trace_exporter_factory: Callable[[TraceExportSettings], Any] | None = None,
    feedback_maintenance: Callable[..., Any] | None = None,
    raven_integration: Any | None = None,
) -> None:
    """Run only native Raven jobs with the callback-token evidence reader.

    The worker owns no Frappe credential or browser identity.  It reconstructs
    the explicit reader from the same private callback configuration as the
    API, claims ``chat_id IS NULL`` jobs only, and closes every client before
    returning a connection to its pool.

    ``raven_integration`` (WS1, 2026-10-29) is the composition root's choice
    of Raven adapters when ``RAVEN_INTEGRATION_MODE`` is not the default
    ``legacy_bridge``.  ``None`` keeps the bridge reader, identity client and
    callback delivery exactly as before.  Otherwise it supplies the source
    ports (``native_ports``), the library identity client
    (``library_identity_client``) and the delivery client
    (``dispatcher_delivery_client``).  It is typed ``Any`` so this module adds
    no import edge to the ``raven`` adapters.
    """

    from scr.observability import configure_observability_identity, configure_safe_namespace_logging

    configure_observability_identity(
        service_name="rag-chat-dispatcher",
        environment=os.getenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "").strip().lower(),
    )
    configure_safe_namespace_logging("raven.job_service")

    from scr.integrations.raven_persistence import require_native_persistence_mode

    require_native_persistence_mode()
    # P11/M8.1: refuse startup on a forbidden tracing configuration before any
    # resource is opened.  Disabled (the default) constructs no exporter and
    # no loader.  Enabled needs both ports from the composition root; the
    # exporter is built here (it validates LANGSMITH_* without any network
    # call) and the loader once the session factory exists.
    trace_settings = TraceExportSettings.from_environment()
    trace_exporter: Any | None = None
    if trace_settings.enabled:
        require_trace_ports(
            exporter_factory=trace_exporter_factory, loader_factory=trace_loader_factory, needs_loader=True,
        )
        assert trace_exporter_factory is not None
        trace_exporter = trace_exporter_factory(trace_settings)
    trace_sink: JobTraceSink = NULL_JOB_TRACE_SINK

    from scr.DB.config import DatabaseSettings
    from scr.DB.database import create_session_factory
    from scr.integrations.frappe_native_reader import build_native_raven_runtime_ports
    from scr.integrations.raven_chat_service import (
        MedMoHttpChatClient,
        RavenChatService,
        RavenChatServiceSettings,
        RavenChatStore,
        RedisLeaseManager,
    )
    from scr.integrations.raven_persistence import (
        RavenPersistenceAdapter,
        RavenPersistenceSettings,
        SQLAlchemyRavenChatCrud,
    )
    from scr.shared.service_auth import ServiceAuthSettings

    chat_settings = RavenChatServiceSettings.from_environment()
    service_auth_settings = ServiceAuthSettings.from_environment()
    database_settings = DatabaseSettings.from_environment()
    # Plan 2026-11-23, Part 3 (أ): one factory for the whole dispatcher, able to
    # pin one connection for a database-only stretch (``RAVEN_DB_CONNECTION_PIN_ENABLED``).
    session_factory = PinnableSessionFactory(
        create_session_factory(database_settings), ConnectionPinSettings.from_environment(),
    )
    if trace_exporter is not None and trace_loader_factory is not None:
        trace_sink = job_trace_sink_from_settings(
            trace_settings,
            loader=trace_loader_factory(session_factory, include_text=trace_settings.mode == TRACE_FULL_TEXT_MODE),
            exporter=trace_exporter,
        )
    leases = RedisLeaseManager(chat_settings.redis_url)
    llm = _worker_model_client(chat_settings, service_auth_settings, trace_sink)
    delivery: DeliveryPort | None = None
    stream_store = None
    ports = None
    library_search_pipeline = None
    library_reranker = None
    library_context_assembler = None
    model_readiness: ModelGatewayReadiness | None = None
    job_done_publisher: RedisJobDonePublisher | None = None
    try:
        crud = SQLAlchemyRavenChatCrud(session_factory)
        # Native jobs are independently authorized by the bridge reader; the
        # adapter is retained only for shared chat-model plumbing (site and
        # deterministic identifiers).
        adapter = RavenPersistenceAdapter(settings=RavenPersistenceSettings(site=chat_settings.site))
        chat = RavenChatService(
            adapter=adapter,
            store=RavenChatStore(crud),
            llm=llm,
            leases=leases,
            settings=chat_settings,
        )
        runtime_settings = RavenJobRuntimeSettings.from_environment()
        if runtime_settings.generation_lease_seconds <= chat_settings.request_timeout_seconds + 5:
            raise ValueError("RAVEN_JOB_GENERATION_LEASE_SECONDS must exceed Raven chat request timeout by at least 5 seconds")
        # Capacity plan 2026-11-09: database calls get as many threads as the
        # pool has connections; retrieval and Frappe reads get their own.
        thread_limiters = DispatcherThreadLimiters.install(
            runtime_settings.capacity,
            database_threads=runtime_settings.capacity.database_threads(
                pool_size=database_settings.pool_size, max_overflow=database_settings.max_overflow,
            ),
        )
        LOGGER.info(
            "raven_job_dispatcher_capacity concurrency=%s delivery=%s retrieval_threads=%s raven_threads=%s "
            "db_threads=%s",
            runtime_settings.concurrency, runtime_settings.capacity.delivery_concurrency,
            runtime_settings.capacity.retrieval_threads, runtime_settings.capacity.raven_threads,
            anyio.to_thread.current_default_thread_limiter().total_tokens,
        )
        await anyio.to_thread.run_sync(crud.verify_schema)
        if raven_integration is None:
            delivery_settings = RavenDeliverySettings.from_environment()
            ports = build_native_raven_runtime_ports(
                site=chat_settings.site,
                delivery_settings=delivery_settings,
                service_auth_settings=service_auth_settings,
            )
            delivery = RavenBridgeDeliveryClient(
                delivery_settings,
                service_auth_settings=service_auth_settings,
                site=chat_settings.site,
            )
        else:
            # WS3: with the session factory the integration also answers the
            # history of mobile conversations from the job ledger.
            # 2026-11-03: a mobile question's image waits in the chat Redis until delivery.
            mobile_images = raven_integration.mobile_image_store(chat_settings.redis_url)
            ports = raven_integration.native_ports(
                site=chat_settings.site, service_auth_settings=service_auth_settings,
                session_factory=session_factory, mobile_images=mobile_images,
            )
            delivery = raven_integration.dispatcher_delivery_client(
                site=chat_settings.site, service_auth_settings=service_auth_settings, mobile_images=mobile_images,
                session_factory=session_factory,
            )
        stream_settings = RavenStreamSettings.from_environment()
        stream_store = RedisRavenStreamEventStore(stream_settings) if stream_settings.enabled else None
        if stream_store is not None:
            await stream_store.ping()
        library_context_assembler, library_search_pipeline, library_reranker = compose_native_library_context(
            session_factory=session_factory,
            service_auth_settings=service_auth_settings,
            expected_site=chat_settings.site,
            identity_client_factory=(
                raven_integration.library_identity_client if raven_integration is not None else None
            ),
            integration_mode=raven_integration.mode if raven_integration is not None else "legacy_bridge",
            prompt_settings=runtime_settings.prompt,
        )
        native_memory = None
        if _environment_bool("RAVEN_LANGGRAPH_MEMORY_ENABLED", False):
            from scr.stores.Orchestration.native_checkpoint import NativeMySQLCheckpoints
            from scr.stores.Orchestration.native_langgraph_memory import NativeLangGraphMemory
            checkpoints = NativeMySQLCheckpoints(session_factory)
            await anyio.to_thread.run_sync(checkpoints.check_ready)
            native_memory = NativeLangGraphMemory(session_factory=session_factory, checkpoints=checkpoints, renderer=chat._memory)
        if runtime_settings.queue_wait.enabled:
            model_readiness = ModelGatewayReadiness(
                gateway_url=chat_settings.model_gateway_url,
                ready_cache_seconds=ready_cache_seconds_from_environment(),
            )
        # Capacity review B2/B10: "job ended" over the chat Redis (``job_done_notify``).
        job_done_settings = JobDoneNotifySettings.from_environment()
        if job_done_settings.enabled:
            job_done_publisher = RedisJobDonePublisher(job_done_settings, redis_client(chat_settings.redis_url))
        dispatcher = create_native_raven_dispatcher(
            session_factory=session_factory,
            chat_service=chat,
            delivery_client=delivery,
            settings=runtime_settings,
            history_provider=ports.history_provider,
            stream_publisher=RavenStreamPublisher(stream_store) if stream_store is not None else None,
            library_context_assembler=library_context_assembler,
            image_resolver=ports.client,
            native_answer_evidence_factory=_native_answer_evidence_repository,
            native_memory=native_memory,
            trace_sink=trace_sink,
            model_readiness=model_readiness,
            # M13 T15: the composed library actor resolver also lists the
            # student's selectable courses; absent without a library runtime.
            course_catalog=getattr(library_context_assembler, "course_catalog", None),
            # B9: the same fresh-identity resolver reads a waiting question's files.
            pending_files=getattr(library_context_assembler, "course_catalog", None),
            thread_limiters=thread_limiters,
            job_done_publisher=job_done_publisher,
        )
        scale_loop = _gpu_scale_loop(
            session_factory=session_factory, chat_settings=chat_settings, service_auth_settings=service_auth_settings,
        )
        async with running_job_trace_sink(trace_sink), AsyncExitStack() as maintenance:
            maintenance.callback(_stop_on_signals(asyncio.get_running_loop(), dispatcher.stop))
            if feedback_maintenance is not None:
                await maintenance.enter_async_context(feedback_maintenance(session_factory, trace_settings, trace_exporter))
            if scale_loop is None:
                await dispatcher.run_forever()
            else:
                async with asyncio.TaskGroup() as group:
                    scaler_task = group.create_task(scale_loop)
                    try:
                        await dispatcher.run_forever()
                    finally:
                        scaler_task.cancel()
    finally:
        if model_readiness is not None:
            with suppress(Exception):
                await model_readiness.close()
        if job_done_publisher is not None:
            await job_done_publisher.close()
        if trace_exporter is not None:
            closer = getattr(trace_exporter, "close", None)
            if callable(closer):
                with suppress(Exception):
                    await anyio.to_thread.run_sync(closer)
        await _close_native_runner_resources(
            delivery=delivery,
            stream_store=stream_store,
            ports=ports,
            library_context_assembler=library_context_assembler,
            library_search_pipeline=library_search_pipeline,
            library_reranker=library_reranker,
            llm=llm,
            leases=leases,
        )


class _NativeLibraryActorResolver:
    """Bridge fresh Frappe evidence to the worker's narrow retrieval actor port."""

    def __init__(
        self, *, identity_resolver: Any, expected_site: str, management: Any | None = None,
        attempt_memo: JobAttemptMemoSettings | None = None,
    ) -> None:
        self._identity_resolver = identity_resolver
        self._expected_site = expected_site
        # Plan 2026-11-23, Part 3 (ب)2: one fresh identity per job attempt.
        self._attempt_memo = attempt_memo if attempt_memo is not None else JobAttemptMemoSettings()
        # M13 T15: the course menu reads through the same fresh identity.
        self._management = management

    def _course_actor(self, *, owner_user_id: str) -> Any | None:
        """Fresh library authority for the course commands, ``None`` when denied."""

        try:
            actor = self._identity_resolver.resolve(owner_user_id=owner_user_id)
        except Exception as error:
            # ``library_access.LibraryIdentityDenied``, matched by name (like
            # ``JobQueueFull`` above) so this read adds no import edge.  Every
            # other failure is an identity outage and retries.
            if any(kind.__name__ == "LibraryIdentityDenied" for kind in type(error).__mro__):
                return None
            raise LibraryRetrievalUnavailable("native library identity is unavailable") from error
        if getattr(actor, "owner_user_id", None) != owner_user_id:
            return None
        return actor

    def pending_file_state(self, *, owner_user_id: str, idempotency_key: str) -> PendingFileState | None:
        """``PendingFileStates`` (B9): one staged file of the student, as the waiting answer sees it.

        The library's own read (``student_file_state_by_key``) under a fresh
        identity; a denied identity can use no file, so it reads ``failed``.
        """

        if self._management is None:
            raise LibraryRetrievalUnavailable("library file states are not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return PendingFileState("failed")
        state = self._management.student_file_state_by_key(actor=actor, idempotency_key=idempotency_key)
        if state is None:
            return None
        status = state.status if state.status in ("processing", "ready") else "failed"
        return PendingFileState(status, state.resource_id)

    def selectable_courses(self, *, owner_user_id: str) -> tuple[Any, ...]:
        """The course menu (``LibraryManagementService.list_selectable_courses``).

        A denied identity -- no student role, no enrolment -- offers nothing.
        """

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return ()
        return tuple(self._management.list_selectable_courses(actor=actor))

    def selectable_books(self, *, owner_user_id: str, course_keys: tuple[str, ...]) -> tuple[Any, ...]:
        """The book menu (``LibraryManagementService.list_selectable_books``, M13 T20)."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return ()
        return tuple(self._management.list_selectable_books(actor=actor, course_keys=tuple(course_keys)))

    def plan_book_selection(self, *, owner_user_id: str, book_refs: tuple[str, ...]) -> Any:
        """Which chosen books still resolve (``plan_book_selection``, M13 T20)."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            actor = LibraryActor(owner_user_id, frozenset(), frozenset())
        return self._management.plan_book_selection(actor=actor, book_refs=tuple(book_refs))

    def course_menu_titles(self, *, course_keys: tuple[str, ...]) -> dict[str, str]:
        """Display titles of chosen course keys (``course_menu_titles``, T17 §9-ز).

        Read without an identity: the keys are the student's own stored
        choice, the titles are only shown back to them, and a denied identity
        (enrolment ended) is exactly when a withdrawn course must be named.
        """

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        return dict(self._management.course_menu_titles(course_keys=tuple(course_keys)))

    def _course_refs_by_key(self, actor: Any, course_keys: tuple[str, ...]) -> dict[str, str]:
        """The library course_ref of each chosen menu key, as the mobile menu names it.

        An LMS-linked line is its LMS course (``canonical_lms_course_ref``),
        else its single ``course_ref`` (the same rule as Raven file intake).
        """

        refs: dict[str, str] = {}
        for line in self._management.list_selectable_courses(actor=actor):
            if line.ref not in course_keys:
                continue
            if getattr(line, "lms_course", None):
                refs[line.ref] = canonical_lms_course_ref(line.lms_course)
            elif len(line.course_refs) == 1:
                refs[line.ref] = line.course_refs[0]
        return refs

    def course_lessons(self, *, owner_user_id: str, course_keys: tuple[str, ...]) -> tuple[LessonLine, ...]:
        """``/دروس`` (2026-11-05): the lessons with material of the chosen courses, in LMS order."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return ()
        refs = self._course_refs_by_key(actor, tuple(course_keys))
        lines: list[LessonLine] = []
        for key in course_keys:
            chapters = self._management.list_course_lessons(actor=actor, course_key=key) if key in refs else None
            for chapter in chapters or ():
                for lesson in chapter.lessons:
                    if lesson.has_material and lesson.ref:
                        lines.append(LessonLine(
                            ref=lesson.ref,
                            title=f"{chapter.title} — {lesson.title}",
                            course=refs[key],
                        ))
        return tuple(lines)

    def course_outline(self, *, owner_user_id: str, course_refs: tuple[str, ...]) -> tuple[Any, ...]:
        """``CourseOutlinePort`` (plan 2026-11-08 A7/G7b): the chosen courses' chapters and readable lessons.

        The course tree comes from the library (``rag_library_nodes``, through
        ``list_course_lessons``); an LMS course keeps only the lessons the
        live ``authorize_lms_lessons`` allows.  A course the student cannot
        pick lists nothing.
        """

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return ()
        wanted = set(course_refs)
        outlines = []
        for line in self._management.list_selectable_courses(actor=actor):
            lms_course = getattr(line, "lms_course", None)
            ref = (
                canonical_lms_course_ref(lms_course) if lms_course
                else line.course_refs[0] if len(line.course_refs) == 1 else None
            )
            if ref not in wanted:
                continue
            chapters = tuple(self._management.list_course_lessons(actor=actor, course_key=line.ref) or ())
            allowed = self._readable_lessons(owner_user_id, lms_course, chapters) if lms_course else None
            outline_chapters = tuple(
                CourseOutlineChapter(
                    title=chapter.title,
                    lessons=tuple(
                        lesson.title for lesson in chapter.lessons if allowed is None or lesson.lesson in allowed
                    ),
                )
                for chapter in chapters
            )
            outlines.append(CourseOutline(course_title=line.title, chapters=outline_chapters))
        return tuple(outlines)

    def _readable_lessons(self, owner_user_id: str, lms_course: str, chapters: tuple[Any, ...]) -> frozenset[str]:
        """The live subset of a course's lessons the student may read, 100 per request."""

        authorize = getattr(self._identity_resolver, "authorize_lms_lessons", None)
        if not callable(authorize):
            raise LibraryRetrievalUnavailable("native LMS lesson authorization is unavailable")
        names = tuple(sorted({lesson.lesson for chapter in chapters for lesson in chapter.lessons if lesson.lesson}))
        permitted: set[str] = set()
        for start in range(0, len(names), 100):
            batch = names[start:start + 100]
            allowed = authorize(owner_user_id=owner_user_id, course=lms_course, lessons=batch)
            if not isinstance(allowed, frozenset) or not allowed <= set(batch):
                raise LibraryRetrievalUnavailable("native LMS lesson authorization is invalid")
            permitted.update(allowed)
        return frozenset(permitted)

    def own_files(self, *, owner_user_id: str, course_keys: tuple[str, ...]) -> tuple[OwnFileLine, ...]:
        """``/ملفاتي`` (2026-11-05): the student's own files in the chosen courses, newest first."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return ()
        lines: list[OwnFileLine] = []
        for course_ref in dict.fromkeys(self._course_refs_by_key(actor, tuple(course_keys)).values()):
            page = self._management.list_private_resources_page(actor=actor, course_ref=course_ref, cursor=None, limit=50)
            for item in page.items:
                lines.append(OwnFileLine(
                    ref=str(item.resource_id), title=item.source_name or item.title,
                    course=course_ref, state=item.state,
                ))
        return tuple(lines)

    def delete_own_file(self, *, owner_user_id: str, file_id: str) -> bool:
        """``/امسح`` (2026-11-05): request the deletion of one own file; ``False`` when refused."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            return False
        try:
            self._management.request_resource_deletion(actor=actor, resource_id=UUID(file_id))
        except LibraryConflict as conflict:
            # 2026-11-10 (parity with the mobile DELETE): the library checks
            # ownership first, so a file of this student already being deleted,
            # or already gone, is what the student asked for -- not a refusal.
            return getattr(conflict, "code", None) in {"resource_being_deleted", "resource_deleted"}
        except (LibraryAccessDenied, ValueError):
            return False
        return True

    def plan_course_selection(self, *, owner_user_id: str, course_keys: tuple[str, ...]) -> Any:
        """Which chosen courses still resolve (``plan_whole_course_selection``)."""

        if self._management is None:
            raise LibraryRetrievalUnavailable("library course catalog is not composed")
        actor = self._course_actor(owner_user_id=owner_user_id)
        if actor is None:
            # A denied identity keeps none of its chosen courses.
            actor = LibraryActor(owner_user_id, frozenset(), frozenset())
        return self._management.plan_whole_course_selection(actor=actor, course_keys=tuple(course_keys))

    def authorize_native_lms_candidates(self, *, owner_user_id: str, candidates: tuple[Any, ...]) -> tuple[Any, ...]:
        """Revalidate every native lesson before any vector text read."""
        try:
            grouped: dict[str, set[str]] = {}
            for candidate in candidates:
                # Validate the SQL identity binding individually. A whole
                # course may have more than 100 lessons; the bridge accepts
                # at most 100 per live ACL request.
                for group in lms_groups_from_sources((candidate,)):
                    grouped.setdefault(group.course, set()).update(group.lessons)
            if len(grouped) > 8:
                raise ValueError("native LMS course limit exceeded")
            authorize = getattr(self._identity_resolver, "authorize_lms_lessons", None)
            if not callable(authorize):
                raise ValueError("native LMS lesson authorization is unavailable")
            permitted = set()
            for course, names in sorted(grouped.items()):
                lessons = tuple(sorted(names))
                for start in range(0, len(lessons), 100):
                    batch = lessons[start:start + 100]
                    allowed = authorize(owner_user_id=owner_user_id, course=course, lessons=batch)
                    if not isinstance(allowed, frozenset) or not allowed <= set(batch):
                        raise ValueError("native LMS lesson authorization is invalid")
                    permitted.update((course, lesson) for lesson in allowed)
            return tuple(candidate for candidate in candidates
                         if (candidate.native_lms_course_id, candidate.native_lms_lesson_id) in permitted)
        except Exception as error:
            if any(kind.__name__ == "LibraryIdentityDenied" for kind in type(error).__mro__):
                raise LibraryAccessDenied("native LMS lesson access was refused") from error
            raise LibraryRetrievalUnavailable("native LMS lesson authorization is unavailable") from error

    def resolve_native_actor(
        self, *, owner_user_id: str, site: str, channel_id: str, course_ref: str
    ) -> Any:
        if site != self._expected_site or not isinstance(channel_id, str) or not channel_id:
            raise LibraryAccessDenied("native library source is not bound to this site")
        from scr.integrations.library_access import LibraryIdentityDenied, LibraryIdentityUnavailable

        try:
            known, actor = job_attempt_memo.recall("library_identity", owner_user_id, self._attempt_memo)
            if not known:
                resolve = getattr(self._identity_resolver, "resolve_fresh", None)
                if not callable(resolve):
                    resolve = self._identity_resolver.resolve
                actor = resolve(owner_user_id=owner_user_id)
                if getattr(actor, "owner_user_id", None) == owner_user_id:
                    job_attempt_memo.remember("library_identity", owner_user_id, actor, self._attempt_memo)
        except LibraryIdentityDenied as error:
            raise LibraryAccessDenied("native library access is no longer permitted") from error
        except LibraryIdentityUnavailable as error:
            raise LibraryRetrievalUnavailable("native library identity is unavailable") from error
        except Exception as error:
            raise LibraryRetrievalUnavailable("native library identity is unavailable") from error
        if (
            getattr(actor, "owner_user_id", None) != owner_user_id
            or not callable(getattr(actor, "permits_course", None))
            or not actor.permits_course(course_ref)
        ):
            raise LibraryAccessDenied("native library course access is no longer permitted")
        return actor


#: ``RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS`` bounds (capacity plan 2026-11-09).
LIBRARY_GATEWAY_MAX_CONNECTIONS_RANGE = (1, 4096)


def _library_gateway_max_connections() -> int | None:
    """Connections each retrieval gateway client may hold; unset keeps httpx's 100."""

    raw = os.getenv("RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS", "").strip()
    if not raw:
        return None
    minimum, maximum = LIBRARY_GATEWAY_MAX_CONNECTIONS_RANGE
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError("RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS must be an integer") from error
    if not minimum <= value <= maximum:
        raise ValueError(f"RAVEN_LIBRARY_GATEWAY_MAX_CONNECTIONS must be between {minimum} and {maximum}")
    return value


def _library_rerank_timeout_seconds() -> float:
    """Reserve a bounded post-search window only when reranking is enabled."""

    timeout = _positive_float("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS", "20")
    if timeout > 60:
        raise ValueError("RAVEN_LIBRARY_RERANK_TIMEOUT_SECONDS must not exceed 60")
    return timeout


def _library_qdrant_batched() -> bool:
    """``RAVEN_LIBRARY_QDRANT_BATCHED`` (plan 2026-11-11 wave 2.2b, default off).

    On, a question with several search texts sends all its dense and sparse
    Qdrant reads in one ``query_batch_points`` per collection.  It acts only
    with ``RAVEN_LIBRARY_BATCHED_RETRIEVAL``, which searches the texts together.
    """

    return strict_boolean("RAVEN_LIBRARY_QDRANT_BATCHED", os.environ.get("RAVEN_LIBRARY_QDRANT_BATCHED"))


def _library_batched_retrieval() -> bool:
    """``RAVEN_LIBRARY_BATCHED_RETRIEVAL`` (plan 2026-11-11 wave 2.2a/c, default off).

    On, a question with extra queries (the English rewrite, sub-questions)
    embeds all its search texts in one request and reranks all its windows in
    one grouped request (falling back to one per window if that is refused).
    """

    return strict_boolean("RAVEN_LIBRARY_BATCHED_RETRIEVAL", os.environ.get("RAVEN_LIBRARY_BATCHED_RETRIEVAL"))


def _library_neighbor_batched() -> bool:
    """``RAVEN_LIBRARY_NEIGHBOR_BATCHED`` (plan 2026-11-11 wave 2.2d, default off).

    On, every kept source's neighbours are read with one Qdrant ID
    ``retrieve`` per collection instead of one filtered ``scroll`` per source;
    the chunks and their order are the same (``LibraryManifestNeighbors``).
    """

    return strict_boolean("RAVEN_LIBRARY_NEIGHBOR_BATCHED", os.environ.get("RAVEN_LIBRARY_NEIGHBOR_BATCHED"))


def _library_neighbor_timeout_seconds() -> float:
    """Bound the manifest-adjacent read that widens each kept source.

    Since M13 T18 the neighbour merge is on by default (``NEIGHBOR_SEEDS=3``)
    and this read runs *after* the vector envelope, not inside it: reserving
    it from the envelope would cut the reviewed 90 s query embedding.  So the
    whole retrieval may take up to ``retrieval_timeout_seconds`` plus this
    timeout before generation starts (60 s + 15 s with the local query
    settings).  Composition refuses unless envelope + this timeout stays
    inside the SQL search lease.  The read is one filtered scroll (hybrid) or
    one filtered two-point query per seed (dense) under one shared deadline,
    so it normally ends far below the cap; ``RAVEN_LIBRARY_NEIGHBOR_SEEDS=0``
    turns it off.
    """

    timeout = _positive_float("RAVEN_LIBRARY_NEIGHBOR_TIMEOUT_SECONDS", "15")
    if timeout > 60:
        raise ValueError("RAVEN_LIBRARY_NEIGHBOR_TIMEOUT_SECONDS must not exceed 60")
    return timeout


def _library_post_processing_policy() -> RetrievalPostProcessingPolicy:
    """The retrieval cycle (M13 T18): 20 candidates reranked, 3 kept, 3 widened.

    Read strictly by ``RetrievalPostProcessingPolicy.from_environment``; an
    invalid value stops the process at composition.  The retired
    ``RAVEN_LIBRARY_NEIGHBORS_ENABLED=true`` gate turned on neighbour chunks as
    *separate* sources behind a frozen evaluation hash.  That mode no longer
    exists: neighbours are merged into each kept source and are set by
    ``RAVEN_LIBRARY_NEIGHBOR_SEEDS`` (0 turns them off).  An environment that
    still enables the old gate refuses loudly rather than starting with a
    different meaning; ``false`` or unset is accepted.
    """

    if _environment_bool("RAVEN_LIBRARY_NEIGHBORS_ENABLED", False):
        raise ValueError(
            "RAVEN_LIBRARY_NEIGHBORS_ENABLED is retired: neighbour chunks are merged into each kept "
            "source and set by RAVEN_LIBRARY_NEIGHBOR_SEEDS"
        )
    # The retired gate's evidence digest is read by nothing any more.  A
    # deployment that still sets it believes it is pinning an evaluation, so
    # refuse loudly instead of ignoring it (T18 review).  Every paid
    # evaluation manifest prepared before T18 is refused too, because its
    # runtime policy has no ``retrieval_cycle`` and states the retired
    # ``neighbors.evaluation_sha256``.
    if os.getenv("RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256", "").strip():
        raise ValueError(
            "RAVEN_LIBRARY_NEIGHBORS_EVALUATION_SHA256 is retired with RAVEN_LIBRARY_NEIGHBORS_ENABLED; "
            "remove it"
        )
    return RetrievalPostProcessingPolicy.from_environment()


def _reranker_floor(
    calibration: Any, post_processing: RetrievalPostProcessingPolicy, *, reranked: bool
) -> dict[str, Any]:
    """The relevance floor a retrieval policy applies: a pinned calibration wins over the setting.

    Without a reranker there is no relevance to compare, so no floor.
    """

    if calibration is not None:
        return {"min_reranker_relevance": calibration.min_relevance,
                "reranker_calibration_version": calibration.version}
    if reranked and post_processing.min_relevance is not None:
        return {"min_reranker_relevance": post_processing.min_relevance,
                "reranker_calibration_version": MIN_RERANK_RELEVANCE_VERSION}
    return {}


def _library_neighbor_merge_enabled(policy: RetrievalPostProcessingPolicy) -> bool:
    return policy.neighbor_seeds > 0 and policy.neighbors_per_seed > 0


def _library_diversity_evaluation_hash() -> str | None:
    """Keep page diversity disabled until a frozen development comparison exists."""

    if not _environment_bool("RAVEN_LIBRARY_DIVERSITY_ENABLED", False):
        return None
    value = os.getenv("RAVEN_LIBRARY_DIVERSITY_EVALUATION_SHA256", "").strip().lower()
    if len(value) != 64 or any(character not in "0123456789abcdef" for character in value):
        raise ValueError("RAVEN_LIBRARY_DIVERSITY_EVALUATION_SHA256 must be a frozen SHA-256 artifact hash")
    return value


def native_library_runtime_policy_evidence() -> dict[str, Any]:
    """Return the resolved, non-secret selected-library policy.

    This is deliberately built from the same validated environment helpers
    used by the native dispatcher composition.  Evaluation records it before
    a paid call so a mounted policy file cannot silently describe a different
    threshold, ranker, or retrieval mode.  It contains no paths, URLs, or
    credentials.
    """

    from scr.stores.library.medmo_prompt_tokenizer import load_enabled_medmo_prompt_token_counter

    from scr.stores.library.reranker_calibration import load_reranker_calibration

    reranker_calibration = load_reranker_calibration()
    local_query = _local_query_model_settings()
    # Strict, shared parse: the API process and the ingestion worker refuse
    # to start on an unrecognised value, so this query path must refuse the
    # same input rather than tolerantly reading it as on or off.
    hybrid_enabled = library_hybrid_enabled_from_environment()
    if local_query is not None and hybrid_enabled:
        _require_local_query_hybrid_parity_receipt()
    rerank_enabled = _environment_bool("RAVEN_LIBRARY_RERANK_ENABLED", False)
    if reranker_calibration is not None and not rerank_enabled:
        raise ValueError("reranker calibration requires the reranker")
    post_processing = _library_post_processing_policy()
    diversity_hash = _library_diversity_evaluation_hash()
    structured_enabled = _structured_answer_profile_enabled()
    prompt_token_counter = load_enabled_medmo_prompt_token_counter()
    local_query_evidence: dict[str, Any] | None = None
    if local_query is not None:
        settings, _url = local_query
        canonical_settings = json.dumps(
            settings.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        local_query_evidence = {
            "enabled": True,
            "settings_sha256": sha256(canonical_settings).hexdigest(),
            "embedding_contract": {
                "repository": settings.index_embedding_repository,
                "revision": settings.index_embedding_revision,
                "dimensions": settings.index_embedding_dimensions,
                "max_length": settings.index_embedding_max_length,
                "l2_normalized": settings.index_embeddings_l2_normalized,
            },
            "retrieval_timeout_seconds": settings.retrieval_timeout_seconds,
            "lease_seconds": settings.lease_seconds,
            "end_to_end_timeout_seconds": settings.end_to_end_timeout_seconds,
            "llm_timeout_seconds": settings.llm_timeout_seconds,
            "max_new_tokens": settings.max_new_tokens,
            # The GPU reranker's own window (its configured input/output caps),
            # read from the settings rather than restated as literals.  The
            # backend cycle actually sent to it is ``retrieval_cycle`` below.
            "rerank_candidates": settings.rerank_top_k_in,
            "rerank_keep": settings.rerank_top_k_out,
            "hybrid_parity_receipt_sha256": (
                os.getenv("RAVEN_LIBRARY_LOCAL_QUERY_HYBRID_PARITY_SHA256", "").strip().lower()
                if hybrid_enabled
                else None
            ),
        }
    evidence = {
        # hybrid-v1 is the only index profile (D1); a library without it
        # refuses to compose, so the receipt names it unconditionally.
        "collection_policy_version": "hybrid-v1",
        # Bind the complete bilingual answer instruction contract, rather than
        # treating a model-version change as equivalent prompt evidence.
        # ``RAVEN_PROMPT_SYSTEM`` picks the contract: v9 (byte-identical) or v10.
        "prompt_contract": dict(prompt_contract_evidence(PromptSystemSettings.from_environment().system)),
        "extraction_quality_policy": pdf_extraction_quality_policy_evidence(),
        # Since 2026-11-02 only the v3 educational image contract is
        # structured; the text-answer JSON contract was removed.
        "structured_answer": (
            {"enabled": True, "contract_sha256": sha256(json.dumps(
                {"educational_response_format": _structured_answer_response_format(),
                 "educational_instruction": _structured_answer_instruction(),
                 "image_only_response_format": _structured_answer_response_format(image_only=True),
                 "image_only_instruction": _structured_answer_instruction(image_only=True)},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()}
            if structured_enabled else {"enabled": False}
        ),
        "image_prompt": {"enabled": True, **native_image_prompt_contract_evidence()},
        "prompt_tokenizer": (
            {
                "enabled": True,
                "revision": prompt_token_counter.revision,
                "tokenizer_sha256": prompt_token_counter.tokenizer_sha256,
                "tokenizer_config_sha256": prompt_token_counter.tokenizer_config_sha256,
                "chat_template_sha256": prompt_token_counter.chat_template_sha256,
            }
            if prompt_token_counter is not None else {"enabled": False}
        ),
        "reranker_calibration": (
            {"enabled": True,
             "sha256": os.environ["RAVEN_LIBRARY_RERANK_CALIBRATION_SHA256"],
             "calibration_version": reranker_calibration.version,
             "min_relevance": reranker_calibration.min_relevance,
             "format": "reranker-calibration-v3",
             "evidence_sha256": reranker_calibration.evidence_sha256,
             "development_dataset_sha256": reranker_calibration.development_dataset_sha256,
             "transform": "sigmoid-v1"}
            if reranker_calibration is not None else {"enabled": False}
        ),
        "rerank": (
            {"enabled": True, "timeout_seconds": _library_rerank_timeout_seconds(),
             # M9.7: raw reranker scores depend on this construction.
             "query_construction": RERANK_QUERY_CONSTRUCTION}
            if rerank_enabled
            else {"enabled": False}
        ),
        "hybrid": {"enabled": hybrid_enabled},
        # M13 T18: the resolved retrieval cycle (candidates reranked, sources
        # kept, sources widened, neighbours per source), not literals.
        "retrieval_cycle": post_processing.evidence(),
        "neighbors": (
            {
                "enabled": True,
                "timeout_seconds": _library_neighbor_timeout_seconds(),
                "context": NEIGHBOR_CONTEXT_POLICY,
            }
            if _library_neighbor_merge_enabled(post_processing)
            else {"enabled": False}
        ),
        "diversity": (
            {"enabled": True, "evaluation_sha256": diversity_hash}
            if diversity_hash is not None
            else {"enabled": False}
        ),
        # The model query rewrite was removed (owner, 2026-11-02).  The key
        # stays, always disabled, so earlier evaluation artifacts still compare.
        "query_rewrite": {"enabled": False},
    }
    if local_query_evidence is not None:
        evidence["local_query"] = local_query_evidence
    return evidence


def compose_native_library_context(
    *,
    session_factory: Any,
    service_auth_settings: Any,
    expected_site: str,
    identity_client_factory: Callable[[], Any] | None = None,
    integration_mode: str = "legacy_bridge",
    prompt_settings: PromptSystemSettings | None = None,
) -> tuple[Any | None, Any | None, Any | None]:
    """Compose selected-source retrieval only in an isolated or signed production runtime.

    Historical jobs with no library selection still use normal Raven chat.  A
    selected job fails closed if this concrete runtime was not configured.
    ``identity_client_factory`` (WS1) builds the identity client the composition
    root chose; ``None`` keeps the bridge client the resolver builds itself.
    ``integration_mode`` (WS4) is the composition root's ``RAVEN_INTEGRATION_MODE``;
    in ``rest`` the production gate asks for ``FRAPPE_REST_*`` instead of the
    bridge URLs.  ``prompt_settings`` is the dispatcher's ``RAVEN_PROMPT_*``;
    ``None`` (the evaluation entry point) reads them here, at this edge.
    """

    if not library_runtime_enabled_from_environment():
        return None, None, None
    from scr.integrations.library_access import RavenLibraryIdentityResolver, require_library_deployment_environment

    if integration_mode == "rest":
        require_library_deployment_environment(integration_mode="rest")
    else:
        require_library_deployment_environment()
    from scr.integrations.vision_context_policy import isolated_medmo_vision_context_policy
    from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
    from scr.stores.library.hybrid_qdrant import LibraryHybridQdrantStore, excluded_page_kinds_from_environment
    from scr.stores.library.management import LibraryManagementService
    from scr.stores.library.medmo_prompt_tokenizer import resolve_prompt_token_counter
    from scr.stores.library.neighbors import LibraryManifestNeighbors
    from scr.stores.library.qdrant import LibraryQdrantSettings
    from scr.stores.library.search_pipeline import (
        HybridFusionSettings, HybridLibraryPipelineReadiness, HybridLibrarySearchPipeline,
        build_library_search_embedding_http_client,
    )
    from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker

    local_query = _local_query_model_settings()
    # Exact serving tokenizer by default; conservative UTF-8 upper bound when
    # its hash-pinned artifacts are unavailable.  Never a word-count estimate.
    prompt_token_counter = resolve_prompt_token_counter()
    # Strict, shared parse: the API process and the ingestion worker refuse
    # to start on an unrecognised value, so this query path must refuse the
    # same input rather than tolerantly reading it as on or off.
    # hybrid-v1 is the library's only index profile (release track D1).
    if not library_hybrid_enabled_from_environment():
        raise ValueError("the library serves only hybrid-v1 and needs RAVEN_LIBRARY_HYBRID_ENABLED=true")
    # Hybrid routing requires a deployment-produced, read-only same-model
    # parity proof.  Until it exists, fail before any Qdrant or provider I/O.
    if local_query is not None:
        _require_local_query_hybrid_parity_receipt()

    from scr.stores.library.reranker_calibration import load_reranker_calibration
    reranker_calibration = load_reranker_calibration()
    if reranker_calibration is not None and not _environment_bool("RAVEN_LIBRARY_RERANK_ENABLED", False):
        raise ValueError("reranker calibration requires the reranker")

    local_settings = local_query[0] if local_query is not None else None
    local_query_url = local_query[1] if local_query is not None else None
    retrieval_envelope_seconds = (
        float(local_settings.retrieval_timeout_seconds) if local_settings is not None else 120.0
    )
    lease_seconds = int(local_settings.lease_seconds) if local_settings is not None else 180
    rerank_timeout = (
        _library_rerank_timeout_seconds()
        if _environment_bool("RAVEN_LIBRARY_RERANK_ENABLED", False)
        else 0.0
    )
    # M13 T18: 20 candidates reranked, 3 kept, each widened with its two
    # manifest neighbours merged into its own label.  Refused here, before any
    # store or transport opens, when a value is invalid.
    post_processing = _library_post_processing_policy()
    neighbor_timeout = (
        _library_neighbor_timeout_seconds()
        if _library_neighbor_merge_enabled(post_processing)
        else 0.0
    )
    # Only the reranker is reserved from the vector envelope.  The neighbour
    # read is one bounded, filtered Qdrant read that runs after it under its
    # own timeout; reserving it too would cut the interactive query-embedding
    # budget below its reviewed 90 seconds and stop the default stack at
    # startup.  The SQL search lease must still outlive the whole retrieval.
    if rerank_timeout >= retrieval_envelope_seconds:
        raise ValueError("library post-processing reserve must leave vector retrieval time")
    if retrieval_envelope_seconds + neighbor_timeout >= lease_seconds:
        raise ValueError("library neighbor timeout must fit inside the search lease")
    # The GPU reranker refuses more documents than its own window, so a larger
    # backend window would fail every question rather than at startup.
    if (
        local_settings is not None
        and rerank_timeout
        and post_processing.rerank_candidates > local_settings.rerank_top_k_in
    ):
        raise ValueError("RAVEN_LIBRARY_RERANK_CANDIDATES must not exceed the local query rerank window")
    vector_deadline_seconds = retrieval_envelope_seconds - rerank_timeout
    # Capacity plan 2026-11-09: the search and rerank clients' connection
    # ceiling, read once here (unset keeps httpx's own 100).
    gateway_max_connections = _library_gateway_max_connections()
    # Passed only when set, so every client builder keeps its own default.
    connection_limit = {} if gateway_max_connections is None else {"max_connections": gateway_max_connections}

    # D3: the Qdrant settings are read once, here, and passed to every store.
    qdrant_settings = LibraryQdrantSettings.from_environment()

    def hybrid_embedder() -> Any:
        return ModalBGEHybridEmbeddingProvider(
            service_auth_settings=service_auth_settings,
            http_client=build_library_search_embedding_http_client(
                deadline_seconds=vector_deadline_seconds, **connection_limit,
            ),
            **({"gateway_url": local_query_url} if local_query_url is not None else {}),
        )

    readiness = HybridLibraryPipelineReadiness(
        qdrant=LibraryHybridQdrantStore(settings=qdrant_settings), embedder=hybrid_embedder(),
    )
    try:
        # This only checks pre-provisioned named collections and local
        # signed-client configuration.  It never creates a collection or
        # invokes an embedding model during dispatcher startup.
        readiness.check_ready()
    finally:
        readiness.close()
    # The hybrid store the search reads is also the one the neighbour merge
    # reads, so both share one client and one lifetime.
    hybrid_qdrant = LibraryHybridQdrantStore(settings=qdrant_settings)
    search = HybridLibrarySearchPipeline(
        qdrant=hybrid_qdrant,
        # BGE-M3 weighted dense+sparse fusion (2026-11-05), read once here.
        fusion=HybridFusionSettings.from_environment(),
        # B14: cover/title/copyright/TOC/index pages never reach a prompt.
        excluded_page_kinds=excluded_page_kinds_from_environment(),
        embedder=hybrid_embedder(),
        qdrant_batched=_library_qdrant_batched(),
        **(
            {
                "qdrant_timeout_seconds": local_settings.qdrant_timeout_seconds,
                "safe_retry_count": local_settings.safe_retry_count,
                "safe_retry_backoff_seconds": local_settings.safe_retry_backoff_seconds,
            }
            if local_settings is not None
            else {}
        ),
    )
    reranker = None
    neighbors = None
    diversity_enabled = _library_diversity_evaluation_hash() is not None
    default_retrieval_policy = RetrievalPolicy()
    retrieval_policy = RetrievalPolicy(
        # The student sees at most ``rerank_keep`` references (5), with or
        # without a reranker.
        max_sources=post_processing.rerank_keep,
        # Ask Qdrant for at least the reranker window: the global limit (50)
        # already covers it, and one selected version may fill it (its
        # per-version cap stays 8 without a reranker).
        search_limit=max(default_retrieval_policy.search_limit, post_processing.rerank_candidates),
        per_version_limit=(
            min(20, max(default_retrieval_policy.per_version_limit, post_processing.rerank_candidates))
            if rerank_timeout
            else default_retrieval_policy.per_version_limit
        ),
        diversity_enabled=diversity_enabled,
        search_deadline_seconds=vector_deadline_seconds,
        lease_seconds=lease_seconds,
        **_reranker_floor(reranker_calibration, post_processing, reranked=bool(rerank_timeout)),
    )
    if rerank_timeout:
        # Reserve the reranker window from the same retrieval
        # envelope. A failed reranker terminates retrieval; it does not
        # silently substitute uncalibrated dense or fused ordering.
        reranker = ModalBGEReranker(
            service_auth_settings=service_auth_settings,
            request_timeout_seconds=rerank_timeout,
            **connection_limit,
            **({"gateway_url": local_query_url} if local_query_url is not None else {}),
        )
        try:
            reranker.validate_configuration()
        except Exception:
            reranker.close()
            raise
    if neighbor_timeout:
        neighbors = LibraryManifestNeighbors(
            hybrid_qdrant=hybrid_qdrant, deadline_seconds=neighbor_timeout, batched=_library_neighbor_batched(),
        )
    retrieval = AuthorizedLibraryRetrievalService(
        management=LibraryManagementService(session_factory),
        search=search,
        batched=_library_batched_retrieval(),
        attempt_memo=JobAttemptMemoSettings.from_environment(),
        post_processor=(
            BoundedRetrievalPostProcessor(reranker=reranker, neighbors=neighbors, policy=post_processing)
            if reranker is not None or neighbors is not None
            else None
        ),
    )
    return (
        NativeLibraryContextAssembler(
            actor_resolver=_NativeLibraryActorResolver(
                # The legacy call stays exactly ``(session_factory)``; only the
                # REST mode passes its identity client.
                identity_resolver=(
                    RavenLibraryIdentityResolver(session_factory)
                    if identity_client_factory is None
                    else RavenLibraryIdentityResolver(session_factory, identity_client=identity_client_factory())
                ),
                expected_site=expected_site,
                # M13 T15: the same resolver lists the student's courses.
                management=LibraryManagementService(session_factory),
                attempt_memo=JobAttemptMemoSettings.from_environment(),
            ),
            retrieval=retrieval,
            policy=retrieval_policy,
            image_context_policy=isolated_medmo_vision_context_policy(),
            **({"token_counter": prompt_token_counter} if prompt_token_counter is not None else {}),
            **(
                {
                    "serving_context_tokens": local_settings.sglang_context_length,
                    "max_answer_tokens": local_settings.max_new_tokens,
                }
                if local_settings is not None
                else {}
            ),
            prompt_settings=prompt_settings if prompt_settings is not None else PromptSystemSettings.from_environment(),
            # Plan 2026-11-08 A6: the same reranker scores cited sentences (record only).
            citation_scorer=reranker,
        ),
        search,
        reranker,
    )


def _native_answer_evidence_repository(session: Any) -> Any:
    """Build the retrieval-provenance writer for one dispatcher transaction."""

    return native_answer_evidence.NativeAnswerEvidenceRepository(session)


async def _close_native_runner_resources(
    *, delivery: Any, stream_store: Any, ports: Any, library_context_assembler: Any,
    library_search_pipeline: Any, library_reranker: Any, llm: Any, leases: Any
) -> None:
    """Close every native-runner resource even when an earlier close fails."""

    try:
        if delivery is not None:
            await delivery.close()
    finally:
        try:
            if stream_store is not None:
                await stream_store.close()
        finally:
            try:
                if library_context_assembler is not None:
                    library_context_assembler.close()
            finally:
                try:
                    if library_search_pipeline is not None:
                        library_search_pipeline.close()
                finally:
                    try:
                        if library_reranker is not None:
                            library_reranker.close()
                    finally:
                        try:
                            if ports is not None:
                                ports.close()
                        finally:
                            try:
                                await llm.close()
                            finally:
                                await leases.close()
