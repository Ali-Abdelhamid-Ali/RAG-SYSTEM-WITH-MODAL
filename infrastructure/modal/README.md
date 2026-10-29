# Modal HTTP inference

> **Moving to another Modal account.** Use the one-command flow in
> [`docs/modal-account-migration.md`](../../docs/modal-account-migration.md):
> `modal token new` (or `modal profile activate`), then
> `python -m scr.gpu_modal.prepare2 plan`, then
> `python -m scr.gpu_modal.prepare2 run --yes`. It prepares the Volumes,
> deploys the one app `rag-query-path-inference` (MedMO, BGE-M3 dense+sparse
> and the reranker on one L4) with `min_containers=0` and a 300-second idle
> scale-down, and writes the endpoint URLs and the proxy token to two
> gitignored, mode-0600 files the gateway loads after `.gateway.runtime.env`.
> The per-model `*/prepare.py` jobs it replaced were deleted on 2026-10-11.

> **Which generation app is live.** The deployed generation service is
> **`rag-query-path-inference`** (`scr/gpu_modal/query_path_inference/`), a
> co-resident app that runs MedMO through SGLang alongside local BGE-M3 and
> BGE-reranker instances in one replica. The separate
> **`medmo-8b-fp8-inference`** app it replaced was **retired and its code
> removed on 2026-10-06** (its weight-preparation step followed on 2026-10-11,
> replaced by `prepare2`); its serving profile, including the old `MEDMO_*` deployment table, is recorded in
> `docs/modal-retired-gpu-profiles.md`. The live app's own settings are in
> `scr/gpu_modal/query_path_inference/README.md`, and its prompt-budget
> consequences in `scr/prompt_budget.py`.
>
> How this was established, so it can be re-checked rather than trusted:
> `.cache/query-path-restricted/query-runtime-handoff.json` records
> `rag-query-path-inference`'s deploy command with `app_state: ready`; the
> readiness path the activated gateway is configured to poll
> (`GATEWAY_MEDMO_READINESS_PATH: /readyz` in
> `infrastructure/raven_isolated/query.gateway.activate.compose.yml`) is
> implemented only by `query_path_inference/http_server.py`, while the MedMO
> app runs bare SGLang and exposes only `/health`; and the served model name
> differs (`rag-query-medmo` versus `medmo-8b-fp8`).

This project deploys one authenticated Modal HTTP Server, `rag-query-path-inference`,
that serves every model from one replica. MedMO uses SGLang 0.5.19 on CUDA 12.9;
BGE-M3 and BGE-reranker-v2-m3 run in-process through their native FlagEmbedding
runtimes so their embedding and ranking behaviour is unchanged. The Server has
validated capacity settings, a local readiness check before a replica accepts
traffic, and graceful process-group shutdown. The API
reaches models only over HTTP through the gateway (`MODEL_GATEWAY_URL`); the
legacy `*_TRANSPORT=rpc` fallback and its Modal RPC providers have been removed.

## The live generation window: 8192 tokens

`rag-query-path-inference` launches SGLang with `--context-length` taken from
`sglang_context_length`, whose default is `8192`
(`scr/gpu_modal/query_path_inference/config.py`), and no compose file, env file
or deploy script in this repository sets its only override name
`RAG_QUERY_SGLANG_CONTEXT_LENGTH`. So **8192** is the serving window: prompt
plus generated tokens combined.

State the strength of that claim accurately. 8192 is the *proven and smallest
credible* value, derived from the default plus the absence of any override in
the tree — it is **not** cryptographically pinned. The byte-exact confirmation
would be recomputing `settings_sha256` in the handoff receipt, which needs the
live private env files and was not done here. A smaller window is therefore
conceivable only via an override that does not exist in this repository; a
larger one cannot be assumed at all.

Raising the window requires, in this order: a deployed-config receipt showing a
larger launched `--context-length`, the serving-side change itself, and only
then any backend prompt-budget increase. Never raise a budget above a window
that can be proven. Note also that the `8192` appearing in
`query_path_inference/model_contract.json` is BGE-M3's *embedding* length — a
numeric coincidence with this context window, not the same quantity.

