"""Lifecycle for the additive, single-L4 query model process.

This module owns local model-process lifecycle only.  It has no Qdrant,
authorization, index, collection, or answer-persistence dependency.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
from typing import Callable, Mapping
from urllib.request import urlopen

from .config import LoadedEmbeddingContract, QueryPathSettings, QueryRuntimeMeasurements
from .providers import GpuExecutorOccupancy, QueryGpuExecutor, build_local_query_providers, load_flag_embedding_models
from .serving_metrics import (
    GpuMemoryAttribution,
    KvObservation,
    SglangStartupReport,
    attribute_gpu_processes,
    kv_architecture_from_model_config,
    parse_compute_apps,
    resolve_kv_observation,
    sglang_startup_report,
)
from .medmo_model import load_medmo_model_contract, prepared_model_problem
from .startup_timeline import mark
from .vision_contract import prepare_vision_overlay


@dataclass(frozen=True)
class QueryModelPaths:
    """Read-only paths mounted into the co-resident query container."""

    medmo_model: Path
    embedding_model: Path
    reranker_model: Path
    embedding_metadata: Path
    reranker_metadata: Path
    contract_manifest: Path


def default_query_model_paths() -> QueryModelPaths:
    """Return the fixed, read-only locations for the co-resident models."""

    root = Path("/weights/rag/source")
    return QueryModelPaths(
        medmo_model=load_medmo_model_contract().model_path,
        embedding_model=root / "bge-m3",
        reranker_model=root / "bge-reranker-v2-m3",
        embedding_metadata=root / "bge-m3/.cache/huggingface/download/config.json.metadata",
        reranker_metadata=root / "bge-reranker-v2-m3/.cache/huggingface/download/config.json.metadata",
        contract_manifest=Path(__file__).with_name("model_contract.json"),
    )


def validate_hybrid_parity_receipt(settings: QueryPathSettings, receipt: object) -> bool:
    """Validate only safe, measured same-model hybrid-parity metadata.

    The caller may retain a validated in-memory receipt for the current process
    or load a hash-pinned read-only receipt. This function deliberately does
    not read files, allocate models, or infer parity from configuration alone.
    """

    if not isinstance(receipt, dict):
        return False
    embedding = receipt.get("embedding")
    parity = receipt.get("parity")
    if not isinstance(embedding, dict) or not isinstance(parity, dict):
        return False
    if receipt.get("format_version") != 1 or receipt.get("profile") != "bge-m3-hybrid-v1":
        return False
    if embedding != {
        "repository": settings.index_embedding_repository,
        "revision": settings.index_embedding_revision,
        "dimensions": settings.index_embedding_dimensions,
        "max_length": settings.index_embedding_max_length,
        "l2_normalized": settings.index_embeddings_l2_normalized,
    }:
        return False
    cosine = parity.get("dense_cosine")
    maximum_difference = parity.get("dense_max_abs_difference")
    probe_count = parity.get("probe_count")
    return (
        parity.get("flag_embedding_version") == settings.flag_embedding_version
        and parity.get("normalize_embeddings") is True
        and parity.get("sparse_token_ids_exact") is True
        and parity.get("sparse_values_exact") is True
        and isinstance(probe_count, int)
        and not isinstance(probe_count, bool)
        and probe_count >= 1
        and isinstance(cosine, (int, float))
        and not isinstance(cosine, bool)
        and math.isfinite(float(cosine))
        and math.isclose(float(cosine), 1.0, rel_tol=0.0, abs_tol=1e-12)
        and isinstance(maximum_difference, (int, float))
        and not isinstance(maximum_difference, bool)
        and math.isfinite(float(maximum_difference))
        and float(maximum_difference) == 0.0
    )


@dataclass(frozen=True)
class QueryRuntimeReadiness:
    """Safe readiness projection for the model service."""

    status: str
    queue_depth: int
    configured_max_inputs: int
    configured_sglang_running_requests: int
    kv_pool_tokens: int | None
    kv_bytes_per_token: int | None
    gpu_free_bytes_after_load: int | None
    resolved_kv_cache_dtype: str | None
    cold_start_seconds: float | None


@dataclass(frozen=True)
class QueryRuntimeObservability:
    """Cheap, I/O-free view of runtime state for the wrapper's ``/metrics``."""

    ready: bool
    kv: KvObservation
    sglang_startup: SglangStartupReport
    occupancy: GpuExecutorOccupancy | None
    embedding_module: object | None
    reranker_module: object | None


