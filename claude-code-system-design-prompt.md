# System design task: RAG platform for 3,500 concurrent students

## 0. How to work
- You are acting as the system architect and lead engineer for this codebase.
- Before writing code: explore the repo, report the current state (structure, how models are
  called, DB access patterns, sync vs async, where state lives), then propose a plan with the
  files you will create or change. Wait for my approval.
- Work in small, reviewable steps. After each step: what changed, what's next, what's at risk.
- Never invent performance numbers. Every capacity claim must come from a formula with stated
  inputs, or from a measurement. When an input is unknown, say so and propose how to measure it.
- If anything below conflicts with the existing code or is ambiguous, ask instead of guessing.
- Placeholders in <angle brackets> must be filled from the repo or confirmed with me.

Stack: **Python >=3.12 / FastAPI + Uvicorn** (`requirements-api.txt:4,7`; `scr/main.py:1009`),
**MariaDB** via SQLAlchemy 2 + PyMySQL (`requirements-api.txt:9-10`; `scr/DB/config.py:90`),
**Qdrant** (`requirements-api.txt:30`), orchestration = **Docker Compose** for self-hosted
services + **Modal** for the GPU app (`scr/gpu_modal/docker-compose.yml`,
`infrastructure/qdrant/compose.yaml`, `scr/gpu_modal/query_path_inference/deployment.py`);
**no Kubernetes manifest exists in this tree**. RAG orchestration is LangGraph 1.2.12 with a
MySQL checkpointer (`requirements-api.txt:19-21`).
Models: LLM **`prithivMLmods/MedMO-8B-FP8`** (`Qwen3VLForConditionalGeneration`, FP8
`compressed-tensors` weights, pinned revision `62de7b62`) served by **SGLang 0.5.19 on CUDA
12.9** — NOT vLLM (`scr/gpu_modal/query_path_inference/Dockerfile:1`;
`medmo_content_manifest.json:2-3,98-102`), embedding **`BAAI/bge-m3`** rev `5617a9f6`, 1024-dim
(`model_contract.json:2-8`), reranker **`BAAI/bge-reranker-v2-m3`** rev `953dc6f6`
(`model_contract.json:9-12`)
(embedding + reranker served by **FlagEmbedding 1.4.2 co-resident in the *same* Uvicorn process
as SGLang, on the same GPU** — NOT TEI and not a separate pool: `config.py:183-186`,
`uvicorn_workers == 1` validated exact at `config.py:206,258-259`, all four model routes in one
app at `http_server.py:247,256,303,338`)
GPU type: **one NVIDIA L4, 24 GB** — not an L40S 48GB and not an A100 80GB.
`modal_gpu: Literal["L4"]` (`config.py:90`) with `max_containers=1, buffer_containers=0`
enforced unconditionally (`deployment.py:92-93`).
Capacity consequences of all of the above: `docs/adr/0001-capacity-model-3500-students.md`.

---

## 1. The capacity target: 3,500 students

"3,500 students at the same time" can mean very different loads. Model all three explicitly and
confirm with me which one is the design target:
<DECISION REQUIRED: design target scenario — A, B or C. Changes which of ADR §1.3 / §1.4 / §1.5
the GPU count is sized from; A and B differ by smoothing, not by kind, while C is an overload
condition by arithmetic (3.79 TiB of KV cache) and cannot be a synchronous target.>

- **A. Steady state:** 3,500 students online, each asking roughly one question every
  <DECISION REQUIRED: think time in seconds — sets lambda_A = 3500 / think_time and therefore
  every row of ADR §2.5. The 120 below is the brief's own illustration and is NOT adopted.>
  <120> seconds (think time).
- **B. Burst:** an exam or class starts and a large share
  (<DECISION REQUIRED: burst share, e.g. 30-50% — with the window below it sets lambda_B in ADR
  §1.4; at 30-50% in 60 s, lambda_B lands in the same range as scenario A at a 120 s think time,
  so B becomes a queue-depth question rather than a GPU-count one>)
  asks within
  <DECISION REQUIRED: burst window in seconds — the denominator of lambda_B above>
  <60> seconds.
- **C. Worst case:** all 3,500 have a generation in flight at the same moment.

Default assumption unless I say otherwise: the system must fully serve A, absorb B through
queuing and backpressure with degraded but controlled latency, and handle C as an overload
condition (bounded queue, clear "busy" response), not as a synchronous target.

