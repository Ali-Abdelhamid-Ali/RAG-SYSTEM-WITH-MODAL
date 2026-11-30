"""Validated, query-only serving settings for the co-resident Modal process.

These are starting values supplied by the user, not measured capacity claims.
Deployment code owns Modal decorators, scheduled autoscaling, SGLang launch, and
runtime measurement.  This module deliberately does not alter indexing or any
Qdrant collection contract.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_ENV_PREFIX = "RAG_QUERY_"
LIVE_MODAL_APP_NAME = "rag-query-path-inference"
EXPERIMENT_MODAL_APP_NAME = "rag-query-path-inference-exp"
ModalAppName = Literal["rag-query-path-inference", "rag-query-path-inference-exp"]

# The accepted input set for this module's one strict boolean gate,
# ``allow_scale_to_zero``.  It mirrors ``scr/shared/env_flags.py``'s
# ``TRUE_VALUES``/``FALSE_VALUES`` byte-for-byte and deliberately does not
# import them: ``scr/gpu_modal/**`` is separately deployed, and the recorded
# ``gpu_service_boundary`` contract permits this package only the documented
# monolith infrastructure modules (``scr/observability.py``), so the
# import would register a new boundary violation.  ``on``/``off``/``1``/``0``/
# ``yes``/``no`` are rejected on both sides: that narrowing was researched
# against every artefact in the tree that sets a correctness gate, and a
# tolerant parser here would silently resolve a typo into a continuously
# billing GPU, or out of one.
#
# A mirror is only safe while a test proves it exact, so
# ``test/scr/gpu_modal/query_path_inference/test_warm_floor_policy.py`` parses
# the shared seam and asserts both sets are identical.
STRICT_TRUE_VALUES = frozenset({"true"})
STRICT_FALSE_VALUES = frozenset({"false"})


@dataclass(frozen=True)
class ParameterDoc:
    """One row for the requested operator-facing configuration table."""

    name: str
    meaning: str
    increase_when: str
    decrease_when: str
    relationship: str


@dataclass(frozen=True)
class LoadedEmbeddingContract:
    """Verified model-manifest data supplied by the deployment runtime.

    The runtime reads the immutable, read-only manifest beside the weights and
    verifies its digest.  This query module accepts that verified result rather
    than reading a mutable model name or inferring compatibility from a path.
    """

    repository: str
    revision: str
    dimensions: int
    max_length: int
    l2_normalized: bool


@dataclass(frozen=True)
class QueryRuntimeMeasurements:
    """Values emitted by the running process, never estimated from model size.

    ``kv_bytes_per_token`` is the one derived figure: the mounted checkpoint's
    architecture (2 x layers x kv_heads x head_dim) times the KV element width
    *SGLang resolved* -- from a concrete dtype in ``/server_info`` or from the
    pool bytes SGLang itself reports.  It stays ``None`` while the width is
    unresolved; ``auto`` is never read as a width.  The KV guard in
    ``validate_runtime_measurements`` does not read it.
    """

    kv_pool_tokens: int | None = None
    kv_bytes_per_token: int | None = None
    observed_peak_context_tokens: int | None = None
    gpu_free_bytes_after_load: int | None = None
    cold_start_seconds: float | None = None
    resolved_kv_cache_dtype: str | None = None


class QueryPathSettings(BaseModel):
    """Server-owned, validated settings for a single-GPU query container.

    Every numeric value here is an unmeasured candidate pending the benchmark
    specified by the user.  Values must be changed through environment
    variables, never copied into model or request code.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Modal container policy: one GPU type per container.  L4 (24 GB) is the
    # development default; L40S (48 GB) is the production size and the owner's
    # choice when L4 capacity runs out (2026-11-01).  Set RAG_QUERY_MODAL_GPU.
    modal_gpu: Literal["L4", "L40S"] = Field("L4", description="One GPU type per Modal container.")
    # Plan 2026-11-24 (Part 6): capacity experiments run on their own app so a
    # trial profile never replaces the app students use.  prepare2 always
    # forces the live name; the experiment app is held to one container.
    modal_app_name: ModalAppName = Field(LIVE_MODAL_APP_NAME, description="Modal app this deployment registers as.")
    vision_wire_diagnostic_request_id: str | None = Field(
        None, description="One canonical request UUID for one metadata-only last-hop capture per container; off by default."
    )
    min_containers: int = Field(1, ge=0, description="Warm-container floor; fixed at one pending measurements.")
    max_containers: int = Field(1, ge=1, description="Container ceiling; at most max_containers_ceiling.")
    # Plan 2026-11-10 (owner: a cold 3500-question burst inside 8 minutes):
    # several containers, each one GPU with its own SGLang + BGE + reranker,
    # serve one app.  The ceiling bounds cost; Modal Starter allows 10 GPUs.
    max_containers_ceiling: int = Field(4, ge=1, le=10, description="Hard ceiling on max_containers and on a runtime scale-out.")
    scale_reconcile_seconds: int = Field(60, ge=30, le=300, description="Interval for reconciling the durable GPU floor lease.")
    # 2026-11-30: the CPU scale functions kept Modal's default 60 s idle window
    # while the guard calls them every scale_reconcile_seconds (60 s), so they
    # never went idle long enough to stop and ran all day.  Their idle window
    # must stay below the reconcile interval.
    scale_control_scaledown_seconds: int = Field(
        5, ge=2, le=60, description="Idle seconds before a CPU scale-control container stops; below scale_reconcile_seconds."
    )
    buffer_containers: int = Field(0, ge=0, description="Extra warm containers while active; disabled initially.")
    # A warm floor is a *serving* choice with a continuous price: while the app
    # is deployed, min_containers=1 holds a warm L4 and bills even with zero
    # application calls.  A non-serving phase -- repair, testing, a paused
    # project -- has no student to protect from a cold model load, so it may
    # opt out, but only by saying so explicitly.  Deployment refuses a silent
    # mismatch between this gate and the floor.  See
    # ``docs/modal-warm-floor-tradeoff.md`` for the measured-cost reasoning.
    allow_scale_to_zero: bool = Field(
        False,
        description="Explicit non-serving cost gate; permits min_containers=0 at the price of a cold model load per request.",
    )
    scaledown_window_seconds: int = Field(600, ge=2, le=1_200, description="Idle scale-down window in seconds.")
    request_timeout_seconds: int = Field(660, ge=1, description="Modal input execution timeout in seconds.")
    # 30 s (2026-11-03): a question with images is uploaded from the
    # application over the internet; 5 s refused a real chest X-ray with 408.
    body_read_timeout_seconds: float = Field(30.0, gt=0, le=60, allow_inf_nan=False, description="Bounded request body read deadline before model dispatch.")
    startup_timeout_seconds: int = Field(900, ge=1, description="Maximum model/process startup time in seconds.")
    enable_memory_snapshot: bool = Field(
        False,
        description="CPU snapshot experiment gate; disabled until L4 measurement confirms behavior.",
    )
    schedules_enabled: bool = Field(
        False,
        description="Scheduled autoscaling gate; disabled because work/exam periods are not yet defined.",
    )
    max_inputs: int = Field(48, ge=1, description="Maximum Modal inputs accepted concurrently per container.")
    target_inputs: int = Field(32, ge=1, description="Modal autoscaling target input count; must stay below max_inputs.")

    # SGLang process policy.  Deployment must verify these flags against pinned SGLang 0.5.19 --help.
    sglang_quantization: Literal["auto", "fp8"] = Field(
        "auto",
        description="Checkpoint-compatible SGLang quantization mode; auto is the safe starting value.",
    )
    requested_sglang_quantization_override: Literal["fp8"] | None = Field(
        None,
        description="Requested FP8 override, inert until exact image help and checkpoint compatibility are verified.",
    )
    enable_sglang_quantization_override: bool = Field(
        False,
        description="Explicit gate for requested SGLang quantization override; disabled by default.",
    )
    sglang_kv_cache_dtype: Literal["auto", "fp8_e5m2", "fp8_e4m3", "bf16", "bfloat16"] = Field(
        "auto", description="SGLang KV-cache dtype; starts with the model-selected auto mode."
    )
    # Environment variables are strings. Keep this as a parsed integer, then
    # enforce the one-GPU invariant in the relationship validator below.
    sglang_tensor_parallel_size: int = Field(1, ge=1, description="Single-GPU tensor-parallel size.")
    sglang_mem_fraction_static: float = Field(0.75, gt=0, lt=1, description="SGLang static model/KV memory fraction.")
    sglang_max_running_requests: int = Field(32, ge=1, description="Maximum simultaneous SGLang generations.")
    # 8192 -> 32768 and 512 -> 2048 by the owner on 2026-11-02: prompts are no
    # longer trimmed, so every selected source goes in full and a detailed
    # question gets a complete answer.  The API mirrors both
    # (``MEDMO_CONTEXT_LENGTH`` and ``MEDMO_DEFAULT_MAX_NEW_TOKENS``).  The KV
    # pool is sized by ``sglang_mem_fraction_static``, not by this window, so
    # a longer window lowers how many full-length prompts run at once, not
    # whether the model loads.
    sglang_context_length: int = Field(32_768, ge=1, description="Maximum prompt plus completion token context.")
    # 2048 -> 8000 by the owner on 2026-11-16 (every answer, text or image).
    max_new_tokens: int = Field(8_000, ge=1, description="Maximum generated completion tokens.")
    sglang_chunked_prefill_size: int = Field(4_096, ge=1, description="Maximum tokens per SGLang prefill chunk.")
    sglang_max_prefill_tokens: int = Field(16_384, ge=1, description="Maximum tokens in one SGLang prefill batch.")
    sglang_schedule_policy: Literal["fcfs", "lpm"] = Field("fcfs", description="SGLang request scheduling policy.")
    sglang_schedule_conservativeness: float = Field(1.0, gt=0, description="SGLang scheduler OOM-safety conservativeness.")
    sglang_cuda_graph_max_batch_size: int = Field(32, ge=1, description="Largest batch covered by CUDA graph execution.")
    # Plan 2026-11-11, wave 1A.5: SGLang v0.5.19 captures 20 decode graphs up
    # to 128 (53 s of the measured cold start).  An explicit sparse list
    # (``--cuda-graph-bs-decode``) captures fewer; a batch between two sizes
    # is padded up to the next one.  Empty keeps SGLang's own list.  Its
    # largest entry must equal ``sglang_cuda_graph_max_batch_size`` so no
    # batch up to the ceiling runs eager (SGLang sets max = max(list)).
    sglang_cuda_graph_batch_sizes: tuple[int, ...] = Field(
        (), description="Explicit decode CUDA-graph batch sizes, comma-separated; empty keeps SGLang's list.",
    )
    sglang_enable_metrics: bool = Field(True, description="Require SGLang queue/token metrics.")
    sglang_enable_cache_report: bool = Field(
        False, description="Ask SGLang to report prefix-cache hits in each completion's usage (capacity measurement)."
    )
    # The decoding guard (plan 2026-11-08, phase 4): SGLang's built-in
    # ``DeepseekOCRNoRepeatNGramLogitProcessor`` bans any token that would
    # repeat an n-gram of the last ``window`` tokens of prompt + answer, so a
    # loop and a long copy from the history cannot be decoded.  It needs
    # SGLang's ``--enable-custom-logit-processor`` (off by default because a
    # processor string is executable); this server injects the one allowlisted
    # processor itself and refuses any client value.  Off until measured.
    sglang_enable_custom_logit_processor: bool = Field(
        False, description="Launch SGLang with --enable-custom-logit-processor (server-injected guard only).",
    )
    decoding_guard_ngram_size: int = Field(
        0, ge=0, le=64, description="Token n-gram the guard forbids repeating; 0 turns the guard off.",
    )
    decoding_guard_window_size: int = Field(
        0, ge=0, le=8_192, description="Trailing prompt+answer tokens the guard searches (its per-token cost).",
    )

    # Query-only FlagEmbedding and reranking policy.
    embedding_max_length: int = Field(8_192, ge=1, description="BGE query token limit; must equal the active index contract.")
    index_embedding_max_length: int = Field(
        8_192,
        ge=1,
        description="Read-only active-index BGE token-limit contract; mismatch fails closed.",
    )
    index_embedding_dimensions: int = Field(
        1_024,
        ge=1,
        description="Read-only active-index dense-vector dimension contract.",
    )
    index_embedding_repository: str = Field(
        "BAAI/bge-m3",
        min_length=1,
        description="Read-only active-index embedding repository contract.",
    )
    index_embedding_revision: str | None = Field(
        "5617a9f61b028005a4858fdac845db406aefb181",
        description="Immutable active-index embedding revision; required before local query serving starts.",
    )
    model_contract_sha256: str = Field(
        "23e7d4cfe76b0b921ef5b628eef802d4fff811071b87c348273944873106453f",
        min_length=64,
        max_length=64,
        description="Server-owned SHA-256 of the packaged immutable model contract.",
    )
    index_embeddings_l2_normalized: bool = Field(
        True,
        description="Read-only active-index normalization contract; BGE is constructed to match it.",
    )
    flag_embedding_version: Literal["1.4.2"] = Field(
        "1.4.2",
        description="Pinned FlagEmbedding runtime used for the same-model hybrid compatibility probe.",
    )
    local_query_hybrid_parity_receipt_path: str | None = Field(
        None,
        description="Read-only parity receipt path; hybrid serving remains unavailable without it.",
    )
    local_query_hybrid_parity_receipt_sha256: str | None = Field(
        None,
        description="SHA-256 for the exact read-only hybrid parity receipt.",
    )
    # 8 -> 32 by the owner on 2026-11-01, with the move to L40S (48 GB).
    embedding_batch_size: int = Field(32, ge=1, description="Texts per BGE encode invocation.")
    # 16 -> 32 by the owner on 2026-11-01 (L40S).
    rerank_batch_size: int = Field(32, ge=1, description="Query-document pairs per FlagReranker invocation.")
    # The owner raised this to the model's own ceiling on 2026-11-01: at 1,024 a
    # long textbook chunk refused the whole rerank call (400) and the student's
    # question failed.  bge-reranker-v2-m3 accepts 8,192 tokens per pair;
    # batches pad to their longest pair, so GPU memory grows with it.
    rerank_max_length: int = Field(8_192, ge=1, le=8_192, description="Maximum tokens per reranker query-document pair.")
    rerank_top_k_in: int = Field(50, ge=1, description="Maximum candidates sent to the reranker.")
    rerank_top_k_out: int = Field(5, ge=1, description="Maximum ranked candidates returned from local reranking.")
    # 2 -> 200 by the owner on 2026-11-01, against the stated risk: every
    # embedding/rerank call shares the one GPU with SGLang, so many at once can
    # exhaust memory and take the whole container down.  In practice concurrency
    # is also capped by max_inputs and the gateway's in-flight limits.
    # Since the model lanes (2026-11-09) each model runs one call at a time,
    # so at most one slot per lane is ever held; ``gpu_semaphore +
    # max_queue_depth`` is now the number of requests that may wait in the lanes.
    gpu_semaphore: int = Field(200, ge=1, description="Maximum simultaneous local FlagEmbedding GPU calls.")
    thread_pool_size: int = Field(200, ge=1, description="Bounded worker-thread count for synchronous FlagEmbedding calls.")
    # Model lanes (2026-11-09, capacity plan for 300 simultaneous questions):
    # each local model and its tokenizer run on one dedicated thread fed by a
    # coalescing queue, replacing up to 200 threads that shared one fast
    # tokenizer (the 2026-11-08 load test failed above 24 users with a hidden
    # RuntimeError).  A lane call takes every queued request up to its unit
    # cap; FlagEmbedding still splits that call into ``*_batch_size`` chunks
    # on the GPU, so GPU memory is bounded by the batch sizes, not by the caps.
    model_lane_window_ms: int = Field(
        0, ge=0, le=1_000,
        description="Extra wait before a lane call to collect more requests; 0 takes what queued while the model was busy.",
    )
    embedding_lane_max_texts: int = Field(256, ge=1, description="Most texts one embedding lane call encodes.")
    rerank_lane_max_pairs: int = Field(256, ge=1, description="Most query-document pairs one rerank lane call scores.")
    # Plan 2026-11-11 (wave 1A): FlagReranker.compute_score spends one extra
    # forward pass per call and our lane tokenized each pair twice; the lane
    # was 75-81% busy with SGLang's KV at 7-12%.  ``direct`` tokenizes once and
    # runs one forward per batch (rerank_direct.py); start-up compares it with
    # compute_score on fixed pairs and keeps ``flag`` if the logits differ by
    # more than the parity bound.  ``flag`` is the old behaviour.
    # Plan 2026-11-11 wave 1A.6: FlagEmbedding builds both query models in
    # host RAM (``from_pretrained`` with no device, heads via
    # ``torch.load(map_location='cpu')``) and moves them to the GPU only on
    # their first call.  ``parallel_cpu`` builds them while SGLang starts
    # instead of after it (25 s measured), so no CUDA memory is taken before
    # SGLang sizes its KV pool.  ``after_sglang`` is the old order.
    query_models_preload: Literal["after_sglang", "parallel_cpu"] = Field(
        "after_sglang", description="When the BGE/reranker objects are built: after SGLang is healthy, or in RAM while it starts.",
    )
    rerank_scorer: Literal["flag", "direct"] = Field(
        "flag", description="Rerank scoring path: FlagEmbedding compute_score, or the direct one-pass scorer.",
    )
    rerank_direct_batch_size: int = Field(
        64, ge=1, le=512, description="Pairs per forward pass of the direct rerank scorer (measured before raising).",
    )
    rerank_direct_parity_max_delta: float = Field(
        1e-3, gt=0, le=0.1, description="Largest logit difference from compute_score that still enables the direct scorer.",
    )
    # Plan 2026-11-11 (wave 1A/2): one /v1/rerank request may carry the groups
    # of one question (main query, English rewrite, sub-questions); the lane
    # scores them in one model call, as it already merges concurrent requests.
    rerank_max_groups: int = Field(8, ge=1, le=16, description="Most {query, documents} groups in one /v1/rerank request.")

    # Gateway/query request budgets.  B's app maps queue rejection to an honest 503/Retry-After.
    uvicorn_workers: int = Field(1, ge=1, description="Exactly one worker because models share one process/GPU.")
    max_queue_depth: int = Field(64, ge=0, description="Queued local model requests beyond active GPU slots before rejection.")
    qdrant_timeout_seconds: float = Field(3.0, gt=0, description="Qdrant operation timeout.")
    retrieval_timeout_seconds: float = Field(60.0, gt=0, description="Retrieval plus rerank budget before generation.")
    llm_timeout_seconds: float = Field(
        600.0,
        gt=0,
        description="SGLang generation ceiling; each request remains bounded by its absolute end-to-end deadline.",
    )
    end_to_end_timeout_seconds: float = Field(600.0, gt=0, description="Whole query-request budget.")
    sglang_client_keepalive_seconds: float = Field(
        2.0,
        gt=0,
        le=60,
        description=(
            "Seconds an idle connection to SGLang is kept for reuse.  SGLang's uvicorn closes one after 5 s, "
            "httpx's default; equal windows raced and failed chats in 8-18 ms (2026-11-29)."
        ),
    )
    lease_seconds: int = Field(720, ge=1, description="Authorized local-search lease duration in seconds.")
    qdrant_transport: Literal["local"] = Field(
        "local",
        description="Local Qdrant-only query transport; remote capability paths are intentionally unavailable.",
    )
    qdrant_pool_size: int = Field(20, ge=1, description="Qdrant client connection-pool size.")
    safe_retry_count: int = Field(2, ge=0, description="Safe-to-retry Qdrant operation count.")
    safe_retry_backoff_seconds: float = Field(0.2, gt=0, description="Initial safe-retry backoff in seconds.")

    @field_validator("vision_wire_diagnostic_request_id", mode="before")
    @classmethod
    def _canonical_vision_diagnostic_id(cls, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("vision diagnostic request ID must be a canonical UUID")
        try:
            canonical = str(UUID(value))
        except ValueError:
            raise ValueError("vision diagnostic request ID must be a canonical UUID") from None
        if value != canonical:
            raise ValueError("vision diagnostic request ID must be a canonical UUID")
        return value

    @field_validator("sglang_cuda_graph_batch_sizes", mode="before")
    @classmethod
    def _parse_graph_batch_sizes(cls, value: object) -> object:
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part.strip()]
            return tuple(int(part) for part in parts)
        return value

    @field_validator("sglang_cuda_graph_batch_sizes")
    @classmethod
    def _graph_batch_sizes_increase(cls, value: tuple[int, ...]) -> tuple[int, ...]:
        if any(size < 1 for size in value) or list(value) != sorted(set(value)):
            raise ValueError("sglang_cuda_graph_batch_sizes must be positive and strictly increasing")
        return value

    @field_validator("sglang_enable_custom_logit_processor", mode="before")
    @classmethod
    def _strict_custom_logit_processor_gate(cls, value: object) -> object:
        """Only ``true``/``false``: this flag lets SGLang execute a processor string."""

        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized in STRICT_TRUE_VALUES:
            return True
        if normalized in STRICT_FALSE_VALUES:
            return False
        raise ValueError("sglang_enable_custom_logit_processor must be exactly 'true' or 'false'")

    @field_validator("allow_scale_to_zero", mode="before")
    @classmethod
    def _strict_scale_to_zero_gate(cls, value: object) -> object:
        """Accept only ``true``/``false`` for the one flag that moves money.

        Environment variables are strings, and pydantic's ordinary boolean
        coercion would also read ``1``, ``yes`` and ``on``.  This gate decides
        whether a GPU bills continuously, so an unrecognised spelling must be
        loud rather than quietly resolved in either direction.

        The accepted value set lives in ``STRICT_TRUE_VALUES`` and
        ``STRICT_FALSE_VALUES`` above, which mirror
        ``scr/shared/env_flags.strict_boolean`` byte-for-byte and explain why
        that seam is mirrored rather than imported.  The flag itself still has
        one source: this field, read only through
        ``RAG_QUERY_ALLOW_SCALE_TO_ZERO``.
        """

        if not isinstance(value, str):
            return value
        normalized = value.strip().lower()
        if normalized in STRICT_TRUE_VALUES:
            return True
        if normalized in STRICT_FALSE_VALUES:
            return False
        raise ValueError("allow_scale_to_zero must be exactly 'true' or 'false'")

    @model_validator(mode="after")
    def _validate_relationships(self) -> "QueryPathSettings":
        if self.sglang_tensor_parallel_size != 1:
            raise ValueError("sglang_tensor_parallel_size must be exactly one")
        if self.uvicorn_workers != 1:
            raise ValueError("uvicorn_workers must be exactly one")
        if self.decoding_guard_ngram_size and not self.sglang_enable_custom_logit_processor:
            raise ValueError("the decoding guard needs sglang_enable_custom_logit_processor")
        if self.decoding_guard_ngram_size and self.decoding_guard_window_size < self.decoding_guard_ngram_size:
            raise ValueError("decoding_guard_window_size must be at least decoding_guard_ngram_size")
        if self.scale_control_scaledown_seconds >= self.scale_reconcile_seconds:
            raise ValueError("scale_control_scaledown_seconds must be lower than scale_reconcile_seconds")
        if self.max_containers > self.max_containers_ceiling:
            raise ValueError("max_containers cannot exceed max_containers_ceiling")
        if self.modal_app_name == EXPERIMENT_MODAL_APP_NAME and self.max_containers != 1:
            raise ValueError("the experiment app is limited to one container")
        if self.min_containers > self.max_containers:
            raise ValueError("min_containers cannot exceed max_containers")
        if self.buffer_containers > self.max_containers:
            raise ValueError("buffer_containers cannot exceed max_containers")
        if self.target_inputs >= self.max_inputs:
            raise ValueError("target_inputs must be lower than max_inputs")
        if self.max_inputs < self.sglang_max_running_requests:
            raise ValueError("max_inputs must be at least sglang_max_running_requests")
        if self.sglang_cuda_graph_batch_sizes and self.sglang_cuda_graph_batch_sizes[-1] != self.sglang_cuda_graph_max_batch_size:
            raise ValueError("the largest sglang_cuda_graph_batch_sizes entry must equal sglang_cuda_graph_max_batch_size")
        if self.max_new_tokens >= self.sglang_context_length:
            raise ValueError("max_new_tokens must be lower than sglang_context_length")
        if self.end_to_end_timeout_seconds > self.request_timeout_seconds:
            raise ValueError("end_to_end_timeout_seconds cannot exceed request_timeout_seconds")
        if self.retrieval_timeout_seconds > self.end_to_end_timeout_seconds:
            raise ValueError("retrieval_timeout_seconds cannot exceed end_to_end_timeout_seconds")
        if self.llm_timeout_seconds > self.end_to_end_timeout_seconds:
            raise ValueError("llm_timeout_seconds cannot exceed end_to_end_timeout_seconds")
        receipt_fields = (self.local_query_hybrid_parity_receipt_path, self.local_query_hybrid_parity_receipt_sha256)
        if any(receipt_fields) and not all(receipt_fields):
            raise ValueError("hybrid parity receipt path and SHA-256 must be configured together")
        if self.local_query_hybrid_parity_receipt_sha256 and not re.fullmatch(
            r"[0-9a-f]{64}", self.local_query_hybrid_parity_receipt_sha256
        ):
            raise ValueError("hybrid parity receipt SHA-256 must be lowercase hexadecimal")
        if self.rerank_top_k_out > self.rerank_top_k_in:
            raise ValueError("rerank_top_k_out cannot exceed rerank_top_k_in")
        if self.thread_pool_size < self.gpu_semaphore:
            raise ValueError("thread_pool_size must be at least gpu_semaphore")
        if self.rerank_lane_max_pairs < self.rerank_top_k_in:
            raise ValueError("rerank_lane_max_pairs must hold at least one full rerank request (rerank_top_k_in)")
        if self.embedding_max_length != self.index_embedding_max_length:
            raise ValueError(
                "embedding_max_length must exactly match index_embedding_max_length; "
                "reindex under an explicit new profile before changing it"
            )
        if (
            len(self.model_contract_sha256) != 64
            or any(character not in "0123456789abcdef" for character in self.model_contract_sha256)
        ):
            raise ValueError("model_contract_sha256 must be a lowercase SHA-256 digest")
        if self.enable_sglang_quantization_override and self.requested_sglang_quantization_override is None:
            raise ValueError("an enabled SGLang quantization override requires a requested override value")
        return self

    @property
    def effective_sglang_quantization(self) -> Literal["auto", "fp8"]:
        """Return an override only when its explicit compatibility gate is enabled."""

        if self.enable_sglang_quantization_override:
            assert self.requested_sglang_quantization_override is not None
            return self.requested_sglang_quantization_override
        return self.sglang_quantization

    @property
    def model_lane_window_seconds(self) -> float:
        """Convert the configured millisecond collection window once at the boundary."""

        return self.model_lane_window_ms / 1_000

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "QueryPathSettings":
        """Read only declared ``RAG_QUERY_*`` values; unknown variables are ignored."""

        source = os.environ if env is None else env
        values = {
            field_name: source[f"{_ENV_PREFIX}{field_name.upper()}"]
            for field_name in cls.model_fields
            if f"{_ENV_PREFIX}{field_name.upper()}" in source
        }
        return cls.model_validate(values)

    def runtime_measurement_requirements(self) -> tuple[str, ...]:
        """Explicitly list constraints that cannot be proven from static config."""

        return (
            "Measure SGLang-reported KV-pool tokens against observed concurrent context usage.",
            "Measure GPU memory for SGLang, BGE, reranker, and activations together on L4 before increasing concurrency.",
            "Measure cold-start duration before asserting startup_timeout_seconds is sufficient.",
            "Verify each SGLang CLI flag against the pinned v0.5.19 image help before launch.",
        )

    def validate_runtime_measurements(self, measured: QueryRuntimeMeasurements) -> tuple[str, ...]:
        """Validate only observed data and return explicit remaining unknowns.

        The caller should log this result at startup.  It intentionally does
        not estimate L4 memory from a model architecture or manufacture a KV
        capacity from the configured memory fraction.
        """

        warnings: list[str] = []
        if measured.cold_start_seconds is None:
            warnings.append("cold-start duration remains unmeasured")
        elif measured.cold_start_seconds >= self.startup_timeout_seconds:
            raise RuntimeError("measured cold start exceeds startup_timeout_seconds")
        if measured.kv_pool_tokens is None or measured.observed_peak_context_tokens is None:
            warnings.append("KV-pool capacity remains unmeasured")
        elif self.sglang_max_running_requests * measured.observed_peak_context_tokens > measured.kv_pool_tokens:
            raise RuntimeError("observed concurrent context demand exceeds measured KV-pool tokens")
        if measured.kv_bytes_per_token is None or measured.gpu_free_bytes_after_load is None:
            warnings.append("combined L4 memory headroom remains unmeasured")
        if self.sglang_kv_cache_dtype == "auto" and not measured.resolved_kv_cache_dtype:
            warnings.append("SGLang resolved KV-cache dtype has not been reported")
        return tuple(warnings)

    def kv_guard_would_refuse(self, *, kv_pool_tokens: int | None, peak_context_tokens: int | None) -> bool | None:
        """Project the KV guard in ``validate_runtime_measurements`` without raising.

        Observation only.  Returns ``None`` exactly where that guard
        short-circuits to a warning, otherwise whether it would raise.  The
        guard itself is deliberately left as written; a test asserts this
        mirror agrees with it, using the guard as the oracle.
        """

        if kv_pool_tokens is None or peak_context_tokens is None:
            return None
        return self.sglang_max_running_requests * peak_context_tokens > kv_pool_tokens

    def require_local_embedding_contract(
        self,
        *,
        repository: str,
        revision: str,
        dimensions: int,
        max_length: int,
        l2_normalized: bool,
    ) -> None:
        """Fail closed unless the loaded local model matches the indexed profile.

        Existing dense preparation did not pin a revision, so a deployment must
        supply a verified immutable revision before it can adopt this local
        query path.  Matching dimensions alone is not evidence of vector
        compatibility.
        """

        if not self.index_embedding_revision:
            raise RuntimeError("index_embedding_revision is required before local query serving")
        if (
            repository != self.index_embedding_repository
            or revision != self.index_embedding_revision
            or dimensions != self.index_embedding_dimensions
            or max_length != self.index_embedding_max_length
            or l2_normalized != self.index_embeddings_l2_normalized
        ):
            raise RuntimeError("local query embedder does not match the active index embedding contract")

    def validate_loaded_embedding_contract(self, contract: LoadedEmbeddingContract) -> None:
        self.require_local_embedding_contract(
            repository=contract.repository,
            revision=contract.revision,
            dimensions=contract.dimensions,
            max_length=contract.max_length,
            l2_normalized=contract.l2_normalized,
        )


