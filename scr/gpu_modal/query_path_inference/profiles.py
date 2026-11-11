"""The tracked deploy profiles of the query-path GPU app (plan 2026-11-08, phase 5A).

Before this, the production GPU class lived only on the deploy command line
(``RAG_QUERY_MODAL_GPU=L40S``); a deploy that forgot it fell back to the code
default L4, the GPU that ran out of capacity on 2026-11-01.  A profile names
``QueryPathSettings`` fields and their deploy values; ``prepare2`` applies one
(``--profile``, default ``production``) and refuses a conflicting value given
in the environment instead of silently overriding it.  A measured change to
a serving setting (KV dtype, memory fraction, the decoding guard) is made
here, in a reviewed commit.
"""
from __future__ import annotations

from typing import Mapping

from .config import QueryPathSettings

__all__ = ["DEFAULT_PROFILE", "PROFILES", "ProfileConflict", "apply_profile", "profile_environment"]

_ENV_PREFIX = "RAG_QUERY_"

PROFILES: Mapping[str, Mapping[str, str]] = {
    # The live deploy (owner, 2026-11-01): L40S; every other setting stays at
    # its code default until a replay measurement changes it here.
    "production": {"modal_gpu": "L40S"},
    # The capacity plan (owner, 2026-11-09): one container accepts 300
    # questions sent in the same second and answers them all, the last ones
    # after an orderly wait.  Deployed only to measure; promoted to
    # ``production`` once the 300 test passes (zero errors, no OOM).
    # Measured 2026-11-08: KV pool 165,882 bf16 tokens, a full question 3-5k
    # tokens, so about 40 answers decode at once and SGLang queues the rest;
    # 128 running requests lets short prompts (turn analysis) through beside
    # them.  Lanes take 300 embedding + 300 rerank requests at once (200
    # active slots + 400 queued).
    "capacity-300": {
        "modal_gpu": "L40S",
        "max_inputs": "320",
        "target_inputs": "300",
        "sglang_max_running_requests": "128",
        "sglang_cuda_graph_max_batch_size": "128",
        "sglang_schedule_policy": "lpm",
        "max_queue_depth": "400",
    },
    # The same with an FP8 KV cache (about twice the tokens).  Adopted only if
    # ``tools/dev/answer_replay.py`` shows no worse answers than bf16.
    "capacity-300-fp8kv": {
        "modal_gpu": "L40S",
        "max_inputs": "320",
        "target_inputs": "300",
        "sglang_max_running_requests": "128",
        "sglang_cuda_graph_max_batch_size": "128",
        "sglang_schedule_policy": "lpm",
        "max_queue_depth": "400",
        "sglang_kv_cache_dtype": "fp8_e5m2",
    },
    # The burst plan (owner, 2026-11-10): 3500 questions in the same second,
    # GPU asleep, all answered within 8 minutes of acceptance.  Up to four
    # L40S containers (static floor 0; the backlog raises it at run time with
    # ``update_autoscaler``).  ``target_inputs`` 96 lets Modal's own autoscaler
    # add a container once one holds about three batches of answers; both it
    # and the SGLang values are starting points the phase-5 run measures.
    "burst-3500": {
        "modal_gpu": "L40S",
        "max_containers": "4",
        "max_inputs": "320",
        # Plan 2026-11-11 wave 1B, measured on production (21ce86e, one L40S):
        # 6.8 / 10.3 / 11.8 / 12.35 questions/s at 24 / 48 / 72 / 96 at once,
        # the curve flattening at ~96 (lanes 60% busy, KV 12%, no SGLang queue).
        # A question holds one GPU input at a time, so Modal opens the next
        # container at 90% of that knee.
        "target_inputs": "86",
        "sglang_max_running_requests": "128",
        "sglang_cuda_graph_max_batch_size": "128",
        # Plan 2026-11-11 wave 1A.5: 11 graphs instead of 20 (measured: the
        # in-container start fell from ~170 s to ~98 s with 1A.6).
        "sglang_cuda_graph_batch_sizes": "1,2,4,8,16,24,32,48,64,96,128",
        # Wave 1A.1/1A.6, measured 2026-11-11: start-up parity "within"; rerank
        # lane 34% busy at 80 (was 75-81%); models ready 1.3 s after SGLang (was 25 s).
        "rerank_scorer": "direct",
        "query_models_preload": "parallel_cpu",
        "sglang_schedule_policy": "lpm",
        "max_queue_depth": "400",
    },
}
DEFAULT_PROFILE = "production"


class ProfileConflict(ValueError):
    """The environment sets a profile field to another value."""


def profile_environment(name: str) -> dict[str, str]:
    """The ``RAG_QUERY_*`` variables of a profile, validated against the settings model."""

    if name not in PROFILES:
        raise ValueError(f"unknown deploy profile: {name}")
    values = dict(PROFILES[name])
    unknown = sorted(set(values) - set(QueryPathSettings.model_fields))
    if unknown:
        raise ValueError(f"deploy profile {name} names unknown settings: {unknown}")
    environment = {f"{_ENV_PREFIX}{field.upper()}": value for field, value in values.items()}
    QueryPathSettings.from_env(environment)  # the profile itself must be a valid settings set
    return environment


def apply_profile(environ: Mapping[str, str], name: str) -> dict[str, str]:
    """``environ`` with the profile's values; a different explicit value is refused."""

    merged = dict(environ)
    for key, value in profile_environment(name).items():
        if key in merged and merged[key] != value:
            raise ProfileConflict(f"{key}={merged[key]} conflicts with deploy profile {name} ({value})")
        merged[key] = value
    return merged