Success is defined by SLOs, not by "it doesn't crash":
- TTFT p95 < <2 s>, inter-token latency p99 < <100 ms>, error rate < <1%> under scenario A
  <DECISION REQUIRED: TTFT p95 target — the pass/fail threshold for the throughput sweep in ADR
  §5.5. No default supplied.>
  <DECISION REQUIRED: inter-token latency p99 target — also bounds W_decode in ADR §1.1, since
  W_decode = 512 tokens / inter-token rate. No default supplied.>
  <DECISION REQUIRED: error rate target — the budget the 429/503 refusals in ADR §6.1 are allowed
  to spend. No default supplied.>
  [Repo note: **none of these three is instrumented today.** A case-insensitive search for
  `ttft`, `time_to_first_token` and `first_token` across `scr/`, `test/` and `docs/` returns
  nothing, so even an agreed target cannot be verified until that instrumentation exists —
  ADR §5.6. This is why no default is offered: an unchosen SLO treated as agreed is exactly the
  failure §0's "never invent performance numbers" rule guards against.]
- Under B: no crashes, no unbounded queues, every request gets either an answer or a fast,
  explicit "busy, retry" response

## 2. Capacity math (do this first, write it into an ADR)

Use Little's Law: `L = λ × W` (in-flight requests = arrival rate × time in system).

Starting estimates to recompute with the real config:
```
Scenario A: λ = 3,500 / 120 s ≈ 29 questions/s
            W ≈ 15 s (streaming answer)
            L ≈ 29 × 15 ≈ 440 generations in flight
```

GPU capacity is bounded by KV cache memory:
```
KV bytes per token = 2 × layers × kv_heads × head_dim × bytes_per_value
Llama 3.1 8B FP16:  2 × 32 × 8 × 128 × 2 = 128 KB/token
Per question:       (~4,000 context + ~500 output) × 128 KB ≈ 0.55 GB
L40S 48GB example:  ~25 GB free for KV after weights/overhead → ~40-45 in flight per GPU
```
[Repo note: the formula holds; **all four numbers in that example are wrong for this stack** and
the corrected derivation is ADR §2, not duplicated here. The three architecture inputs come from
the pinned checkpoint's `config.json` (layers **36**, kv_heads **8**, head_dim **128**); the
context envelope is **8,192** total, not ~4,000+500, giving an 8,064-token in-flight peak
(ADR §1.2); and the GPU is one **L4 24GB**, not an L40S 48GB. Net effect: ~**144 KiB/token**
rather than 128, and an in-flight ceiling of **<=6 per GPU** rather than 40-45.]
So scenario A needs on the order of ~10 LLM GPUs before caching and optimizations.
[Repo note: ~10 is the L40S figure. On this hardware the same formula yields 57-4,487 GPUs
depending on two inputs that are respectively unchosen (think time) and unmeasured (W) —
ADR §2.5 tabulates it rather than picking one.]
Recompute this precisely and produce a capacity model (markdown table or spreadsheet) with:
- in-flight capacity per GPU and resulting GPU count for A and B
- the effect of each lever: FP8/AWQ quantization of weights, FP8 KV cache, shorter retrieved
  context (fewer/shorter chunks), max output tokens, cache hit rate, smaller model for simple queries
- target GPU utilization of 60-70%, not 100% (queueing theory: latency explodes as utilization → 1)

Implication: at this scale we are past the single-GPU phase. The criteria we agreed for
separating the small models from the LLM GPUs are met (more than one LLM GPU is needed).

## 3. Architecture principles (apply to every decision)
- **Universal Scalability Law:** `C(N) = N / (1 + α(N−1) + βN(N−1))`. Minimize α (contention:
  shared locks, shared tables, single writers, small pools) and β (coherency: state synced
  between instances, chatty synchronous service-to-service calls). Call out any design
  choice that raises α or β.
- **Amdahl:** identify every serial point every request passes through, and remove or scale it.
- **Tail at scale (Dean & Barroso):** fan-out multiplies tail latency. Avoid synchronous fan-out
  to many services or shards on the request path; use replicas before shards.
- **Bottleneck first:** system capacity = capacity of the most constrained resource.
  Expect the GPU pool to be the bottleneck; the app, DB, and vector DB must never be.

## 4. Application: modular monolith (CPU only)
- Modules (adapt to repo): `auth`, `courses`, `conversation`, `ingestion`, `retrieval`,
  `generation`, `inference` (adapter to the gateway), `billing/metering`.
- Each module: own public API, own DB schema/tables, no reads of another module's tables,
  communication via interfaces or in-process events.
- Enforce boundaries with architecture tests that fail the build (ArchUnit / NetArchTest /
  import-linter / equivalent).
- **Async I/O end to end.** Each question holds a connection ~15 s while streaming; ~440+ open
  streams must be cheap. No thread-per-request blocking design.
- **Stateless containers:** sessions, caches, and uploads live in Redis / DB / object storage,
  never in process memory or local disk. Scale by adding replicas.
- **Never hold a resource during streaming:** load what's needed (history, retrieval), release
  DB connections and transactions, stream, then persist the answer at the end.
- Size connection pools (DB, Redis, gateway) from Little's Law, not defaults.
- Align timeouts across load balancer, app, and gateway. The load balancer idle timeout must
  exceed the longest expected generation. SSE streaming must work through every hop.

## 5. The GPU boundary (hard rules)
- No model is loaded in the app process. The app image has no torch/CUDA/inference libraries.
- The app reaches models ONLY through the inference gateway base URL from config.
  No model-server hostnames anywhere in app code.
- All inference goes through `LLMClient`, `EmbeddingProvider`, `RerankerProvider` in the
  `inference` module. Business modules depend on these interfaces only.
- Architecture tests fail the build if any app module imports an ML library, calls the gateway
  outside the adapter, or bypasses the interfaces.

## 6. Inference gateway
- Separate stateless deployable, at least 2 replicas, no single point of failure.
- OpenAI-compatible routes: `/v1/chat/completions` (SSE), `/v1/embeddings`, `/v1/rerank`,
  each mapped to its own upstream pool via config.
- Load balancing: least-outstanding-requests minimum. Prefer KV-cache/prefix-aware routing
  (llm-d Endpoint Picker / Gateway API Inference Extension) with session affinity for
  multi-turn conversations. Evaluate and recommend.
- **Admission control:** bounded queue per route; when full return 429 + Retry-After.
  Never let requests pile up until the app times out.
- **Priority classes:** `interactive` (student chat) > `batch` (ingestion). Batch is throttled first.
- Per-tenant and per-student rate limits; token metering.
- Generation-length timeouts, circuit breaker per upstream, health checks that verify the model
  is loaded and serving.
- Fallback policy (configurable): smaller model, cached answer, or explicit busy response.
- Adding, removing, or moving a model pool must be a config change only.

## 7. GPU topology
- Separate pools behind the gateway: **LLM pool** (expensive GPUs) and **small-model pool**
  (embedding + reranker on cheaper GPUs, shared by all LLM replicas). Do not duplicate small
  models on every LLM GPU.
  [Repo note: **no such separation exists today** — this is the single largest structural gap.
  One L4 holds all three models in one Uvicorn worker, so the gateway's per-route budgets (chat
  **4**, embedding **16**, rerank **16**, hybrid **16** — `gateway/config.py:61-64`) are four
  semaphores in front of one process on one GPU and partition nothing. Two consequences in
  ADR §4.2: today's real chat concurrency ceiling is **4**, not SGLang's 32; and ingestion
  outranks students **4:1** on the GPU chat depends on, inverting §6's `interactive` > `batch`
  priority. The priority *mechanism* exists; only the numbers are backwards.]
