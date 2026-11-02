"""Pure-helper tests for the query runtime's observability (no GPU, no network).

OBSERVABILITY-MARKER: serving-metrics-tests-v1-20261005.
"""

from __future__ import annotations

import hashlib
import json
import sys
import types
from pathlib import Path

import pytest

from scr.gpu_modal.query_path_inference import serving_metrics as sm
from scr.gpu_modal.query_path_inference.config import QueryPathSettings, QueryRuntimeMeasurements

_REPO = Path(__file__).resolve().parents[4]
_PINNED_CONFIG = _REPO / ".cache/medmo-provenance-review-20261004/config.json"
_MANIFEST = _REPO / "scr/gpu_modal/query_path_inference/medmo_content_manifest.json"
# The text_config fields of the pinned MedMO-8B-FP8 revision, mirrored so the
# arithmetic is checked even where the untracked provenance cache is absent.
_PINNED_TEXT_CONFIG = {"num_hidden_layers": 36, "num_key_value_heads": 8, "head_dim": 128,
                       "hidden_size": 4096, "num_attention_heads": 32}

# Recorded from the tagged SGLang v0.5.19 source,
# python/sglang/srt/observability/metrics_collector.py.  A later autoscaling
# step writes config against these names, so a change here must be deliberate.
_RECORDED_SGLANG_FAMILIES = {
    "sglang:num_running_reqs", "sglang:num_queue_reqs", "sglang:num_grammar_queue_reqs",
    "sglang:num_paused_reqs", "sglang:num_retracted_reqs", "sglang:gen_throughput",
    "sglang:cache_hit_rate", "sglang:decode_sum_seq_lens", "sglang:utilization",
    "sglang:new_token_ratio", "sglang:is_cuda_graph", "sglang:token_usage",
    "sglang:full_token_usage", "sglang:num_used_tokens", "sglang:kv_available_tokens",
    "sglang:kv_evictable_tokens", "sglang:kv_used_tokens", "sglang:max_total_num_tokens",
    "sglang:weight_memory_usage_gb", "sglang:kv_cache_memory_usage_gb", "sglang:graph_memory_usage_gb",
    "sglang:page_size", "sglang:num_pages", "sglang:context_len", "sglang:startup_available_gpu_memory_gb",
    "sglang:startup_time_seconds", "sglang:num_retracted_requests", "sglang:prompt_tokens",
    "sglang:generation_tokens", "sglang:cached_tokens", "sglang:num_requests",
    "sglang:num_aborted_requests", "sglang:queue_time_seconds", "sglang:time_to_first_token_seconds",
    "sglang:inter_token_latency_seconds", "sglang:e2e_request_latency_seconds",
}

SGLANG_SAMPLE = """\
# HELP sglang:num_running_reqs The number of running requests.
# TYPE sglang:num_running_reqs gauge
sglang:num_running_reqs{engine_type="unified",model_name="rag-query-medmo",moe_ep_rank="0",pp_rank="0",tp_rank="0"} 3.0
# HELP sglang:num_queue_reqs The number of requests in the waiting queue.
# TYPE sglang:num_queue_reqs gauge
sglang:num_queue_reqs{engine_type="unified",model_name="rag-query-medmo",moe_ep_rank="0",pp_rank="0",tp_rank="0"} 7.0
# TYPE sglang:kv_used_tokens gauge
sglang:kv_used_tokens{model_name="rag-query-medmo",tp_rank="0"} 12345.0
# TYPE sglang:max_total_num_tokens gauge
sglang:max_total_num_tokens{model_name="rag-query-medmo",tp_rank="0"} 47000.0
# TYPE sglang:prompt_tokens counter
sglang:prompt_tokens_total{is_streaming="true",model_name="rag-query-medmo"} 900.0
sglang:prompt_tokens_created{is_streaming="true",model_name="rag-query-medmo"} 1.7e+09
sglang:prompt_tokens_total{model_name="rag-query-medmo",student="Ahmed asked about the retina"} 5.0
sglang:num_requests_total{model_name="rag-query-medmo",x_user_id="ahmed.k"} 2.0
# TYPE sglang:time_to_first_token_seconds histogram
sglang:time_to_first_token_seconds_bucket{is_streaming="true",le="0.1",model_name="rag-query-medmo"} 2.0
sglang:time_to_first_token_seconds_bucket{is_streaming="true",le="+Inf",model_name="rag-query-medmo"} 4.0
sglang:time_to_first_token_seconds_sum{is_streaming="true",model_name="rag-query-medmo"} 1.25
sglang:time_to_first_token_seconds_count{is_streaming="true",model_name="rag-query-medmo"} 4.0
# TYPE sglang:http_requests_total counter
sglang:http_requests_total{endpoint="/v1/chat/completions?q=secret",method="POST"} 9.0
# TYPE sglang:routing_keys_active gauge
sglang:routing_keys_active 1.0
sglang:num_queue_reqs{model_name="has \\"quote\\" inside"} 1.0
sglang:kv_available_tokens{model_name="rag-query-medmo"} not-a-number
"""