Install `scr/requirements.txt` in the deployment environment, from the
repository root (`python -m pip install -r scr/requirements.txt`): it includes
`requirements-api.txt` so the deployment client resolves exactly the pin set
the reviewed API image ships, and adds only the Modal SDK on top. Run it on
**CPython 3.12**, the single target for CI, the images and the local `.venv`
(`scr/pyproject.toml` records that contract). Modal Servers
require **Modal SDK 1.5.1 or newer**. This repository bounds it below 2.0.
The GPU runtimes — `torch`, `FlagEmbedding` and `huggingface_hub` — are
deliberately absent from that file. They are imported only inside remote
container functions and the GPU service image, which install them:
`huggingface_hub` (plus `torch`, `transformers`, `llmcompressor` and
`accelerate` for quantization) through the inline `modal.Image` specs in
`scr/gpu_modal/prepare2_modal.py`, from `DOWNLOAD_PACKAGES` and
`QUANTIZE_PACKAGES` in `scr/gpu_modal/prepare2.py`; `FlagEmbedding` through
`scr/gpu_modal/query_path_inference/Dockerfile`, whose SGLang base image
already carries `torch`. Nothing installs `torchao` any more, and
`qwen_vl_utils` has no importer: it survives only as the `local-gpu-legacy`
extra in `scr/pyproject.toml`, for reference. Local tests and importing the
deployment module do not start GPU containers.
The preparation and deployment command below contacts Modal and can incur costs;
run it only when ready to perform the GPU smoke test.

The `medmo-model` Volume must contain `MedMO-8B-FP8/config.json` and the
complete checkpoint, and the `rag-models` Volume the pinned BGE-M3 and
reranker snapshots. The serving app does not create empty model volumes or
download missing weights automatically. Startup checks every shard listed in a
weight index and rejects missing or empty files. This verifies completeness, not
checkpoint correctness or compatibility. `prepare2` fills both Volumes at pinned
revisions and then deploys the app, in one command (`plan` first; it contacts
nothing):

```bash
python -m scr.gpu_modal.prepare2 plan
python -m scr.gpu_modal.prepare2 run --yes
```

The live `rag-query-path-inference` app mounts `medmo-model` at `/weights/medmo`
(so it reads `/weights/medmo/MedMO-8B-FP8`) and `rag-models` for its
co-resident BGE weights. It validates the pinned BGE and reranker revisions and
the SHA-256 of its `model_contract.json` at startup.

Deploy only through `prepare2`. It passes the scale-to-zero overrides
(`min_containers=0`, a 300-second idle scale-down); a hand-run
`modal deploy -m scr.gpu_modal.query_path_inference.deployment` takes the code
defaults, which keep a warm L4 floor (`CLAUDE.md` §2.3).

The per-model preparation jobs, the separate BGE embedding, hybrid and reranker
serving apps and the standalone `medmo-8b-fp8-inference` app can no longer be
run from this repository: their code was removed (the MedMO app on 2026-10-06,
the rest on 2026-10-11). `tools/check_modal_runtime_cost.py` still warns if an
app with the retired MedMO description ever appears deployed on Modal.

The local deployment process reads `.env`; exported environment variables take
precedence. Deployment settings are explicitly forwarded to remote containers
without forwarding backend credentials. Model Volumes are mounted read-only.
The server checks HTTP `/health` and process exit during startup. On scale-down,
Modal lets requests drain for the configured grace period, then the exit hook
terminates SGLang and its worker process group, with a bounded forced-stop fallback.

Set credentials separately from serving resource settings. The Modal URLs and
the proxy token belong to the **gateway** only; the API, dispatcher and worker
receive `MODEL_GATEWAY_URL` instead (`docs/env-contract.md` §1):

```text
MEDMO_SERVER_URL=<the query Server base URL>                 # gateway
BGE_SERVER_URL=<the same query Server base URL>              # gateway
RERANKER_SERVER_URL=<the same query Server base URL>         # gateway
HYBRID_BGE_SERVER_URL=<the same query Server base URL>       # gateway; served after its startup self-check
MODAL_PROXY_TOKEN=<Modal workspace proxy token>              # gateway
```

`prepare2 run` writes all five for the active account
(`infrastructure/raven_isolated/.modal-endpoints.runtime.env`,
`.modal-proxy-token.runtime.env`); see `docs/modal-account-migration.md`.

`MEDMO_CACHE_SALT_SECRET`, which used to be listed here for the API, is no
longer read by any process, including the gateway and `scr/gpu_modal/**`
(`docs/env-contract.md` §7). Both chat generation and image-to-text indexing
use HTTP. Keep proxy credentials outside source control.