- Each model in its own container with explicit memory budget (`gpu_memory_utilization`) and
  explicit device assignment.
  [Repo note: **`gpu_memory_utilization` is a vLLM flag and does not exist in SGLang.** The
  equivalent here is **`--mem-fraction-static`, currently `0.75`** (`config.py:141`,
  `runtime.py:179`). Also: the three models are **not** in separate containers today — one
  process, one Uvicorn worker, one L4 (ADR §4.2), and the remaining 0.25 fraction shared by
  BGE-M3 and the reranker is recorded in the code as an *unmet* measurement requirement
  (`config.py:333`), so there is no number for it to compare against.]
- Evaluate prefill/decode disaggregation (DistServe, Splitwise, llm-d P/D) for the LLM pool:
  long RAG prompts make prefill heavy and it interferes with decode. Recommend when it pays off.
- The reranker is not free: reranking ~20 chunks × 512 tokens costs a meaningful fraction of LLM
  prefill compute. Include it in capacity math and tune the number of reranked chunks.

## 8. Caching layers (in this order)
1. **vLLM prefix caching** (`--enable-prefix-caching`). Prompt layout: static parts first
   (system prompt, instructions), variable parts last (retrieved chunks, question).
   Note: llm-d provides prefix-cache-aware routing, not semantic caching.
   [Repo note: **`--enable-prefix-caching` is a vLLM flag and does not exist in SGLang.** The
   equivalent is SGLang's **radix cache**, which is **on by default** and is *not* disabled by
   this app — its argv (`runtime.py:171-190`) omits `--disable-radix-cache`, unlike the separate
   embedding app which passes it explicitly (`bge_m3_embedding_inference/modal_app.py:30`). So
   item 1 is already in place; the prompt-layout advice still applies and is a prompt-builder
   change, not a flag. The hit rate is **unmeasured and currently unmeasurable** — ADR §5.7.]