def test_recorded_sglang_family_names_are_exactly_the_relay_allowlist() -> None:
    assert set(sm.SGLANG_RELAYED_FAMILIES) == _RECORDED_SGLANG_FAMILIES
    # vLLM names that do not exist in SGLang 0.5.19 must never be relied on.
    for vllm_name in ("num_requests_waiting", "num_requests_running", "gpu_cache_usage_perc", "kv_cache_usage_perc"):
        assert not any(vllm_name in family for family in sm.SGLANG_RELAYED_FAMILIES)


def test_relay_keeps_only_allowlisted_families_with_closed_labels() -> None:
    result = sm.filter_sglang_exposition(SGLANG_SAMPLE)
    text = "\n".join(result.lines)

    assert 'sglang:num_running_reqs{engine_type="unified",model_name="rag-query-medmo",moe_ep_rank="0",pp_rank="0",tp_rank="0"} 3' in text
    assert "sglang:kv_used_tokens{" in text and "} 12345" in text
    assert "sglang:max_total_num_tokens{" in text
    assert 'sglang:prompt_tokens_total{is_streaming="true",model_name="rag-query-medmo"} 900' in text
    assert 'le="+Inf"' in text and "sglang:time_to_first_token_seconds_count" in text
    # Request content, free-form endpoints, routing keys and _created stamps never pass.
    for forbidden in ("Ahmed", "ahmed", "x_user_id", "retina", "student=", "secret", "http_requests", "routing_keys",
                      "_created", "quote", "sglang:num_requests_total"):
        assert forbidden not in text
    # Upstream HELP text is regenerated from the allowlist, not relayed.
    assert "The number of running requests." not in text
    assert "# TYPE sglang:prompt_tokens counter" in text
    # Allowlisted family samples that failed validation are counted: the
    # free-text custom label, the well-formed but unknown label name
    # (request-header-derived custom labels look like this), the quoted label
    # value and the non-numeric value.
    assert result.rejected_samples == 4


def test_relay_of_empty_or_garbage_text_is_empty_not_an_error() -> None:
    assert sm.filter_sglang_exposition("").lines == ()
    assert sm.filter_sglang_exposition("\x00{{{ }}} nonsense\n# TYPE x\n").lines == ()


def test_wrapper_series_refuse_names_labels_and_values_outside_the_vocabulary() -> None:
    lines = sm.render_wrapper_series((
        sm.WrapperSample("rag_query_runtime_ready", 1),
        sm.WrapperSample("rag_query_refusals_total", 4, (("stage", "http_admission"),)),
        sm.WrapperSample("rag_query_refusals_total", 9, (("stage", "student-question"),)),
        sm.WrapperSample("rag_query_refusals_total", 9),
        sm.WrapperSample("rag_query_gpu_process_memory_bytes", 5, (("owner", "wrapper_process"), ("pid", "7"))),
        sm.WrapperSample("rag_query_unknown_series", 1),
        sm.WrapperSample("rag_query_kv_bytes_per_token", float("nan")),
        sm.WrapperSample("rag_query_kv_element_bytes", True),
    ))
    text = "\n".join(lines)
    assert "rag_query_runtime_ready 1" in text
    assert 'rag_query_refusals_total{stage="http_admission"} 4' in text
    assert "# TYPE rag_query_refusals counter" in text
    for forbidden in ("student-question", "pid", "unknown_series", "kv_bytes_per_token", "kv_element_bytes", "} 9"):
        assert forbidden not in text