# The SGLang child gets an explicit device assignment.  With exactly one GPU
# visible to the container, CUDA enumerates it as ordinal 0 whether or not the
# variable is set, so pinning "0" selects the same device SGLang (tp=1, base
# GPU 0) and FlagEmbedding (``devices="cuda:0"``) already use.  A value the
# platform already set is passed through untouched, never overridden.
SGLANG_CHILD_CUDA_DEVICE = "0"


def sglang_child_environment(parent: Mapping[str, str]) -> dict[str, str]:
    """Copy the parent environment and pin the SGLang child's device only if unset."""

    environment = dict(parent)
    if "CUDA_VISIBLE_DEVICES" not in environment:
        environment["CUDA_VISIBLE_DEVICES"] = SGLANG_CHILD_CUDA_DEVICE
    return environment


class QueryRuntime:
    """Start SGLang and co-load local BGE/reranker exactly once per process."""

    def __init__(
        self,
        *,
        settings: QueryPathSettings,
        paths: QueryModelPaths,
        port: int,
        popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    ) -> None:
        self._settings = settings
        self._paths = paths
        self._port = port
        self._popen = popen
        self._process: subprocess.Popen[bytes] | None = None
        self.embedder = None
        self.reranker = None
        self.executor: QueryGpuExecutor | None = None
        self._measurements = QueryRuntimeMeasurements()
        self._kv_observation = KvObservation()
        self._sglang_startup = SglangStartupReport()
        self._started_at: float | None = None
        self._contract_sha256: str | None = None
        # Set only after the mounted metadata matches the packaged contract.
        self.reranker_revision: str | None = None
        self._vision_overlay = None

    def sglang_command(self) -> list[str]:
        """Build only flags verified in the pinned v0.5.19 source.

        The pinned image's ``sglang serve --help`` was attempted on L4 but
        timed out before output.  We therefore keep checkpoint quantization in
        auto mode and use the non-deprecated decode CUDA-graph flag identified
        in the v0.5.19 tagged source.  An explicit FP8 override remains refused
        until a future image-local compatibility check succeeds.
        """

        if self._settings.effective_sglang_quantization != "auto":
            raise RuntimeError("SGLang quantization override is not verified for the mounted checkpoint")
        command = [
            "sglang", "serve",
            "--model-path", self._vision_overlay.name if self._vision_overlay else str(self._paths.medmo_model),
            "--served-model-name", "rag-query-medmo",
            "--host", "127.0.0.1",
            "--port", str(self._port),
            "--tp-size", str(self._settings.sglang_tensor_parallel_size),
            "--kv-cache-dtype", self._settings.sglang_kv_cache_dtype,
            "--mem-fraction-static", str(self._settings.sglang_mem_fraction_static),
            "--max-running-requests", str(self._settings.sglang_max_running_requests),
            "--context-length", str(self._settings.sglang_context_length),
            "--chunked-prefill-size", str(self._settings.sglang_chunked_prefill_size),
            "--max-prefill-tokens", str(self._settings.sglang_max_prefill_tokens),
            "--schedule-policy", self._settings.sglang_schedule_policy,
            "--schedule-conservativeness", str(self._settings.sglang_schedule_conservativeness),
            "--cuda-graph-max-bs-decode", str(self._settings.sglang_cuda_graph_max_batch_size),
        ]
        if self._settings.sglang_cuda_graph_batch_sizes:
            # Verified in the v0.5.19 source (server_args.py, memory_hook.py):
            # an explicit decode list wins and its max becomes the ceiling.
            command += ["--cuda-graph-bs-decode", *(str(size) for size in self._settings.sglang_cuda_graph_batch_sizes)]
        if self._settings.sglang_enable_metrics:
            command.append("--enable-metrics")
        if self._settings.sglang_enable_cache_report:
            # Adds ``usage.prompt_tokens_details.cached_tokens`` only (plan 2026-11-24, Part 6).
            command.append("--enable-cache-report")
        if self._settings.sglang_enable_custom_logit_processor:
            # Only the server-injected decoding guard uses it (http_server.py).
            command.append("--enable-custom-logit-processor")
        return command

    async def start(self) -> QueryRuntimeReadiness:
        if self._process is not None:
            return self.readiness()
        mark("runtime_start_begin")
        self._validate_mounted_models()
        contract = _load_contract(self._paths.contract_manifest)
        self._verify_mounted_revisions(contract)
        self._settings.validate_loaded_embedding_contract(contract)
        mark("mounted_models_validated")
        self._started_at = time.monotonic()
        preload: asyncio.Future[object] | None = None
        try:
            self._vision_overlay = tempfile.TemporaryDirectory(prefix="medmo-serving-")
            prepare_vision_overlay(self._paths.medmo_model, Path(self._vision_overlay.name))
            mark("vision_overlay_ready")
            self._process = self._popen(
                self.sglang_command(), start_new_session=True, env=sglang_child_environment(os.environ),
            )
            mark("sglang_spawned")
            if self._settings.query_models_preload == "parallel_cpu":
                # Host RAM only: nothing here touches CUDA before SGLang sizes
                # its KV pool; the GPU move happens on each model's first call.
                preload = asyncio.ensure_future(asyncio.to_thread(self._load_models_in_ram, contract))
            await asyncio.to_thread(_wait_for_health, self._process, self._port, self._settings.startup_timeout_seconds)
            mark("sglang_healthy")
            preloaded = await preload if preload is not None else None
            self.embedder, self.reranker, self.executor = await asyncio.to_thread(
                build_local_query_providers,
                embedding_model_path=str(self._paths.embedding_model),
                reranker_model_path=str(self._paths.reranker_model),
                embedding_contract=contract,
                settings=self._settings,
                preloaded_models=preloaded,
            )
            mark("query_providers_ready")
            self._measurements = await asyncio.to_thread(self._collect_measurements)
            self._settings.validate_runtime_measurements(self._measurements)
            mark("runtime_measurements_done")
        except BaseException:
            if preload is not None and not preload.done():
                # A failed start must not leave an unobserved loader error behind.
                preload.add_done_callback(lambda done: done.cancelled() or done.exception())
            await self.aclose()
            raise
        return self.readiness()

    def _load_models_in_ram(self, contract: LoadedEmbeddingContract) -> object:
        models = load_flag_embedding_models(
            embedding_model_path=str(self._paths.embedding_model),
            reranker_model_path=str(self._paths.reranker_model),
            embedding_contract=contract,
            settings=self._settings,
        )
        mark("query_models_loaded")
        return models

    async def smoke_local_models(self) -> None:
        """Run permitted synthetic embed/rerank checks; never calls MedMo."""

        if self.embedder is None or self.reranker is None:
            raise RuntimeError("query runtime is not ready")
        await self.embedder.embed_queries(("query runtime readiness",))
        await self.reranker.rerank("query runtime readiness", ("query runtime readiness",))

    def readiness(self) -> QueryRuntimeReadiness:
        return QueryRuntimeReadiness(
            status="ready" if self._process is not None and self._process.poll() is None else "unavailable",
            queue_depth=self._local_queue_depth(),
            configured_max_inputs=self._settings.max_inputs,
            configured_sglang_running_requests=self._settings.sglang_max_running_requests,
            kv_pool_tokens=self._measurements.kv_pool_tokens,
            kv_bytes_per_token=self._measurements.kv_bytes_per_token,
            gpu_free_bytes_after_load=self._measurements.gpu_free_bytes_after_load,
            resolved_kv_cache_dtype=self._measurements.resolved_kv_cache_dtype,
            cold_start_seconds=self._measurements.cold_start_seconds,
        )

    def _local_queue_depth(self) -> int:
        try:
            return self.executor.occupancy().waiting if self.executor is not None else 0
        except Exception:  # noqa: BLE001 - readiness must never fail on a metric
            return 0

    def observability_snapshot(self) -> QueryRuntimeObservability:
        """Return state for ``/metrics`` without I/O, locks, or model calls."""

        def _occupancy() -> GpuExecutorOccupancy | None:
            try:
                return self.executor.occupancy() if self.executor is not None else None
            except Exception:  # noqa: BLE001 - observability is total
                return None

        def _module(provider: object) -> object | None:
            accessor = getattr(provider, "resident_module", None)
            try:
                return accessor() if callable(accessor) else None
            except Exception:  # noqa: BLE001 - observability is total
                return None

        return QueryRuntimeObservability(
            ready=self._process is not None and self._process.poll() is None,
            kv=self._kv_observation,
            sglang_startup=self._sglang_startup,
            occupancy=_occupancy(),
            embedding_module=_module(self.embedder),
            reranker_module=_module(self.reranker),
        )

    def gpu_memory_attribution(self) -> GpuMemoryAttribution:
        """Blocking nvidia-smi probe; callers run it off the event loop."""

        device = _gpu_device_memory_bytes()
        apps = _gpu_compute_apps()
        process = self._process
        by_owner = None if apps is None else attribute_gpu_processes(
            apps,
            sglang_session_id=process.pid if process is not None else None,
            wrapper_pid=os.getpid(),
            getsid=os.getsid,
        )
        return GpuMemoryAttribution(
            device_used_bytes=device[0] if device else None,
            device_total_bytes=device[1] if device else None,
            processes_listed=bool(apps),
            by_owner=by_owner if apps else None,
        )

    async def aclose(self) -> None:
        try:
            if self.embedder is not None:
                await self.embedder.aclose()
            if self.reranker is not None:
                await self.reranker.aclose()
        finally:
            try:
                if self.executor is not None:
                    await self.executor.aclose()
            finally:
                process, self._process = self._process, None
                if process is not None:
                    await asyncio.to_thread(_stop_process, process)
                if self._vision_overlay is not None:
                    self._vision_overlay.cleanup()
                    self._vision_overlay = None

    def _validate_mounted_models(self) -> None:
        problem = prepared_model_problem(self._paths.medmo_model, load_medmo_model_contract())
        if problem is not None:
            raise RuntimeError(f"mounted MedMo checkpoint is not the contracted model: {problem}")
        config = _read_json(self._paths.medmo_model / "config.json")
        if config.get("quantization_config", {}).get("quant_method") != "compressed-tensors":
            raise RuntimeError("mounted MedMo checkpoint is not the expected compressed-tensors format")
        for path in (self._paths.embedding_model, self._paths.reranker_model):
            if not path.is_dir():
                raise RuntimeError("required read-only query model directory is unavailable")
        embedding_config = _read_json(self._paths.embedding_model / "config.json")
        maximum = embedding_config.get("max_position_embeddings")
        if (
            not isinstance(maximum, int)
            or isinstance(maximum, bool)
            or maximum < self._settings.index_embedding_max_length
        ):
            raise RuntimeError("mounted BGE config does not support the active index token limit")

    def _verify_mounted_revisions(self, contract: LoadedEmbeddingContract) -> None:
        manifest_bytes = self._paths.contract_manifest.read_bytes()
        self._contract_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        if self._contract_sha256 != self._settings.model_contract_sha256:
            raise RuntimeError("packaged model contract does not match the server-owned contract digest")
        if _metadata_revision(self._paths.embedding_metadata) != contract.revision:
            raise RuntimeError("mounted BGE revision does not match the immutable query contract")
        reranker = _read_json(self._paths.contract_manifest).get("reranker")
        revision = reranker.get("revision") if isinstance(reranker, dict) else None
        if not isinstance(revision, str) or _metadata_revision(self._paths.reranker_metadata) != revision:
            raise RuntimeError("mounted reranker revision does not match the immutable query contract")
        self.reranker_revision = revision

    def _collect_measurements(self) -> QueryRuntimeMeasurements:
        info = _read_server_info(self._port)
        gpu_free = _gpu_free_bytes()
        reported_kv_dtype = _as_string(info.get("kv_cache_dtype"))
        # ``auto`` is the launch request, not evidence of SGLang's resolved
        # storage dtype. Keep that configured value in settings and only expose
        # an observed dtype when server_info reports a concrete value.
        resolved_kv_dtype = None if reported_kv_dtype in {None, "", "auto"} else reported_kv_dtype
        self._sglang_startup, self._kv_observation = _observe_kv(self._paths.medmo_model, info, resolved_kv_dtype)
        return QueryRuntimeMeasurements(
            kv_pool_tokens=_as_nonnegative_int(info.get("max_total_num_tokens")),
            kv_bytes_per_token=self._kv_observation.kv_bytes_per_token,
            observed_peak_context_tokens=None,
            gpu_free_bytes_after_load=gpu_free,
            cold_start_seconds=(time.monotonic() - self._started_at) if self._started_at is not None else None,
            resolved_kv_cache_dtype=resolved_kv_dtype,
        )


