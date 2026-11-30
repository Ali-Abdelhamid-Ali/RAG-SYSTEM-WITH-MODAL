"""Additive Modal packaging for one bounded L4 query-runtime diagnostic.

The diagnostic does not expose a public query endpoint, create a collection, or
issue a generation.  It starts the local SGLang child, co-loads BGE/reranker,
and performs the permitted synthetic embed/rerank readiness checks.
"""

from __future__ import annotations

from pathlib import Path
import subprocess
import json
import time

import modal

from . import scale_control
from .config import QueryPathSettings
from .runtime import QueryModelPaths, QueryRuntime, default_query_model_paths
from ..shared.server_process import stop_server_process, wait_for_server


APP_NAME = "rag-query-path-inference"
INTERNAL_SGLANG_PORT = 8000
HTTP_PORT = 8080
app = modal.App(APP_NAME)
diagnostic_app = modal.App(f"{APP_NAME}-diagnostic")
image = modal.Image.from_dockerfile(Path(__file__).with_name("Dockerfile"))
medmo_volume = modal.Volume.from_name("medmo-model")
rag_models_volume = modal.Volume.from_name("rag-models")
_settings = QueryPathSettings.from_env()
# prepare2 reads the literal APP_NAME.  A capacity experiment (plan 2026-11-24,
# Part 6) deploys this module with ``modal deploy --name`` and sets
# RAG_QUERY_MODAL_APP_NAME to match, so the lookups below find its own server.
DEPLOYED_APP_NAME = _settings.modal_app_name


def settings_environment(settings: QueryPathSettings) -> dict[str, str]:
    """Forward only declared, non-secret query settings into the new container."""

    return {f"RAG_QUERY_{key.upper()}": _env_value(value)
            for key, value in settings.model_dump().items() if value is not None}


def _env_value(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (tuple, list)):
        return ",".join(str(item) for item in value)  # read back by the field's comma parser
    return str(value)


def diagnostic_options(settings: QueryPathSettings) -> dict[str, object]:
    """Modal options for the single bounded startup diagnostic."""

    return {
        "image": image,
        "gpu": settings.modal_gpu,
        # Startup happens inside this diagnostic function, so its lifecycle
        # budget must include both the configured startup and request budgets.
        "timeout": settings.startup_timeout_seconds + settings.request_timeout_seconds,
        # Diagnostics are an explicit one-off action.  They must never reserve
        # a second warm L4 alongside the serving server.
        "min_containers": 0,
        "max_containers": 1,
        "buffer_containers": 0,
        "scaledown_window": settings.scaledown_window_seconds,
        "volumes": {"/weights/medmo": medmo_volume, "/weights/rag": rag_models_volume},
        "env": settings_environment(settings),
    }


