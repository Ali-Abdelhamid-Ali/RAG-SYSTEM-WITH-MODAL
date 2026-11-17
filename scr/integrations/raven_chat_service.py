"""Standalone Raven-to-MedMo chat service with no RAG or Qdrant dependency.

The ``answering`` slice owns this module (``MODULE_BY_PREFIX`` in
``test/inventory/non_rag_inventory.py``): the gateway client
``MedMoHttpChatClient``, the generation telemetry helpers and the signed
``/v1/raven/jobs*`` routes.  It builds no application.  The wiring that
composes it with the other slices -- ``create_raven_chat_app``,
``initialize_raven_chat_service`` and ``install_raven_chat_routes`` -- is in
the composition root, ``scr/integrations/raven_chat_app.py``.
"""

from __future__ import annotations

import asyncio
import codecs
from dataclasses import dataclass, replace
import json
import logging
import math
import os
import re
import secrets
import time
from functools import partial
from typing import Any, Awaitable, Callable, Literal, Protocol
from uuid import UUID

import anyio
import httpx

from scr.shared.account_epoch_evidence import account_evidence, message_account_epoch
from scr.shared.retirement_http_admission import acquire_http_identity, HttpIdentityUnavailable, retirement_http_enabled
from scr.shared.env_flags import strict_boolean
from scr.observability import current_correlation_context, log_metric
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator, model_validator

from scr.integrations.raven_persistence import (
    RavenPersistenceAdapter,
    SQLAlchemyRavenChatCrud,
)
from scr.DB.validation import (
    MAX_ACCESS_USER_ID_LENGTH,
    MAX_DATABASE_INTEGER,
    MAX_RAVEN_IDENTIFIER_LENGTH,
    AnswerFallbackStatus,
    AnswerFinishReason,
    AnswerOutcome,
    validate_access_user_id,
    validate_raven_identifier,
)
from scr.integrations.api_contracts import ApiErrorResponse
from scr.model_gateway_settings import DEFAULT_SERVED_MODEL_NAME, ModelGatewaySettings
from scr.integrations.raven_job_contract import (
    GatewayAdmissionRejected,
    RavenJobAccepted,
    RavenJobRequest,
    canonical_question_digest,
)
from scr.integrations.raven_job_service import (
    RavenJobQueueFull,
    RavenJobEpochReconciliation,
    RavenJobIdentityUnavailable,
    RavenJobServiceError,
    clear_preselected_native_course,
    inherit_native_course_selection,
    load_native_course_selection,
    preselect_native_course,
)
from scr.integrations.assistant_commands import parse_assistant_command
from scr.integrations.raven_native_source import (
    RavenNativeImageUnsupported,
    RavenNativeSourceDenied,
    RavenNativeSourceUnavailable,
)
from scr.prompt_budget import MAX_ANSWER_TOKENS
from scr.shared.image_type import MAX_QUESTION_IMAGES
from scr.shared.prompts import plan as plan_prompts, render, summary as summary_prompts, turn as turn_prompts
from scr.integrations.raven_metadata_service import RavenMetadataService
from scr.integrations.library_api import (
    resolve_lms_course_preselection,
    resolve_native_library_selection,
    resolve_saved_book_selection,
    resolve_saved_course_selection,
)
from scr.integrations.chat_access import resolve_chat_access
from scr.integrations.chat_api import document_chat_access_headers
from scr.integrations.service_auth import (
    require_claims,
    require_service_request,
)
from scr.observability import outbound_trace_headers

from scr.shared.service_auth import (
    ServiceAuthConfigurationError,
    ServiceAuthError,
    ServiceAuthSettings,
    ServicePrincipal,
    ServicePurpose,
    legacy_development_mode_enabled,
    sign_service_request,
)
from scr.integrations.model_telemetry import (
    ModelInvocation,
    ModelInvocationFinish,
    ModelRunRecorder,
    NullModelRunRecorder,
    PromptMessageSnapshot,
    ProviderUsage,
    RequestParametersSnapshot,
)
from scr.stores.access import ChatMessage, StudentAccessContext
from scr.stores.Orchestration.memory_store import SQLChatMemoryOrchestrator

LOGGER = logging.getLogger("raven.chat_service")
MAX_HISTORY_MESSAGES = 40
MAX_QUESTION_CHARS = 12_000
MAX_TEXT_BYTES = 60_000
MAX_SSE_EVENT_BYTES = 65_536
MAX_SSE_LINE_BYTES = 65_536
GATEWAY_DISPATCH_STATE_HEADER = "X-RAG-Dispatch-State"
GATEWAY_STREAM_TIMEOUT_ERROR_CODE = "stream_timeout"
# WS4: the retired bridge's ``/v1/raven/jobs*`` operations and the chat health
# probes are two routers, so the composition root can mount the jobs only while
# ``LEGACY_BRIDGE_ROUTES_ENABLED`` is on.  ``raven_router`` (built after the
# routes below) still holds both, in the original order, for the standalone
# chat app.
raven_jobs_router = APIRouter()
raven_health_router = APIRouter()


class ServiceConfigurationError(RuntimeError):
    pass


class ChatBusyError(RuntimeError):
    pass


class LockLostError(RuntimeError):
    pass


class ModelUnavailableError(RuntimeError):
    pass


class ModelOutputIncompleteError(ModelUnavailableError):
    """The provider conclusively ended an answer without a usable completion.

    This differs from a timeout or transport failure: the response reached a
    terminal provider finish, so a dispatcher can safely fail the job without
    retrying a paid generation or leaving later channel work blocked.
    """


class ModelRequestRejectedError(ModelUnavailableError):
    """The model service refused this exact request with a 4xx (not admission).

    For example a prompt longer than the serving window.  The refusal is
    final: the same request gets the same answer, so a dispatcher fails the
    job at once instead of retrying or leaving it uncertain.
    """


class AnalyticsCaptureUnavailable(ModelUnavailableError):
    """The pre-dispatch audit write failed, so no Gateway POST was attempted."""


class GatewaySigningUnavailable(AnalyticsCaptureUnavailable):
    """The exact Gateway request could not be signed before any HTTP POST."""


@dataclass(frozen=True)
class ModelAnswer:
    text: str
    completion_tokens: int = 0
    # Deprecated compatibility field for older fake clients. Runtime message
    # persistence must use ``output_tokens`` so unknown provider usage remains
    # NULL rather than becoming a fabricated zero.
    output_tokens: int | None = None
    input_tokens: int | None = None
    total_tokens: int | None = None
    cached_tokens: int | None = None
    usage_source: str | None = None
    returned_model: str | None = None
    finish_reason: str | None = None
    gateway_request_id: str | None = None
    #: The first generated token's alternatives ``(token, logprob)``, present
    #: only when the call asked for ``logprobs`` (the attachment-reference
    #: question, 2026-11-10); bounded by ``_first_token_top_logprobs``.
    first_token_top_logprobs: tuple[tuple[str, float], ...] = ()


StreamDeltaCallback = Callable[[str], Awaitable[None]]


class _SSEProtocolError(ValueError):
    """A bounded Gateway SSE stream was malformed or ended incompletely."""


class _SSEGatewayTimeout(RuntimeError):
    """The authenticated gateway timed out after it had begun an SSE reply."""


class _SSEEventDecoder:
    """Incrementally decode SSE bytes without losing split UTF-8 characters.

    The Gateway may split both UTF-8 sequences and SSE lines across arbitrary
    transport frames.  Keep only one bounded pending line and event, and emit
    joined ``data:`` fields when an empty CRLF/LF line terminates the event.
    """

    def __init__(self) -> None:
        self._utf8 = codecs.getincrementaldecoder("utf-8")("strict")
        self._line = ""
        self._data_lines: list[str] = []
        self._event_bytes = 0

    def feed(self, raw: bytes) -> list[str]:
        try:
            self._line += self._utf8.decode(raw)
        except UnicodeDecodeError as error:
            raise _SSEProtocolError("stream is not valid UTF-8") from error
        events: list[str] = []
        while True:
            newline = self._line.find("\n")
            if newline < 0:
                break
            line, self._line = self._line[:newline], self._line[newline + 1 :]
            if line.endswith("\r"):
                line = line[:-1]
            if len(line.encode("utf-8")) > MAX_SSE_LINE_BYTES:
                raise _SSEProtocolError("stream line exceeds the configured limit")
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
        if len(self._line.encode("utf-8")) > MAX_SSE_LINE_BYTES:
            raise _SSEProtocolError("stream line exceeds the configured limit")
        return events

    def finish(self) -> list[str]:
        try:
            self._line += self._utf8.decode(b"", final=True)
        except UnicodeDecodeError as error:
            raise _SSEProtocolError("stream ended with incomplete UTF-8") from error
        events: list[str] = []
        if self._line:
            event = self._consume_line(self._line[:-1] if self._line.endswith("\r") else self._line)
            self._line = ""
            if event is not None:
                events.append(event)
        if self._data_lines:
            events.append(self._drain_event())
        return events

    def _consume_line(self, line: str) -> str | None:
        if not line:
            return self._drain_event() if self._data_lines else None
        if line.startswith(":"):
            return None
        field, separator, value = line.partition(":")
        if not separator:
            value = ""
        elif value.startswith(" "):
            value = value[1:]
        if field == "event" and value == "error":
            raise _SSEProtocolError("stream emitted an error event")
        if field != "data":
            return None
        self._event_bytes += len(value.encode("utf-8")) + 1
        if self._event_bytes > MAX_SSE_EVENT_BYTES:
            raise _SSEProtocolError("stream event exceeds the configured limit")
        self._data_lines.append(value)
        return None

    def _drain_event(self) -> str:
        event = "\n".join(self._data_lines)
        self._data_lines = []
        self._event_bytes = 0
        return event


_SUMMARY_SYSTEM_INSTRUCTION = summary_prompts.SYSTEM
#: The fewest words a usable summary has (``RAVEN_CHAT_SUMMARY_MIN_WORDS``).
#: A structural floor, not a word list (2026-11-05): an acknowledgement
#: ("تمام", "That's correct.") is shorter; what a summary says is set by its
#: prompt (summary v2 records only what the student said).
DEFAULT_SUMMARY_MIN_WORDS = 3


SUMMARY_CHUNK_SOURCE_BYTES = 7_000
#: The largest plan body read back (a 1024-token plan is well below it).
QUESTION_PLAN_MAX_BYTES = 16_000
#: The attachment-reference answer is one token (2026-11-10).
ATTACHMENT_REFERENCE_MAX_BYTES = 64
SUMMARY_MAX_CHUNKS = 10
SUMMARY_PRIOR_BYTES = 4_000


def _summary_role(role: object) -> str:
    return {"user": "USER", "human": "USER", "assistant": "ASSISTANT", "ai": "ASSISTANT", "system": "SYSTEM"}.get(role, "OTHER")


def _summary_record_text(record: Any) -> str:
    content = getattr(record, "content", None)
    role = getattr(record, "role", None)
    value = content.strip() if isinstance(content, str) else ""
    return f"{_summary_role(role)}: {value}" if value else ""


def _render_summary_transcript(transcript: list[ChatMessage]) -> str:
    lines = [
        _summary_record_text(item)
        for item in transcript
        if _summary_record_text(item)
    ]
    return "\n".join(lines) if lines else "[empty]"


def _summary_chunk_budget(configured_budget: int) -> int:
    # The persisted-message maximum is 65,535 bytes. A fixed 7KB chunk and
    # ten chunks cover that maximum plus role labels, whereas a smaller
    # configuration would permanently stall the first uncovered record.
    # Keep the conservative per-prompt limit fixed rather than treating this
    # legacy source-budget setting as permission to under-size a chunk.
    del configured_budget
    return SUMMARY_CHUNK_SOURCE_BYTES


def _truncate_utf8(value: str, *, byte_budget: int) -> str:
    return "".join(_utf8_chunks(value, byte_budget=byte_budget)[:1])


def _summary_prompt_from_rendered(
    rendered_transcript: str, *, prior_summary: str | None = None
) -> list[ChatMessage]:
    sections: list[str] = [summary_prompts.USER_INTRO]
    if isinstance(prior_summary, str) and prior_summary.strip():
        sections.append(render(
            summary_prompts.PRIOR,
            prior_summary=_truncate_utf8(prior_summary.strip(), byte_budget=SUMMARY_PRIOR_BYTES),
        ))
    sections.append(render(summary_prompts.TRANSCRIPT, transcript=rendered_transcript))
    return [
        ChatMessage(role="system", content=_SUMMARY_SYSTEM_INSTRUCTION),
        ChatMessage(role="user", content="\n\n".join(sections)),
    ]


def build_summary_prompt(
    transcript: list[ChatMessage], *, prior_summary: str | None = None
) -> list[ChatMessage]:
    """Serialize role-labelled untrusted context into one final user request."""

    return _summary_prompt_from_rendered(
        _render_summary_transcript(transcript), prior_summary=prior_summary
    )


def select_summary_records(records: list[Any], *, source_byte_budget: int) -> list[Any]:
    """Keep a contiguous full prefix that fits the shared chunk contract.

    Selection measures the exact role-labelled UTF-8 text that will enter the
    chunker. The first uncovered record is never skipped or truncated.
    """

    if source_byte_budget <= 0:
        return []
    total_limit = _summary_chunk_budget(source_byte_budget) * SUMMARY_MAX_CHUNKS
    selected: list[Any] = []
    used = 0
    for record in records:
        rendered = _summary_record_text(record)
        if not rendered:
            break
        size = len(rendered.encode("utf-8")) + (1 if selected else 0)
        if size > total_limit or used + size > total_limit:
            break
        selected.append(record)
        used += size
    return selected


def _utf8_chunks(value: str, *, byte_budget: int) -> list[str]:
    """Split text on character boundaries without losing or duplicating bytes."""

    if not value:
        return ["[empty]"]
    chunks: list[str] = []
    current: list[str] = []
    used = 0
    for character in value:
        size = len(character.encode("utf-8"))
        if current and used + size > byte_budget:
            chunks.append("".join(current))
            current, used = [], 0
        if size > byte_budget:
            # UTF-8 code points are at most four bytes; this only protects a
            # misconfigured budget and preserves the source unchanged.
            return []
        current.append(character)
        used += size
    if current:
        chunks.append("".join(current))
    return chunks if len(chunks) <= SUMMARY_MAX_CHUNKS else []


def is_usable_summary(value: str, *, min_words: int = DEFAULT_SUMMARY_MIN_WORDS) -> bool:
    """Whether a summary output has content: letters or digits, and at least ``min_words`` words."""

    if not isinstance(value, str):
        return False
    words = [word for word in value.split() if any(character.isalnum() for character in word)]
    return len(words) >= max(1, min_words)


@dataclass(frozen=True)
class SamplingProfile:
    """One named set of answer sampling fields sent to the model (plan 2026-11-08).

    Used for the single regeneration of a degenerate answer: its fields
    replace the answer's own ``temperature`` and ``sampling_extras`` for that
    call only.  ``None`` fields are not sent.
    """

    name: str
    temperature: float | None = None
    top_p: float | None = None
    top_k: int | None = None
    presence_penalty: float | None = None
    frequency_penalty: float | None = None
    repetition_penalty: float | None = None

    def fields(self) -> dict[str, float | int]:
        values = {
            "temperature": self.temperature, "top_p": self.top_p, "top_k": self.top_k,
            "presence_penalty": self.presence_penalty, "frequency_penalty": self.frequency_penalty,
            "repetition_penalty": self.repetition_penalty,
        }
        return {name: value for name, value in values.items() if value is not None}


