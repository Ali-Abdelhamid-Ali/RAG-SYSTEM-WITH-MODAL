"""Pure observability helpers for the co-resident query runtime.

OBSERVABILITY-MARKER: serving-metrics-v1-20261005.

Nothing in this module starts a process, loads a model, imports ``torch``,
opens a socket, or raises into a caller.  Every function is total: malformed
or missing input yields ``None`` (or an empty result), never an exception, so
that no observation can turn a starting server into one that refuses to start.

SGLang metric names below were read from the tagged SGLang ``v0.5.19`` source
(``python/sglang/srt/observability/metrics_collector.py``), not assumed from
vLLM.  ``num_requests_waiting`` is a vLLM name; SGLang's waiting-queue gauge is
``sglang:num_queue_reqs``.
"""

from __future__ import annotations

import math
import re
import sys
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

GIB = 1 << 30
MIB = 1 << 20

# --------------------------------------------------------------------------
# SGLang 0.5.19 relay allowlist
# --------------------------------------------------------------------------

# Exposition *family* names (``# TYPE`` names) and their types.  Counters are
# listed without the ``_total`` suffix that prometheus_client strips from the
# family name and re-adds to the sample name.
SGLANG_RELAYED_FAMILIES: Mapping[str, str] = {
    # Scheduler queue and throughput (SchedulerMetricsCollector).
    "sglang:num_running_reqs": "gauge",
    "sglang:num_queue_reqs": "gauge",
    "sglang:num_grammar_queue_reqs": "gauge",
    "sglang:num_paused_reqs": "gauge",
    "sglang:num_retracted_reqs": "gauge",
    "sglang:gen_throughput": "gauge",
    "sglang:cache_hit_rate": "gauge",
    "sglang:decode_sum_seq_lens": "gauge",
    "sglang:utilization": "gauge",
    "sglang:new_token_ratio": "gauge",
    "sglang:is_cuda_graph": "gauge",
    # KV pool usage, refreshed by the scheduler at prefill, every
    # decode_log_interval decode steps, and on idle.
    "sglang:token_usage": "gauge",
    "sglang:full_token_usage": "gauge",
    "sglang:num_used_tokens": "gauge",
    "sglang:kv_available_tokens": "gauge",
    "sglang:kv_evictable_tokens": "gauge",
    "sglang:kv_used_tokens": "gauge",
    # Constants emitted once at startup (emit_constants).
    "sglang:max_total_num_tokens": "gauge",
    "sglang:weight_memory_usage_gb": "gauge",
    "sglang:kv_cache_memory_usage_gb": "gauge",
    "sglang:graph_memory_usage_gb": "gauge",
    "sglang:page_size": "gauge",
    "sglang:num_pages": "gauge",
    "sglang:context_len": "gauge",
    "sglang:startup_available_gpu_memory_gb": "gauge",
    "sglang:startup_time_seconds": "gauge",
    # Counters.
    "sglang:num_retracted_requests": "counter",
    "sglang:prompt_tokens": "counter",
    "sglang:generation_tokens": "counter",
    "sglang:cached_tokens": "counter",
    "sglang:num_requests": "counter",
    "sglang:num_aborted_requests": "counter",
    # Latency histograms.
    "sglang:queue_time_seconds": "histogram",
    "sglang:time_to_first_token_seconds": "histogram",
    "sglang:inter_token_latency_seconds": "histogram",
    "sglang:e2e_request_latency_seconds": "histogram",
}

# Label names SGLang 0.5.19 attaches to the families above.  A sample carrying
# any other label -- notably request-header-derived custom labels
# (``--tokenizer-metrics-custom-labels-header``) or the free-form HTTP
# ``endpoint`` label SGLang itself warns may be high-cardinality -- is dropped
# whole rather than stripped, so no two upstream series can collapse into one.
SGLANG_RELAYED_LABELS = frozenset({
    "model_name", "engine_type", "tp_rank", "pp_rank", "moe_ep_rank", "dp_rank",
    "priority", "phase", "is_streaming", "cache_source", "le",
})