def server_options(settings: QueryPathSettings) -> dict[str, object]:
    """Serve one authenticated, one-worker L4 container at the approved bounds."""

    # Validate environment overrides before Modal registers this serving app.
    # Generic settings remain reusable; this accepted deployment profile does not.
    #
    # The original pin required the whole tuple (1, 1, 0).  Two different
    # strengths of claim were folded into that one check, and they are kept
    # apart here:
    #
    # * ``max=1`` and ``buffer=0`` are a real invariant.  One L4 holds SGLang
    #   plus a co-resident BGE-M3 and reranker inside a single Uvicorn worker;
    #   ``uvicorn_workers`` and ``sglang_tensor_parallel_size`` are separately
    #   validated to exactly one, and the one-off diagnostic app is pinned to
    #   ``min_containers=0`` precisely so it can never reserve a second warm L4
    #   beside this server.  A ceiling above one replica, or any buffer
    #   replica, breaks that and is refused unconditionally.
    # * ``min=1`` is a deliberate *serving* choice, not an invariant.  It buys a
    #   student a warm model instead of a cold SGLang load, and the README gates
    #   changing it on "a cost and saturation review".  Its price is continuous:
    #   while this app is deployed it holds a warm GPU and bills with zero
    #   application calls.  Cold-start duration on this stack is still
    #   unmeasured -- see ``QueryPathSettings.runtime_measurement_requirements``
    #   -- so the floor is never traded away silently.  A non-serving phase opts
    #   out by setting ``RAG_QUERY_ALLOW_SCALE_TO_ZERO=true`` together with
    #   ``RAG_QUERY_MIN_CONTAINERS=0``; the gate and the floor must agree, so a
    #   half-applied opt-out cannot leave a warm container billing while the
    #   operator believes it was released.  ``docs/modal-warm-floor-tradeoff.md``
    #   records the latency the opt-out costs.
    # Plan 2026-11-10: the one-replica pin is lifted for the 3500 burst.  Each
    # container is a whole GPU with its own co-resident models, so replicas do
    # not share memory; the ceiling bounds the cost.  A buffer replica would
    # bill on every single question, so it stays refused; extra containers
    # come only from a runtime ``update_autoscaler`` driven by the backlog.
    if settings.buffer_containers != 0:
        raise ValueError("approved serving pool requires buffer=0")
    if not 1 <= settings.max_containers <= settings.max_containers_ceiling:
        raise ValueError("approved serving pool requires 1 <= max <= max_containers_ceiling")
    if settings.allow_scale_to_zero:
        if settings.min_containers != 0:
            raise ValueError(
                "approved serving pool requires min=0 when allow_scale_to_zero is enabled"
            )
    elif settings.min_containers != 1:
        raise ValueError(
            "approved serving pool requires min=1, max=1, buffer=0 unless "
            "allow_scale_to_zero is explicitly enabled"
        )

    return {
        "image": image,
        "gpu": settings.modal_gpu,
        "port": HTTP_PORT,
        "min_containers": settings.min_containers,
        "max_containers": settings.max_containers,
        "buffer_containers": settings.buffer_containers,
        "target_concurrency": settings.target_inputs,
        "scaledown_window": settings.scaledown_window_seconds,
        "startup_timeout": settings.startup_timeout_seconds,
        "volumes": {"/weights/medmo": medmo_volume, "/weights/rag": rag_models_volume},
        "env": settings_environment(settings),
        "unauthenticated": False,
    }


def model_paths() -> QueryModelPaths:
    return default_query_model_paths()


image = image.add_local_file(
    Path(__file__).with_name("model_contract.json"),
    "/root/scr/gpu_modal/query_path_inference/model_contract.json",
    copy=True,
).add_local_file(
    Path(__file__).with_name("medmo_model.json"),
    "/root/scr/gpu_modal/query_path_inference/medmo_model.json",
    copy=True,
).add_local_python_source("scr")


@diagnostic_app.function(**diagnostic_options(_settings))
@modal.concurrent(max_inputs=_settings.max_inputs, target_inputs=_settings.target_inputs)
async def run_coload_diagnostic() -> dict[str, object]:
    """One permitted L4 startup + synthetic BGE/reranker readiness attempt."""

    settings = QueryPathSettings.from_env()
    runtime = QueryRuntime(settings=settings, paths=model_paths(), port=INTERNAL_SGLANG_PORT)
    try:
        readiness = await runtime.start()
        await runtime.smoke_local_models()
        return {
            "status": readiness.status,
            "queue_depth": readiness.queue_depth,
            "configured_max_inputs": readiness.configured_max_inputs,
            "configured_sglang_running_requests": readiness.configured_sglang_running_requests,
            "kv_pool_tokens": readiness.kv_pool_tokens,
            "kv_bytes_per_token": readiness.kv_bytes_per_token,
            "gpu_free_bytes_after_load": readiness.gpu_free_bytes_after_load,
            "resolved_kv_cache_dtype": readiness.resolved_kv_cache_dtype,
            "cold_start_seconds": readiness.cold_start_seconds,
            "synthetic_embed_rerank": "passed",
        }
    finally:
        await runtime.aclose()


