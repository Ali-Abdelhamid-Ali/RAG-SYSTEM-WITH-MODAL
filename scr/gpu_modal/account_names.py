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
INTENTIONALLY_NOT_RECREATED = {
    "bge-m3-embedding-inference": (
        "user decision 2026-10-11: one app serves every model; dense /v1/embeddings is served by "
        "rag-query-path-inference (query_path_inference/http_server.py) from source/bge-m3 (runtime.py:57)"
    ),
    "bge-m3-hybrid-inference": (
        "user decision 2026-10-11 (one app, one L4): /v1/hybrid/embeddings is served by rag-query-path-inference "
        "from the same BGE-M3 object it uses for /v1/embeddings (providers.py:90, one encode returns dense and "
        "sparse); its container-start self-check (http_server.py _run_startup_hybrid_self_check) enables the "
        "route with no manual call, so a second L4 and a second copy of the same weights are not needed"
    ),
    "bge-reranker-v2-m3-inference": (
        "no extra model: /v1/rerank is served by rag-query-path-inference (query_path_inference/http_server.py:460) "
        "from the same folder source/bge-reranker-v2-m3 at the same pinned revision (runtime.py:58, model_contract.json)"
    ),
}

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
#: The gateway's credential for the proxy-authenticated Servers (gateway/config.py:247; app.py:178).
PROXY_TOKEN_VARIABLE = "MODAL_PROXY_TOKEN"
#: A label for the proxy token prepare2 creates.  Not an account name.
PROXY_TOKEN_LABEL = "rag-gateway-prepare2"

#: Declared next to a serving app, run only as one-off ``modal run`` jobs.
AUXILIARY_APPS = ("rag-query-path-inference-diagnostic",)

#: The old per-model preparation apps; prepare2 replaces them.
PREPARATION_APPS = (
    "bge-m3-preparation",
    "bge-m3-hybrid-preparation",
    "bge-reranker-v2-m3-preparation",
    "medmo-8b-fp8-preparation",
)

#: Known only to the runtime-cost tool; its code was removed.  Never recreated.
RETIRED_APPS = ("medmo-8b-fp8-inference",)

VOLUMES = ("medmo-model", "rag-models")

#: No ``modal.Secret`` is referenced anywhere in scr/, tools/ or infrastructure/.
SECRETS: tuple[str, ...] = ()

#: Folders inside each Volume, relative to the Volume root, that a deployed app reads.
VOLUME_FOLDERS = {
    "medmo-model": ("MedMO-8B-FP8",),
    "rag-models": (
        "source/bge-m3",  # rag-query-path-inference: /v1/embeddings and /v1/hybrid/embeddings
        "source/bge-reranker-v2-m3",  # rag-query-path-inference: /v1/rerank
    ),
}

#: Files that must exist (exact names) inside a folder.  ``None`` = not known
#: without contacting Hugging Face.
VOLUME_FILES: dict[tuple[str, str], tuple[str, ...] | None] = {
    ("medmo-model", "MedMO-8B-FP8"): (
        "README.md",
        "added_tokens.json",
        "chat_template.jinja",
        "config.json",
        "generation_config.json",
        "merges.txt",
        "model-00001-of-00003.safetensors",
        "model-00002-of-00003.safetensors",
        "model-00003-of-00003.safetensors",
        "model.safetensors.index.json",
        "preprocessor_config.json",
        "recipe.yaml",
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
    "rag-models": {
        "source/bge-m3-hybrid-5617a9f61b028005": (
            "duplicate of source/bge-m3 (same BAAI/bge-m3 revision 5617a9f61b028005a4858fdac845db406aefb181, about "
            "2.1 GiB); read only by bge-m3-hybrid-inference, which is not deployed (see INTENTIONALLY_NOT_RECREATED)"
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
    "bge-m3-embedding-inference": "scr/gpu_modal/bge_m3_embedding_inference/modal_app.py:15",
    "bge-m3-hybrid-inference": "scr/gpu_modal/bge_m3_hybrid_inference/modal_app.py:16",
    "bge-reranker-v2-m3-inference": "scr/gpu_modal/bge_reranker_v2_m3_inference/modal_app.py:16",
    "bge-m3-preparation": "scr/gpu_modal/bge_m3_embedding_inference/prepare.py:8",
    "bge-m3-hybrid-preparation": "scr/gpu_modal/bge_m3_hybrid_inference/prepare.py:11",
    "bge-reranker-v2-m3-preparation": "scr/gpu_modal/bge_reranker_v2_m3_inference/prepare.py:9",
    "medmo-8b-fp8-preparation": "scr/gpu_modal/medmo_8b_fp8_inference/prepare.py:10",
    "medmo-8b-fp8-inference": "tools/check_modal_runtime_cost.py:101",
    "medmo-model": "scr/gpu_modal/query_path_inference/deployment.py:29",
    "rag-models": "scr/gpu_modal/query_path_inference/deployment.py:30",
    "MedMO-8B-FP8": "scr/gpu_modal/query_path_inference/runtime.py:56",
    "source/bge-m3": "scr/gpu_modal/query_path_inference/runtime.py:54,57",
    "source/bge-m3-hybrid-5617a9f61b028005": "scr/gpu_modal/bge_m3_hybrid_inference/modal_app.py:14",
    "source/bge-reranker-v2-m3": "scr/gpu_modal/query_path_inference/runtime.py:54,58",
    "MedMO-8B-FP8 files": "scr/gpu_modal/query_path_inference/medmo_content_manifest.json expected_files",
    "MEDMO_SERVER_URL": "scr/gpu_modal/gateway/config.py:248",
    "BGE_SERVER_URL": "scr/gpu_modal/gateway/config.py:249",
    "RERANKER_SERVER_URL": "scr/gpu_modal/gateway/config.py:250",
    "HYBRID_BGE_SERVER_URL": "scr/gpu_modal/gateway/config.py:252",
    "MODAL_PROXY_TOKEN": "scr/gpu_modal/gateway/config.py:247",
}