2. **Exact-match answer cache:** key = hash(normalized question + course_id + document-set version).
3. **Semantic cache** (e.g. vLLM Semantic Router or own implementation): only after 1 and 2,
   scoped per course, keyed by document-set version, high similarity threshold (start ≥ 0.95),
   invalidated on re-ingestion. Measure the false-hit rate on real questions before widening.
   Watch for near-duplicates with opposite meaning ("difference between" vs "similarity between").
- Report the expected cache hit rate and its effect on required GPU count.

## 9. Overload behavior (must be designed, not accidental)
- Scaling app replicas must never push unbounded load to the GPUs; the gateway is the guard.
- Under burst B: queue up to a bound, then 429. The UI shows a clear "busy, retrying" state
  with client-side backoff, not a frozen screen.
- Define degradation order: pause ingestion → shorten context / fewer reranked chunks →
  smaller model for simple questions → busy response.

## 10. Ingestion
- Uploads never touch the request path: upload → object storage → queue → ingestion workers
  (same codebase, separate entrypoint, CPU containers).
- Workers call `/v1/embeddings` with priority `batch`, small batches, concurrency limits.
  A 500-page book must not degrade live chat latency.
- Store embedding model name + version with every vector.

## 11. Vector DB
- Capacity math: `chunks × dims × 4 bytes` (+ graph overhead). Expected chunk count: <N>.
  <DECISION REQUIRED: expected chunk count — the only unknown in this formula. `dims` is already
  fixed at **1024** (`model_contract.json:5`, `config.py:159-163`), so memory is linear in this
  one number and nothing can be sized without it.>
- Index: HNSW by default (tune `M`, `ef_construction`, `ef_search`). Move to quantization /
  IVF-PQ / DiskANN only if memory requires it; justify with numbers.
- Tune `ef_search` by measuring recall@10 against a flat (exact) index on ~1,000 real
  questions; pick the lowest value with recall ≥ <0.95>, then load-test latency at that value.
  <DECISION REQUIRED: recall threshold — sets which `ef_search` is selected, and therefore the
  search-latency floor. Raising it costs latency; lowering it costs answer groundedness.>
  [Repo note: a baseline exists but at a different scale — the adopted dense+rerank policy
  measured recall `1.0`, top-1 `0.947368`, MRR `0.973684` over **19** grounded development
  cases (`RAG_IMPLEMENTATION_PLAN.md:39`), not the ~1,000 this section asks for.]
- **Course filtering / multi-tenancy:** avoid naive post-filtering (can return 0 results for
  small courses) and filters that break HNSW recall. Choose and justify: partition/collection
  per course, payload index on `course_id`, or filtered HNSW support.
- Replicas for read throughput before sharding (sharding = fan-out = worse tail).
- Batch inserts; measure search latency during heavy ingestion.
- Embedding model change = blue/green: new collection, background re-index, switch alias.
- Evaluate hybrid search (BM25 + vector) for terminology-heavy educational content.

## 12. Relational DB
- Indexes for every hot query, no N+1, short transactions.
- Pool size from Little's Law; consider PgBouncer if many app replicas.
  [Repo note: **this is MariaDB, not Postgres** — `scr/DB/config.py:90` requires
  `mysql+pymysql`. PgBouncer is inapplicable; the equivalents would be **ProxySQL or MaxScale**,
  and only if measurements show the need. `scr/DB/config.py:39` already reasons about the idle
  cost of the current pool. Pool sizing needs `L`, hence `W`, which is unmeasured — ADR §1.1.]