def _observe_kv(
    medmo_model: Path, info: dict[str, object], resolved_kv_dtype: str | None,
) -> tuple[SglangStartupReport, KvObservation]:
    """Total: any failure yields an unresolved observation, never an exception into ``start()``."""

    try:
        startup = sglang_startup_report(info)
        try:
            config = json.loads((medmo_model / "config.json").read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            config = None
        observation = resolve_kv_observation(
            architecture=kv_architecture_from_model_config(config),
            reported_dtype=resolved_kv_dtype,
            startup=startup,
        )
        return startup, observation
    except Exception:  # noqa: BLE001 - an observer must never fail start()
        return SglangStartupReport(), KvObservation()


def _load_contract(path: Path) -> LoadedEmbeddingContract:
    data = _read_json(path).get("embedding")
    if not isinstance(data, dict):
        raise RuntimeError("query model contract has no embedding record")
    try:
        return LoadedEmbeddingContract(
            repository=str(data["repository"]), revision=str(data["revision"]),
            dimensions=int(data["dimensions"]), max_length=int(data["max_length"]),
            l2_normalized=bool(data["l2_normalized"]),
        )
    except (KeyError, TypeError, ValueError) as error:
        raise RuntimeError("query model contract is invalid") from error


def _read_json(path: Path) -> dict[str, object]:
    try:
        result = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("required read-only model metadata is unavailable") from error
    if not isinstance(result, dict):
        raise RuntimeError("model metadata must be an object")
    return result


def _metadata_revision(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError) as error:
        raise RuntimeError("mounted model revision metadata is unavailable") from error
    if len(value) != 40 or any(character not in "0123456789abcdef" for character in value):
        raise RuntimeError("mounted model revision metadata is invalid")
    return value


def _wait_for_health(process: subprocess.Popen[bytes], port: int, timeout: int) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError("SGLang exited during query-runtime startup")
        try:
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise TimeoutError("SGLang did not become healthy before the configured startup timeout")


def _read_server_info(port: int) -> dict[str, object]:
    try:
        with urlopen(f"http://127.0.0.1:{port}/server_info", timeout=2) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _gpu_free_bytes() -> int | None:
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"], text=True, timeout=5,
        )
        value = int(output.splitlines()[0].strip())
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    return value * 1024 * 1024


def _gpu_device_memory_bytes() -> tuple[int, int] | None:
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"],
            text=True, timeout=5,
        )
        used, total = (int(part.strip()) for part in output.splitlines()[0].split(","))
    except (OSError, subprocess.SubprocessError, ValueError, IndexError):
        return None
    return used * 1024 * 1024, total * 1024 * 1024


def _gpu_compute_apps() -> tuple[tuple[int, int], ...] | None:
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return parse_compute_apps(output)


def _as_nonnegative_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _as_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _stop_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)