#: Decoding guards the GPU server accepts by name (mirrors its
#: ``DECODING_GUARDS``, pinned by a test); the server builds the processor.
DECODING_GUARDS = frozenset({"raven_no_repeat_ngram_v1"})

#: The served model's own decoding: the ``generation_config.json`` of
#: ``MBZUAI/MedMO-8B-Next@44f78725`` -- do_sample, temperature 0.7, top_p 0.8,
#: top_k 20, no penalties.  Images keep it (owner, 2026-11-16: images stay as
#: they are until revisited).
MODEL_SAMPLING_DEFAULTS = {"temperature": 0.7, "top_p": 0.8, "top_k": 20}
#: A text answer (owner, 2026-11-17: adopt Harness² ``nx-d``).  Measured on
#: Next over 528 dev cases (``design/review/eval/HARNESS-NEXT-OPTIMIZATION-20261116.ar.md``):
#: the card's sampling cited a source in 89.4% of sourced answers (99% greedy),
#: echoed the question in 5.9% and needed regeneration in 16%; greedy decoding
#: with repetition penalty 1.1 and a 48-token study floor is the measured best.
#: top_p/top_k are sent as measured but do not act at temperature 0.
ANSWER_SAMPLING_DEFAULTS = {**MODEL_SAMPLING_DEFAULTS, "temperature": 0.0, "repetition_penalty": 1.1}
ANSWER_MIN_TOKENS_DEFAULT = 48
#: The one regeneration of a degenerate answer (``RAVEN_ANSWER_RETRY_*``): the
#: card's sampling with repetition penalty 1.1, as measured in ``nx-d``.
RETRY_SAMPLING_DEFAULTS = {**MODEL_SAMPLING_DEFAULTS, "repetition_penalty": 1.1}
#: A question with an image (``RAVEN_IMAGE_TEMPERATURE|TOP_P|TOP_K|MIN_TOKENS``).
IMAGE_SAMPLING_DEFAULTS = dict(MODEL_SAMPLING_DEFAULTS)
IMAGE_MIN_TOKENS_DEFAULT = 0
#: The internal structured calls (turn analysis, question plan, the yes/no
#: attachment question scored by logprobs) are classifiers, not answers: they
#: stay deterministic so a route never changes between two runs of one message,
#: and the attachment threshold (0.75) was calibrated on greedy logprobs.
#: ``RAVEN_CHAT_STRUCTURED_TEMPERATURE``; ``none`` sends none.
STRUCTURED_TEMPERATURE_DEFAULT = "0"
#: B1 (2026-11-10): the students write Arabic; ``ar`` or ``en``.
IMAGE_ONLY_LANGUAGE_DEFAULT = "ar"
IMAGE_ONLY_LANGUAGES = ("ar", "en")

#: The study-answer floor (plan 2026-11-08 A1); 0 is off.
ANSWER_MIN_TOKENS_ENV = "RAVEN_CHAT_ANSWER_MIN_TOKENS"
MAX_ANSWER_MIN_TOKENS = 512


