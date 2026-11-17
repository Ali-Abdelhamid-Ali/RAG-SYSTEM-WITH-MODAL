# Co-resident query path

This is an additive, query-only Modal service. One L4 replica runs MedMO through
SGLang plus one local BGE-M3 instance and one local BGE reranker instance. It does not own
authorization, Qdrant, leases, indexing, collections, or answer persistence;
the local backend retains those responsibilities.

The serving profile is one L4 container (`min=1`, `max=1`, `buffer=0`) with
scheduled autoscaling disabled. The separately named one-off diagnostic app
uses `min=0`, `max=1` so it can never reserve a second warm GPU alongside
serving. These are candidate settings, not measured capacity guarantees. The
SGLang checkpoint uses its mounted compressed-tensors FP8 format with `auto`
loader behavior; no separate FP8 requantization flag is applied.

The `max=1` / `buffer=0` **ceiling is an unconditional invariant** and
deployment refuses any override of it: one GPU holds SGLang plus the
co-resident BGE-M3 and reranker in a single Uvicorn worker, and
`uvicorn_workers` and `sglang_tensor_parallel_size` are separately validated to
exactly one.

The `min=1` **floor is a serving choice, and the cost and saturation review
this table used to defer to has now been done.** Computed from the published
L4 rate (not a bill), a warm floor costs about **$0.80/hour and $19.18/day at
zero traffic** — it bills continuously while the app is deployed, with no
application calls, and that cost is invisible to both `modal app list` and the
call ledger. Break-even against cold starts is roughly **540 cold starts per
day**, so for any phase that is not serving students the floor is pure loss.
A non-serving phase therefore opts out explicitly:

```
RAG_QUERY_ALLOW_SCALE_TO_ZERO=true
RAG_QUERY_MIN_CONTAINERS=0
```

Both are required and must agree; deployment refuses a half-applied opt-out, so
the gate cannot be set while a warm container keeps billing. The floor remains
the default, because scaling to zero makes the first request pay an
**unmeasured** cold model load (70–160 s on the nearest evidence available).
Note that scaling to zero does not make idle cost vanish: `scaledown_window_seconds`
defaults to **600**, so the container stays up ten minutes after the last
request. `docs/modal-warm-floor-tradeoff.md` records the full reasoning,
the evidence behind the cold-start range, and the retry interactions.

| Setting | Initial value | What it controls | Change only after |
| --- | ---: | --- | --- |
| GPU / tensor parallelism | L4 / 1 | One GPU per replica | A measured replacement profile |
| `max/buffer_containers` | 1 / 0 | One-replica ceiling (unconditional invariant) | A measured replacement profile; never an override |
| `min_containers` | 1 | Warm floor; bills continuously while deployed | Cost review done — opt out per phase via `allow_scale_to_zero` |
| `allow_scale_to_zero` | off | Explicit non-serving opt-out of the warm floor | Enable only while no student is being served |
| `scaledown_window_seconds` | 600 | Idle time before a container above the floor stops | The idle-cost knob once the gate is on |
| Scheduled scaling | off | No calendar-driven scaling is active | Explicit dates and measurements |
| `max_inputs` / target | 48 / 32 | HTTP hard-admission cap / Modal concurrency target | Queue and GPU-contention evidence |
| SGLang context / output | 32768 / 8000 | Prompt-plus-output and reply cap (owner, 2026-11-16; was 32768 / 2048, and 8192 / 512 before 2026-11-02) | A model-quality and memory measurement |
| SGLang static memory fraction | 0.75 | Model/KV reservation | Actual combined L4 memory evidence |
| BGE max length / dimension | 8192 / 1024 | Must match the active index contract | An explicit reindex/profile migration |
| Rerank input / retained | 50 / 5 | Backend candidate handling | Retrieval-quality and latency evidence |
| Startup / request / end-to-end | 900 / 660 / 600 seconds | Process startup, Modal request, and query deadlines | Healthy tail-latency evidence |
| Retrieval / Qdrant / lease | 60 / 3 / 720 seconds | Backend read and lease limits | Backend safety review |

The deployment checks the pinned BGE and reranker revisions and the
server-owned SHA-256 of `model_contract.json` before it starts SGLang. Hybrid
routing needs a separate, hash-pinned parity receipt proving the local BGE
output matches the active hybrid profile; dense+sparse output by itself is not
enough to enable it.

The service starts a single Uvicorn worker. Its Modal endpoint is authenticated
by Modal; the local backend applies its existing signed request authorization
before calling it. Admission failures return a bounded retryable response before
model work begins.

## Observability (`GET /metrics`)

The wrapper on 8080 serves Prometheus text. It does not take an HTTP admission
token, so a scrape still works when the server is saturated. Only one scrape
runs at a time, with an 8 s deadline. The response has two parts:

* **Relayed SGLang series.** SGLang's loopback `127.0.0.1:8000/metrics` is
  filtered through a closed allowlist of families and label names in
  `serving_metrics.SGLANG_RELAYED_FAMILIES`. The names come from the tagged
  SGLang v0.5.19 source. The waiting-queue gauge is `sglang:num_queue_reqs`;
  `num_requests_waiting` is a vLLM name and does not exist here. Live KV use is
  `sglang:kv_used_tokens`, `sglang:kv_available_tokens`,
  `sglang:kv_evictable_tokens` and `sglang:token_usage`, against the constant
  `sglang:max_total_num_tokens`.
* **Wrapper series (`rag_query_*`).** These cover the local FlagEmbedding
  semaphore and queue, refusals by stage, and KV sizing:
  `rag_query_kv_bytes_per_token` is present only once SGLang's own pool bytes
  or a concrete dtype resolve the element width. They also cover GPU memory
  attribution. Every label vocabulary is closed (`serving_metrics.WRAPPER_SERIES`).

The memory figures are bounded by what one process allows.
`rag_query_gpu_process_memory_bytes{owner="wrapper_process"}` and
`rag_query_wrapper_cuda_allocator_bytes` are **BGE-M3, the reranker and their
activations combined**. Only `rag_query_model_resident_weight_bytes{model=...}`
is per model, and it counts weights only. FlagEmbedding 1.4.2 moves weights to
the GPU on first use, so this figure reads 0 until then.
