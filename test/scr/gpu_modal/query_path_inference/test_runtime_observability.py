"""Runtime observability: device pinning, KV figures at startup, executor occupancy.

OBSERVABILITY-MARKER: runtime-observability-tests-v1-20261005.

Every test here drives ``QueryRuntime.start()`` or the executor with fakes; no
GPU, model, SGLang process or network is involved.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import signal
import threading
from pathlib import Path

import pytest

from test.scr.gpu_modal.query_path_inference.medmo_record import write_prepared_medmo_record
from scr.gpu_modal.query_path_inference import runtime as runtime_module
from scr.gpu_modal.query_path_inference import serving_metrics as sm
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.providers import QueryAdmissionRejected, QueryGpuExecutor
from scr.gpu_modal.query_path_inference.runtime import (
    QueryModelPaths,
    QueryRuntime,
    sglang_child_environment,
)

_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
_RERANKER_REVISION = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"
_MEDMO_CONFIG = {
    "quantization_config": {"quant_method": "compressed-tensors", "kv_cache_scheme": None},
    "text_config": {"num_hidden_layers": 36, "num_key_value_heads": 8, "head_dim": 128},
}


def test_child_environment_pins_device_only_when_unset_and_never_mutates_parent() -> None:
    parent = {"PATH": "/usr/bin", "HF_HUB_OFFLINE": "1"}
    child = sglang_child_environment(parent)
    assert child == {"PATH": "/usr/bin", "HF_HUB_OFFLINE": "1", "CUDA_VISIBLE_DEVICES": "0"}
    assert "CUDA_VISIBLE_DEVICES" not in parent
    # A platform-set value -- including an empty one that hides every GPU -- is
    # passed through untouched, so the pin can never select a different device.
    for existing in ("0", "GPU-0e1f", "3", ""):
        assert sglang_child_environment({"CUDA_VISIBLE_DEVICES": existing})["CUDA_VISIBLE_DEVICES"] == existing


class _Process:
    pid = 4242

    def __init__(self) -> None:
        self.stopped = False

    def poll(self) -> None:
        return None

    def wait(self, timeout: int) -> None:
        return None


class _Provider:
    def __init__(self, module: object | None = None) -> None:
        self._module = module

    def resident_module(self) -> object | None:
        return self._module

    async def aclose(self) -> None:
        return None


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, server_info: dict[str, object], medmo_config=None):
    medmo, embedding, reranker = (tmp_path / name for name in ("medmo", "embedding", "reranker"))
    for path in (medmo, embedding, reranker):
        path.mkdir()
    (medmo / "config.json").write_text(json.dumps(_MEDMO_CONFIG if medmo_config is None else medmo_config))
    write_prepared_medmo_record(medmo)
    (embedding / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))
    embedding_metadata = tmp_path / "embedding.metadata"
    reranker_metadata = tmp_path / "reranker.metadata"
    embedding_metadata.write_text(_REVISION + "\n")
    reranker_metadata.write_text(_RERANKER_REVISION + "\n")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "embedding": {"repository": "BAAI/bge-m3", "revision": _REVISION, "dimensions": 1024, "max_length": 8192, "l2_normalized": True},
        "reranker": {"repository": "BAAI/bge-reranker-v2-m3", "revision": _RERANKER_REVISION},
    }))
    settings = QueryPathSettings(model_contract_sha256=hashlib.sha256(contract.read_bytes()).hexdigest())
    executor = QueryGpuExecutor(settings)
    popen_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    process = _Process()

    def popen(*args: object, **kwargs: object) -> _Process:
        popen_calls.append((args, kwargs))
        return process

    monkeypatch.setattr(runtime_module, "prepare_vision_overlay", lambda *args: None)
    monkeypatch.setattr(runtime_module, "_wait_for_health", lambda *args: None)
    monkeypatch.setattr(runtime_module, "_read_server_info", lambda port: server_info)
    monkeypatch.setattr(runtime_module, "_gpu_free_bytes", lambda: 4 * sm.GIB)
    monkeypatch.setattr(
        runtime_module, "build_local_query_providers",
        lambda **kwargs: (_Provider("embedding-module"), _Provider("reranker-module"), executor),
    )
    monkeypatch.setattr(runtime_module.os, "killpg", lambda pid, sig: None)
    runtime = QueryRuntime(
        settings=settings,
        paths=QueryModelPaths(medmo, embedding, reranker, embedding_metadata, reranker_metadata, contract),
        port=8000,
        popen=popen,
    )
    return runtime, popen_calls, executor


def _server_info(tokens: int = 47_000, width: int = 2) -> dict[str, object]:
    return {
        "kv_cache_dtype": "auto",
        "max_total_num_tokens": tokens,
        "internal_states": [{
            "memory_usage": {"weight": 10.1, "kvcache": round(tokens * 73_728 * width / sm.GIB, 3), "graph": {}},
            "effective_max_running_requests_per_dp": 32,
        }],
    }


def test_start_passes_the_pinned_environment_and_reports_resolved_kv_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    runtime, popen_calls, _ = _runtime(tmp_path, monkeypatch, server_info=_server_info())

    readiness = asyncio.run(runtime.start())
    try:
        assert readiness.status == "ready"
        ((command, *_), kwargs), = popen_calls
        assert command == runtime.sglang_command()
        assert kwargs["start_new_session"] is True
        assert kwargs["env"]["CUDA_VISIBLE_DEVICES"] == "0"
        # Everything else in the child's environment is the parent's, unchanged.
        assert {k: v for k, v in kwargs["env"].items() if k != "CUDA_VISIBLE_DEVICES"} == dict(runtime_module.os.environ)
        assert readiness.kv_pool_tokens == 47_000
        assert readiness.kv_bytes_per_token == 147_456
        # SGLang keeps reporting "auto"; that is still not claimed as a dtype.
        assert readiness.resolved_kv_cache_dtype is None
        snapshot = runtime.observability_snapshot()
        assert snapshot.kv.basis == "sglang_kv_pool_bytes" and snapshot.kv.element_bytes == 2
        assert snapshot.sglang_startup.effective_max_running_requests == 32
        assert (snapshot.embedding_module, snapshot.reranker_module) == ("embedding-module", "reranker-module")
    finally:
        asyncio.run(runtime.aclose())


@pytest.mark.parametrize("server_info", [{}, {"max_total_num_tokens": "x", "internal_states": 5}, _server_info(width=3)])
def test_start_still_succeeds_when_kv_figures_cannot_be_resolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, server_info: dict[str, object],
) -> None:
    runtime, _, _ = _runtime(tmp_path, monkeypatch, server_info=server_info)
    readiness = asyncio.run(runtime.start())
    try:
        assert readiness.status == "ready"
        assert readiness.kv_bytes_per_token is None
    finally:
        asyncio.run(runtime.aclose())


def test_a_crashing_kv_observer_cannot_fail_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _, _ = _runtime(tmp_path, monkeypatch, server_info=_server_info())

    def explode(**kwargs: object) -> None:
        raise ZeroDivisionError("observer bug")

    monkeypatch.setattr(runtime_module, "resolve_kv_observation", explode)
    monkeypatch.setattr(runtime_module, "kv_architecture_from_model_config", lambda config: 1 / 0)
    readiness = asyncio.run(runtime.start())
    try:
        assert readiness.status == "ready"
        assert readiness.kv_bytes_per_token is None
        assert runtime.observability_snapshot().kv == sm.KvObservation()
    finally:
        asyncio.run(runtime.aclose())


def test_existing_startup_refusals_are_unchanged_by_observability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime, popen_calls, _ = _runtime(tmp_path, monkeypatch, server_info=_server_info())
    monkeypatch.setattr(runtime_module, "_wait_for_health", lambda *args: (_ for _ in ()).throw(TimeoutError("health")))
    stopped: list[tuple[int, int]] = []
    monkeypatch.setattr(runtime_module.os, "killpg", lambda pid, sig: stopped.append((pid, sig)))
    with pytest.raises(TimeoutError, match="health"):
        asyncio.run(runtime.start())
    assert stopped == [(4242, signal.SIGTERM)]
    assert len(popen_calls) == 1


def test_readiness_queue_depth_reports_waiting_local_calls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _, executor = _runtime(tmp_path, monkeypatch, server_info=_server_info())
    asyncio.run(runtime.start())
    try:
        assert runtime.readiness().queue_depth == 0
        held = [executor.reserve() for _ in range(3)]
        assert runtime.readiness().queue_depth == 3  # reservations without a GPU slot are waiting
        for reservation in held:
            reservation.release()
        assert runtime.readiness().queue_depth == 0
    finally:
        asyncio.run(runtime.aclose())


def test_gpu_memory_attribution_uses_the_sglang_session_and_this_pid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime, _, _ = _runtime(tmp_path, monkeypatch, server_info=_server_info())
    asyncio.run(runtime.start())
    try:
        wrapper = runtime_module.os.getpid()
        monkeypatch.setattr(runtime_module, "_gpu_device_memory_bytes", lambda: (20 * sm.GIB, 22 * sm.GIB))
        monkeypatch.setattr(runtime_module, "_gpu_compute_apps", lambda: ((4243, 16 * sm.GIB), (wrapper, 3 * sm.GIB), (9, 1)))
        monkeypatch.setattr(runtime_module.os, "getsid", lambda pid: 4242 if pid == 4243 else 1)
        attribution = runtime.gpu_memory_attribution()
        assert attribution.device_used_bytes == 20 * sm.GIB and attribution.device_total_bytes == 22 * sm.GIB
        assert attribution.by_owner == {"sglang_process_tree": 16 * sm.GIB, "wrapper_process": 3 * sm.GIB, "unattributed": 1}

        monkeypatch.setattr(runtime_module, "_gpu_compute_apps", lambda: ())
        empty = runtime.gpu_memory_attribution()
        assert empty.processes_listed is False and empty.by_owner is None
    finally:
        asyncio.run(runtime.aclose())


def test_executor_occupancy_counts_slots_waiters_and_refusals() -> None:
    settings = QueryPathSettings(gpu_semaphore=1, thread_pool_size=1, max_queue_depth=1)

    async def scenario() -> None:
        executor = QueryGpuExecutor(settings)
        release = threading.Event()
        entered = threading.Event()

        def blocking() -> int:
            entered.set()
            release.wait(5)
            return 1

        first = asyncio.create_task(executor.run(blocking))
        await asyncio.to_thread(entered.wait, 5)
        occupancy = executor.occupancy()
        assert (occupancy.semaphore_in_use, occupancy.waiting, occupancy.reservations_held) == (1, 0, 1)
        second = asyncio.create_task(executor.run(lambda: 2))
        await asyncio.sleep(0)
        assert executor.occupancy().waiting == 1
        with pytest.raises(QueryAdmissionRejected):
            executor.reserve()
        with pytest.raises(QueryAdmissionRejected):
            executor.reserve()
        assert executor.occupancy().refusals_total == 2
        release.set()
        assert (await first, await second) == (1, 2)
        final = executor.occupancy()
        assert (final.semaphore_in_use, final.waiting, final.reservations_held, final.refusals_total) == (0, 0, 0, 2)
        assert (final.semaphore_limit, final.reservation_capacity, final.max_queue_depth) == (1, 2, 1)
        await executor.aclose()

    asyncio.run(scenario())
