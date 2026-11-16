"""The names the serving code gives to Modal objects, as one table ``prepare2`` reproduces.

Generic by construction: nothing here names a Modal workspace, account, profile
or environment.  ``prepare2`` acts on whichever account the active Modal
credentials select (``modal token new`` / ``modal profile activate``), shows
that workspace name at run time, and stores it nowhere.

Every value below is read from the serving code (each row cites file:line).
Spelling is exact: case, dashes, underscores and slashes all matter.
``prepare2`` refuses to run while this table and the names it derives from the
serving code disagree; each disagreement is reported with both spellings and
the code's file:line, never silently resolved in either direction.

Pure data: importing this module imports nothing, so it is safe everywhere.
"""

from __future__ import annotations

#: Where these values came from.
TABLE_SOURCE = "serving code, read 2026-10-11"

#: Apps ``prepare2 run`` deploys, always with ``min_containers=0``.  The live one is first.
SERVING_APPS = ("rag-query-path-inference",)
LIVE_APP = "rag-query-path-inference"

#: Declared in the code but deliberately not deployed, with the reason.  Their
#: model folders are still prepared when (and only when) a deployed app reads them.
#: Empty since 2026-10-11: the three standalone serving apps (dense BGE-M3,
#: hybrid BGE-M3, BGE reranker) were deleted from the code, because
#: rag-query-path-inference serves all three routes (ENDPOINT_VARIABLES below).
#: prepare2 still compares this table with the code, so a serving app added
#: later and kept undeployed must be listed here.
INTENTIONALLY_NOT_RECREATED: dict[str, str] = {}

#: Gateway upstream variable -> the deployed app whose URL it receives.  The
#: gateway reads these names (gateway/config.py:247-252) and relays the route
#: below to ``<url><route>`` (gateway/app.py:1317,1450,1457,1470).
#:
#: All four point at the one app.  /v1/hybrid/embeddings answers once the
#: same-process hybrid self-check has passed; the serving process runs it
#: automatically at every container start, before uvicorn binds its port
#: (query_path_inference/http_server.py ``create_app`` lifespan), so a cold
#: scale-to-zero container serves hybrid on its first request.  A failed check
#: keeps hybrid at 503 and logs a fixed reason code.
ENDPOINT_VARIABLES = {
    "MEDMO_SERVER_URL": "rag-query-path-inference",
    "BGE_SERVER_URL": "rag-query-path-inference",
    "RERANKER_SERVER_URL": "rag-query-path-inference",
    "HYBRID_BGE_SERVER_URL": "rag-query-path-inference",
}
#: The route the gateway relays for each variable; the target app must serve it.
ENDPOINT_ROUTES = {
    "MEDMO_SERVER_URL": "/v1/chat/completions",
    "BGE_SERVER_URL": "/v1/embeddings",
    "RERANKER_SERVER_URL": "/v1/rerank",
    "HYBRID_BGE_SERVER_URL": "/v1/hybrid/embeddings",
}
#: Control endpoints (plan 2026-11-10, phase 3.2): gateway variable -> (app,
#: function).  ``GPU_SCALE_URL`` is the small CPU function that raises the
#: query server's runtime floor for a burst (``query_path_inference/
#: deployment.py`` ``gpu_scale``).  It is not a model route, so it is kept out
#: of ``ENDPOINT_VARIABLES`` and its route check.
CONTROL_ENDPOINT_VARIABLES = {
    "GPU_SCALE_URL": ("rag-query-path-inference", "gpu_scale"),
}
#: The gateway's credential for the proxy-authenticated Servers (gateway/config.py:247; app.py:178).
PROXY_TOKEN_VARIABLE = "MODAL_PROXY_TOKEN"
#: A label for the proxy token prepare2 creates.  Not an account name.
PROXY_TOKEN_LABEL = "rag-gateway-prepare2"

#: Declared next to a serving app, run only as one-off ``modal run`` jobs.
AUXILIARY_APPS = ("rag-query-path-inference-diagnostic",)

#: The old per-model preparation apps that prepare2 replaced.  Empty since
#: 2026-10-11, when their ``*/prepare.py`` files were deleted; prepare2 still
#: compares this table with any ``*/prepare.py`` the code declares.
PREPARATION_APPS: tuple[str, ...] = ()

#: Known only to the runtime-cost tool; its code was removed.  Never recreated.
RETIRED_APPS = ("medmo-8b-fp8-inference",)

VOLUMES = ("medmo-model", "rag-models")

#: No ``modal.Secret`` is referenced anywhere in scr/, tools/ or infrastructure/.
SECRETS: tuple[str, ...] = ()