def test_every_wrapper_label_vocabulary_is_closed_and_small() -> None:
    for name, (kind, _help, vocabulary) in sm.WRAPPER_SERIES.items():
        assert name.startswith("rag_query_")
        assert kind in {"gauge", "counter"}
        for values in vocabulary.values():
            assert isinstance(values, frozenset) and 0 < len(values) <= 4


def test_kv_values_per_token_from_the_pinned_architecture() -> None:
    if _PINNED_CONFIG.is_file():
        raw = _PINNED_CONFIG.read_bytes()
        manifest = json.loads(_MANIFEST.read_text())
        assert hashlib.sha256(raw).hexdigest() == manifest["expected_files"]["config.json"]["sha256"]
        config = json.loads(raw)
        assert {key: config["text_config"][key] for key in _PINNED_TEXT_CONFIG} == _PINNED_TEXT_CONFIG
    else:
        config = {"text_config": _PINNED_TEXT_CONFIG}
    architecture = sm.kv_architecture_from_model_config(config)
    assert architecture == sm.KvArchitecture(num_layers=36, num_kv_heads=8, head_dim=128)
    assert architecture.values_per_token == 73_728
    assert architecture.values_per_token * 2 == 147_456  # bf16
    assert architecture.values_per_token * 1 == 73_728   # fp8


@pytest.mark.parametrize("config", [None, [], {}, {"text_config": {"num_hidden_layers": True}},
                                     {"num_hidden_layers": 36, "num_key_value_heads": 0, "head_dim": 128}])
def test_kv_architecture_is_none_for_incomplete_configs(config: object) -> None:
    assert sm.kv_architecture_from_model_config(config) is None


def test_head_dim_falls_back_to_hidden_over_heads_only_when_divisible() -> None:
    assert sm.kv_architecture_from_model_config(
        {"num_hidden_layers": 2, "num_key_value_heads": 2, "hidden_size": 256, "num_attention_heads": 4}
    ) == sm.KvArchitecture(2, 2, 64)
    assert sm.kv_architecture_from_model_config(
        {"num_hidden_layers": 2, "num_key_value_heads": 2, "hidden_size": 255, "num_attention_heads": 4}
    ) is None


def _info(*, tokens: int, kv_gib: float, effective: int = 32) -> dict[str, object]:
    # Shape of SGLang 0.5.19 /server_info: scheduler_info at the top level and
    # build_memory_usage() under internal_states[0] (GB rounded to 3 places).
    return {
        "kv_cache_dtype": "auto",
        "max_total_num_tokens": tokens,
        "internal_states": [{
            "memory_usage": {"weight": 10.123, "kvcache": round(kv_gib, 3), "startup_available": 12.0,
                             "token_capacity": tokens, "token_capacity_swa": None, "graph": {"decode": 0.4}},
            "effective_max_running_requests_per_dp": effective,
        }],
    }


@pytest.mark.parametrize(("width", "tokens"), [(2, 47_000), (1, 94_000), (2, 3_000)])
def test_element_width_is_inferred_from_sglang_pool_bytes(width: int, tokens: int) -> None:
    kv_gib = tokens * 73_728 * width / sm.GIB
    startup = sm.sglang_startup_report(_info(tokens=tokens, kv_gib=kv_gib))
    assert startup.kv_pool_tokens == tokens and startup.effective_max_running_requests == 32
    observation = sm.resolve_kv_observation(
        architecture=sm.KvArchitecture(36, 8, 128), reported_dtype=None, startup=startup,
    )
    assert observation.basis == "sglang_kv_pool_bytes"
    assert observation.element_bytes == width
    assert observation.kv_bytes_per_token == 73_728 * width