Resource defaults bound an MVP experiment; they are not measured production
capacity. Changing GPU type or context length requires measuring model
quality, memory and latency. The live `rag-query-path-inference` app reads its
own `RAG_QUERY_*` variables (`scr/gpu_modal/query_path_inference/config.py`).
The retired app's `MEDMO_GPU` … `MEDMO_ROUTING_REGION` deployment variables are
read by nothing now; their former defaults are recorded in
`docs/modal-retired-gpu-profiles.md`. (`MEDMO_CONTEXT_LENGTH` is a different
matter: the API's prompt budget still reads that name —
`scr/prompt_budget.py`.)

The separate BGE services' `BGE_SERVER_*` and `RERANKER_SERVER_*` capacity
fields left with those services on 2026-10-11 and are read by nothing now. The
co-resident BGE models are bounded by the live app's own `RAG_QUERY_*` settings
(`scr/gpu_modal/query_path_inference/config.py`); `BGE_MAX_LENGTH` is the API's
embedding-length ceiling (`scr/stores/embeddings/batching.py`).

Raise any replica cap only after measurements and budget review. A new replica
starts with an empty conversation prefix cache; adding GPUs can temporarily lower
the hit rate. Scale-to-zero destroys in-memory KV. The model Volume preserves
weights, not user KV tensors. Neither cached prefixes nor affinity are required
for correctness: each request must contain its full needed context.

No code under `scr/` sends a `Modal-Session-Id` header or a `cache_salt` field
today (a search for both names finds nothing, 2026-10-06), so SGLang cache
isolation by per-user salt is not in force. Modal may
reroute on scale changes, overload or replacement. There is no permanent
`user_id -> GPU` assignment and no separate GPU container pool per user. Unrelated
conversations from one user can use different replicas. Prefix reuse depends on
the actual common token prefix and available cache blocks; repeat user identity
alone does not create a cache hit. Request logs are disabled, and SGLang returns
include cached prompt token counts in its usage response.

With zero ready replicas, Modal Servers return HTTP 503 while a container starts.
The backend retries this status within `MEDMO_REQUEST_TIMEOUT_SECONDS`, with
separate connect, pool, write and read timeouts for HTTP operations. This retry
budget is not a hard wall-clock deadline for the entire response. Ambiguous
network or read timeouts are not retried. Its local
concurrency limit protects each API process; multiple API processes multiply that
limit. Modal's concurrency target and SGLang's running-request limit do not implement a
distributed admission queue. Add shared admission control if load tests show that
multiple backend workers overfill the serving queue.

Run the free local checks before a GPU experiment:

```bash
python3 -m unittest discover -s tests -p 'test_modal_server*.py' -v
```

The exact FP8 checkpoint, multimodal processor, image size, CUDA runtime and SGLang
combination still require a live GPU smoke test. First test one text request and
one synthetic image request. Verify the model name, response, usage and memory
before switching production traffic. The configured sequence cap is not a promise
that two worst-case image/context requests fit in memory. Backend text estimates
also cannot guarantee exact tokenizer/image token counts; over-length input must
fail clearly, without silent truncation.

SGLang starts with `--enable-multimodal` and uses the processor packaged with the
checkpoint. Verify OCR and medical-image detail quality with live image requests
before production: image resolution directly affects visual-token count, GPU work,
and batch capacity. See the [SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html)
and the [Qwen3-VL processor guide](https://github.com/QwenLM/Qwen3-VL#image-resolution-for-performance-boost).

For a useful load experiment, include fresh conversations, repeated stable
prefixes, different private users, long contexts, images, realistic output lengths,
and gaps between turns. Run cache-on/cache-off comparisons on the same traffic.
Record failures, queue wait, p50/p95/p99 latency, time to first token only when
actually streaming, output tokens per second, cached prompt tokens, GPU memory,
replica count and billed GPU time. Then test 503 cold starts, scale-out to two
replicas, scale-down and replacement. Local tests do not establish GPU throughput,
cache-hit rate, model quality or live cost savings.

References: [Modal Servers](https://modal.com/docs/guide/servers),
[SDK releases](https://modal.com/docs/sdk/py/releases),
[Modal session affinity](https://modal.com/docs/guide/endpoints),
[SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html).
