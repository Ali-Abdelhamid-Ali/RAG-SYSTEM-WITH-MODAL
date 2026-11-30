from __future__ import annotations

import pytest
from pydantic import ValidationError

from scr.gpu_modal.query_path_inference.config import (
    QUERY_PARAMETER_DOCS,
    LoadedEmbeddingContract,
    QueryPathSettings,
    QueryRuntimeMeasurements,
)
from scr.gpu_modal.query_path_inference.deployment import settings_environment


_REVISION = "a" * 40


def _settings(**values: object) -> QueryPathSettings:
    return QueryPathSettings(index_embedding_revision=_REVISION, **values)


def test_query_settings_use_the_user_approved_single_l4_starting_profile() -> None:
    settings = _settings()

    assert settings.modal_gpu == "L4"
    assert (settings.min_containers, settings.max_containers, settings.buffer_containers) == (1, 1, 0)
    assert settings.schedules_enabled is False
    assert settings.embedding_max_length == settings.index_embedding_max_length == 8192
    assert settings.flag_embedding_version == "1.4.2"
    assert settings.effective_sglang_quantization == "auto"
    assert settings.max_inputs == 48
    assert settings.target_inputs == 32
    assert settings.startup_timeout_seconds == 900
    assert settings.request_timeout_seconds == 660
    assert settings.end_to_end_timeout_seconds == 600
    assert settings.llm_timeout_seconds == 600
    assert settings.retrieval_timeout_seconds == 60
    assert settings.qdrant_timeout_seconds == 3
    assert settings.safe_retry_count == 2
    assert settings.lease_seconds == 720
    assert settings.qdrant_transport == "local"
    assert settings.runtime_measurement_requirements()


def test_the_gpu_is_l4_by_default_and_l40s_by_choice_and_nothing_else() -> None:
    import pydantic
    import pytest as _pytest

    assert _settings().modal_gpu == "L4"
    assert _settings(modal_gpu="L40S").modal_gpu == "L40S"
    for other in ("A10G", "H100", "l40s", ""):
        with _pytest.raises(pydantic.ValidationError):
            _settings(modal_gpu=other)


def test_the_rerank_pair_limit_is_the_models_8192_ceiling() -> None:
    import pydantic
    import pytest as _pytest

    assert _settings().rerank_max_length == 8_192
    # Owner, 2026-11-02: the serving window; 2026-11-16: the answer cap 8000.
    assert (_settings().sglang_context_length, _settings().max_new_tokens) == (32_768, 8_000)
    assert _settings().embedding_batch_size == 32
    assert _settings().rerank_batch_size == 32
    assert (_settings().gpu_semaphore, _settings().thread_pool_size) == (200, 200)
    with _pytest.raises(pydantic.ValidationError):
        _settings(rerank_max_length=8_193)


def test_query_settings_reject_invalid_cross_field_capacity_and_timeout_relations() -> None:
    with pytest.raises(ValidationError, match="target_inputs"):
        _settings(target_inputs=48)
    with pytest.raises(ValidationError, match="max_inputs"):
        _settings(max_inputs=31)
    with pytest.raises(ValidationError, match="end_to_end_timeout"):
        _settings(end_to_end_timeout_seconds=661)
    with pytest.raises(ValidationError, match="retrieval_timeout"):
        _settings(retrieval_timeout_seconds=601)
    with pytest.raises(ValidationError, match="llm_timeout"):
        _settings(llm_timeout_seconds=601)
    with pytest.raises(ValidationError, match="max_new_tokens"):
        _settings(max_new_tokens=32_768)
    with pytest.raises(ValidationError, match="embedding_max_length"):
        _settings(embedding_max_length=1024)
    with pytest.raises(ValidationError, match="quantization override"):
        _settings(enable_sglang_quantization_override=True)
    with pytest.raises(ValidationError):
        _settings(qdrant_transport="remote")


