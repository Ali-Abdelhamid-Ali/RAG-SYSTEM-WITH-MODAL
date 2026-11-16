from __future__ import annotations

from pathlib import Path
import asyncio
import hashlib
import json
import signal

import pytest

from test.scr.gpu_modal.query_path_inference.medmo_record import write_prepared_medmo_record
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference import runtime as runtime_module
from scr.gpu_modal.query_path_inference.runtime import QueryModelPaths, QueryRuntime, validate_hybrid_parity_receipt


def test_sglang_command_uses_checkpoint_auto_mode_and_single_gpu_flags(tmp_path: Path) -> None:
    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo", embedding_model=tmp_path / "embedding", reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata", reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=Path("scr/gpu_modal/query_path_inference/model_contract.json"),
    )
    runtime = QueryRuntime(settings=QueryPathSettings(), paths=paths, port=8000)

    command = runtime.sglang_command()

    assert "--quantization" not in command
    assert ["--tp-size", "1"] == command[command.index("--tp-size"):command.index("--tp-size") + 2]
    assert "--cuda-graph-max-bs-decode" in command
    assert "--enable-metrics" in command


def test_sglang_command_refuses_unverified_quantization_override(tmp_path: Path) -> None:
    settings = QueryPathSettings(
        requested_sglang_quantization_override="fp8", enable_sglang_quantization_override=True
    )
    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo", embedding_model=tmp_path / "embedding", reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata", reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=Path("scr/gpu_modal/query_path_inference/model_contract.json"),
    )
    runtime = QueryRuntime(settings=settings, paths=paths, port=8000)

    import pytest
    with pytest.raises(RuntimeError, match="not verified"):
        runtime.sglang_command()


def test_startup_health_failure_terminates_the_sglang_process_group(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revision = "5617a9f61b028005a4858fdac845db406aefb181"
    reranker_revision = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
    medmo, embedding, reranker = (tmp_path / name for name in ("medmo", "embedding", "reranker"))
    for path in (medmo, embedding, reranker):
        path.mkdir()
    (medmo / "config.json").write_text(json.dumps({"quantization_config": {"quant_method": "compressed-tensors"}}))
    write_prepared_medmo_record(medmo)
    (medmo / "tokenizer_config.json").write_text('{}')
    (medmo / "preprocessor_config.json").write_text(json.dumps({"processor_class": "Qwen3VLProcessor", "patch_size": 16, "merge_size": 2}))
    (embedding / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))
    embedding_metadata = tmp_path / "embedding.metadata"
    reranker_metadata = tmp_path / "reranker.metadata"
    embedding_metadata.write_text(revision + "\n")
    reranker_metadata.write_text(reranker_revision + "\n")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "embedding": {"repository": "BAAI/bge-m3", "revision": revision, "dimensions": 1024, "max_length": 8192, "l2_normalized": True},
        "reranker": {"repository": "BAAI/bge-reranker-v2-m3", "revision": reranker_revision},
    }))
    settings = QueryPathSettings(model_contract_sha256=hashlib.sha256(contract.read_bytes()).hexdigest())

    class _Process:
        pid = 73
        def poll(self) -> None: return None
        def wait(self, timeout: int) -> None: return None

    stopped: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(runtime_module, "_wait_for_health", lambda *args: (_ for _ in ()).throw(TimeoutError("health")))
    monkeypatch.setattr(runtime_module.os, "killpg", lambda pid, sig: stopped.append((pid, sig)))
    runtime = QueryRuntime(
        settings=settings,
        paths=QueryModelPaths(medmo, embedding, reranker, embedding_metadata, reranker_metadata, contract),
        port=8000,
        popen=lambda *args, **kwargs: _Process(),
    )

    with pytest.raises(TimeoutError, match="health"):
        asyncio.run(runtime.start())
    assert stopped == [(73, signal.SIGTERM)]


def test_start_refuses_a_packaged_contract_that_differs_from_server_owned_digest(
    tmp_path: Path,
) -> None:
    medmo, embedding, reranker = (tmp_path / name for name in ("medmo", "embedding", "reranker"))
    for path in (medmo, embedding, reranker):
        path.mkdir()
    (medmo / "config.json").write_text(json.dumps({"quantization_config": {"quant_method": "compressed-tensors"}}))
    write_prepared_medmo_record(medmo)
    (embedding / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))
    metadata = tmp_path / "metadata"
    metadata.write_text("5617a9f61b028005a4858fdac845db406aefb181\n")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({"embedding": {"repository": "BAAI/bge-m3", "revision": "5617a9f61b028005a4858fdac845db406aefb181", "dimensions": 1024, "max_length": 8192, "l2_normalized": True}}))
    runtime = QueryRuntime(
        settings=QueryPathSettings(),
        paths=QueryModelPaths(medmo, embedding, reranker, metadata, metadata, contract),
        port=8000,
    )

    with pytest.raises(RuntimeError, match="server-owned contract digest"):
        asyncio.run(runtime.start())