#: Folders inside each Volume, relative to the Volume root, that a deployed app reads.
VOLUME_FOLDERS = {
    "medmo-model": ("MedMO-8B-Next-FP8",),
    "rag-models": (
        "source/bge-m3",  # rag-query-path-inference: /v1/embeddings and /v1/hybrid/embeddings
        "source/bge-reranker-v2-m3",  # rag-query-path-inference: /v1/rerank
    ),
}

#: Files that must exist (exact names) inside a folder.  ``None`` = not known
#: without contacting Hugging Face.
VOLUME_FILES: dict[tuple[str, str], tuple[str, ...] | None] = {
    # 2026-11-16: MBZUAI/MedMO-8B-Next quantized by prepare2 (medmo_model.json).
    # The weight file names depend on the quantizer's transformers version
    # (one ``model.safetensors`` on 2026-11-16, or shards plus an index), so
    # only the files every requantized folder has are listed; the weights are
    # checked by ``validate_model_artifacts``.
    ("medmo-model", "MedMO-8B-Next-FP8"): (
        "added_tokens.json",
        "chat_template.jinja",
        "config.json",
        "generation_config.json",
        "merges.txt",
        "preprocessor_config.json",
        "special_tokens_map.json",
        "tokenizer.json",
        "tokenizer_config.json",
        "video_preprocessor_config.json",
        "vocab.json",
    ),
    ("rag-models", "source/bge-m3"): None,
    ("rag-models", "source/bge-reranker-v2-m3"): None,
}

#: Repository paths no serving code reads; never downloaded.  ``onnx/`` is a
#: second, ONNX export of the same weights and ``imgs/`` holds README figures.
#: FlagEmbedding and transformers load the directory root only.
SNAPSHOT_IGNORE_PATTERNS = ("onnx/*", "imgs/*")

#: Paths an older account may hold that no deployed app reads, with the reason.
#: prepare2 lists them and never creates, downloads or deletes them.
UNSERVED_PATHS: dict[str, dict[str, str]] = {
    "medmo-model": {
        "MedMO-8B-FP8": (
            "prithivMLmods/MedMO-8B-FP8 (MedMO-8B), served until 2026-11-16; kept only to roll back by pointing "
            "medmo_model.json at it again (source mirror); no deployed app reads it"
        ),
        "models/MedMO-8B-Next": "the BF16 base prepare2 quantizes from; no deployed app reads it",
    },
    "rag-models": {
        "source/bge-m3-hybrid-5617a9f61b028005": (
            "duplicate of source/bge-m3 (same BAAI/bge-m3 revision 5617a9f61b028005a4858fdac845db406aefb181, about "
            "2.1 GiB); no deployed app reads it: rag-query-path-inference serves /v1/hybrid/embeddings from "
            "source/bge-m3 (runtime.py:57)"
        ),
    },
}

#: Names prepare2 itself introduces.
PREPARE2_APP = "rag-prepare2"
PREPARE2_MANIFEST_SUFFIX = ".prepare2.json"

#: file:line for every name above that the code declares.
CITATIONS = {
    "rag-query-path-inference": "scr/gpu_modal/query_path_inference/deployment.py:23,26",
    "rag-query-path-inference-diagnostic": "scr/gpu_modal/query_path_inference/deployment.py:27",
    "medmo-8b-fp8-inference": "tools/check_modal_runtime_cost.py:104",
    "medmo-model": "scr/gpu_modal/query_path_inference/deployment.py:30",
    "rag-models": "scr/gpu_modal/query_path_inference/deployment.py:30",
    "MedMO-8B-Next-FP8": "scr/gpu_modal/query_path_inference/medmo_model.json served_folder",
    "source/bge-m3": "scr/gpu_modal/query_path_inference/runtime.py:54,57",
    "source/bge-reranker-v2-m3": "scr/gpu_modal/query_path_inference/runtime.py:54,58",
    "MedMO-8B-Next-FP8 files": "scr/gpu_modal/account_names.py VOLUME_FILES (files every requantized folder has)",
    "MEDMO_SERVER_URL": "scr/gpu_modal/gateway/config.py:248",
    "BGE_SERVER_URL": "scr/gpu_modal/gateway/config.py:249",
    "RERANKER_SERVER_URL": "scr/gpu_modal/gateway/config.py:250",
    "HYBRID_BGE_SERVER_URL": "scr/gpu_modal/gateway/config.py:252",
    "MODAL_PROXY_TOKEN": "scr/gpu_modal/gateway/config.py:247",
}