@dataclass(frozen=True)
class RavenChatServiceSettings:
    """Production settings for this standalone service only."""

    site: str
    service_token: str
    database_url: str
    redis_url: str
    model_gateway_url: str
    model_gateway_api_key: str
    gateway_key_id: str = ""
    auxiliary_gateway_key_id: str = ""
    cursor_secret: str = ""
    medmo_model: str = DEFAULT_SERVED_MODEL_NAME
    request_timeout_seconds: float = 420.0
    connect_timeout_seconds: float = 10.0
    max_inflight: int = 2
    history_limit: int = 20
    history_char_budget: int = 24_000
    max_new_tokens: int = MAX_ANSWER_TOKENS
    #: Answer ceiling of a question with an image: the same as every answer
    #: (owner, 2026-11-16; was 1024).
    image_max_new_tokens: int = MAX_ANSWER_TOKENS
    #: Sampling temperature of a text answer call (``ANSWER_SAMPLING_DEFAULTS``,
    #: greedy). ``None`` sends none.
    answer_temperature: float | None = ANSWER_SAMPLING_DEFAULTS["temperature"]
    #: Temperature of the structured classifier calls (``STRUCTURED_TEMPERATURE_DEFAULT``).
    structured_temperature: float | None = 0.0
    #: Anti-repetition sampling of an answer call (plan W3, 2026-11-05): greedy
    #: decoding of the 8B model looped ("الجسم النقطي" twenty times) until the
    #: token limit.  Each is sent only when set (``None``: not sent, the
    #: server's default); the values are chosen by the evaluation set.
    answer_presence_penalty: float | None = None
    answer_frequency_penalty: float | None = None
    answer_repetition_penalty: float | None = ANSWER_SAMPLING_DEFAULTS["repetition_penalty"]
    answer_top_p: float | None = ANSWER_SAMPLING_DEFAULTS["top_p"]
    answer_top_k: int | None = ANSWER_SAMPLING_DEFAULTS["top_k"]
    #: The sampling of the one regeneration of a degenerate answer
    #: (``RAVEN_ANSWER_RETRY_*``, plan 2026-11-08 phase 3).
    retry_sampling: SamplingProfile = SamplingProfile(name="retry", **RETRY_SAMPLING_DEFAULTS)
    #: The sampling of every call that carries an image (model card, 2026-11-09).
    image_sampling: SamplingProfile = SamplingProfile(name="image", **IMAGE_SAMPLING_DEFAULTS)
    #: The fewest tokens an image answer may stop at; 0 (none) as the model card (2026-11-16).
    image_min_tokens: int = IMAGE_MIN_TOKENS_DEFAULT
    #: The reply language of an image sent with no text (B1, 2026-11-10):
    #: there is no question text to read it from (``RAVEN_IMAGE_ONLY_LANGUAGE``).
    image_only_language: str = IMAGE_ONLY_LANGUAGE_DEFAULT
    #: Plan 2026-11-11 wave 4.4 (``RAVEN_IMAGE_LANGUAGE_LINE``, off until the 76
    #: labelled images are re-measured): the labelled language line goes just
    #: before the student's words, as Harness² L2 placed it for text answers.
    image_language_line: bool = False
    #: A server-side decoding guard named on answer calls
    #: (``RAVEN_CHAT_ANSWER_DECODING_GUARD``, off until measured, 2026-11-08).
    answer_decoding_guard: str | None = None
    #: The fewest tokens a study answer may stop at (``RAVEN_CHAT_ANSWER_MIN_TOKENS``,
    #: plan 2026-11-08 A1/G1): the 8B model ended study answers after their
    #: opening line (8-19 tokens, ``finish_reason=stop``); ``min_tokens=48``
    #: turned them into full answers and left a short sound answer unchanged
    #: (``design/review/eval/EARLY-STOP-FIX-20261108.jsonl``).  It lengthened a
    #: greeting too, so the dispatcher sends it on study routes only, never on
    #: a structured call.  Measured again on MedMO-8B-Next (``nx-d``,
    #: 2026-11-16): without it 3.2% of answers stopped after their opening.
    #: 0 is off.
    answer_min_tokens: int = ANSWER_MIN_TOKENS_DEFAULT
    lock_lease_seconds: float = 460.0
    memory_token_budget: int = 6_000
    summary_source_limit: int = 12
    summary_max_tokens: int = 256
    summary_timeout_seconds: float = 12.0
    summary_total_timeout_seconds: float = 150.0
    summary_char_budget: int = 9_000
    summary_min_words: int = DEFAULT_SUMMARY_MIN_WORDS

    def sampling_extras(self) -> dict[str, float | int]:
        """The anti-repetition fields that are set (SGLang's OpenAI-compatible names)."""

        values = {
            "presence_penalty": self.answer_presence_penalty,
            "frequency_penalty": self.answer_frequency_penalty,
            "repetition_penalty": self.answer_repetition_penalty,
            "top_p": self.answer_top_p,
            "top_k": self.answer_top_k,
        }
        return {name: value for name, value in values.items() if value is not None}

    @classmethod
    def from_environment(cls) -> "RavenChatServiceSettings":
        gateway = ModelGatewaySettings.from_environment()
        settings = cls(
            site=os.getenv("RAVEN_CHAT_SITE", "").strip(),
            service_token=os.getenv("RAVEN_CHAT_SERVICE_TOKEN", "").strip(),
            database_url=os.getenv("DATABASE_URL", "").strip(),
            redis_url=os.getenv("RAVEN_CHAT_REDIS_URL", "").strip(),
            model_gateway_url=gateway.url,
            model_gateway_api_key=os.getenv("MODEL_GATEWAY_API_KEY", "").strip(),
            gateway_key_id=os.getenv("RAVEN_CHAT_GATEWAY_KEY_ID", "").strip(),
            auxiliary_gateway_key_id=os.getenv("RAVEN_CHAT_AUXILIARY_GATEWAY_KEY_ID", "").strip(),
            cursor_secret=os.getenv("RAVEN_CHAT_CURSOR_SECRET", "").strip(),
            medmo_model=gateway.served_model_name,
            request_timeout_seconds=_positive_float("RAVEN_CHAT_REQUEST_TIMEOUT_SECONDS", "420"),
            connect_timeout_seconds=_positive_float("RAVEN_CHAT_CONNECT_TIMEOUT_SECONDS", "10"),
            max_inflight=_positive_int("RAVEN_CHAT_MAX_INFLIGHT", "2"),
            history_limit=_positive_int("RAVEN_CHAT_HISTORY_LIMIT", "20"),
            history_char_budget=_positive_int("RAVEN_CHAT_HISTORY_CHAR_BUDGET", "24000"),
            max_new_tokens=_positive_int("RAVEN_CHAT_MAX_NEW_TOKENS", str(MAX_ANSWER_TOKENS)),
            image_max_new_tokens=_positive_int("RAVEN_CHAT_IMAGE_MAX_NEW_TOKENS", str(MAX_ANSWER_TOKENS)),
            answer_temperature=_optional_temperature(
                "RAVEN_CHAT_ANSWER_TEMPERATURE", str(ANSWER_SAMPLING_DEFAULTS["temperature"]),
            ),
            structured_temperature=_optional_temperature(
                "RAVEN_CHAT_STRUCTURED_TEMPERATURE", STRUCTURED_TEMPERATURE_DEFAULT,
            ),
            answer_presence_penalty=_optional_number("RAVEN_CHAT_ANSWER_PRESENCE_PENALTY", -2.0, 2.0),
            answer_frequency_penalty=_optional_number("RAVEN_CHAT_ANSWER_FREQUENCY_PENALTY", -2.0, 2.0),
            answer_repetition_penalty=_number_or_default(
                "RAVEN_CHAT_ANSWER_REPETITION_PENALTY", ANSWER_SAMPLING_DEFAULTS["repetition_penalty"], 0.5, 2.0,
            ),
            answer_top_p=_number_or_default("RAVEN_CHAT_ANSWER_TOP_P", ANSWER_SAMPLING_DEFAULTS["top_p"], 0.01, 1.0),
            answer_top_k=_integer_or_default("RAVEN_CHAT_ANSWER_TOP_K", ANSWER_SAMPLING_DEFAULTS["top_k"], 1, 1000),
            answer_decoding_guard=_optional_choice("RAVEN_CHAT_ANSWER_DECODING_GUARD", DECODING_GUARDS),
            answer_min_tokens=_integer_or_default(
                ANSWER_MIN_TOKENS_ENV, ANSWER_MIN_TOKENS_DEFAULT, 0, MAX_ANSWER_MIN_TOKENS,
            ),
            retry_sampling=SamplingProfile(
                name="retry",
                temperature=_number_or_default("RAVEN_ANSWER_RETRY_TEMPERATURE", RETRY_SAMPLING_DEFAULTS["temperature"], 0.0, 2.0),
                top_p=_number_or_default("RAVEN_ANSWER_RETRY_TOP_P", RETRY_SAMPLING_DEFAULTS["top_p"], 0.01, 1.0),
                top_k=_integer_or_default("RAVEN_ANSWER_RETRY_TOP_K", RETRY_SAMPLING_DEFAULTS["top_k"], 1, 1000),
                repetition_penalty=_number_or_default(
                    "RAVEN_ANSWER_RETRY_REPETITION_PENALTY", RETRY_SAMPLING_DEFAULTS["repetition_penalty"], 0.5, 2.0,
                ),
            ),
            image_sampling=SamplingProfile(
                name="image",
                temperature=_number_or_default("RAVEN_IMAGE_TEMPERATURE", IMAGE_SAMPLING_DEFAULTS["temperature"], 0.0, 2.0),
                top_p=_number_or_default("RAVEN_IMAGE_TOP_P", IMAGE_SAMPLING_DEFAULTS["top_p"], 0.01, 1.0),
                top_k=_integer_or_default("RAVEN_IMAGE_TOP_K", IMAGE_SAMPLING_DEFAULTS["top_k"], 1, 1000),
            ),
            image_min_tokens=_optional_integer("RAVEN_IMAGE_MIN_TOKENS", 0, MAX_ANSWER_MIN_TOKENS)
            if os.getenv("RAVEN_IMAGE_MIN_TOKENS", "").strip() else IMAGE_MIN_TOKENS_DEFAULT,
            image_only_language=(os.getenv("RAVEN_IMAGE_ONLY_LANGUAGE", "").strip().lower() or IMAGE_ONLY_LANGUAGE_DEFAULT),
            image_language_line=strict_boolean("RAVEN_IMAGE_LANGUAGE_LINE", os.getenv("RAVEN_IMAGE_LANGUAGE_LINE")),
            lock_lease_seconds=_positive_float("RAVEN_CHAT_LOCK_LEASE_SECONDS", "460"),
            memory_token_budget=_positive_int("RAVEN_CHAT_MEMORY_TOKEN_BUDGET", "6000"),
            summary_source_limit=_positive_int("RAVEN_CHAT_SUMMARY_SOURCE_LIMIT", "12"),
            summary_max_tokens=_positive_int("RAVEN_CHAT_SUMMARY_MAX_TOKENS", "256"),
            summary_timeout_seconds=_positive_float("RAVEN_CHAT_SUMMARY_TIMEOUT_SECONDS", "12"),
            summary_total_timeout_seconds=_positive_float("RAVEN_CHAT_SUMMARY_TOTAL_TIMEOUT_SECONDS", "150"),
            summary_char_budget=_positive_int("RAVEN_CHAT_SUMMARY_CHAR_BUDGET", "9000"),
            summary_min_words=_positive_int("RAVEN_CHAT_SUMMARY_MIN_WORDS", str(DEFAULT_SUMMARY_MIN_WORDS)),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if not self.site:
            raise ServiceConfigurationError("RAVEN_CHAT_SITE is required")
        if not 1 <= self.summary_min_words <= 50:
            raise ServiceConfigurationError("RAVEN_CHAT_SUMMARY_MIN_WORDS must be from 1 to 50")
        if len(self.service_token) < 32 or any(c in self.service_token for c in "\r\n"):
            raise ServiceConfigurationError("RAVEN_CHAT_SERVICE_TOKEN must contain at least 32 characters")
        if not self.database_url.startswith("mysql+pymysql://"):
            raise ServiceConfigurationError("DATABASE_URL must use mysql+pymysql for ERP MariaDB")
        if not self.redis_url.startswith(("redis://", "rediss://")):
            raise ServiceConfigurationError("RAVEN_CHAT_REDIS_URL is required for the distributed lock")
        try:
            url = httpx.URL(self.model_gateway_url)
        except httpx.InvalidURL:
            raise ServiceConfigurationError("MODEL_GATEWAY_URL is invalid") from None
        if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
            raise ServiceConfigurationError("MODEL_GATEWAY_URL must be an HTTP(S) base URL without credentials, query or fragment")
        if not self.model_gateway_api_key or any(c in self.model_gateway_api_key for c in "\r\n"):
            raise ServiceConfigurationError("MODEL_GATEWAY_API_KEY is required")
        for name, key_id in (
            ("RAVEN_CHAT_GATEWAY_KEY_ID", self.gateway_key_id),
            ("RAVEN_CHAT_AUXILIARY_GATEWAY_KEY_ID", self.auxiliary_gateway_key_id),
        ):
            if key_id and (
                len(key_id) > 128 or not key_id.isascii()
                or any(character.isspace() or ord(character) < 33 for character in key_id)
            ):
                raise ServiceConfigurationError(f"{name} is invalid")
        if not self.medmo_model:
            raise ServiceConfigurationError("MEDMO_SERVED_MODEL_NAME is required")
        if not 1 <= self.history_limit <= MAX_HISTORY_MESSAGES:
            raise ServiceConfigurationError(f"RAVEN_CHAT_HISTORY_LIMIT must be 1..{MAX_HISTORY_MESSAGES}")
        if not MAX_QUESTION_CHARS <= self.history_char_budget <= MAX_TEXT_BYTES:
            raise ServiceConfigurationError(
                f"RAVEN_CHAT_HISTORY_CHAR_BUDGET must be {MAX_QUESTION_CHARS}..{MAX_TEXT_BYTES}"
            )
        # The ceiling is the completion
        # reservation that ``input_token_capacity()`` withholds from the proven
        # serving window, so this is the largest answer the budget can honour;
        # the API now returns a configuration error for exactly what the client
        # would reject.  It is imported, never redeclared, so the two layers
        # cannot drift apart again.
        if not 1 <= self.max_new_tokens <= MAX_ANSWER_TOKENS:
            # The value itself is never echoed: it comes from an operator's
            # private runtime file.  The message names both spellings because
            # the isolated stack sets this variable from
            # RAVEN_ISOLATED_MAX_NEW_TOKENS (api.compose.yml), and an operator
            # who only sees the container-side name cannot find the line.
            raise ServiceConfigurationError(
                f"RAVEN_CHAT_MAX_NEW_TOKENS must be 1..{MAX_ANSWER_TOKENS}: the allowed maximum is "
                f"{MAX_ANSWER_TOKENS} (the answer token reservation, scr/prompt_budget.py MAX_ANSWER_TOKENS); "
                "in the isolated stack it is set from RAVEN_ISOLATED_MAX_NEW_TOKENS in .api.runtime.env; "
                "the configured value is not shown"
            )
        if self.image_only_language not in IMAGE_ONLY_LANGUAGES:
            raise ServiceConfigurationError("RAVEN_IMAGE_ONLY_LANGUAGE must be ar or en")
        if not 1 <= self.image_max_new_tokens <= MAX_ANSWER_TOKENS:
            raise ServiceConfigurationError(f"RAVEN_CHAT_IMAGE_MAX_NEW_TOKENS must be 1..{MAX_ANSWER_TOKENS}")
        min_tokens_ceiling = min(MAX_ANSWER_MIN_TOKENS, self.max_new_tokens - 1)
        if (
            isinstance(self.answer_min_tokens, bool) or not isinstance(self.answer_min_tokens, int)
            or not 0 <= self.answer_min_tokens <= min_tokens_ceiling
        ):
            raise ServiceConfigurationError(f"{ANSWER_MIN_TOKENS_ENV} must be an integer from 0 to {min_tokens_ceiling}")
        if not 1 <= self.memory_token_budget <= 12_000:
            raise ServiceConfigurationError("RAVEN_CHAT_MEMORY_TOKEN_BUDGET must be 1..12000")
        if not 1 <= self.summary_source_limit <= 40:
            raise ServiceConfigurationError("RAVEN_CHAT_SUMMARY_SOURCE_LIMIT must be 1..40")
        if not 1 <= self.summary_max_tokens <= 512:
            raise ServiceConfigurationError("RAVEN_CHAT_SUMMARY_MAX_TOKENS must be 1..512")
        if not 1 <= self.summary_char_budget <= MAX_TEXT_BYTES:
            raise ServiceConfigurationError("RAVEN_CHAT_SUMMARY_CHAR_BUDGET is invalid")
        if not self.summary_timeout_seconds <= self.summary_total_timeout_seconds <= 180:
            raise ServiceConfigurationError("RAVEN_CHAT_SUMMARY_TOTAL_TIMEOUT_SECONDS must be at least the per-call timeout and at most 180")
        # A request may never write an answer after its lock has expired.  This
        # avoids relying on a renewal task while an isolated ai_chat worker is
        # blocked in the model call.
        if self.lock_lease_seconds <= self.request_timeout_seconds + 5:
            raise ServiceConfigurationError(
                "RAVEN_CHAT_LOCK_LEASE_SECONDS must exceed request timeout by at least 5 seconds"
            )


class _RepositoryBoundedJobLocator(BaseModel):
    """Owner and Raven identifiers bounded exactly as persistence bounds them.

    The repository validators are imported, never restated.  Before they were
    applied here, a signed body whose ``reply_message_id`` carried a control
    character, or whose owner carried an inner space, passed this contract and
    then raised ``ValueError`` (or a Pydantic ``ValidationError``) inside the
    metadata service or the job repository, which the app answered with 500.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    owner_user_id: str = Field(min_length=1, max_length=MAX_ACCESS_USER_ID_LENGTH)
    channel_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)

    @field_validator("owner_user_id")
    @classmethod
    def _repository_bounded_owner(cls, value: str) -> str:
        return validate_access_user_id(value)

    @field_validator("channel_id")
    @classmethod
    def _repository_bounded_channel(cls, value: str) -> str:
        return validate_raven_identifier(value, "channel_id")


class RavenJobStatusRequest(_RepositoryBoundedJobLocator):
    question_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)
    source_revision: StrictInt = Field(default=0, ge=0, le=MAX_DATABASE_INTEGER)

    @field_validator("question_message_id")
    @classmethod
    def _repository_bounded_question(cls, value: str) -> str:
        return validate_raven_identifier(value, "question_message_id")


class RavenReplyCitationsRequest(_RepositoryBoundedJobLocator):
    """A bridge-verified durable assistant reply identifier.

    The browser never supplies this to the API directly. The bridge derives
    owner and channel from its current Frappe session before signing it.
    """

    reply_message_id: str = Field(min_length=1, max_length=MAX_RAVEN_IDENTIFIER_LENGTH)

    @field_validator("reply_message_id")
    @classmethod
    def _repository_bounded_reply(cls, value: str) -> str:
        return validate_raven_identifier(value, "reply_message_id")


class RavenJobStatusResponse(BaseModel):
    job_id: str
    # The durable ledger publishes a bounded safe vocabulary today, but this
    # endpoint must remain forward-compatible with a future non-sensitive
    # public state rather than rejecting an otherwise valid owner response.
    status: str
    updated_at: str
    terminal: "RavenTerminalAnswerMetadata | None" = None


class RavenTerminalAnswerMetadata(BaseModel):
    """Small durable terminal projection for the trusted Raven bridge only."""

    model_config = ConfigDict(extra="forbid")

    outcome: AnswerOutcome
    finish_reason: AnswerFinishReason | None = None
    fallback_status: AnswerFallbackStatus
    observation_kind: Literal["visual_observation"] | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def visual_observation_is_a_model_terminal_only(self) -> "RavenTerminalAnswerMetadata":
        if self.observation_kind is not None and (
            self.outcome != "model"
            or self.finish_reason is None
            or self.fallback_status in {"no_context", "clarification"}
        ):
            raise ValueError("visual observation terminal metadata is invalid")
        return self

    @model_validator(mode="after")
    def outside_sources_is_a_completed_model_terminal(self) -> "RavenTerminalAnswerMetadata":
        # M5.3: a completed answer that displays no citation.  It always has a
        # finish reason, may follow a no-context retrieval, and is never a
        # clarification or a visual observation.
        if self.outcome == "outside_sources" and (
            self.finish_reason is None
            or self.fallback_status == "clarification"
            or self.observation_kind is not None
        ):
            raise ValueError("outside-sources terminal metadata is invalid")
        return self


class RavenCancelledResponse(BaseModel):
    status: Literal["cancelled"]


class RavenLibraryCitationResponse(BaseModel):
    label: str
    title: str
    # Always emitted, null for an unpaginated or cross-page source: the bridge
    # rejects a citation key set without it.
    page_number_zero_based: StrictInt | None = Field(default=None, ge=0)
    # Omitted for legacy/single-page citations.  A cross-page answer carries
    # the complete ordered page list while preserving the old nullable field.
    page_numbers_zero_based: list[StrictInt] | None = Field(default=None, exclude_if=lambda value: value is None)
    rank: StrictInt = Field(ge=1)
    scope: Literal["public", "private"]


class RavenLibraryCitationsResponse(BaseModel):
    state: Literal["pending", "available", "none"] = "available"
    citations: list[RavenLibraryCitationResponse]


class RavenLibraryRelevanceSourceResponse(BaseModel):
    label: str
    reranker_score: float | None = None
    reranker_relevance: float | None = Field(default=None, ge=0, le=1)
    reranker_relevance_transform: Literal["sigmoid-v1"] | None = None


class RavenLibraryRelevanceResponse(BaseModel):
    state: Literal["pending", "available", "none"]
    sources: list[RavenLibraryRelevanceSourceResponse]


class RavenReplyTerminalResponse(BaseModel):
    state: Literal["pending", "available", "none"]
    terminal: RavenTerminalAnswerMetadata | None = None


class RavenHealthResponse(BaseModel):
    status: Literal["ok", "ready"]


_S2S_UNAVAILABLE_RESPONSE = {
    401: {"model": ApiErrorResponse, "description": "Missing or invalid bridge bearer token."},
    422: {"model": ApiErrorResponse, "description": "The request body is invalid."},
    503: {"model": ApiErrorResponse, "description": "The chat dependency is unavailable."},
}


class Lease(Protocol):
    async def assert_held(self) -> None: ...

    async def release(self) -> None: ...


class LeaseManager(Protocol):
    async def acquire(self, *, key: str, lease_seconds: float) -> Lease | None: ...

    async def ping(self) -> None: ...

    async def close(self) -> None: ...


class RedisLease:
    def __init__(self, client: Any, key: str, token: str) -> None:
        self._client, self._key, self._token = client, key, token

    async def assert_held(self) -> None:
        if await self._client.get(self._key) != self._token:
            raise LockLostError("Raven channel lease was lost before reply persistence")

    async def release(self) -> None:
        await self._client.eval(
            "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) end return 0",
            1,
            self._key,
            self._token,
        )


class RedisLeaseManager:
    """Redis token lease; production cannot fall back to process-local locking."""

    def __init__(self, redis_url: str) -> None:
        try:
            import redis.asyncio as redis
        except ImportError as exc:  # pragma: no cover - deployment configuration branch
            raise ServiceConfigurationError("redis package is required for Raven chat locking") from exc
        self._client = redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=2,
        )

    async def acquire(self, *, key: str, lease_seconds: float) -> Lease | None:
        token = secrets.token_urlsafe(32)
        acquired = await self._client.set(key, token, nx=True, px=int(lease_seconds * 1000))
        return RedisLease(self._client, key, token) if acquired else None

    async def ping(self) -> None:
        if await self._client.ping() is not True:
            raise RuntimeError("Redis did not acknowledge ping")

    async def close(self) -> None:
        await self._client.aclose()


class AsyncMedMoClient(Protocol):
    async def generate(self, *, user_id: str, chat_id: UUID, messages: list[ChatMessage]) -> ModelAnswer | str: ...

    async def summarize(self, *, messages: list[ChatMessage], max_tokens: int) -> str: ...

    async def complete_metadata(self, *, messages: list[ChatMessage], max_tokens: int) -> str: ...

    async def close(self) -> None: ...


def _model_stage(event: str, *, stage: str, invocation: ModelInvocation | None, outcome: str | None = None, **fields: Any) -> None:
    """Emit bounded model-path timing without prompts, bodies, URLs, or errors."""

    context = current_correlation_context()
    payload: dict[str, Any] = {"stage": stage, "provider": "gateway", **fields}
    if invocation is not None:
        run_id = str(invocation.run_id)
        payload.update({"run_id": run_id, "trace_id": context.get("trace_id", run_id), "kind": invocation.kind})
        # A summary chunk's logical request ID is a call-level identifier
        # (``<job-id>:chunk:<n>``), not the durable job identifier.  Preserve
        # the worker-bound job ID when available; only a standalone canonical
        # UUID may serve as a conservative fallback.
        if context.get("job_id"):
            payload["job_id"] = context["job_id"]
        elif invocation.logical_request_id is not None:
            try:
                payload["job_id"] = str(UUID(invocation.logical_request_id))
            except (TypeError, ValueError, AttributeError):
                pass
    elif context.get("trace_id"):
        payload["trace_id"] = context["trace_id"]
    if outcome is not None:
        payload["outcome"] = outcome
    log_metric(event, **payload)


class MedMoHttpChatClient:
    """Bounded Raven-to-gateway client.  It imports no RAG graph or Modal SDK."""

    def __init__(
        self,
        settings: RavenChatServiceSettings,
        *,
        http_client: httpx.AsyncClient | None = None,
        model_run_recorder: ModelRunRecorder | None = None,
        service_auth_settings: ServiceAuthSettings | None = None,
    ) -> None:
        self._settings = settings
        self._own_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            follow_redirects=False,
            limits=httpx.Limits(max_connections=settings.max_inflight, max_keepalive_connections=settings.max_inflight),
        )
        self._slots = asyncio.BoundedSemaphore(settings.max_inflight)
        self._model_run_recorder = model_run_recorder or NullModelRunRecorder()
        self._service_auth_settings = service_auth_settings

    def set_service_auth_settings(self, settings: ServiceAuthSettings | None) -> None:
        """Set lifecycle-owned S2S settings after standalone startup validation."""

        self._service_auth_settings = settings

    def _gateway_request(self, *, payload: dict[str, Any], invocation: ModelInvocation | None) -> tuple[str, dict[str, str], bytes]:
        """Serialize once and, in signed mode, bind exact bytes to the Gateway."""

        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        target = httpx.URL(f"{self._settings.model_gateway_url}/v1/chat/completions")
        headers: dict[str, str] = {"content-type": "application/json"}
        auth = self._service_auth_settings
        if auth is not None and auth.mode == "signed":
            try:
                key_id = (
                    self._settings.auxiliary_gateway_key_id
                    if invocation is not None and invocation.kind in {"title", "summary"}
                    and self._settings.auxiliary_gateway_key_id
                    else self._settings.gateway_key_id or None
                )
                headers = sign_service_request(
                    settings=auth,
                    purpose=ServicePurpose.GATEWAY,
                    site=self._settings.site,
                    method="POST",
                    transport_url=str(target),
                    body=body,
                    owner_user_id=invocation.native_ref.owner_user_id if invocation and invocation.native_ref else None,
                    channel_id=invocation.native_ref.channel_id if invocation and invocation.native_ref else None,
                    key_id=key_id,
                )
                # Correlation is metadata, not an authority claim. The Gateway
                # reads it only after this RFC 9421 request has authenticated.
                headers.update(outbound_trace_headers())
            except (ServiceAuthConfigurationError, ServiceAuthError) as exc:
                # This happens before ``httpx`` receives a request object.  It
                # is therefore safe for the fenced dispatcher to use its
                # confirmed-pre-dispatch retry path.  Do not merge this with a
                # generic analytics write failure, which can occur after an
                # actual provider response has been received.
                raise GatewaySigningUnavailable("Gateway service signing is unavailable") from exc
        else:
            if not legacy_development_mode_enabled():
                raise AnalyticsCaptureUnavailable("Gateway service authentication is not configured")
            headers["Authorization"] = f"Bearer {self._settings.model_gateway_api_key}"
        if invocation is not None:
            headers["X-Request-ID"] = str(invocation.run_id)
        return str(target), headers, body

    async def generate(self, *, user_id: str, chat_id: UUID, messages: list[ChatMessage], response_format: dict[str, Any] | None = None) -> ModelAnswer:
        return await self._generate(messages=messages, invocation=None, response_format=response_format)

    async def generate_with_telemetry(
        self,
        *,
        user_id: str,
        chat_id: UUID,
        messages: list[ChatMessage],
        invocation: ModelInvocation,
        on_delta: StreamDeltaCallback | None = None,
        response_format: dict[str, Any] | None = None,
        sampling: SamplingProfile | None = None,
        min_tokens: int | None = None,
        max_tokens: int | None = None,
    ) -> ModelAnswer:
        """Generate one answer, using SSE only when an ordered delta sink is supplied."""
        return await self._generate(
            messages=messages, invocation=invocation, on_delta=on_delta, response_format=response_format,
            sampling=sampling, min_tokens=min_tokens, max_tokens=max_tokens,
        )

    async def _generate(
        self,
        *,
        messages: list[ChatMessage],
        invocation: ModelInvocation | None,
        on_delta: StreamDeltaCallback | None = None,
        response_format: dict[str, Any] | None = None,
        sampling: SamplingProfile | None = None,
        min_tokens: int | None = None,
        max_tokens: int | None = None,
    ) -> ModelAnswer:
        """Run one answer POST.  A replay never reaches this method.

        ``min_tokens`` (plan 2026-11-08 A1) is sent only when the caller passes
        a positive value: the dispatcher passes it for a study answer only,
        never for a greeting or a structured call (it is not a sampling extra).
        """
        payload = {
            "model": self._settings.medmo_model,
            # The caller's messages are sent as they are: the fixed gateway
            # system line was removed (owner, 2026-11-02), so each prompt has
            # one versioned system message.
            "messages": [_gateway_chat_message(item) for item in messages],
            # A question with an image has its own, shorter ceiling.
            "max_tokens": (
                min(self._settings.image_max_new_tokens, self._settings.max_new_tokens)
                if any(item.images for item in messages) else self._settings.max_new_tokens
            ),
        }
        if self._settings.answer_temperature is not None:
            payload["temperature"] = self._settings.answer_temperature
        payload.update(self._settings.sampling_extras())
        if self._settings.answer_decoding_guard is not None:
            # The GPU server swaps this name for its own processor (2026-11-08).
            payload["decoding_guard"] = self._settings.answer_decoding_guard
        if any(item.images for item in messages):
            # An image call is sampled as the model card shows: the text
            # answer's temperature, penalties and decoding guard do not apply.
            for name in ("temperature", "top_p", "top_k", "presence_penalty", "frequency_penalty", "repetition_penalty"):
                payload.pop(name, None)
            payload.pop("decoding_guard", None)
            payload.update(self._settings.image_sampling.fields())
        if sampling is not None:
            # One regeneration of a degenerate answer (plan 2026-11-08): its
            # profile replaces the answer's own sampling for this call only.
            for name in ("temperature", "top_p", "top_k", "presence_penalty", "frequency_penalty", "repetition_penalty"):
                payload.pop(name, None)
            payload.update(sampling.fields())
        if max_tokens is not None and max_tokens > 0:
            # A caller's own smaller ceiling (plan 2026-11-08 A8: the translation call).
            payload["max_tokens"] = min(int(payload["max_tokens"]), int(max_tokens))
        if min_tokens is not None and min_tokens > 0:
            if response_format is not None:
                raise ValueError("min_tokens is for a free-text answer only")
            payload["min_tokens"] = min(int(min_tokens), int(payload["max_tokens"]) - 1)
        if invocation is not None:
            # The durable run UUID is server-generated before the signed POST.
            # The co-resident Gateway maps this opaque field to SGLang's
            # internal ``rid`` and rejects caller-supplied ``rid`` values, so
            # a bounded cancellation can target only this exact generation.
            payload["request_id"] = str(invocation.run_id)
        if response_format is not None:
            payload["response_format"] = _validated_structured_answer_response_format(response_format, image_count=sum(len(item.images) for item in messages))
        if on_delta is not None:
            payload["stream"] = True
            # SGLang/OpenAI-compatible servers send the final provider usage
            # in a choices=[] SSE event only when this is requested.
            payload["stream_options"] = {"include_usage": True}
            return await self._stream_completion(
                payload=payload,
                timeout_seconds=self._settings.request_timeout_seconds,
                invocation=invocation,
                maximum_bytes=MAX_TEXT_BYTES,
                on_delta=on_delta,
            )
        return await self._completion(
            payload=payload,
            timeout_seconds=self._settings.request_timeout_seconds,
            invocation=invocation,
            maximum_bytes=MAX_TEXT_BYTES,
        )

    async def _completion(
        self,
        *,
        payload: dict[str, Any],
        timeout_seconds: float,
        invocation: ModelInvocation | None,
        maximum_bytes: int,
    ) -> ModelAnswer:
        invocation = _with_actual_request_snapshot(invocation, payload)
        admission_started = time.monotonic()
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as exc:
            _model_stage("stage_failure", stage="admission", invocation=invocation, outcome="failure", duration_ms=int((time.monotonic() - admission_started) * 1000), error_class=type(exc).__name__)
            raise ChatBusyError("MedMo admission is full") from exc
        _model_stage("stage_end", stage="admission", invocation=invocation, outcome="success", duration_ms=int((time.monotonic() - admission_started) * 1000))
        generation_started: float | None = None
        try:
            if invocation is not None and not await self._model_run_recorder.start(invocation):
                # No POST is attempted without its intended audit record.
                # Callers must still keep generic analytics failures
                # quarantined: a custom model implementation may raise the
                # same class after it has already contacted a provider.
                raise AnalyticsCaptureUnavailable("model analytics start is unavailable")
            started = time.monotonic()
            generation_started = started
            _model_stage("stage_begin", stage="generation", invocation=invocation)
            try:
                target, headers, raw_body = self._gateway_request(payload=payload, invocation=invocation)
            except GatewaySigningUnavailable:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    failure_kind="gateway_signing_unavailable",
                )
                raise
            try:
                response = await self._http.post(
                    target,
                    headers=headers,
                    content=raw_body,
                    timeout=httpx.Timeout(
                        timeout_seconds,
                        connect=self._settings.connect_timeout_seconds,
                        pool=0.05,
                    ),
                )
            except asyncio.CancelledError:
                await self._record_unknown(
                    invocation, "cancelled", latency_ms=int((time.monotonic() - started) * 1000)
                )
                raise
            except httpx.TimeoutException as exc:
                await self._record_unknown(
                    invocation, "timeout", latency_ms=int((time.monotonic() - started) * 1000)
                )
                raise ModelUnavailableError("MedMo request timed out") from exc
            except httpx.HTTPError as exc:
                await self._record_unknown(
                    invocation, "transport", latency_ms=int((time.monotonic() - started) * 1000)
                )
                raise ModelUnavailableError("MedMo is unavailable") from exc
            elapsed_ms = int((time.monotonic() - started) * 1000)
            # ``http.post`` has already consumed the complete non-stream body.
            # Keep this distinct from the streaming response-header milestone.
            _model_stage("stage_end", stage="body_received", invocation=invocation, outcome="success" if response.status_code < 400 else "failure", duration_ms=elapsed_ms, http_status=response.status_code, bytes_received=len(response.content), retry_count=0)
            if (
                response.status_code in {429, 503}
                and response.headers.get(GATEWAY_DISPATCH_STATE_HEADER) == "not-dispatched"
            ):
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=elapsed_ms,
                    upstream_http_status=response.status_code,
                    failure_kind="gateway_admission_rejected",
                    gateway_request_id=_gateway_request_id(response),
                )
                raise GatewayAdmissionRejected(
                    "Gateway rejected before model dispatch", status_code=response.status_code
                )
            if response.status_code != 200:
                # A 5xx response may follow an upstream timeout after work was
                # accepted. Mark the analytic outcome explicitly uncertain;
                # the durable job remains quarantined and is never regenerated.
                if 400 <= response.status_code < 500:
                    await self._record_terminal(
                        invocation,
                        outcome="failed",
                        latency_ms=elapsed_ms,
                        upstream_http_status=response.status_code,
                        failure_kind="gateway_http_rejection",
                        gateway_request_id=_gateway_request_id(response),
                    )
                    raise ModelRequestRejectedError("MedMo refused the request")
                else:
                    await self._record_unknown(
                        invocation,
                        "upstream_5xx",
                        latency_ms=elapsed_ms,
                        upstream_http_status=response.status_code,
                        gateway_request_id=_gateway_request_id(response),
                    )
                raise ModelUnavailableError("MedMo rejected the request")
            try:
                decoded = response.json()
            except ValueError as exc:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=elapsed_ms,
                    upstream_http_status=response.status_code,
                    failure_kind="invalid_provider_response",
                    gateway_request_id=_gateway_request_id(response),
                )
                raise ModelUnavailableError("MedMo returned an invalid response") from exc
            usage = _provider_usage(decoded, invocation=invocation)
            returned_model = _bounded_provider_text(decoded.get("model") if isinstance(decoded, dict) else None, 255)
            choices = decoded.get("choices") if isinstance(decoded, dict) else None
            finish_reason = _bounded_provider_text(
                choices[0].get("finish_reason") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None,
                64,
            )
            try:
                answer = decoded["choices"][0]["message"]["content"]
            except (KeyError, IndexError, TypeError) as exc:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=elapsed_ms,
                    upstream_http_status=response.status_code,
                    failure_kind="invalid_provider_response",
                    gateway_request_id=_gateway_request_id(response),
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelUnavailableError("MedMo returned an invalid response") from exc
            if not isinstance(answer, str) or not answer.strip():
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=elapsed_ms,
                    upstream_http_status=response.status_code,
                    failure_kind="incomplete_provider_output",
                    gateway_request_id=_gateway_request_id(response),
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelOutputIncompleteError("MedMo returned an incomplete answer")
            if len(answer.encode("utf-8")) > maximum_bytes:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=elapsed_ms,
                    upstream_http_status=response.status_code,
                    failure_kind="provider_output_too_large",
                    gateway_request_id=_gateway_request_id(response),
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelUnavailableError("MedMo answer exceeds the chat storage limit")
            # ``length`` means the provider stopped at its output budget.  A
            # nonempty, syntactically valid response is still real model
            # output: preserve it and retain the exact finish reason in the
            # model run.  We never continue or retry the paid request here.
            await self._record_terminal(
                invocation,
                outcome="succeeded",
                latency_ms=elapsed_ms,
                upstream_http_status=response.status_code,
                gateway_request_id=_gateway_request_id(response),
                returned_model=returned_model,
                finish_reason=finish_reason,
                usage=usage,
                raw_completion=answer,
            )
            _model_stage("stage_end", stage="generation", invocation=invocation, outcome="success", duration_ms=elapsed_ms, http_status=response.status_code, bytes_received=len(response.content), retry_count=0, finish_reason=finish_reason or "unknown", prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens, total_tokens=usage.total_tokens, cached_tokens=usage.cached_tokens)
            return ModelAnswer(
                text=answer,
                completion_tokens=usage.output_tokens or 0,
                output_tokens=usage.output_tokens,
                input_tokens=usage.input_tokens,
                total_tokens=usage.total_tokens,
                cached_tokens=usage.cached_tokens,
                usage_source=usage.usage_source,
                returned_model=returned_model,
                finish_reason=finish_reason,
                gateway_request_id=_gateway_request_id(response),
                first_token_top_logprobs=_first_token_top_logprobs(decoded) if payload.get("logprobs") else (),
            )
        except asyncio.CancelledError:
            if generation_started is not None:
                _model_stage("stage_end", stage="generation", invocation=invocation, outcome="cancelled", duration_ms=int((time.monotonic() - generation_started) * 1000), retry_count=0, transport_result="consumer_closed")
            raise
        except Exception as error:
            if generation_started is not None:
                _model_stage("stage_failure", stage="generation", invocation=invocation, outcome="failure", duration_ms=int((time.monotonic() - generation_started) * 1000), retry_count=0, error_class=type(error).__name__)
            raise
        finally:
            self._slots.release()

    async def _stream_completion(
        self,
        *,
        payload: dict[str, Any],
        timeout_seconds: float,
        invocation: ModelInvocation | None,
        maximum_bytes: int,
        on_delta: StreamDeltaCallback,
    ) -> ModelAnswer:
        """Make one bounded SSE request and validate a complete answer stream.

        A transport error after the POST starts is deliberately *uncertain*: the
        model may have generated even when the client did not receive a terminal
        event.  This method never retries that POST.
        """
        invocation = _with_actual_request_snapshot(invocation, payload)
        admission_started = time.monotonic()
        try:
            await asyncio.wait_for(self._slots.acquire(), timeout=0.05)
        except TimeoutError as exc:
            _model_stage("stage_failure", stage="admission", invocation=invocation, outcome="failure", duration_ms=int((time.monotonic() - admission_started) * 1000), error_class=type(exc).__name__)
            raise ChatBusyError("MedMo admission is full") from exc
        _model_stage("stage_end", stage="admission", invocation=invocation, outcome="success", duration_ms=int((time.monotonic() - admission_started) * 1000))
        started = time.monotonic()
        generation_started: float | None = started
        transport_bytes = 0
        transport_chunks = 0
        _model_stage("stage_begin", stage="generation", invocation=invocation)
        try:
            if invocation is not None and not await self._model_run_recorder.start(invocation):
                raise AnalyticsCaptureUnavailable("model analytics start is unavailable")
            try:
                target, headers, raw_body = self._gateway_request(payload=payload, invocation=invocation)
            except GatewaySigningUnavailable:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    failure_kind="gateway_signing_unavailable",
                )
                raise
            decoder = _SSEEventDecoder()
            text_parts: list[str] = []
            output_bytes = 0
            first_content_logged = False
            done = False
            finish_reason: str | None = None
            returned_model: str | None = None
            usage = ProviderUsage()
            gateway_request_id: str | None = None
            try:
                async with asyncio.timeout(timeout_seconds):
                    async with self._http.stream(
                        "POST",
                        target,
                        headers=headers,
                        content=raw_body,
                        timeout=httpx.Timeout(
                            timeout_seconds,
                            connect=self._settings.connect_timeout_seconds,
                            pool=0.05,
                        ),
                    ) as response:
                        gateway_request_id = _gateway_request_id(response)
                        elapsed_ms = int((time.monotonic() - started) * 1000)
                        _model_stage("stage_end", stage="upstream_headers", invocation=invocation, outcome="success" if response.status_code < 400 else "failure", duration_ms=elapsed_ms, http_status=response.status_code, retry_count=0)
                        if (
                            response.status_code in {429, 503}
                            and response.headers.get(GATEWAY_DISPATCH_STATE_HEADER) == "not-dispatched"
                        ):
                            await response.aread()
                            await self._record_terminal(
                                invocation,
                                outcome="failed",
                                latency_ms=elapsed_ms,
                                upstream_http_status=response.status_code,
                                failure_kind="gateway_admission_rejected",
                                gateway_request_id=gateway_request_id,
                            )
                            raise GatewayAdmissionRejected(
                                "Gateway rejected before model dispatch", status_code=response.status_code
                            )
                        if response.status_code != 200:
                            await response.aread()
                            if 400 <= response.status_code < 500:
                                await self._record_terminal(
                                    invocation,
                                    outcome="failed",
                                    latency_ms=elapsed_ms,
                                    upstream_http_status=response.status_code,
                                    failure_kind="gateway_http_rejection",
                                    gateway_request_id=gateway_request_id,
                                )
                                raise ModelRequestRejectedError("MedMo refused the request")
                            else:
                                await self._record_unknown(
                                    invocation,
                                    "upstream_5xx",
                                    latency_ms=elapsed_ms,
                                    upstream_http_status=response.status_code,
                                    gateway_request_id=gateway_request_id,
                                )
                            raise ModelUnavailableError("MedMo rejected the request")
                        async for raw_chunk in response.aiter_bytes():
                            transport_bytes += len(raw_chunk)
                            transport_chunks += 1
                            for raw_event in decoder.feed(raw_chunk):
                                if raw_event == "[DONE]":
                                    if done:
                                        raise _SSEProtocolError("stream emitted more than one terminal event")
                                    done = True
                                    break
                                if done:
                                    raise _SSEProtocolError("stream emitted data after [DONE]")
                                try:
                                    event = json.loads(raw_event)
                                except json.JSONDecodeError as exc:
                                    raise _SSEProtocolError("stream event is not valid JSON") from exc
                                if not isinstance(event, dict):
                                    raise _SSEProtocolError("stream event must be an object")
                                if "error" in event:
                                    error = event.get("error")
                                    if (
                                        isinstance(error, dict)
                                        and error.get("code") == GATEWAY_STREAM_TIMEOUT_ERROR_CODE
                                    ):
                                        raise _SSEGatewayTimeout()
                                    raise _SSEProtocolError("stream emitted an error payload")
                                returned_model = _bounded_provider_text(event.get("model"), 255) or returned_model
                                event_usage = _provider_usage(event, invocation=invocation)
                                if any(value is not None for value in event_usage.__dict__.values()):
                                    usage = event_usage
                                choices = event.get("choices")
                                if choices is None or choices == []:
                                    continue
                                if finish_reason is not None:
                                    raise _SSEProtocolError("stream emitted choices after terminal finish")
                                if not isinstance(choices, list) or not isinstance(choices[0], dict):
                                    raise _SSEProtocolError("stream choices are invalid")
                                choice = choices[0]
                                if choice.get("index", 0) != 0:
                                    raise _SSEProtocolError("stream first choice is not index zero")
                                candidate_finish = _bounded_provider_text(choice.get("finish_reason"), 64)
                                delta = choice.get("delta")
                                if delta is not None:
                                    if not isinstance(delta, dict):
                                        raise _SSEProtocolError("stream delta is invalid")
                                    content = delta.get("content")
                                    if content is not None:
                                        if not isinstance(content, str):
                                            raise _SSEProtocolError("stream content is invalid")
                                        if content:
                                            output_bytes += len(content.encode("utf-8"))
                                            if output_bytes > maximum_bytes:
                                                raise _SSEProtocolError("stream output exceeds the chat storage limit")
                                            # Awaiting makes callback order and backpressure explicit; only
                                            # answer text reaches the consumer, never reasoning/tool deltas.
                                            if not first_content_logged:
                                                first_content_logged = True
                                                _model_stage("stage_end", stage="first_content_received", invocation=invocation, outcome="success", duration_ms=int((time.monotonic() - started) * 1000), bytes_received=transport_bytes, chunk_count=transport_chunks)
                                            await on_delta(content)
                                            text_parts.append(content)
                                # OpenAI-compatible providers may put the final
                                # content delta and finish reason in the same event.
                                # It becomes terminal only after that delta is kept.
                                if candidate_finish is not None:
                                    finish_reason = candidate_finish
                            if done:
                                break
                        if not done:
                            for raw_event in decoder.finish():
                                if raw_event == "[DONE]":
                                    if done:
                                        raise _SSEProtocolError("stream emitted more than one terminal event")
                                    done = True
                                else:
                                    raise _SSEProtocolError("stream ended with an incomplete SSE event")
            except asyncio.CancelledError:
                await self._record_unknown(
                    invocation, "cancelled", latency_ms=int((time.monotonic() - started) * 1000), gateway_request_id=gateway_request_id
                )
                raise
            except (TimeoutError, httpx.TimeoutException):
                await self._record_unknown(
                    invocation, "timeout", latency_ms=int((time.monotonic() - started) * 1000), gateway_request_id=gateway_request_id
                )
                raise ModelUnavailableError("MedMo stream timed out") from None
            except _SSEGatewayTimeout:
                await self._record_unknown(
                    invocation, "timeout", latency_ms=int((time.monotonic() - started) * 1000), gateway_request_id=gateway_request_id
                )
                raise ModelUnavailableError("MedMo stream timed out") from None
            except httpx.HTTPError as exc:
                await self._record_unknown(
                    invocation, "transport", latency_ms=int((time.monotonic() - started) * 1000), gateway_request_id=gateway_request_id
                )
                raise ModelUnavailableError("MedMo is unavailable") from exc
            except _SSEProtocolError as exc:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    upstream_http_status=200,
                    failure_kind="invalid_provider_response",
                    gateway_request_id=gateway_request_id,
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelUnavailableError("MedMo returned an invalid stream") from exc
            except GatewayAdmissionRejected:
                raise
            except ModelUnavailableError:
                raise
            except Exception as exc:
                # A consumer failure can close a live response after dispatch;
                # it must not be recorded as a failed model answer or retried.
                await self._record_unknown(
                    invocation, "stream_consumer", latency_ms=int((time.monotonic() - started) * 1000), gateway_request_id=gateway_request_id
                )
                raise ModelUnavailableError("MedMo stream was interrupted") from exc
            if not done or finish_reason is None:
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    upstream_http_status=200,
                    failure_kind="invalid_provider_response",
                    gateway_request_id=gateway_request_id,
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelUnavailableError("MedMo stream ended without a complete answer")
            if not "".join(text_parts).strip():
                await self._record_terminal(
                    invocation,
                    outcome="failed",
                    latency_ms=int((time.monotonic() - started) * 1000),
                    upstream_http_status=200,
                    failure_kind="incomplete_provider_output",
                    gateway_request_id=gateway_request_id,
                    returned_model=returned_model,
                    finish_reason=finish_reason,
                    usage=usage,
                )
                raise ModelOutputIncompleteError("MedMo returned an incomplete answer")
            # An explicit output-budget finish with collected text is a
            # completed transport result, even when its prose may be
            # truncated.  Persist it once and expose ``finish_reason`` for
            # honest downstream presentation; do not generate a continuation.
            elapsed_ms = int((time.monotonic() - started) * 1000)
            await self._record_terminal(
                invocation,
                outcome="succeeded",
                latency_ms=elapsed_ms,
                upstream_http_status=200,
                gateway_request_id=gateway_request_id,
                returned_model=returned_model,
                finish_reason=finish_reason,
                usage=usage,
                raw_completion="".join(text_parts),
            )
            _model_stage("stage_end", stage="stream_closed", invocation=invocation, outcome="success", duration_ms=elapsed_ms, http_status=200, bytes_received=transport_bytes, chunk_count=transport_chunks, retry_count=0, finish_reason=finish_reason or "unknown", transport_result="closed", prompt_tokens=usage.input_tokens, completion_tokens=usage.output_tokens, total_tokens=usage.total_tokens, cached_tokens=usage.cached_tokens)
            _model_stage("stage_end", stage="generation", invocation=invocation, outcome="success", duration_ms=elapsed_ms, http_status=200, bytes_received=transport_bytes, chunk_count=transport_chunks, retry_count=0, finish_reason=finish_reason or "unknown")
            return ModelAnswer(
                text="".join(text_parts),
                completion_tokens=usage.output_tokens or 0,
                output_tokens=usage.output_tokens,
                input_tokens=usage.input_tokens,
                total_tokens=usage.total_tokens,
                cached_tokens=usage.cached_tokens,
                usage_source=usage.usage_source,
                returned_model=returned_model,
                finish_reason=finish_reason,
                gateway_request_id=gateway_request_id,
            )
        except asyncio.CancelledError:
            _model_stage("stage_end", stage="stream_closed", invocation=invocation, outcome="cancelled", duration_ms=int((time.monotonic() - started) * 1000), bytes_received=transport_bytes, chunk_count=transport_chunks, retry_count=0, transport_result="consumer_closed")
            _model_stage("stage_end", stage="generation", invocation=invocation, outcome="cancelled", duration_ms=int((time.monotonic() - started) * 1000), retry_count=0, transport_result="consumer_closed")
            raise
        except Exception as error:
            _model_stage("stage_failure", stage="stream_closed", invocation=invocation, outcome="failure", duration_ms=int((time.monotonic() - started) * 1000), bytes_received=transport_bytes, chunk_count=transport_chunks, retry_count=0, transport_result="stream_error", error_class=type(error).__name__)
            _model_stage("stage_failure", stage="generation", invocation=invocation, outcome="failure", duration_ms=int((time.monotonic() - started) * 1000), retry_count=0, error_class=type(error).__name__)
            raise
        finally:
            self._slots.release()

    async def summarize(self, *, messages: list[ChatMessage], max_tokens: int) -> str:
        """Create a summary from transcript records through the same Gateway."""
        prompt = build_summary_prompt(messages)
        answer = await self._completion(
            payload={
                "model": self._settings.medmo_model,
                "messages": [{"role": item.role, "content": item.content} for item in prompt],
                "max_tokens": max_tokens,
            },
            timeout_seconds=self._settings.summary_timeout_seconds,
            invocation=None,
            maximum_bytes=12_000,
        )
        return answer.text.strip()

    async def summarize_with_telemetry(
        self,
        *,
        messages: list[ChatMessage],
        max_tokens: int,
        invocation: ModelInvocation,
        already_rendered: bool = False,
    ) -> ModelAnswer:
        """Persist telemetry for transcript records or a shared rendered prompt."""
        prompt = messages if already_rendered else build_summary_prompt(messages)
        return await self._completion(
            payload={
                "model": self._settings.medmo_model,
                "messages": [{"role": item.role, "content": item.content} for item in prompt],
                "max_tokens": max_tokens,
            },
            timeout_seconds=self._settings.summary_timeout_seconds,
            invocation=invocation,
            maximum_bytes=12_000,
        )

    async def complete_metadata(self, *, messages: list[ChatMessage], max_tokens: int) -> str:
        """Bounded non-answer completion for a title; still goes through Gateway only."""

        answer = await self._completion(
            payload={
                "model": self._settings.medmo_model,
                "messages": [{"role": item.role, "content": item.content} for item in messages],
                "max_tokens": max_tokens,
            },
            timeout_seconds=self._settings.summary_timeout_seconds,
            invocation=None,
            maximum_bytes=1024,
        )
        return answer.text

    async def complete_question_plan(
        self,
        *,
        messages: list[ChatMessage],
        max_tokens: int,
        response_format: dict[str, Any],
        timeout_seconds: float,
        invocation: ModelInvocation | None = None,
    ) -> ModelAnswer:
        """v10 call 1: one bounded ``json_schema`` plan completion, no stream."""
        payload: dict[str, Any] = {
            "model": self._settings.medmo_model,
            "messages": [_gateway_chat_message(item) for item in messages],
            "max_tokens": max_tokens,
            "response_format": _validated_structured_answer_response_format(response_format, image_count=0),
        }
        if self._settings.structured_temperature is not None:
            payload["temperature"] = self._settings.structured_temperature
        if invocation is not None:
            payload["request_id"] = str(invocation.run_id)
        return await self._completion(
            payload=payload,
            timeout_seconds=min(timeout_seconds, self._settings.request_timeout_seconds),
            invocation=invocation,
            maximum_bytes=QUESTION_PLAN_MAX_BYTES,
        )

    async def complete_turn_analysis(
        self,
        *,
        messages: list[ChatMessage],
        max_tokens: int,
        response_format: dict[str, Any],
        timeout_seconds: float,
        invocation: ModelInvocation | None = None,
    ) -> ModelAnswer:
        """The turn analysis before retrieval (2026-11-05): one bounded ``json_schema`` completion."""
        payload: dict[str, Any] = {
            "model": self._settings.medmo_model,
            "messages": [_gateway_chat_message(item) for item in messages],
            "max_tokens": max_tokens,
            "response_format": _validated_structured_answer_response_format(response_format, image_count=0),
        }
        # 2026-11-05: a classification is decoded like the answer (greedy by
        # default); unset, the server sampled and routed a lesson question as social.
        if self._settings.structured_temperature is not None:
            payload["temperature"] = self._settings.structured_temperature
        if invocation is not None:
            payload["request_id"] = str(invocation.run_id)
        return await self._completion(
            payload=payload,
            timeout_seconds=min(timeout_seconds, self._settings.request_timeout_seconds),
            invocation=invocation,
            maximum_bytes=QUESTION_PLAN_MAX_BYTES,
        )

    async def complete_attachment_reference(
        self,
        *,
        messages: list[ChatMessage],
        top_logprobs: int,
        timeout_seconds: float,
        invocation: ModelInvocation | None = None,
    ) -> ModelAnswer:
        """The yes/no attachment-reference question (2026-11-10): one token and its alternatives.

        Greedy like every classification here; the decision is the caller's,
        made from ``first_token_top_logprobs``, never from the chosen token.
        """
        payload: dict[str, Any] = {
            "model": self._settings.medmo_model,
            "messages": [_gateway_chat_message(item) for item in messages],
            "max_tokens": 1,
            "logprobs": True,
            "top_logprobs": top_logprobs,
        }
        if self._settings.structured_temperature is not None:
            payload["temperature"] = self._settings.structured_temperature
        if invocation is not None:
            payload["request_id"] = str(invocation.run_id)
        return await self._completion(
            payload=payload,
            timeout_seconds=min(timeout_seconds, self._settings.request_timeout_seconds),
            invocation=invocation,
            maximum_bytes=ATTACHMENT_REFERENCE_MAX_BYTES,
        )

    async def complete_metadata_with_telemetry(
        self, *, messages: list[ChatMessage], max_tokens: int, invocation: ModelInvocation
    ) -> ModelAnswer:
        return await self._completion(
            payload={
                "model": self._settings.medmo_model,
                "messages": [{"role": item.role, "content": item.content} for item in messages],
                "max_tokens": max_tokens,
            },
            timeout_seconds=self._settings.summary_timeout_seconds,
            invocation=invocation,
            maximum_bytes=1024,
        )

    async def _record_terminal(
        self,
        invocation: ModelInvocation | None,
        *,
        outcome: Literal["succeeded", "failed", "cancelled", "uncertain"],
        latency_ms: int,
        upstream_http_status: int | None = None,
        failure_kind: str | None = None,
        gateway_request_id: str | None = None,
        returned_model: str | None = None,
        finish_reason: str | None = None,
        usage: ProviderUsage = ProviderUsage(),
        raw_completion: str | None = None,
    ) -> None:
        if invocation is None:
            return
        persisted = await self._model_run_recorder.finish(
            invocation,
            ModelInvocationFinish(
                outcome=outcome,
                latency_ms=latency_ms,
                upstream_http_status=upstream_http_status,
                failure_kind=failure_kind,
                gateway_request_id=gateway_request_id,
                returned_model=returned_model,
                finish_reason=finish_reason,
                usage=usage,
                raw_completion=raw_completion,
            ),
        )
        LOGGER.info(
            "model_gateway_stage run_id=%s kind=%s outcome=%s duration_ms=%d http_status=%s analytics_persisted=%s",
            invocation.run_id,
            invocation.kind,
            outcome,
            latency_ms,
            upstream_http_status,
            persisted,
        )

    async def _record_unknown(
        self,
        invocation: ModelInvocation | None,
        reason: str,
        *,
        latency_ms: int,
        upstream_http_status: int | None = None,
        gateway_request_id: str | None = None,
    ) -> None:
        if invocation is None:
            return
        LOGGER.warning("model_run_outcome_uncertain run_id=%s kind=%s reason=%s", invocation.run_id, invocation.kind, reason)
        await self._record_terminal(
            invocation,
            outcome="uncertain",
            latency_ms=latency_ms,
            upstream_http_status=upstream_http_status,
            failure_kind=reason,
            gateway_request_id=gateway_request_id,
        )

    async def close(self) -> None:
        if self._own_client:
            await self._http.aclose()


def _nonnegative_int(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= MAX_DATABASE_INTEGER else None


#: At most this many first-token alternatives are kept, each token at most this long.
FIRST_TOKEN_LOGPROBS_MAX_ITEMS = 20
FIRST_TOKEN_LOGPROBS_MAX_TOKEN_CHARS = 64


def _first_token_top_logprobs(decoded: Any) -> tuple[tuple[str, float], ...]:
    """The OpenAI-shaped ``choices[0].logprobs.content[0].top_logprobs`` as bounded pairs.

    A missing or malformed field is an empty tuple: the caller then has no
    score and falls back, never fails.  Only finite, non-positive log
    probabilities of short string tokens are kept.
    """

    try:
        alternatives = decoded["choices"][0]["logprobs"]["content"][0]["top_logprobs"]
    except (KeyError, IndexError, TypeError):
        return ()
    if not isinstance(alternatives, list):
        return ()
    pairs: list[tuple[str, float]] = []
    for item in alternatives[:FIRST_TOKEN_LOGPROBS_MAX_ITEMS]:
        if not isinstance(item, dict):
            continue
        token, logprob = item.get("token"), item.get("logprob")
        if not isinstance(token, str) or len(token) > FIRST_TOKEN_LOGPROBS_MAX_TOKEN_CHARS:
            continue
        if isinstance(logprob, bool) or not isinstance(logprob, (int, float)):
            continue
        if not math.isfinite(float(logprob)) or float(logprob) > 0.0:
            continue
        pairs.append((token, float(logprob)))
    return tuple(pairs)


def _bounded_provider_text(value: Any, maximum: int) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value[:maximum] if value else None


def _provider_usage(decoded: Any, *, invocation: ModelInvocation | None = None) -> ProviderUsage:
    """Read only OpenAI-compatible provider counters; never estimate tokens."""

    usage = decoded.get("usage") if isinstance(decoded, dict) else None
    if not isinstance(usage, dict):
        return ProviderUsage()
    def number(name: str, value: Any) -> int | None:
        parsed = _nonnegative_int(value)
        if value is not None and parsed is None:
            LOGGER.info(
                "provider_usage_discarded run_id=%s kind=%s field=%s",
                invocation.run_id if invocation else None,
                invocation.kind if invocation else None,
                name,
            )
        return parsed

    cached = number("cached_tokens", usage.get("cached_tokens"))
    details = usage.get("prompt_tokens_details")
    if cached is None and isinstance(details, dict):
        cached = number("prompt_tokens_details.cached_tokens", details.get("cached_tokens"))
    values = ProviderUsage(
        input_tokens=number("prompt_tokens", usage.get("prompt_tokens")),
        output_tokens=number("completion_tokens", usage.get("completion_tokens")),
        total_tokens=number("total_tokens", usage.get("total_tokens")),
        cached_tokens=cached,
    )
    if any(value is not None for value in (values.input_tokens, values.output_tokens, values.total_tokens, values.cached_tokens)):
        # Counters came from the OpenAI-compatible response body returned by
        # the upstream model through the Gateway.  Keep the DB vocabulary so
        # the terminal analytics write validates rather than failing silently.
        return ProviderUsage(**{**values.__dict__, "usage_source": "upstream_reported"})
    return values


def _with_actual_request_snapshot(
    invocation: ModelInvocation | None, payload: dict[str, Any]
) -> ModelInvocation | None:
    """Attach only the exact bounded text request sent to Gateway.

    This executes immediately before the recorder start and HTTP POST.  It is
    intentionally strict: an unexpected payload shape yields no snapshot
    rather than serialising a new request feature (for example binary images,
    headers, or tools) into analytics without an explicit review.
    """

    if invocation is None:
        return None
    # Each request must prove its own snapshot; never reuse an older one.
    invocation = replace(invocation, prompt_snapshot_complete=False,
                         prompt_messages=None, request_parameters=None)
    messages = payload.get("messages")
    model = payload.get("model")
    max_tokens = payload.get("max_tokens")
    temperature = payload.get("temperature")
    min_tokens = payload.get("min_tokens")
    if not isinstance(messages, list) or not isinstance(model, str) or type(max_tokens) is not int:
        return invocation
    snapshots: list[PromptMessageSnapshot] = []
    total_bytes = 0
    for message in messages:
        if not isinstance(message, dict):
            return invocation
        role = message.get("role")
        content = message.get("content")
        if role not in {"system", "user", "assistant", "tool"}:
            return invocation
        if isinstance(content, str):
            text_content = content
        elif isinstance(content, list):
            # Preserve only prompt text for the in-process trace record.  Image
            # bytes/data URIs are deliberately never recorded in model
            # invocation snapshots.
            text_parts = [
                part.get("text")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str)
            ]
            if len(text_parts) != 1:
                return invocation
            text_content = text_parts[0]
        else:
            return invocation
        if not text_content:
            return invocation
        total_bytes += len(text_content.encode("utf-8"))
        if len(snapshots) >= 64 or total_bytes > 65_535:
            return invocation
        snapshots.append(PromptMessageSnapshot(role=role, content=text_content))
    return replace(
        invocation,
        prompt_messages=tuple(snapshots),
        prompt_snapshot_complete=bool(snapshots),
        request_parameters=RequestParametersSnapshot(
            model=model, max_tokens=max_tokens,
            temperature=float(temperature) if isinstance(temperature, (int, float)) and not isinstance(temperature, bool) else None,
            min_tokens=min_tokens if type(min_tokens) is int else None,
        ),
    )



async def summarize_records_with_telemetry(
    llm: AsyncMedMoClient,
    *,
    transcript: list[ChatMessage],
    prior_summary: str | None,
    max_tokens: int,
    invocation_for_chunk: Callable[[int], ModelInvocation],
    source_byte_budget: int,
    min_words: int = DEFAULT_SUMMARY_MIN_WORDS,
) -> tuple[str, int | None] | None:
    """Summarize every bounded transcript chunk before advancing coverage.

    Each chunk is a separately recorded real model invocation. A failed or
    acknowledgement-only chunk returns ``None`` so callers leave the persisted
    summary watermark unchanged.
    """

    rendered = _render_summary_transcript(transcript)
    chunks = _utf8_chunks(rendered, byte_budget=_summary_chunk_budget(source_byte_budget))
    if not chunks:
        return None
    rolling = prior_summary
    output_tokens: int | None = None
    for index, chunk in enumerate(chunks, start=1):
        result = await _summarize_rendered_with_telemetry(
            llm,
            rendered_transcript=chunk,
            prior_summary=rolling,
            max_tokens=max_tokens,
            invocation=invocation_for_chunk(index),
        )
        summary, output_tokens = _summary_text_and_output_tokens(result)
        if not is_usable_summary(summary, min_words=min_words):
            return None
        rolling = summary
    return rolling, output_tokens



def _summary_text_and_output_tokens(result: ModelAnswer | str) -> tuple[str, int | None]:
    """Keep uninstrumented clients compatible without inventing token usage."""

    if isinstance(result, ModelAnswer):
        return result.text, result.output_tokens
    return str(result), None


def _gateway_chat_message(message: ChatMessage) -> dict[str, Any]:
    """Render the question's server-verified native images (send order), then its text, for Gateway.

    The images come first, as in MedMO's own example (image, then prompt).
    """

    if not message.images:
        return {"role": message.role, "content": message.content}
    if message.role != "user":
        raise ValueError("only a user question may carry a native image")
    return {
        "role": message.role,
        "content": [
            *({"type": "image_url", "image_url": {"url": image.data_uri}} for image in message.images),
            {"type": "text", "text": message.content},
        ],
    }


def _gateway_request_id(response: httpx.Response) -> str | None:
    value = response.headers.get("X-Request-ID", "").strip()
    return value[:255] if value else None


async def stream_chat_answer(
    client: MedMoHttpChatClient,
    *,
    user_id: str,
    chat_id: UUID,
    messages: list[ChatMessage],
    invocation: ModelInvocation,
    on_delta: StreamDeltaCallback,
    response_format: dict[str, Any] | None = None,
    min_tokens: int | None = None,
) -> ModelAnswer:
    """Run the chat-only LangGraph stream for a durable worker callback.

    The graph owns delta forwarding; this thin public seam prevents workers
    from bypassing it and calling the HTTP client's stream callback directly.
    """

    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    from scr.integrations.chat_graph import stream_chat_answer as run_graph_stream
    from scr.stores.llm.medmo_chat_model import MedMoChatModel

    message_types = {"user": HumanMessage, "assistant": AIMessage, "system": SystemMessage}
    rendered = []
    for message in messages:
        message_type = message_types.get(message.role)
        if message_type is None:
            raise ValueError(f"unsupported MedMo stream role: {message.role}")
        if not message.images:
            rendered.append(message_type(content=message.content))
        else:
            rendered.append(message_type(
                content=[
                    {"type": "text", "text": message.content},
                    *({"type": "image_url", "image_url": {"url": image.data_uri}} for image in message.images),
                ],
                additional_kwargs={"raven_verified_images": message.images},
            ))
    model = MedMoChatModel(
        client=client,
        user_id=user_id,
        chat_id=chat_id,
        invocation=invocation,
        response_format=response_format,
        min_tokens=min_tokens,
    )
    return await run_graph_stream(model=model, messages=rendered, on_delta=on_delta)


async def _generate_with_telemetry(
    llm: AsyncMedMoClient,
    *,
    user_id: str,
    chat_id: UUID,
    messages: list[ChatMessage],
    invocation: ModelInvocation,
    on_delta: StreamDeltaCallback | None = None,
    response_format: dict[str, Any] | None = None,
    sampling: SamplingProfile | None = None,
    min_tokens: int | None = None,
    max_tokens: int | None = None,
) -> ModelAnswer | str:
    method = getattr(llm, "generate_with_telemetry", None)
    if callable(method):
        arguments: dict[str, Any] = {
            "user_id": user_id,
            "chat_id": chat_id,
            "messages": messages,
            "invocation": invocation,
        }
        if on_delta is not None:
            arguments["on_delta"] = on_delta
        if response_format is not None:
            arguments["response_format"] = response_format
        if sampling is not None:
            arguments["sampling"] = sampling
        if min_tokens:
            arguments["min_tokens"] = min_tokens
        if max_tokens:
            arguments["max_tokens"] = max_tokens
        return await method(**arguments)
    if min_tokens or max_tokens:
        raise ModelUnavailableError("This model client does not support min_tokens or max_tokens")
    if sampling is not None:
        raise ModelUnavailableError("This model client does not support a sampling profile")
    if response_format is not None:
        raise ModelUnavailableError("This model client does not support structured output")
    if on_delta is not None:
        raise ModelUnavailableError("This model client does not support streaming")
    return await llm.generate(user_id=user_id, chat_id=chat_id, messages=messages)


def _validated_structured_answer_response_format(value: object, *, image_count: int = 0) -> dict[str, Any]:
    """Allow only the closed set of reviewed provider JSON-schema envelopes.

    Since 2026-11-02 the set is the v3 educational image contract (one
    verified image) and the v10 question plan (no image).  The text-answer
    v1/v2 envelopes were removed.  This validation is not evidence that the
    serving SGLang build honors the schema.
    """

    from scr.stores.library.answer_contract import structured_answer_json_schema

    image_v3_expected = tuple({"type": "json_schema", "json_schema": {
        "name": "raven_library_image_educational_v3", "strict": True,
        "schema": structured_answer_json_schema(image_only=only),
    }} for only in (False, True))
    if value in image_v3_expected:
        if not 1 <= image_count <= MAX_QUESTION_IMAGES:
            raise ValueError("v3 educational response format requires verified images")
        return value
    if value == plan_prompts.response_format():
        if image_count != 0:
            raise ValueError("question plan response format takes no image")
        return value
    if value == turn_prompts.response_format():
        # 2026-11-05: the turn analysis reads text only (facts say whether
        # images came with the message).
        if image_count != 0:
            raise ValueError("turn analysis response format takes no image")
        return value
    raise ValueError("structured answer response format is invalid")


async def _summarize_rendered_with_telemetry(
    llm: AsyncMedMoClient,
    *,
    rendered_transcript: str,
    prior_summary: str | None,
    max_tokens: int,
    invocation: ModelInvocation,
) -> ModelAnswer | str:
    prompt = _summary_prompt_from_rendered(rendered_transcript, prior_summary=prior_summary)
    method = getattr(llm, "summarize_with_telemetry", None)
    if callable(method):
        return await method(messages=prompt, max_tokens=max_tokens, invocation=invocation, already_rendered=True)
    return await llm.summarize(messages=prompt, max_tokens=max_tokens)


async def _complete_metadata_with_telemetry(
    llm: AsyncMedMoClient,
    *,
    messages: list[ChatMessage],
    max_tokens: int,
    invocation: ModelInvocation,
) -> str:
    method = getattr(llm, "complete_metadata_with_telemetry", None)
    if callable(method):
        result = await method(messages=messages, max_tokens=max_tokens, invocation=invocation)
        return result.text if isinstance(result, ModelAnswer) else str(result)
    return await llm.complete_metadata(messages=messages, max_tokens=max_tokens)


class RavenChatStore:
    """Readiness checks over the native assistant schema.

    The legacy projection reads and writes this store used to front
    (``prepare``/``persist_reply``/summaries/facts) were removed with the
    non-native mode; readiness and the dispatchers still need these two.
    """

    def __init__(self, crud: SQLAlchemyRavenChatCrud) -> None:
        self._crud = crud

    def ping(self) -> None:
        self._crud.ping()

    def verify_schema(self) -> None:
        self._crud.verify_schema()


class RavenChatService:
    """Shared chat-model plumbing for the native handler.

    It owns no request flow of its own any more: the synchronous ``answer`` and
    the projection memory-fact chain were caller-less and went with the legacy
    mode.  The native job handler reads ``_adapter``, ``_llm``, ``_leases``,
    ``_settings`` and ``_memory`` from it; readiness reads ``_store``.
    """

    def __init__(
        self,
        *,
        adapter: RavenPersistenceAdapter,
        store: RavenChatStore,
        llm: AsyncMedMoClient,
        leases: LeaseManager,
        settings: RavenChatServiceSettings,
    ) -> None:
        self._adapter, self._store, self._llm, self._leases, self._settings = adapter, store, llm, leases, settings
        self._memory = SQLChatMemoryOrchestrator(token_budget=settings.memory_token_budget)


def _mounted_service(request: Request) -> RavenChatService:
    service = getattr(request.app.state, "chat_service", None)
    if not isinstance(service, RavenChatService):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    return service


def _mounted_metadata_service(request: Request) -> RavenMetadataService:
    service = getattr(request.app.state, "raven_metadata_service", None)
    if not isinstance(service, RavenMetadataService):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    return service


def _mounted_settings(request: Request) -> RavenChatServiceSettings:
    settings = getattr(request.app.state, "raven_chat_settings", None)
    if not isinstance(settings, RavenChatServiceSettings):
        raise HTTPException(status_code=503, detail="chat_not_configured")
    return settings


async def _require_mounted_bridge(request: Request) -> ServicePrincipal:
    settings = _mounted_settings(request)
    principal = await require_service_request(
        request,
        purpose=ServicePurpose.JOBS,
        expected_site=settings.site,
        legacy_token=settings.service_token,
        require_owner_channel=True,
    )
    if retirement_http_enabled(request.scope):
        try:
            evidence = await anyio.to_thread.run_sync(account_evidence, request.app, principal.owner_user_id)
            epoch = evidence.epoch
            await acquire_http_identity(request.scope, owner=principal.owner_user_id, epoch=epoch)
        except Exception as error:
            raise HTTPException(status_code=503, detail="identity_unavailable") from error
    return principal


def _native_source_http_error(error: Exception) -> HTTPException:
    """Map a native Raven resolver failure to the bridge's existence-oracle rule.

    A denied source answers exactly like an absent one (404 ``not_found``), so
    a caller cannot learn whether another student's channel or message
    exists.  A bridge outage is retryable (503 with ``Retry-After``) and must
    not be cached as an absence.  Neither body echoes an identifier.
    """

    if isinstance(error, RavenNativeImageUnsupported):
        # The student's own proven image in a format the model does not read
        # (2026-11-16): a named refusal, so the student is told PNG or JPEG.
        return HTTPException(status_code=422, detail="native_image_unsupported")
    if isinstance(error, RavenNativeSourceUnavailable):
        return HTTPException(
            status_code=503,
            detail="native_source_unavailable",
            headers={"Retry-After": str(error.retry_after_seconds)},
        )
    return HTTPException(status_code=404, detail="not_found")


async def _verify_native_job_subject(request: Request, payload: RavenJobStatusRequest):
    """Recheck live native ownership before status, cancellation, or citations."""

    lifecycle = getattr(request.app.state, "raven_native_job_lifecycle", None)
    if lifecycle is None:
        raise HTTPException(status_code=503, detail="native_persistence_not_configured")
    try:
        source = await anyio.to_thread.run_sync(
            partial(
                lifecycle.resolve_question,
                access=StudentAccessContext(
                    user_id=payload.owner_user_id, role="student", course_offering_ids=()
                ),
                channel_id=payload.channel_id,
                message_id=payload.question_message_id,
            )
        )
    except (RavenNativeSourceDenied, RavenNativeSourceUnavailable) as exc:
        raise _native_source_http_error(exc) from exc
    if (
        source.owner_user_id != payload.owner_user_id
        or source.site != _mounted_settings(request).site
        or source.conversation_channel_id != payload.channel_id
        or source.message_id != payload.question_message_id
        or source.source_revision != payload.source_revision
    ):
        raise HTTPException(status_code=404, detail="not_found")
    return source


@raven_jobs_router.post(
    "/v1/raven/jobs",
    response_model=RavenJobAccepted,
    status_code=202,
    
    tags=["chat-jobs"],
    operation_id="raven_accept_chat_job",
    summary="Durably accept a Raven question",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "The source is not available to this owner."},
        409: {"model": ApiErrorResponse, "description": "The immutable job binding conflicts."},
    },
)
async def mounted_raven_job(
    payload: RavenJobRequest, request: Request, principal: ServicePrincipal = Depends(_require_mounted_bridge)
) -> RavenJobAccepted:
    """Durably acknowledge an already-authorized bridge event without inference."""

    require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
    return await accept_native_job(payload, request)


async def accept_native_job(payload: RavenJobRequest, request: Request, *, fresh_library_identity: bool = False, selection_cleared: bool = False, parent_channel_id: str | None = None) -> RavenJobAccepted:
    """Shared application acceptance after the caller authenticates its own boundary.

    The caller supplies server-derived identity and trusted native envelope only.
    This use case independently resolves and compares current native evidence;
    it neither authenticates browser tokens nor fabricates service principals.
    ``parent_channel_id`` is an internal hint from the inbox's proven channel;
    it is never read from the HTTP body or headers.
    """
    try:
        payload = RavenJobRequest.model_validate(payload)
        if type(selection_cleared) is not bool or (selection_cleared and payload.library_selection is not None):
            raise ValueError("invalid native selection clear")
        lifecycle = getattr(request.app.state, "raven_native_job_lifecycle", None)
        if lifecycle is None:
            # Native acceptance must be explicitly composed with a
            # server-side Raven resolver and native ledger.  There is no
            # projection path to fall back to.
            raise HTTPException(status_code=503, detail="native_persistence_not_configured")
        state = request.app.state
        if (not retirement_http_enabled({'app': request.app})
                or not callable(getattr(getattr(state, 'retirement_http_barrier', None), 'acquire_worker', None))
                or not callable(getattr(getattr(state, 'account_epoch_evidence', None), 'account_evidence', None))):
            raise HTTPException(status_code=503, detail="identity_unavailable")
        access = StudentAccessContext(
            user_id=payload.owner_user_id,
            role="student",
            course_offering_ids=(),
        )
        # Resolve and compare all bridge evidence before it can create a
        # durable job.  A bad S2S payload must leave no pending work.
        # The concrete Frappe reader is synchronous by design and may
        # wait on its private S2S endpoint. Keep that I/O off FastAPI's
        # request loop before any durable acceptance begins.
        source = await anyio.to_thread.run_sync(
            partial(
                lifecycle.resolve_question,
                access=access,
                channel_id=payload.channel_id,
                message_id=payload.question_message_id,
            )
        )
        if (
            source.owner_user_id != payload.owner_user_id
            or source.site != _mounted_settings(request).site
            or source.conversation_channel_id != payload.channel_id
            or source.message_id != payload.question_message_id
            or source.source_revision != payload.source_revision
            or source.content != payload.question
            or source.question_digest != canonical_question_digest(payload.question)
        ):
            raise HTTPException(status_code=409, detail="native_source_conflict")
        try:
            selection_epoch = await anyio.to_thread.run_sync(partial(
                message_account_epoch, request.app, owner_user_id=source.owner_user_id,
                message_created_at=source.message_created_at))
        except ValueError as error:
            raise HTTPException(status_code=409, detail="job_epoch_reconciliation_required") from error
        except Exception as error:
            raise HTTPException(status_code=503, detail="job_identity_unavailable") from error
        source_parent = source.message_channel_id if source.message_channel_id != source.conversation_channel_id else None
        if parent_channel_id is not None and (
            not isinstance(parent_channel_id, str) or not parent_channel_id
            or parent_channel_id == source.conversation_channel_id
            or (source_parent is not None and source_parent != parent_channel_id)
        ):
            raise HTTPException(status_code=409, detail="invalid_thread")
        parent = parent_channel_id or source_parent
        session_factory = getattr(request.app.state, "raven_chat_session_factory", None)
        inherited = None
        command = parse_assistant_command(source.content)
        needs_inheritance = parent is not None and (parent_channel_id is not None or (
            payload.library_selection is None and not selection_cleared
            and not (payload.attachment_ids and command is None)))
        if needs_inheritance and not callable(session_factory):
            raise HTTPException(status_code=503, detail="native_persistence_not_configured")
        if needs_inheritance:
            try:
                inherited = await anyio.to_thread.run_sync(partial(
                    inherit_native_course_selection, session_factory,
                    owner_user_id=source.owner_user_id, site=source.site,
                    channel_id=source.conversation_channel_id, parent_channel_id=parent,
                    clear_parent=source_parent is not None and command is not None and command.kind == "clear",
                    identity_epoch=selection_epoch,
                ))
            except ValueError as error:
                if parent_channel_id is None:
                    raise
                raise HTTPException(status_code=409, detail="invalid_thread") from error
            except Exception as error:
                if parent_channel_id is None:
                    raise
                raise HTTPException(status_code=503, detail="thread_seed_unavailable") from error
        library_selection = None
        selection_options = {"fresh_identity": True} if fresh_library_identity else {}
        assistant_turn = False
        image_needs_course = False

        async def selected_images() -> tuple:
            references = []
            for attachment_id in payload.attachment_ids:
                image_reference = await anyio.to_thread.run_sync(
                    partial(
                        lifecycle.resolve_image_reference,
                        access=access,
                        channel_id=payload.channel_id,
                        question_message_id=source.message_id,
                        question_source_revision=source.source_revision,
                        attachment_id=attachment_id,
                    )
                )
                # The reader binds its response to the same source, but keep
                # this API boundary explicit before freezing it.
                if (
                    getattr(image_reference, "source_message_id", None) != source.message_id
                    or getattr(image_reference, "source_revision", None) != source.source_revision
                ):
                    raise HTTPException(status_code=409, detail="native_image_source_conflict")
                references.append(image_reference)
            return tuple(references)

        # One function-local import for both selection branches below.
        from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection

        if payload.attachment_ids and parse_assistant_command(source.content) is None:
            # Student-modes plan 2026-11-09 (owner): a question with images is
            # the images and the student's text only -- no course needs to be
            # chosen and no chosen material is searched; the dispatcher sends
            # them to the model as its card shows.
            library_selection = NativeLibrarySelection.for_images(images=await selected_images())
        elif payload.library_selection is None and not selection_cleared:
            # M13 T15: the no-patch bridge sends no selection; the student
            # chose courses with chat commands instead.  A command is answered
            # by the dispatcher itself (no selection, binding untouched).  A
            # question takes the conversation's chosen courses, authorized
            # here by the same validator; when that choice cannot be honoured
            # as it stands, the job is accepted as an assistant turn (the
            # decision is stored on it) and the dispatcher tells the student
            # what changed -- never a plain-chat answer instead.  An image is
            # read only inside a chosen course; sent with none chosen, it gets
            # the fixed "choose a course first" reply instead of being dropped.
            # A text question in a conversation that chose nothing stays plain
            # chat, as before.
            saved = None
            command = parse_assistant_command(source.content)
            if parent is not None and session_factory is not None:
                # M13 T16: the root message of an AI thread lives in the
                # parent DM (proven by the Raven resolver).  A course the LMS
                # button chose for that DM seeds the thread on its first
                # acceptance.  ``/الغاء`` typed in the DM itself also clears
                # the DM's choice, so the next thread starts with none.
                saved = inherited
            elif session_factory is not None:
                saved = await anyio.to_thread.run_sync(partial(
                    load_native_course_selection, session_factory,
                    owner_user_id=source.owner_user_id, site=source.site,
                    channel_id=source.conversation_channel_id, identity_epoch=selection_epoch,
                ))
            if command is not None and (not command.bare or (saved is not None and saved.has_menu)):
                assistant_turn = True
            elif saved is not None and (saved.lessons or saved.files):
                # 2026-11-05: chosen lessons and own files narrow the chosen
                # courses -- the Raven form of the mobile ``lessons``/``files``,
                # resolved by the same validator.  One that no longer resolves
                # (withdrawn lesson, deleted file) marks the question, and the
                # dispatcher says so instead of answering from more.
                scoped: dict[str, tuple[list[str], list[UUID]]] = {}
                for entry in saved.lessons:
                    scoped.setdefault(entry.course, ([], []))[0].append(entry.ref)
                for entry in saved.files:
                    scoped.setdefault(entry.course, ([], []))[1].append(UUID(entry.ref))
                try:
                    library_selection = await resolve_native_library_selection(
                        request, owner_user_id=source.owner_user_id,
                        course_selections=tuple(
                            NativeLibraryCourseSelection.from_values(
                                course_ref=course_ref, chapter_refs=(), lesson_refs=tuple(lessons),
                                private_resource_ids=tuple(files),
                            )
                            for course_ref, (lessons, files) in scoped.items()
                        ),
                        images=await selected_images(), **selection_options,
                    )
                except HTTPException as error:
                    if error.status_code not in {400, 403, 404, 409, 422}:
                        raise
                    library_selection = None
                except ValueError:
                    library_selection = None
                assistant_turn = library_selection is None
            elif saved is not None and saved.books:
                # M13 T20: chosen books narrow the chosen courses -- the
                # question answers from exactly those books.
                library_selection = await resolve_saved_book_selection(
                    request, owner_user_id=source.owner_user_id,
                    book_refs=saved.books, images=await selected_images(), **selection_options,
                )
                assistant_turn = library_selection is None
            elif saved is not None and saved.selected:
                library_selection = await resolve_saved_course_selection(
                    request, owner_user_id=source.owner_user_id,
                    course_keys=saved.selected, images=await selected_images(), **selection_options,
                )
                assistant_turn = library_selection is None
            elif payload.attachment_ids:
                assistant_turn = True
                image_needs_course = True
        elif payload.library_selection is not None:
            images = await selected_images()
            selection_request = payload.library_selection
            if selection_request.courses:
                course_selections = tuple(NativeLibraryCourseSelection.from_values(
                    course_ref=item.course_ref, chapter_refs=item.chapter_refs, lesson_refs=item.lesson_refs,
                    private_resource_ids=item.private_resource_ids,
                ) for item in selection_request.courses)
                library_selection = await resolve_native_library_selection(
                    request, owner_user_id=source.owner_user_id,
                    course_selections=course_selections, images=images, **selection_options,
                )
            else:
                library_selection = await resolve_native_library_selection(
                    request, owner_user_id=source.owner_user_id,
                    course_ref=selection_request.course_ref,
                    chapter_refs=selection_request.chapter_refs,
                    lesson_refs=selection_request.lesson_refs,
                    private_resource_ids=selection_request.private_resource_ids,
                    images=images, **selection_options,
                )
        elif payload.attachment_ids:
            assistant_turn = True
            image_needs_course = True
        # B9: a question sent with files waits for them, and is then answered
        # from its one chosen course widened by those files.  Without exactly
        # one chosen course there is nowhere to add them: refused (422).
        pending_file_keys = tuple(payload.pending_file_keys)
        if pending_file_keys and (
            assistant_turn or library_selection is None or len(library_selection.course_entries) != 1
        ):
            raise HTTPException(status_code=422, detail="pending_files_need_one_course")
        if image_needs_course:
            accepted = await lifecycle.accept_verified_source(source, assistant_turn=True, image_needs_course=True)
        elif assistant_turn:
            accepted = await lifecycle.accept_verified_source(source, assistant_turn=True)
        elif pending_file_keys:
            accepted = await lifecycle.accept_verified_source(
                source, library_selection=library_selection, pending_file_keys=pending_file_keys,
            )
        else:
            accepted = await lifecycle.accept_verified_source(
                source, library_selection=library_selection
            )
        return accepted
    except (RavenNativeSourceDenied, RavenNativeSourceUnavailable) as exc:
        # Raised by the source and image resolvers.  A denied source leaves no
        # durable job and answers like an absent one; an outage is retryable.
        raise _native_source_http_error(exc) from exc
    except RavenJobIdentityUnavailable as exc:
        raise HTTPException(status_code=503, detail="job_identity_unavailable", headers={"Retry-After": "1"}) from exc
    except RavenJobEpochReconciliation as exc:
        raise HTTPException(status_code=409, detail="job_epoch_reconciliation_required") from exc
    except RavenJobQueueFull as exc:
        raise HTTPException(status_code=503, detail="job_queue_full", headers={"Retry-After": "1"}) from exc
    except RavenJobServiceError as exc:
        raise HTTPException(status_code=409, detail="job_conflict") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_job") from exc


@raven_jobs_router.post(
    "/v1/raven/jobs/status",
    response_model=RavenJobStatusResponse,
    
    tags=["chat-jobs"],
    operation_id="raven_get_job_status",
    summary="Get an owner-scoped durable job status",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "The source job is not available to this owner."},
    },
)
async def mounted_raven_job_status(
    payload: RavenJobStatusRequest, request: Request, principal: ServicePrincipal = Depends(_require_mounted_bridge)
) -> RavenJobStatusResponse:
    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        await _verify_native_job_subject(request, payload)
        return await _mounted_metadata_service(request).job_status(**payload.model_dump())
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc


@raven_jobs_router.post(
    "/v1/raven/jobs/citations",
    response_model=RavenLibraryCitationsResponse,
    # No ``response_model_exclude_none``: the Raven bridge accepts only
    # citation key sets that carry ``page_number_zero_based`` (null for an
    # unpaginated or cross-page source) and discards the *whole* response
    # otherwise (raven_chat_bridge/events.py ``library_citations``).
    # ``page_numbers_zero_based`` is dropped by its own ``exclude_if``.
    tags=["chat-jobs"],
    operation_id="raven_get_library_citations",
    summary="Get display-safe citations for a delivered Raven answer",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "No delivered citations are available to this owner."},
    },
)
async def mounted_raven_job_citations(
    payload: RavenJobStatusRequest, request: Request, principal: ServicePrincipal = Depends(_require_mounted_bridge)
) -> RavenLibraryCitationsResponse:
    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        source = await _verify_native_job_subject(request, payload)
        if source is None:
            raise HTTPException(status_code=404, detail="not_found")
        citations = await _mounted_metadata_service(request).library_citations(question=source)
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    return RavenLibraryCitationsResponse(citations=citations)


@raven_jobs_router.post(
    "/v1/raven/jobs/citations/reply",
    response_model=RavenLibraryCitationsResponse,
    # Same exact key set as /v1/raven/jobs/citations; see the note there.
    tags=["chat-jobs"],
    operation_id="raven_get_library_citations_for_reply",
    summary="Get display-safe citations for one durable Raven reply",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "No delivered citations are available to this owner."},
    },
)
async def mounted_raven_reply_citations(
    payload: RavenReplyCitationsRequest,
    request: Request,
    principal: ServicePrincipal = Depends(_require_mounted_bridge),
) -> RavenLibraryCitationsResponse:
    """Resolve citations from a delivered reply, never from a latest source lookup."""

    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        result = await _mounted_metadata_service(request).library_citations_for_reply(
            owner_user_id=payload.owner_user_id,
            channel_id=payload.channel_id,
            reply_message_id=payload.reply_message_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    return RavenLibraryCitationsResponse(**result)


@raven_jobs_router.post(
    "/v1/raven/jobs/relevance/reply",
    response_model=RavenLibraryRelevanceResponse,
    response_model_exclude_none=True,
    tags=["chat-jobs"],
    operation_id="raven_get_library_relevance_for_reply",
    summary="Get label-only reranker relevance metadata for one delivered Raven reply",
    responses={**_S2S_UNAVAILABLE_RESPONSE},
)
async def mounted_raven_reply_relevance(
    payload: RavenReplyCitationsRequest, request: Request, principal: ServicePrincipal = Depends(_require_mounted_bridge),
) -> RavenLibraryRelevanceResponse:
    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        result = await _mounted_metadata_service(request).library_relevance_for_reply(**payload.model_dump())
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    return RavenLibraryRelevanceResponse(**result)


@raven_jobs_router.post(
    "/v1/raven/jobs/terminal/reply",
    response_model=RavenReplyTerminalResponse,
    tags=["chat-jobs"],
    operation_id="raven_get_terminal_answer_for_reply",
    summary="Get safe terminal metadata for one durable Raven reply",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "The reply is not available to this owner."},
    },
)
async def mounted_raven_reply_terminal(
    payload: RavenReplyCitationsRequest,
    request: Request,
    principal: ServicePrincipal = Depends(_require_mounted_bridge),
) -> RavenReplyTerminalResponse:
    """Resolve one reply identity, never a source's latest answer or content."""

    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        result = await _mounted_metadata_service(request).terminal_answer_for_reply(
            owner_user_id=payload.owner_user_id,
            channel_id=payload.channel_id,
            reply_message_id=payload.reply_message_id,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    return RavenReplyTerminalResponse(**result)


@raven_jobs_router.post(
    "/v1/raven/jobs/cancel-uncertain",
    response_model=RavenCancelledResponse,
    
    tags=["chat-jobs"],
    operation_id="raven_cancel_uncertain_job",
    summary="Acknowledge an uncertain job without regenerating it",
    responses={
        **_S2S_UNAVAILABLE_RESPONSE,
        404: {"model": ApiErrorResponse, "description": "The source job is not available to this owner."},
        409: {"model": ApiErrorResponse, "description": "The job is not uncertain."},
    },
)
async def mounted_cancel_uncertain_job(
    payload: RavenJobStatusRequest, request: Request, principal: ServicePrincipal = Depends(_require_mounted_bridge)
) -> RavenCancelledResponse:
    try:
        require_claims(principal, owner_user_id=payload.owner_user_id, channel_id=payload.channel_id)
        await _verify_native_job_subject(request, payload)
        metadata = _mounted_metadata_service(request)
        cancelled = await metadata.cancel_uncertain_job(**payload.model_dump())
        if not cancelled:
            # "No job for this source" and "a job that is not uncertain" both
            # refuse the cancel; only the second is a conflict.  The owned
            # status read raises PermissionError when no job exists, which is
            # the same 404 a foreign or absent source gets.
            await metadata.job_status(**payload.model_dump())
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="not_found") from exc
    if not cancelled:
        raise HTTPException(status_code=409, detail="job_not_uncertain")
    return RavenCancelledResponse(status="cancelled")


@raven_health_router.get(
    "/v1/health/chat/live",
    response_model=RavenHealthResponse,
    tags=["chat-health"],
    operation_id="raven_chat_liveness",
    summary="Check whether the chat API process is live",
)
async def mounted_live() -> RavenHealthResponse:
    return RavenHealthResponse(status="ok")


@raven_health_router.get(
    "/v1/health/chat/ready",
    response_model=RavenHealthResponse,
    tags=["chat-health"],
    operation_id="raven_chat_readiness",
    summary="Check chat dependencies and required schema",
    responses={503: {"model": ApiErrorResponse, "description": "A chat dependency is not ready."}},
)
async def mounted_ready(request: Request) -> RavenHealthResponse:
    service = _mounted_service(request)
    leases = getattr(request.app.state, "lease_manager", None)
    try:
        await leases.ping()
        await anyio.to_thread.run_sync(service._store.ping)
        await anyio.to_thread.run_sync(service._store.verify_schema)
    except Exception as exc:
        LOGGER.warning("raven_chat_readiness_failed type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="not_ready") from exc
    return RavenHealthResponse(status="ready")


#: Every Raven route of this module, jobs first then health, as one router.
#: The same route objects, never copies, so either mounting serves the same
#: handlers.
raven_router = APIRouter(routes=[*raven_jobs_router.routes, *raven_health_router.routes])


# ---------------------------------------------------------------------------
# M13 T16: the LMS course button chooses that course for the assistant DM
# ---------------------------------------------------------------------------

#: Mirrors ``scr/integrations/lms_contract.py`` ``LmsName`` (at most 140
#: characters, no surrounding whitespace, no control or invisible format
#: character).  Importing it would add an ``answering -> raven`` statement the
#: boundary ratchet counts; ``test_library_selection_api.py`` pins the mirror.
_LMS_COURSE_NAME_CONTROL = (
    r"\x00-\x1f\x7f-\x9f\u00ad\u200b-\u200f\u202a-\u202e\u2060-\u2064\u2066-\u2069\ufeff"
)
_LMS_COURSE_NAME = re.compile(
    rf"^[^\s{_LMS_COURSE_NAME_CONTROL}](?:[^{_LMS_COURSE_NAME_CONTROL}]*[^\s{_LMS_COURSE_NAME_CONTROL}])?$"
)
MAX_LMS_COURSE_NAME_LENGTH = 140

library_selection_router = APIRouter()


class ChatLibrarySelectionRequest(BaseModel):
    """The LMS Course whose page the student opened the assistant from."""

    model_config = ConfigDict(extra="forbid")

    lms_course: str = Field(
        min_length=1,
        max_length=MAX_LMS_COURSE_NAME_LENGTH,
        description="The LMS Course document name, as the bridge read it from the course page.",
    )

    @field_validator("lms_course")
    @classmethod
    def _lms_course_name(cls, value: str) -> str:
        if _LMS_COURSE_NAME.fullmatch(value) is None:
            raise ValueError("LMS course name is invalid")
        return value


class ChatLibrarySelectionReceipt(BaseModel):
    """The course is chosen; the response never echoes the course."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["selected"]


class ChatLibrarySelectionClearedReceipt(BaseModel):
    """No course is chosen for the conversation any more (idempotent)."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["cleared"]


@library_selection_router.put(
    "/v1/chats/{chat_id}/library-selection",
    response_model=ChatLibrarySelectionReceipt,
    tags=["chat-activity"],
    operation_id="set_chat_library_selection",
    summary="Choose the LMS course an assistant chat answers from",
    responses={
        401: {"model": ApiErrorResponse, "description": "The Raven bridge authority is missing or invalid."},
        403: {"model": ApiErrorResponse, "description": "The student holds no grant for this course."},
        404: {"model": ApiErrorResponse, "description": "The chat is outside the signed owner and channel."},
        409: {"model": ApiErrorResponse, "description": "The course is granted but has no indexed content yet."},
        422: {"model": ApiErrorResponse, "description": "The request body is invalid."},
        503: {"model": ApiErrorResponse, "description": "The library or the chat runtime is not configured."},
    },
    openapi_extra={"security": [{"RavenServiceSignature": []}]},
    dependencies=[Depends(document_chat_access_headers)],
)
async def set_chat_library_selection(
    chat_id: UUID,
    payload: ChatLibrarySelectionRequest,
    request: Request,
) -> ChatLibrarySelectionReceipt:
    """Store one chosen course on the conversation, like ``/مادة`` (M13 T16).

    The bridge calls this when a student opens the assistant from an LMS
    course page (``raven_chat_bridge.lms_entry.open_assistant``), signed
    for the owner and the student's assistant DM.  The course must be one the
    student may pick now (``resolve_lms_course_preselection``); the choice is
    written to the same ``conversation_state`` column the chat commands use,
    and the next thread the student opens in that DM starts from it
    (``RagChatJobRepository.inherit_course_selection``).  The bridge treats any
    failure here as "no course chosen" and still opens the DM.
    """

    access = await _signed_raven_chat_access(request, chat_id)
    course_key = await resolve_lms_course_preselection(
        request, owner_user_id=access.owner.user_id, lms_course=payload.lms_course,
    )
    try:
        await anyio.to_thread.run_sync(partial(
            preselect_native_course, access.session_factory,
            owner_user_id=access.owner.user_id, site=access.site,
            channel_id=access.channel_id, course_key=course_key, identity_epoch=access.owner.identity_epoch,
        ))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_library_selection") from exc
    return ChatLibrarySelectionReceipt(status="selected")


async def _signed_raven_chat_access(request: Request, chat_id: UUID) -> Any:
    access = await resolve_chat_access(request, chat_id, state_changing=True)
    if (
        access.owner_kind != "raven"
        or not isinstance(access.owner, StudentAccessContext)
        or not isinstance(access.site, str)
        or not access.channel_id
    ):
        raise HTTPException(status_code=404, detail="not_found")
    return access


@library_selection_router.delete(
    "/v1/chats/{chat_id}/library-selection",
    response_model=ChatLibrarySelectionClearedReceipt,
    tags=["chat-activity"],
    operation_id="clear_chat_library_selection",
    summary="Forget the LMS course an assistant chat was opened with",
    responses={
        401: {"model": ApiErrorResponse, "description": "The Raven bridge authority is missing or invalid."},
        404: {"model": ApiErrorResponse, "description": "The chat is outside the signed owner and channel."},
        422: {"model": ApiErrorResponse, "description": "The request is invalid."},
        503: {"model": ApiErrorResponse, "description": "The chat runtime is not configured."},
    },
    openapi_extra={"security": [{"RavenServiceSignature": []}]},
    dependencies=[Depends(document_chat_access_headers)],
)
async def clear_chat_library_selection(chat_id: UUID, request: Request) -> ChatLibrarySelectionClearedReceipt:
    """Empty the conversation's chosen courses (M13 T16).

    The bridge calls this when the student opens the assistant from an LMS
    page that is not a course they may pick (no course, a malformed name, no
    enrolment, or a course the API refused), so the DM stops seeding new AI
    threads with a course the student has left.  Only the choice is emptied:
    the menu snapshot and the material binding are kept.  It reads no
    library and needs no body; nothing is written when nothing is chosen.
    """

    access = await _signed_raven_chat_access(request, chat_id)
    try:
        await anyio.to_thread.run_sync(partial(
            clear_preselected_native_course, access.session_factory,
            owner_user_id=access.owner.user_id, site=access.site, channel_id=access.channel_id,
            identity_epoch=access.owner.identity_epoch,
        ))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="invalid_library_selection") from exc
    return ChatLibrarySelectionClearedReceipt(status="cleared")


def install_library_selection_routes(app: Any) -> None:
    """Mount the LMS-button selection routes (the shared app only: it needs the library)."""

    app.include_router(library_selection_router)



def _optional_number(name: str, low: float, high: float) -> float | None:
    """An optional sampling number in ``low..high``; unset or empty is ``None`` (not sent)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ServiceConfigurationError(f"{name} must be a number from {low:g} to {high:g}") from exc
    if not math.isfinite(value) or not low <= value <= high:
        raise ServiceConfigurationError(f"{name} must be a number from {low:g} to {high:g}")
    return value


def _optional_choice(name: str, allowed: frozenset[str]) -> str | None:
    """An optional value from a closed set; unset or empty is ``None``."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    if raw not in allowed:
        raise ServiceConfigurationError(f"{name} must be one of {', '.join(sorted(allowed))}")
    return raw


def _number_or_default(name: str, default: float, low: float, high: float) -> float:
    """A bounded number from ``name``, or ``default`` when unset."""
    value = _optional_number(name, low, high)
    return float(default) if value is None else value


def _optional_integer(name: str, low: int, high: int) -> int | None:
    """An optional sampling integer in ``low..high``; unset or empty is ``None`` (not sent)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    if not raw.isdigit() or not low <= int(raw) <= high:
        raise ServiceConfigurationError(f"{name} must be an integer from {low} to {high}")
    return int(raw)


def _integer_or_default(name: str, default: int, low: int, high: int) -> int:
    """A bounded integer from ``name``, or ``default`` when unset."""
    value = _optional_integer(name, low, high)
    return int(default) if value is None else value


def _optional_temperature(name: str, default: str) -> float | None:
    """A sampling temperature 0..2, or ``None`` when the variable is set to ``none``."""
    raw = os.getenv(name, default).strip().lower()
    if raw == "none":
        return None
    try:
        value = float(raw)
    except ValueError as exc:
        raise ServiceConfigurationError(f"{name} must be a number from 0 to 2 or none") from exc
    if not math.isfinite(value) or not 0.0 <= value <= 2.0:
        raise ServiceConfigurationError(f"{name} must be a number from 0 to 2 or none")
    return value

def _positive_float(name: str, default: str) -> float:
    try:
        value = float(os.getenv(name, default))
    except ValueError as exc:
        raise ServiceConfigurationError(f"{name} must be numeric") from exc
    if not math.isfinite(value) or value <= 0:
        raise ServiceConfigurationError(f"{name} must be positive")
    return value


def _positive_int(name: str, default: str) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError as exc:
        raise ServiceConfigurationError(f"{name} must be an integer") from exc
    if value <= 0:
        raise ServiceConfigurationError(f"{name} must be positive")
    return value