def test_quantization_override_is_explicitly_gated() -> None:
    settings = _settings(
        requested_sglang_quantization_override="fp8",
        enable_sglang_quantization_override=True,
    )
    assert settings.effective_sglang_quantization == "fp8"


def test_hybrid_parity_receipt_configuration_requires_an_exact_pair() -> None:
    digest = "b" * 64
    settings = _settings(
        local_query_hybrid_parity_receipt_path="/run/query-policy/hybrid-receipt.json",
        local_query_hybrid_parity_receipt_sha256=digest,
    )
    assert settings.local_query_hybrid_parity_receipt_sha256 == digest
    with pytest.raises(ValidationError, match="configured together"):
        _settings(local_query_hybrid_parity_receipt_path="/run/query-policy/hybrid-receipt.json")
    with pytest.raises(ValidationError, match="lowercase"):
        _settings(
            local_query_hybrid_parity_receipt_path="/run/query-policy/hybrid-receipt.json",
            local_query_hybrid_parity_receipt_sha256="B" * 64,
        )


def test_query_settings_read_declared_environment_only() -> None:
    settings = QueryPathSettings.from_env({
        "RAG_QUERY_INDEX_EMBEDDING_REVISION": _REVISION,
        "RAG_QUERY_MAX_QUEUE_DEPTH": "7",
        "RAG_QUERY_RERANK_LANE_MAX_PAIRS": "64",
        "RAG_QUERY_SGLANG_TENSOR_PARALLEL_SIZE": "1",
        "RAG_QUERY_UVICORN_WORKERS": "1",
        "RAG_QUERY_UNRELATED": "ignored",
    })

    assert settings.max_queue_depth == 7
    assert settings.rerank_lane_max_pairs == 64
    assert settings.sglang_tensor_parallel_size == 1
    assert settings.uvicorn_workers == 1


def test_query_settings_round_trips_the_complete_modal_environment() -> None:
    expected = QueryPathSettings()

    assert QueryPathSettings.from_env(settings_environment(expected)) == expected


@pytest.mark.parametrize(
    ("name", "value"),
    (
        ("RAG_QUERY_SGLANG_TENSOR_PARALLEL_SIZE", "2"),
        ("RAG_QUERY_UVICORN_WORKERS", "2"),
    ),
)
def test_query_settings_accepts_singleton_environment_strings_but_preserves_single_process_invariants(
    name: str, value: str,
) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        QueryPathSettings.from_env({
            "RAG_QUERY_INDEX_EMBEDDING_REVISION": _REVISION,
            name: value,
        })


def test_loaded_model_contract_must_match_the_index_contract() -> None:
    settings = _settings()
    matching = LoadedEmbeddingContract(
        repository="BAAI/bge-m3",
        revision=_REVISION,
        dimensions=1024,
        max_length=8192,
        l2_normalized=True,
    )
    settings.validate_loaded_embedding_contract(matching)

    with pytest.raises(RuntimeError, match="does not match"):
        settings.validate_loaded_embedding_contract(
            LoadedEmbeddingContract(
                repository="BAAI/bge-m3",
                revision="b" * 40,
                dimensions=1024,
                max_length=8192,
                l2_normalized=True,
            )
        )
    with pytest.raises(RuntimeError, match="revision is required"):
        QueryPathSettings(index_embedding_revision=None).validate_loaded_embedding_contract(matching)


def test_runtime_measurements_only_validate_observed_capacity() -> None:
    settings = _settings()
    warnings = settings.validate_runtime_measurements(QueryRuntimeMeasurements())
    assert "KV-pool capacity remains unmeasured" in warnings

    with pytest.raises(RuntimeError, match="KV-pool"):
        settings.validate_runtime_measurements(
            QueryRuntimeMeasurements(kv_pool_tokens=100, observed_peak_context_tokens=100)
        )
    with pytest.raises(RuntimeError, match="cold start"):
        settings.validate_runtime_measurements(QueryRuntimeMeasurements(cold_start_seconds=900))