- Read replicas for read-heavy paths if measurements show the need.
- Conversation history: bounded length loaded per request; summarize long histories.

## 13. Autoscaling
- App: HPA on CPU/RPS/open connections; scales fast.
- LLM pool: scale on leading indicators (vLLM `num_requests_waiting`, KV cache usage, TTFT),
  not GPU utilization (KEDA or custom metrics). Target 60-70% effective utilization.
  [Repo note: **`num_requests_waiting` is a vLLM metric name and does not exist in SGLang.**
  SGLang publishes its own metric set, gated on here by `--enable-metrics`
  (`config.py:150`) — but `config.py:335` still lists "verify each SGLang CLI flag against the
  pinned v0.5.19 image help" as an open requirement, so the names are not yet confirmed. The
  other two indicators have **no source at all today**: KV-cache utilisation is not observable
  because `kv_bytes_per_token` is hard-coded `None` (`runtime.py:295`),
  `observed_peak_context_tokens` is hard-coded `None` (`runtime.py:296`), and `kv_pool_tokens` is
  read **once** at startup (`runtime.py:294` via `start()` at `runtime.py:212`) and then replayed
  forever by `readiness()`; TTFT is not instrumented anywhere. So "target 60-70%" has nothing to
  measure utilisation against — ADR §4.3. Also inapplicable as written: autoscaling the LLM pool
  requires more than one replica, and `max_containers=1, buffer_containers=0` is refused
  unconditionally (`deployment.py:92-93`), with `schedules_enabled=False` (`config.py:115-118`).]
- GPU cold start takes minutes (node provisioning, image pull, weight loading):
  warm minimum replicas sized for burst B, pre-pulled images, weights cached on local disk,
  readiness only after the model is loaded. Consider scheduled pre-scaling before known
  class/exam times.

## 14. Failure isolation
- GPU pool down or saturated: app stays up, returns fallbacks or clear errors.
- One model container crashing or OOMing must not affect the others.
- Ingestion failures retry with backoff and never affect chat.
- Vector DB or cache outage: defined degraded behavior, not a crash.

## 15. Observability
- RED (rate, errors, duration) for every service; USE (utilization, saturation, errors) for
  every resource.
- Required: TTFT and inter-token latency p50/p95/p99, queue depth per gateway route,
  429 rate, KV cache usage, tokens/sec, GPU memory per process, cache hit rates per layer,
  vector search latency and recall, DB pool saturation, fallback rate.
- Distributed tracing across app → gateway → model server.

## 16. Load tests (<k6 / Locust>)
<DECISION REQUIRED: load-test harness — k6 or Locust. **Neither is present in this tree**, so
this is a new dependency either way; the choice changes nothing about the capacity model. Note
the ordering constraint in ADR §5.8: the SLO targets above and `W` must both exist first, and
one L4 cannot host scenario A at any `W`, so the first useful run is a knee-finding run against
the real measured ceiling — not a 3,500-student run.>
Workload must be realistic: think time, real prompt and context lengths, real course
distribution, streaming responses, caches in a realistic state, chat mixed with ingestion.
1. Ramp to scenario A (3,500 online) and find the knee of the latency curve.
2. Burst B: measure the first minutes before new GPU replicas are ready.
3. Ingestion burst (large book) during live chat: chat p99 must hold.
4. Kill a GPU replica / the whole pool mid-test: graceful degradation.
5. Soak test for several hours: memory leaks, connection leaks, cache growth.
6. Vector DB: recall vs `ef_search`, and latency under concurrent search + ingestion.
For each run, report which resource saturated first and compare against the capacity model.

## 17. Deliverables
- Capacity model (section 2) with all assumptions and levers
- ADRs in `docs/adr/`: modular monolith boundaries, GPU boundary and gateway, GPU topology,
  caching strategy, vector index and multi-tenancy, overload behavior, autoscaling
- Inference interfaces + gateway adapter in the app; architecture tests
- Gateway service with routes, pools, priorities, limits, fallbacks
- Compose/K8s manifests for app, workers, gateway, LLM pool, small-model pool
- Autoscaling config; dashboards and alerts
- Load test scripts for all scenarios
- Add the hard rules (sections 4 and 5) and the gateway rules (section 6) to `CLAUDE.md`
  so they apply in every future session

Start with step 0: explore and report. Then the capacity model. No implementation before I approve the plan.