# Table data for deployment documentation.  It remains close to the validated
# field definitions so an operator cannot accidentally document a different knob.
QUERY_PARAMETER_DOCS: tuple[ParameterDoc, ...] = (
    ParameterDoc("modal_app_name", "Modal app name the deployment registers as.", "Set to the -exp name only for a capacity experiment.", "prepare2 always deploys the live name.", "The experiment app runs at most one container and never replaces production."),
    ParameterDoc("modal_gpu", "GPU type per container.", "Never without a measured deployment change.", "Never without a measured deployment change.", "One GPU is required because tensor parallel size is one."),
    ParameterDoc("min_containers / max_containers / buffer_containers", "Warm-pool floor, ceiling, and active-load spare containers.", "Increase to reduce cold starts after cost/latency measurement.", "Decrease to reduce reserved GPU cost.", "The approved start is one fixed L4 container; schedules are disabled."),
    ParameterDoc("allow_scale_to_zero", "Explicit gate permitting a scale-to-zero (min=0) serving deployment for a non-serving phase.", "Enable only while nobody is being served, to stop a warm L4 billing continuously.", "Keep disabled for any student-facing serving deployment.", "Deployment requires min_containers=0 exactly when this is enabled; max=1/buffer=0 stay mandatory either way. Scaling to zero trades continuous idle cost for an unmeasured cold model load on the first request."),
    ParameterDoc("scaledown_window_seconds", "Idle time before excess containers scale down.", "Increase for less churn and fewer cold starts.", "Decrease for lower idle cost.", "Only affects containers above min_containers, so it is the idle-cost knob that matters once allow_scale_to_zero is enabled."),
    ParameterDoc("request_timeout_seconds / startup_timeout_seconds", "Modal input and process-start limits.", "Increase only after measured slow but healthy work.", "Decrease to fail unhealthy work sooner.", "The default profile uses Modal 660s and startup 900s; E2E cannot exceed request timeout."),
    ParameterDoc("max_inputs / target_inputs", "Modal hard input limit and autoscaling target.", "Increase after concurrency/OOM measurements.", "Decrease when queueing or GPU contention grows.", "target_inputs is below max_inputs; max_inputs is at least SGLang running requests."),
    ParameterDoc("sglang_mem_fraction_static", "Fraction reserved for SGLang weights and KV pool.", "Increase for larger KV capacity.", "Decrease to leave GPU memory for BGE/reranker/activations.", "Requires measured combined L4 memory headroom."),
    ParameterDoc("sglang_max_running_requests / sglang_context_length / max_new_tokens", "Generation concurrency and per-request token envelope.", "Increase only after KV and latency measurements.", "Decrease to lower KV pressure and response latency.", "Together bound KV use; max_inputs must cover running requests."),
    ParameterDoc("sglang_chunked_prefill_size / sglang_max_prefill_tokens", "Prefill chunk and batch limits.", "Increase for larger prefill throughput after memory tests.", "Decrease to reduce prefill OOM risk and decode interference.", "Must be validated against pinned SGLang help and live measurements."),
    ParameterDoc("sglang_schedule_policy / sglang_schedule_conservativeness", "SGLang queue ordering and OOM-safety bias.", "Increase conservativeness when retractions/OOM occur.", "Decrease only after stable queue measurements.", "fcfs is the starting policy; lpm is a measured cache-policy alternative."),
    ParameterDoc("sglang_quantization / requested_sglang_quantization_override / enable_sglang_quantization_override", "Checkpoint-compatible quantization mode and separately gated FP8 request.", "Enable the override only after image-local help and checkpoint compatibility tests.", "Keep auto when compatibility is unproven.", "Existing launch omits quantization; an FP8 request cannot alter it without the explicit gate."),
    ParameterDoc("sglang_enable_custom_logit_processor / decoding_guard_ngram_size / decoding_guard_window_size", "Server-injected no-repeat n-gram guard over prompt+answer.", "Enable after the replay measurement shows no loop and no blocked medical term.", "Disable (ngram 0) if answers lose legitimate repeated terms or decoding slows.", "The window is scanned in Python every token: measure latency with the window size."),
    ParameterDoc("sglang_kv_cache_dtype / sglang_cuda_graph_max_batch_size", "KV representation and CUDA-graph batch ceiling.", "Increase graph batch only after memory/performance tests.", "Use smaller graph batches or auto KV mode for compatibility/OOM recovery.", "Exact flags require pinned-image help verification."),
    ParameterDoc("embedding_max_length / index_embedding_max_length / index_embedding_repository / index_embedding_revision / index_embeddings_l2_normalized / flag_embedding_version", "Query BGE token, repository, revision, normalization, and library-version contracts for the immutable active index.", "Change only with a separately indexed compatible profile.", "Change only with a separately indexed compatible profile.", "Length must match exactly and the local model must prove the same immutable repository/revision, dimensions, normalization, and pinned FlagEmbedding behavior; mismatch fails closed."),
    ParameterDoc("embedding_batch_size / rerank_batch_size / rerank_max_length", "FlagEmbedding work per GPU invocation and reranker pair limit.", "Increase after L4 memory/latency measurement.", "Decrease on GPU contention or latency growth.", "Compete with SGLang under gpu_semaphore."),
    ParameterDoc("rerank_top_k_in / rerank_top_k_out", "Candidates scored and retained.", "Increase input only after relevance/latency evidence.", "Decrease to reduce cross-encoder work.", "Output cannot exceed input; scores retain source order/provenance."),
    ParameterDoc("gpu_semaphore / thread_pool_size", "Concurrent local GPU calls and workers dispatching synchronous model code.", "Increase only after combined L4 contention measurements.", "Decrease to protect SGLang latency.", "Thread pool is at least the semaphore; work stays off the event loop."),
    ParameterDoc("model_lane_window_ms / embedding_lane_max_texts / rerank_lane_max_pairs", "One thread per local model; concurrent requests coalesce into its next call.", "Raise the caps after a measured throughput gain under load.", "Lower them (or add a window of 0) for lower single-request latency.", "Each request still holds one bounded queue reservation; GPU memory stays bounded by the batch sizes."),
    ParameterDoc("max_queue_depth", "Local model requests allowed to wait behind GPU work.", "Increase only if queue wait remains within E2E budget.", "Decrease to shed load earlier.", "Overflow is an explicit 503/Retry-After, never unbounded accumulation."),
    ParameterDoc("qdrant_timeout_seconds / retrieval_timeout_seconds / llm_timeout_seconds / end_to_end_timeout_seconds / lease_seconds", "Per-stage, lease, and whole-query deadlines.", "Increase only after measured healthy tail latency.", "Decrease to bound stalled work.", "The test profile uses Qdrant 3s, retrieval 60s, E2E 600s and lease 720s; LLM is within E2E, which is within Modal request timeout."),
    ParameterDoc("qdrant_transport / qdrant_pool_size / safe_retry_count / safe_retry_backoff_seconds", "Local Qdrant transport, connection concurrency, and safe retry behavior.", "Increase pool/retries only after connection/error measurements.", "Decrease under upstream pressure.", "Transport is local only; retries apply only to known-safe reads and remain inside retrieval budget."),
)