def test_auto_is_never_read_as_a_width_and_ambiguous_pools_stay_unresolved() -> None:
    architecture = sm.KvArchitecture(36, 8, 128)
    empty = sm.resolve_kv_observation(architecture=architecture, reported_dtype="auto", startup=sm.SglangStartupReport())
    assert (empty.basis, empty.kv_bytes_per_token, empty.values_per_token) == ("unresolved", None, 73_728)
    ambiguous = sm.sglang_startup_report(_info(tokens=47_000, kv_gib=47_000 * 73_728 * 1.5 / sm.GIB))
    assert sm.resolve_kv_observation(architecture=architecture, reported_dtype=None, startup=ambiguous).kv_bytes_per_token is None
    no_arch = sm.resolve_kv_observation(architecture=None, reported_dtype="bf16", startup=sm.SglangStartupReport())
    assert no_arch.kv_bytes_per_token is None


def test_reported_dtype_basis_and_conflict_with_pool_bytes() -> None:
    architecture = sm.KvArchitecture(36, 8, 128)
    reported = sm.resolve_kv_observation(architecture=architecture, reported_dtype="fp8_e4m3", startup=sm.SglangStartupReport())
    assert (reported.basis, reported.kv_bytes_per_token) == ("sglang_reported_dtype", 73_728)
    bf16_pool = sm.sglang_startup_report(_info(tokens=47_000, kv_gib=47_000 * 147_456 / sm.GIB))
    conflict = sm.resolve_kv_observation(architecture=architecture, reported_dtype="fp8_e5m2", startup=bf16_pool)
    assert (conflict.basis, conflict.kv_bytes_per_token, conflict.element_bytes) == ("conflict", None, None)
    agree = sm.resolve_kv_observation(architecture=architecture, reported_dtype="bfloat16", startup=bf16_pool)
    assert (agree.basis, agree.kv_bytes_per_token) == ("sglang_reported_dtype", 147_456)


@pytest.mark.parametrize("info", [None, [], {"internal_states": "x"}, {"internal_states": [None]},
                                   {"max_total_num_tokens": True, "internal_states": [{"memory_usage": {"kvcache": "1"}}]}])
def test_startup_report_is_empty_for_malformed_server_info(info: object) -> None:
    assert sm.sglang_startup_report(info) == sm.SglangStartupReport()


def test_compute_apps_parsing_and_owner_attribution() -> None:
    apps = sm.parse_compute_apps("100, 9000\n200, 1500\n300, [N/A]\n400, 20\ngarbage\n")
    assert apps == ((100, 9000 * sm.MIB), (200, 1500 * sm.MIB), (400, 20 * sm.MIB))

    def getsid(pid: int) -> int:
        if pid == 400:
            raise ProcessLookupError(pid)
        return {100: 77}.get(pid, 1)

    owners = sm.attribute_gpu_processes(apps, sglang_session_id=77, wrapper_pid=200, getsid=getsid)
    assert owners == {"sglang_process_tree": 9000 * sm.MIB, "wrapper_process": 1500 * sm.MIB, "unattributed": 20 * sm.MIB}
    # Without a known SGLang session nothing is guessed into the SGLang bucket.
    blind = sm.attribute_gpu_processes(apps, sglang_session_id=None, wrapper_pid=200, getsid=getsid)
    assert blind["sglang_process_tree"] == 0 and blind["unattributed"] == 9020 * sm.MIB


class _Tensor:
    def __init__(self, device: str, numel: int, size: int) -> None:
        self.device = types.SimpleNamespace(type=device)
        self._numel, self._size = numel, size

    def numel(self) -> int:
        return self._numel

    def element_size(self) -> int:
        return self._size