_SAMPLE_SUFFIXES: Mapping[str, tuple[str, ...]] = {
    "gauge": ("",),
    "counter": ("_total",),
    "histogram": ("_bucket", "_sum", "_count"),
}
_METRIC_NAME = r"[a-zA-Z_:][a-zA-Z0-9_:]*"
_LABEL_VALUE = r"[A-Za-z0-9_.:+\-]{0,64}"
_LABEL_PAIR = rf'[a-zA-Z_][a-zA-Z0-9_]*="{_LABEL_VALUE}"'
_LABEL_BLOCK = re.compile(rf"(?:{_LABEL_PAIR})(?:,{_LABEL_PAIR})*,?")
_LABEL_PAIR_CAPTURE = re.compile(rf'([a-zA-Z_][a-zA-Z0-9_]*)="({_LABEL_VALUE})"')
_SAMPLE_LINE = re.compile(
    rf"^(?P<name>{_METRIC_NAME})(?:\{{(?P<labels>[^{{}}]*)\}})?[ \t]+(?P<value>\S+)(?:[ \t]+-?[0-9]+)?$"
)
_SAMPLE_TO_FAMILY: Mapping[str, str] = {
    family + suffix: family
    for family, kind in SGLANG_RELAYED_FAMILIES.items()
    for suffix in _SAMPLE_SUFFIXES[kind]
}


@dataclass(frozen=True)
class RelayResult:
    """Validated SGLang exposition lines plus the count of rejected samples."""

    lines: tuple[str, ...]
    rejected_samples: int


def filter_sglang_exposition(text: str) -> RelayResult:
    """Keep only allowlisted SGLang families with closed, validated labels.

    Upstream ``# HELP``/``# TYPE`` text is discarded and regenerated from the
    allowlist, so the relayed output is fully determined by this module's
    vocabulary plus validated numeric samples.  ``rejected_samples`` counts
    samples of an *allowlisted* family that failed validation, which is the
    signal that SGLang's label vocabulary drifted after an upgrade.
    """

    grouped: dict[str, list[str]] = {}
    rejected = 0
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        matched = _SAMPLE_LINE.match(line)
        if matched is None:
            continue
        name = matched.group("name")
        family = _SAMPLE_TO_FAMILY.get(name)
        if family is None:
            continue
        rendered_labels = _validated_labels(matched.group("labels"))
        value = _parse_sample_value(matched.group("value"))
        if rendered_labels is None or value is None:
            rejected += 1
            continue
        grouped.setdefault(family, []).append(f"{name}{rendered_labels} {format_sample_value(value)}")
    lines: list[str] = []
    for family, kind in SGLANG_RELAYED_FAMILIES.items():
        samples = grouped.get(family)
        if not samples:
            continue
        lines.append(f"# HELP {family} Relayed from the loopback SGLang 0.5.19 /metrics endpoint.")
        lines.append(f"# TYPE {family} {kind}")
        lines.extend(samples)
    return RelayResult(lines=tuple(lines), rejected_samples=rejected)


def _validated_labels(block: str | None) -> str | None:
    if block is None or block == "":
        return ""
    if _LABEL_BLOCK.fullmatch(block) is None:
        return None
    pairs = _LABEL_PAIR_CAPTURE.findall(block)
    names = [name for name, _ in pairs]
    if len(set(names)) != len(names) or any(name not in SGLANG_RELAYED_LABELS for name in names):
        return None
    return "{" + ",".join(f'{name}="{value}"' for name, value in pairs) + "}"


def _parse_sample_value(text: str) -> float | None:
    if text in {"NaN", "+Inf", "-Inf"}:
        return float(text.replace("Inf", "inf").replace("NaN", "nan"))
    if re.fullmatch(r"[-+]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][-+]?[0-9]+)?", text) is None:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def format_sample_value(value: float) -> str:
    """Render one Prometheus sample value."""

    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    if float(value).is_integer() and abs(value) < 2**53:
        return str(int(value))
    return repr(float(value))


# --------------------------------------------------------------------------
# Wrapper-owned series: closed names, closed label vocabularies
# --------------------------------------------------------------------------