@app.server(**server_options(_settings))
class QueryPathServer:
    """Modal supervisor for the one-worker FastAPI process and its SGLang child."""

    @modal.enter()
    def start(self) -> None:
        deadline = time.monotonic() + _settings.startup_timeout_seconds
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("query startup deadline elapsed")
        self.process = subprocess.Popen(
            ["python", "-m", "scr.gpu_modal.query_path_inference.http_server"],
            start_new_session=True,
        )
        try:
            wait_for_server(
                self.process,
                HTTP_PORT,
                remaining,
                engine="co-resident query service",
            )
        except BaseException:
            stop_server_process(self.process)
            raise

    @modal.exit()
    def stop(self) -> None:
        stop_server_process(getattr(self, "process", None))


# --- Backlog-driven scale-out (plan 2026-11-10, phase 3.2) -------------------
# A small CPU function, not the GPU server: it must answer while the GPU app is
# at zero.  The gateway calls it with the app's proxy token; it sets the GPU
# server's runtime floor with ``update_autoscaler`` and records an expiry that
# the guard below enforces, so a lost release never leaves GPUs billing.  The
# guard reconciles periodically, including after a partial failure.
SCALE_FUNCTION = "gpu_scale"
SCALE_STORE = "rag-gpu-scale"
# The serving image already carries FastAPI and this package, so the control
# function adds no dependency manifest of its own (dependency floors stay in
# one place); it runs on CPU, never on a GPU.
_scale_image = image
_scale_env = {"RAG_QUERY_MAX_CONTAINERS_CEILING": str(_settings.max_containers_ceiling),
              "RAG_QUERY_MODAL_APP_NAME": DEPLOYED_APP_NAME}


# One actor per deployed app serializes both API writes and the scheduled
# expiry/reconciliation operation. The durable Dict holds the desired lease;
# a failed autoscaler call is retried by the next scheduled reconciliation.
@app.cls(image=_scale_image, cpu=0.25, memory=256, timeout=30, max_containers=1, env=_scale_env,
         scaledown_window=_settings.scale_control_scaledown_seconds)
@modal.concurrent(max_inputs=1)
class ScaleController:
    @modal.method()
    def apply(self, wanted: int, ttl: int) -> dict:
        server = modal.Server.from_name(DEPLOYED_APP_NAME, "QueryPathServer")
        store = modal.Dict.from_name(f"{SCALE_STORE}-{DEPLOYED_APP_NAME}", create_if_missing=True)
        return scale_control.apply_scale(wanted, ttl, server=server, store=store).as_dict()

    @modal.method()
    def reconcile(self) -> None:
        server = modal.Server.from_name(DEPLOYED_APP_NAME, "QueryPathServer")
        store = modal.Dict.from_name(f"{SCALE_STORE}-{DEPLOYED_APP_NAME}", create_if_missing=True)
        scale_control.reconcile_scale(server=server, store=store)


@app.function(image=_scale_image, cpu=0.25, memory=256, timeout=30, max_containers=2, env=_scale_env,
              scaledown_window=_settings.scale_control_scaledown_seconds)
@modal.fastapi_endpoint(method="POST", requires_proxy_auth=True)
def gpu_scale(body: dict) -> dict:
    """Set the query server's runtime floor through its serialized controller."""
    import os
    from fastapi import HTTPException

    try:
        wanted, ttl = scale_control.parse_scale_request(
            body, ceiling=int(os.environ["RAG_QUERY_MAX_CONTAINERS_CEILING"]),
        )
    except scale_control.ScaleRequestError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    decision = ScaleController().apply.remote(wanted, ttl)
    print(json.dumps({"event": "gpu_scale", "min_containers": wanted, "ttl_seconds": ttl}), flush=True)
    return decision


@app.function(image=_scale_image, cpu=0.125, memory=128, timeout=30,
              schedule=modal.Period(seconds=_settings.scale_reconcile_seconds), env=_scale_env,
              scaledown_window=_settings.scale_control_scaledown_seconds)
def gpu_scale_guard() -> None:
    """Reconcile even after a failed or interrupted request."""
    ScaleController().reconcile.remote()