def test_documentation_rows_cover_the_server_owned_configuration_families() -> None:
    names = {row.name for row in QUERY_PARAMETER_DOCS}
    assert any("min_containers" in name for name in names)
    assert any("embedding_max_length" in name for name in names)
    assert any("max_queue_depth" in name for name in names)
    assert all(row.meaning and row.increase_when and row.decrease_when and row.relationship for row in QUERY_PARAMETER_DOCS)


def test_vision_wire_diagnostic_defaults_off_and_explicit_uuid_roundtrips():
    request_id = "9b339c21-52f7-4e18-a9f9-d4adb54e471b"
    assert QueryPathSettings().vision_wire_diagnostic_request_id is None
    key = "RAG_QUERY_VISION_WIRE_DIAGNOSTIC_REQUEST_ID"
    assert key not in settings_environment(QueryPathSettings())
    configured = QueryPathSettings.from_env({key: request_id})
    assert configured.vision_wire_diagnostic_request_id == request_id
    assert settings_environment(configured)[key] == request_id


@pytest.mark.parametrize("value", ["", "not-a-uuid", "9B339C21-52F7-4E18-A9F9-D4ADB54E471B",
    "9b339c2152f74e18a9f9d4adb54e471b", "{9b339c21-52f7-4e18-a9f9-d4adb54e471b}",
    " 9b339c21-52f7-4e18-a9f9-d4adb54e471b", True, 1])
def test_vision_wire_diagnostic_rejects_noncanonical_id(value):
    with pytest.raises(ValidationError):
        QueryPathSettings(vision_wire_diagnostic_request_id=value)


def test_the_decoding_guard_needs_its_flag_and_a_window_at_least_its_ngram() -> None:
    import pytest

    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    with pytest.raises(ValueError):
        QueryPathSettings(decoding_guard_ngram_size=12, decoding_guard_window_size=1024)
    with pytest.raises(ValueError):
        QueryPathSettings(sglang_enable_custom_logit_processor=True, decoding_guard_ngram_size=12, decoding_guard_window_size=8)
    ok = QueryPathSettings(sglang_enable_custom_logit_processor=True, decoding_guard_ngram_size=12, decoding_guard_window_size=1024)
    assert ok.decoding_guard_window_size == 1024
    for spelling in ("1", "yes", "on"):
        with pytest.raises(ValueError):
            QueryPathSettings.from_env({"RAG_QUERY_SGLANG_ENABLE_CUSTOM_LOGIT_PROCESSOR": spelling})
    assert QueryPathSettings.from_env({"RAG_QUERY_SGLANG_ENABLE_CUSTOM_LOGIT_PROCESSOR": "true"}).sglang_enable_custom_logit_processor


def test_model_lane_settings_default_to_a_cap_that_holds_full_requests() -> None:
    settings = _settings()
    assert (settings.model_lane_window_ms, settings.embedding_lane_max_texts, settings.rerank_lane_max_pairs) == (0, 256, 256)
    assert settings.model_lane_window_seconds == 0
    with pytest.raises(ValidationError, match="rerank_lane_max_pairs"):
        _settings(rerank_lane_max_pairs=10, rerank_top_k_in=20)
    with pytest.raises(ValidationError):
        _settings(model_lane_window_ms=1_001)


def test_scale_control_idles_below_the_reconcile_interval() -> None:
    # 2026-11-30: with Modal's default 60 s idle window and a 60 s reconcile,
    # the CPU scale functions never stopped.
    assert _settings().scale_control_scaledown_seconds < _settings().scale_reconcile_seconds
    assert _settings(scale_control_scaledown_seconds=2).scale_control_scaledown_seconds == 2
    for bad in (1, 61):
        with pytest.raises(ValidationError):
            _settings(scale_control_scaledown_seconds=bad)
    with pytest.raises(ValidationError, match="lower than scale_reconcile_seconds"):
        _settings(scale_control_scaledown_seconds=30, scale_reconcile_seconds=30)