WRAPPER_SERIES: Mapping[str, tuple[str, str, Mapping[str, frozenset[str]]]] = {
    # name: (type, help, {label_name: allowed values})
    "rag_query_runtime_ready": ("gauge", "1 when the co-resident runtime reports ready.", {}),
    "rag_query_sglang_metrics_up": ("gauge", "1 when the loopback SGLang /metrics scrape succeeded.", {}),
    "rag_query_sglang_relay_rejected_samples": (
        "gauge", "Allowlisted SGLang samples rejected by label/value validation in this scrape.", {},
    ),
    "rag_query_http_admission_capacity": ("gauge", "HTTP admission tokens (max_inputs).", {}),
    "rag_query_http_admission_in_use": ("gauge", "HTTP admission tokens currently held.", {}),
    "rag_query_local_gpu_semaphore_limit": ("gauge", "Configured concurrent local FlagEmbedding GPU calls.", {}),
    "rag_query_local_gpu_semaphore_in_use": ("gauge", "Local FlagEmbedding GPU slots currently held.", {}),
    "rag_query_local_gpu_queue_waiting": (
        "gauge", "Local FlagEmbedding calls holding a queue reservation but not a GPU slot.", {},
    ),
    "rag_query_local_gpu_queue_waiting_limit": ("gauge", "Configured max_queue_depth.", {}),
    "rag_query_refusals_total": (
        "counter", "Requests refused for capacity, by stage.",
        {"stage": frozenset({"http_admission", "local_gpu_queue"})},
    ),
    "rag_query_configured_max_running_requests": ("gauge", "Configured SGLang --max-running-requests.", {}),
    "rag_query_sglang_effective_max_running_requests": (
        "gauge", "SGLang's own effective max running requests from /server_info at startup.", {},
    ),
    "rag_query_kv_pool_tokens_at_startup": (
        "gauge", "SGLang max_total_num_tokens from /server_info at startup.", {},
    ),
    "rag_query_kv_values_per_token": (
        "gauge", "KV values per token from the mounted model architecture: 2 x layers x kv_heads x head_dim.", {},
    ),
    "rag_query_kv_element_bytes": (
        "gauge", "Bytes per KV element as resolved by SGLang; absent while unresolved.", {},
    ),
    "rag_query_kv_bytes_per_token": (
        "gauge", "kv_values_per_token x kv_element_bytes; absent while the element width is unresolved.", {},
    ),
    "rag_query_kv_dtype_resolution": (
        "gauge", "How the KV element width was resolved (1 for the active basis).",
        {"basis": frozenset({"sglang_reported_dtype", "sglang_kv_pool_bytes", "unresolved", "conflict"})},
    ),
    "rag_query_kv_pool_requests_at_context_length": (
        "gauge", "floor(kv_pool_tokens / sglang_context_length): full-context requests the KV pool holds.", {},
    ),
    "rag_query_kv_guard_projection": (
        "gauge",
        "1 if config.py's KV guard WOULD refuse were the observed peak context equal to the assumption; "
        "observation only, the guard itself is unchanged.",
        {"assumed_peak": frozenset({"context_length"})},
    ),
    "rag_query_gpu_device_memory_bytes": (
        "gauge", "Whole-device memory from nvidia-smi.", {"kind": frozenset({"used", "total"})},
    ),
    "rag_query_gpu_process_attribution_available": (
        "gauge", "1 when nvidia-smi listed compute processes for attribution.", {},
    ),
    "rag_query_gpu_process_memory_bytes": (
        "gauge",
        "GPU memory per owner from nvidia-smi compute apps. sglang_process_tree is every PID in the SGLang "
        "child's session; wrapper_process is BGE-M3 + reranker + activations COMBINED, not per model.",
        {"owner": frozenset({"sglang_process_tree", "wrapper_process", "unattributed"})},
    ),
    "rag_query_model_resident_weight_bytes": (
        "gauge",
        "Parameter+buffer bytes resident on CUDA for one co-resident FlagEmbedding model. Excludes activations "
        "and allocator cache. FlagEmbedding 1.4.2 moves weights to the GPU on first use, so 0 before that.",
        {"model": frozenset({"bge_m3", "bge_reranker_v2_m3"})},
    ),
    "rag_query_wrapper_cuda_allocator_bytes": (
        "gauge",
        "torch caching-allocator bytes in the wrapper process: BGE-M3 + reranker + activations COMBINED.",
        {"kind": frozenset({"allocated", "reserved"})},
    ),
}


@dataclass(frozen=True)
class WrapperSample:
    name: str
    value: float
    labels: tuple[tuple[str, str], ...] = ()


def render_wrapper_series(samples: Iterable[WrapperSample]) -> tuple[str, ...]:
    """Render wrapper-owned samples, refusing any name or label outside the vocabulary."""

    grouped: dict[str, list[str]] = {}
    for sample in samples:
        declared = WRAPPER_SERIES.get(sample.name)
        if declared is None or not _finite_or_flag(sample.value):
            continue
        _, _, vocabulary = declared
        names = tuple(name for name, _ in sample.labels)
        if set(names) != set(vocabulary) or len(names) != len(set(names)):
            continue
        if any(value not in vocabulary[name] for name, value in sample.labels):
            continue
        labels = "{" + ",".join(f'{name}="{value}"' for name, value in sample.labels) + "}" if sample.labels else ""
        exposed = sample.name if declared[0] != "counter" or sample.name.endswith("_total") else sample.name + "_total"
        grouped.setdefault(sample.name, []).append(f"{exposed}{labels} {format_sample_value(sample.value)}")
    lines: list[str] = []
    for name, (kind, help_text, _) in WRAPPER_SERIES.items():
        if name not in grouped:
            continue
        family = name[: -len("_total")] if kind == "counter" and name.endswith("_total") else name
        lines.append(f"# HELP {family} {help_text}")
        lines.append(f"# TYPE {family} {kind}")
        lines.extend(grouped[name])
    return tuple(lines)


