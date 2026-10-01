# MedMo HTTP inference on Modal

This project deploys each model as an authenticated Modal HTTP Server. MedMO
uses SGLang 0.5.19 on CUDA 12.9; BGE-M3 and BGE-reranker-v2-m3 keep their native FlagEmbedding
runtimes so their embedding and ranking behaviour is unchanged. They share the
same Server lifecycle: validated capacity settings, a local `/health` check
before a replica accepts traffic, and graceful process-group shutdown. The API
uses HTTP by default. `*_TRANSPORT=rpc` is an explicit, temporary legacy opt-in.

Install `scr/requirements.txt` in the deployment environment. Modal Servers
require **Modal SDK 1.5.1 or newer**. This repository bounds it below 2.0.
Local tests and importing the deployment module do not start GPU containers.
The preparation and deployment commands below contact Modal and can incur costs;
run them only when ready to perform the GPU smoke test.

The `medmo-model` Volume must already contain `MedMO-8B-FP8/config.json` and the
complete checkpoint. The inference apps do not create empty model volumes or
download missing weights automatically. Startup checks every shard listed in a
weight index and rejects missing or empty files. This verifies completeness, not
checkpoint correctness or compatibility. Preparation is now independent per
model:

```bash
modal run -m scr.gpu_modal.medmo_8b_fp8_inference.prepare
modal run -m scr.gpu_modal.bge_m3_embedding_inference.prepare
modal run -m scr.gpu_modal.bge_reranker_v2_m3_inference.prepare
```

To serve any prepared model, run its matching deploy command from the repository
root:

```bash
modal deploy -m scr.gpu_modal.medmo_8b_fp8_inference.modal_app
modal deploy -m scr.gpu_modal.bge_m3_embedding_inference.modal_app
modal deploy -m scr.gpu_modal.bge_reranker_v2_m3_inference.modal_app
```

The local deployment process reads `.env`; exported environment variables take
precedence. Deployment settings are explicitly forwarded to remote containers
without forwarding backend credentials. The Volume is mounted read-only at
`/weights`, so SGLang receives `/weights/MedMO-8B-FP8` as its model directory.
The server checks HTTP `/health` and process exit during startup. On scale-down,
Modal lets requests drain for the configured grace period, then the exit hook
terminates SGLang and its worker process group, with a bounded forced-stop fallback.

Set backend credentials separately from serving resource settings:

```text
MEDMO_TRANSPORT=http
MEDMO_SERVER_URL=<the deployed Modal Server base URL>
BGE_TRANSPORT=http
BGE_SERVER_URL=<the BGE embedding Server base URL>
RERANKER_TRANSPORT=http
RERANKER_SERVER_URL=<the reranker Server base URL>
MODAL_PROXY_TOKEN=<Modal workspace proxy token>
MEDMO_CACHE_SALT_SECRET=<stable random secret of at least 32 characters>
```

Generate the salt secret once, for example with
`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`, and share it across
backend replicas. Both chat generation and image-to-text indexing use HTTP in
HTTP mode. Keep proxy credentials and the salt secret outside source control.

These initial resource defaults bound an MVP experiment; they are not measured
production capacity. Each replica uses one GPU and 32 GiB of CPU RAM. Changing
GPU type or context length requires measuring model quality, memory and latency.

| Deployment variable | Default | Effect |
| --- | --- | --- |
| `MEDMO_GPU` | `L40S` | One GPU per replica; multi-GPU tensor parallelism is not configured. |
| `MEDMO_CPU` | `8` | CPU cores allocated to each MedMO replica. |
| `MEDMO_MEMORY` | `32768` | RAM in MiB allocated to each MedMO replica. |
| `MEDMO_MIN_CONTAINERS` | `0` | Allows scaling to zero; `1` keeps a billed warm replica. |
| `MEDMO_MAX_CONTAINERS` | `2` | Demand-driven scale-out with a two-GPU replica cap. |
| `MEDMO_BUFFER_CONTAINERS` | `0` | Extra warm capacity while active. |
| `MEDMO_TARGET_CONCURRENCY` | `1` | Soft Modal autoscaler target per replica. |
| `MEDMO_MAX_RUNNING_REQUESTS` | `2` | SGLang scheduler capacity, not a cap on HTTP requests waiting in its queue. |
| `MEDMO_CONTEXT_LENGTH` | `24576` | Total model sequence limit: prompt, image tokens and generated tokens combined. |
| `MEDMO_MEM_FRACTION_STATIC` | `0.85` | Fraction of GPU memory available to SGLang's model and KV-cache allocation. |
| `MEDMO_SCALEDOWN_WINDOW` | `120` | Idle window in seconds; it is not a KV retention guarantee. |
| `MEDMO_STARTUP_TIMEOUT` | `600` | Modal cold-start deadline in seconds. |
| `MEDMO_EXIT_GRACE_PERIOD` | `120` | Time allowed for in-flight requests to drain at scale-down. |
| `MEDMO_PREFIX_CACHING` | `true` | Turn off for controlled cache comparisons. |
| `MEDMO_DISABLE_CUDA_GRAPH` | `true` | Initial non-CUDA-graph baseline; benchmark before enabling CUDA graphs. |
| `MEDMO_ROUTING_REGION` | empty | Inherits Modal's default proxy region; choose a supported region after measuring from the backend's location. |

The BGE services use the same capacity fields with model-specific prefixes:
`BGE_SERVER_*` and `RERANKER_SERVER_*` (for example,
`BGE_SERVER_GPU=L4`, `BGE_SERVER_MAX_CONTAINERS=2`). Defaults are one L4 GPU,
4 CPU cores, 16 GiB RAM, a target concurrency of one, up to two replicas, and
scale-to-zero. `BGE_MAX_LENGTH` controls BGE-M3 encoding length. Each BGE
process deliberately admits one inference at a time; raise concurrency only
after a measured batching and GPU-memory test.

The default permits scale-out to two GPU replicas under load and scale-down to zero
when idle. For the cheapest initial smoke test, set `MEDMO_MAX_CONTAINERS=1`;
that prevents scale-out and an overlapping replacement during rolling deployment.
Raise the cap beyond two only after measurements and budget review. A new replica
starts with an empty conversation prefix cache; adding GPUs can temporarily lower
the hit rate. Scale-to-zero destroys in-memory KV. The model Volume preserves
weights, not user KV tensors. Neither cached prefixes nor affinity are required
for correctness: each request must contain its full needed context.

The backend supplies one `Modal-Session-Id` per authenticated user/conversation,
and a separate per-user secret `cache_salt` for SGLang cache isolation. Modal may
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
and batch capacity. The explicit legacy RPC path retains its original processor
settings. See the [SGLang server arguments](https://docs.sglang.ai/advanced_features/server_arguments.html)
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