def test_start_refuses_mounted_bge_below_the_active_index_length(tmp_path: Path) -> None:
    medmo, embedding, reranker = (tmp_path / name for name in ("medmo", "embedding", "reranker"))
    for path in (medmo, embedding, reranker):
        path.mkdir()
    (medmo / "config.json").write_text(json.dumps({"quantization_config": {"quant_method": "compressed-tensors"}}))
    write_prepared_medmo_record(medmo)
    (embedding / "config.json").write_text(json.dumps({"max_position_embeddings": 1024}))
    metadata = tmp_path / "metadata"
    metadata.write_text("5617a9f61b028005a4858fdac845db406aefb181\n")
    runtime = QueryRuntime(
        settings=QueryPathSettings(),
        paths=QueryModelPaths(
            medmo,
            embedding,
            reranker,
            metadata,
            metadata,
            Path("scr/gpu_modal/query_path_inference/model_contract.json"),
        ),
        port=8000,
    )

    with pytest.raises(RuntimeError, match="active index token limit"):
        asyncio.run(runtime.start())


def test_hybrid_parity_receipt_requires_the_exact_contract_and_measured_parity() -> None:
    receipt = {
        "format_version": 1,
        "profile": "bge-m3-hybrid-v1",
        "embedding": {
            "repository": "BAAI/bge-m3",
            "revision": "5617a9f61b028005a4858fdac845db406aefb181",
            "dimensions": 1024,
            "max_length": 8192,
            "l2_normalized": True,
        },
        "parity": {
            "flag_embedding_version": "1.4.2",
            "normalize_embeddings": True,
            "probe_count": 1,
            "dense_cosine": 1.0,
            "dense_max_abs_difference": 0.0,
            "sparse_token_ids_exact": True,
            "sparse_values_exact": True,
        },
    }
    settings = QueryPathSettings()

    assert validate_hybrid_parity_receipt(settings, receipt)

    receipt["parity"]["dense_cosine"] = -1.0
    assert not validate_hybrid_parity_receipt(settings, receipt)
    receipt["parity"]["dense_cosine"] = 1.0
    receipt["parity"]["dense_max_abs_difference"] = 1e-9
    assert not validate_hybrid_parity_receipt(settings, receipt)
    receipt["parity"]["dense_max_abs_difference"] = 0.0
    receipt["parity"]["sparse_values_exact"] = False
    assert not validate_hybrid_parity_receipt(settings, receipt)


def test_measurements_do_not_report_configured_auto_as_a_resolved_kv_dtype(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo",
        embedding_model=tmp_path / "embedding",
        reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata",
        reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=tmp_path / "contract.json",
    )
    runtime = QueryRuntime(settings=QueryPathSettings(), paths=paths, port=8000)
    monkeypatch.setattr(runtime_module, "_gpu_free_bytes", lambda: 123)
    monkeypatch.setattr(runtime_module, "_read_server_info", lambda port: {"max_total_num_tokens": 7, "kv_cache_dtype": "auto"})
    assert runtime._collect_measurements().resolved_kv_cache_dtype is None

    monkeypatch.setattr(runtime_module, "_read_server_info", lambda port: {"max_total_num_tokens": 7, "kv_cache_dtype": "bfloat16"})
    assert runtime._collect_measurements().resolved_kv_cache_dtype == "bfloat16"


@pytest.mark.parametrize("enabled", [False, True])
def test_the_custom_logit_processor_flag_follows_its_setting(tmp_path: Path, enabled: bool) -> None:
    """2026-11-08: only the server-injected decoding guard needs it; off by default."""
    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo", embedding_model=tmp_path / "embedding", reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata", reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=Path("scr/gpu_modal/query_path_inference/model_contract.json"),
    )
    settings = QueryPathSettings(sglang_enable_custom_logit_processor=enabled)
    command = QueryRuntime(settings=settings, paths=paths, port=8000).sglang_command()
    assert ("--enable-custom-logit-processor" in command) is enabled
    assert QueryPathSettings().sglang_enable_custom_logit_processor is False


def test_an_explicit_graph_list_is_passed_and_must_reach_the_ceiling(tmp_path: Path) -> None:
    """Plan 2026-11-11 wave 1A.5: empty keeps SGLang's list; a list must end at the ceiling."""

    paths = QueryModelPaths(
        medmo_model=tmp_path / "medmo", embedding_model=tmp_path / "embedding", reranker_model=tmp_path / "reranker",
        embedding_metadata=tmp_path / "embedding.metadata", reranker_metadata=tmp_path / "reranker.metadata",
        contract_manifest=Path("scr/gpu_modal/query_path_inference/model_contract.json"),
    )
    assert "--cuda-graph-bs-decode" not in QueryRuntime(settings=QueryPathSettings(), paths=paths, port=8000).sglang_command()
    settings = QueryPathSettings.from_env({
        "RAG_QUERY_SGLANG_MAX_RUNNING_REQUESTS": "128", "RAG_QUERY_MAX_INPUTS": "320", "RAG_QUERY_TARGET_INPUTS": "96",
        "RAG_QUERY_SGLANG_CUDA_GRAPH_MAX_BATCH_SIZE": "128",
        "RAG_QUERY_SGLANG_CUDA_GRAPH_BATCH_SIZES": "1,2,4,8,16,24,32,48,64,96,128",
    })
    command = QueryRuntime(settings=settings, paths=paths, port=8000).sglang_command()
    start = command.index("--cuda-graph-bs-decode") + 1
    assert command[start:start + 11] == ["1", "2", "4", "8", "16", "24", "32", "48", "64", "96", "128"]
    for bad in ("1,2,64", "4,2,128", "0,128"):
        with pytest.raises(ValueError):
            QueryPathSettings(sglang_cuda_graph_max_batch_size=128, sglang_max_running_requests=32,
                              sglang_cuda_graph_batch_sizes=bad)  # type: ignore[arg-type]