def _finite_or_flag(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


# --------------------------------------------------------------------------
# KV-cache arithmetic
# --------------------------------------------------------------------------

# Element widths for the KV dtypes ``QueryPathSettings.sglang_kv_cache_dtype``
# admits.  ``auto`` is a request and deliberately absent.
KV_DTYPE_ELEMENT_BYTES: Mapping[str, int] = {
    "bf16": 2, "bfloat16": 2, "fp8_e4m3": 1, "fp8_e5m2": 1,
}
# The observed width must land within this relative distance of a whole
# number of bytes before it is accepted.  SGLang's pool has ``size +
# page_size`` slots and ``/server_info`` rounds GB to three decimals; both are
# orders of magnitude inside this band for any pool above a few hundred MiB.
KV_WIDTH_RELATIVE_TOLERANCE = 0.02
_CANDIDATE_WIDTHS = (1, 2, 4)


@dataclass(frozen=True)
class KvArchitecture:
    num_layers: int
    num_kv_heads: int
    head_dim: int

    @property
    def values_per_token(self) -> int:
        return 2 * self.num_layers * self.num_kv_heads * self.head_dim


@dataclass(frozen=True)
class KvObservation:
    """KV sizing figures with the basis each one rests on."""

    values_per_token: int | None = None
    element_bytes: int | None = None
    kv_bytes_per_token: int | None = None
    basis: str = "unresolved"
    kv_pool_tokens: int | None = None


@dataclass(frozen=True)
class SglangStartupReport:
    """The fields of SGLang 0.5.19 ``/server_info`` this wrapper reads."""

    kv_pool_tokens: int | None = None
    kv_pool_gib: float | None = None
    weight_gib: float | None = None
    effective_max_running_requests: int | None = None


def kv_architecture_from_model_config(config: object) -> KvArchitecture | None:
    """Read layers, KV heads and head_dim from a HF config (``text_config`` first)."""

    if not isinstance(config, Mapping):
        return None
    text = config.get("text_config")
    source = text if isinstance(text, Mapping) else config
    layers = _positive_int(source.get("num_hidden_layers"))
    kv_heads = _positive_int(source.get("num_key_value_heads"))
    head_dim = _positive_int(source.get("head_dim"))
    if head_dim is None:
        hidden = _positive_int(source.get("hidden_size"))
        heads = _positive_int(source.get("num_attention_heads"))
        if hidden is not None and heads is not None and hidden % heads == 0:
            head_dim = hidden // heads
    if layers is None or kv_heads is None or head_dim is None:
        return None
    return KvArchitecture(num_layers=layers, num_kv_heads=kv_heads, head_dim=head_dim)


def sglang_startup_report(info: object) -> SglangStartupReport:
    """Parse SGLang 0.5.19 ``/server_info``; ``internal_states[0].memory_usage`` holds the pool bytes."""

    if not isinstance(info, Mapping):
        return SglangStartupReport()
    states = info.get("internal_states")
    state = states[0] if isinstance(states, list) and states and isinstance(states[0], Mapping) else {}
    memory = state.get("memory_usage") if isinstance(state.get("memory_usage"), Mapping) else {}
    return SglangStartupReport(
        kv_pool_tokens=_nonnegative_int(info.get("max_total_num_tokens")),
        kv_pool_gib=_positive_float(memory.get("kvcache")),
        weight_gib=_positive_float(memory.get("weight")),
        effective_max_running_requests=_positive_int(state.get("effective_max_running_requests_per_dp")),
    )


def infer_kv_element_bytes(*, kv_pool_gib: float | None, kv_pool_tokens: int | None, values_per_token: int | None) -> int | None:
    """Infer the stored KV element width from SGLang's own pool bytes and token count."""

    if kv_pool_gib is None or not kv_pool_tokens or not values_per_token:
        return None
    observed = kv_pool_gib * GIB / kv_pool_tokens / values_per_token
    for width in _CANDIDATE_WIDTHS:
        if abs(observed / width - 1.0) <= KV_WIDTH_RELATIVE_TOLERANCE:
            return width
    return None


def resolve_kv_observation(
    *, architecture: KvArchitecture | None, reported_dtype: str | None, startup: SglangStartupReport,
) -> KvObservation:
    """Combine architecture with what SGLang actually reported; never assume a dtype.

    SGLang 0.5.19 keeps ``kv_cache_dtype == "auto"`` in ``/server_info`` when
    ``auto`` resolves to the model dtype (``configure_kv_cache_dtype`` returns
    ``None`` as its resolved string on that path), so the pool-bytes basis is
    the one expected to resolve on this checkpoint.  Two bases that disagree
    yield ``conflict`` and no figure.
    """

    values = architecture.values_per_token if architecture is not None else None
    from_dtype = KV_DTYPE_ELEMENT_BYTES.get(reported_dtype) if reported_dtype else None
    from_pool = infer_kv_element_bytes(
        kv_pool_gib=startup.kv_pool_gib, kv_pool_tokens=startup.kv_pool_tokens, values_per_token=values,
    )
    if from_dtype is not None and from_pool is not None and from_dtype != from_pool:
        return KvObservation(values_per_token=values, basis="conflict", kv_pool_tokens=startup.kv_pool_tokens)
    width, basis = (from_dtype, "sglang_reported_dtype") if from_dtype is not None else (from_pool, "sglang_kv_pool_bytes")
    if width is None or values is None:
        return KvObservation(values_per_token=values, basis="unresolved", kv_pool_tokens=startup.kv_pool_tokens)
    return KvObservation(
        values_per_token=values, element_bytes=width, kv_bytes_per_token=values * width,
        basis=basis, kv_pool_tokens=startup.kv_pool_tokens,
    )


# --------------------------------------------------------------------------
# GPU memory attribution
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class GpuMemoryAttribution:
    device_used_bytes: int | None = None
    device_total_bytes: int | None = None
    processes_listed: bool = False
    by_owner: Mapping[str, int] | None = None


def parse_compute_apps(output: str) -> tuple[tuple[int, int], ...]:
    """Parse ``nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits``."""

    rows: list[tuple[int, int]] = []
    for line in output.splitlines():
        parts = [part.strip() for part in line.split(",")]
        if len(parts) != 2 or not parts[0].isdigit() or not parts[1].isdigit():
            continue
        rows.append((int(parts[0]), int(parts[1]) * MIB))
    return tuple(rows)


def attribute_gpu_processes(
    apps: Iterable[tuple[int, int]],
    *,
    sglang_session_id: int | None,
    wrapper_pid: int,
    getsid: Callable[[int], int],
) -> dict[str, int]:
    """Attribute per-PID GPU memory to the SGLang session, this process, or nobody.

    SGLang is started with ``start_new_session=True``, so its scheduler and
    detokenizer children share the child's session id.  A PID that cannot be
    resolved in this PID namespace (common inside containers) is
    ``unattributed`` rather than guessed.
    """

    owners = {"sglang_process_tree": 0, "wrapper_process": 0, "unattributed": 0}
    for pid, used in apps:
        owner = "unattributed"
        if pid == wrapper_pid:
            owner = "wrapper_process"
        elif sglang_session_id is not None:
            try:
                if getsid(pid) == sglang_session_id:
                    owner = "sglang_process_tree"
            except (OSError, ValueError, TypeError):
                owner = "unattributed"
        owners[owner] += used
    return owners


def module_cuda_resident_bytes(module: object) -> int | None:
    """Sum parameter and buffer bytes currently on a CUDA device for one module."""

    try:
        parameters = getattr(module, "parameters", None)
        buffers = getattr(module, "buffers", None)
        if not callable(parameters) or not callable(buffers):
            return None
        total = 0
        for tensor in (*tuple(parameters()), *tuple(buffers())):
            device = getattr(tensor, "device", None)
            if getattr(device, "type", None) == "cuda":
                total += int(tensor.numel()) * int(tensor.element_size())
        return total
    except Exception:  # noqa: BLE001 - total by contract
        return None


def wrapper_cuda_allocator_bytes() -> tuple[int, int] | None:
    """Caching-allocator bytes for this process, only if torch is already imported and CUDA initialised.

    Never imports torch and never initialises CUDA: an uninitialised process
    reports ``None`` rather than paying a context creation for a metric.
    """

    torch = sys.modules.get("torch")
    try:
        cuda = getattr(torch, "cuda", None)
        if cuda is None or not cuda.is_initialized():
            return None
        return int(cuda.memory_allocated(0)), int(cuda.memory_reserved(0))
    except Exception:  # noqa: BLE001 - total by contract
        return None


# --------------------------------------------------------------------------
# Small total parsers
# --------------------------------------------------------------------------

def _positive_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def _nonnegative_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _positive_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and number > 0 else None