class _Module:
    def __init__(self, params, buffers) -> None:
        self._params, self._buffers = params, buffers

    def parameters(self):
        return iter(self._params)

    def buffers(self):
        return iter(self._buffers)


def test_module_resident_bytes_counts_only_cuda_tensors_and_is_total() -> None:
    module = _Module([_Tensor("cuda", 10, 2), _Tensor("cpu", 1000, 4)], [_Tensor("cuda", 3, 8)])
    assert sm.module_cuda_resident_bytes(module) == 10 * 2 + 3 * 8
    assert sm.module_cuda_resident_bytes(object()) is None

    class _Broken(_Module):
        def parameters(self):
            raise RuntimeError("mid-move")

    assert sm.module_cuda_resident_bytes(_Broken([], [])) is None


def test_allocator_probe_never_imports_torch_or_initialises_cuda(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delitem(sys.modules, "torch", raising=False)
    assert sm.wrapper_cuda_allocator_bytes() is None
    assert "torch" not in sys.modules

    calls: list[str] = []
    cuda = types.SimpleNamespace(
        is_initialized=lambda: False,
        memory_allocated=lambda device: calls.append("allocated") or 1,
        memory_reserved=lambda device: calls.append("reserved") or 2,
    )
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=cuda))
    assert sm.wrapper_cuda_allocator_bytes() is None
    assert calls == []
    cuda.is_initialized = lambda: True
    assert sm.wrapper_cuda_allocator_bytes() == (1, 2)


# --------------------------------------------------------------------------
# The KV guard: what populating kv_bytes_per_token does and does not change
# --------------------------------------------------------------------------

@pytest.mark.parametrize("pool", [None, 0, 1, 47_000, 262_143, 262_144, 262_145, 10**7])
@pytest.mark.parametrize("peak", [None, 1, 1_468, 1_469, 8_064, 8_192])
def test_guard_projection_agrees_with_the_guard_itself(pool: int | None, peak: int | None) -> None:
    settings = QueryPathSettings()
    measured = QueryRuntimeMeasurements(kv_pool_tokens=pool, observed_peak_context_tokens=peak, cold_start_seconds=1.0)
    projection = settings.kv_guard_would_refuse(kv_pool_tokens=pool, peak_context_tokens=peak)
    try:
        warnings = settings.validate_runtime_measurements(measured)
    except RuntimeError as error:
        assert "KV-pool tokens" in str(error)
        assert projection is True
    else:
        assert projection is not True
        assert (projection is None) == ("KV-pool capacity remains unmeasured" in warnings)


def test_populating_kv_bytes_per_token_cannot_make_startup_refuse() -> None:
    """The guard reads observed_peak_context_tokens, never kv_bytes_per_token."""

    settings = QueryPathSettings()
    for kv_bytes in (None, 73_728, 147_456, 10**12):
        warnings = settings.validate_runtime_measurements(QueryRuntimeMeasurements(
            kv_pool_tokens=1, kv_bytes_per_token=kv_bytes, observed_peak_context_tokens=None,
            gpu_free_bytes_after_load=1, cold_start_seconds=1.0, resolved_kv_cache_dtype=None,
        ))
        assert "KV-pool capacity remains unmeasured" in warnings


def test_the_conflict_the_guard_would_raise_if_fed_a_full_context_peak() -> None:
    """Recorded, not acted on: 32 x 32,768 tokens exceeds any pool one GPU can hold."""

    settings = QueryPathSettings()
    demand = settings.sglang_max_running_requests * settings.sglang_context_length
    assert demand == 1_048_576
    assert demand * 147_456 / sm.GIB == pytest.approx(144.0)  # GiB of bf16 KV, above the L40S's 48 GB
    assert settings.kv_guard_would_refuse(kv_pool_tokens=demand - 1, peak_context_tokens=settings.sglang_context_length)
    assert not settings.kv_guard_would_refuse(kv_pool_tokens=demand, peak_context_tokens=settings.sglang_context_length)
