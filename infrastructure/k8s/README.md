# Kubernetes manifests — PREPARED, NOT APPLIED

> **These manifests have never been applied to any cluster, and nothing in this
> repository applies them.** Deployment to the university and Kubernetes are
> outside the current acceptance (`docs/implementation/unified-rag-plan.md:31,62,289`
> — delivery is MVP acceptance in the isolated local environment, with no
> external or university deployment), and the user decided that the plan
> *prepares* for Kubernetes without deploying. They were validated offline only
> (§7). Several of them cannot work yet; §2 lists exactly what blocks each one
> (B1 and B5 were resolved on 2026-10-06 and are kept there, struck through, as
> the record).
>
> Do not run `kubectl apply` against them from a working session. Do not point
> them at the university's server or database.

Design record: `docs/adr/0002-gpu-isolation-and-inference-gateway.md` (§10).

---

## 1. What is here

| File | Objects | Purpose |
|---|---|---|
| `base/namespace.yaml` | Namespace `rag-assistant` | |
| `base/app-config.yaml` | ConfigMap `rag-app-config` | Non-secret settings for the four application run modes. Deployment-specific values (site, authority, bridge URL, Qdrant URL) are **empty on purpose**: each is required at startup, so an unfilled value refuses to start instead of reaching an invented host. |
| `base/api.yaml` | Deployment, Service, PDB `rag-api` | Run mode `api`: `uvicorn scr.main:app` on 8080, 2 replicas. |
| `base/job-dispatcher.yaml` | Deployment `rag-job-dispatcher` | Run mode `job-dispatcher`: `python -m scr.integrations.raven_job_dispatcher`, 1 replica. |
| `base/library-worker.yaml` | Deployment `rag-library-worker`, PVC `rag-library-originals` | Run mode `library-worker`: `python -m scr.stores.library.worker`, **exactly 1 replica, `Recreate`**. |
| `base/stream-relay.yaml` | Deployment `rag-stream-relay` | Run mode `stream-relay`: **0 replicas, no entry point** (§2). |
| `base/gateway.yaml` | Deployment, Service, PDB `rag-gateway` | The model gateway, **2 replicas**, `GATEWAY_REPLICAS=2`, `maxSurge: 0`. |
| `base/kustomization.yaml` | — | Lists the base. Excludes `autoscaling/`, which is an overlay on it. |
| `autoscaling/` | HPA `rag-api`; adapter rules; GPU-pool policy | §5. Not part of the base. |

One image serves all four run modes (built from
`infrastructure/raven_isolated/api.Dockerfile`); the run mode is the container
`command` plus `RAG_RUN_MODE`, which selects the per-mode database pool defaults
(`scr/DB/config.py:43-51`; nothing sets `RAG_RUN_MODE` anywhere today, so every
process currently runs with the `api` pool). The gateway is a second image
(`scr/gpu_modal/gateway/Dockerfile`). Both references use the host
`registry.invalid`, which can never resolve: an unpinned apply fails at image
pull instead of running an unknown build. Pin digests with `images:` in
`base/kustomization.yaml`.

**The GPU layer is not a Kubernetes workload.** It stays on Modal behind the
gateway. It appears here only as the gateway's upstream URLs, read from the
`rag-gateway-secrets` Secret. No `ExternalName` Service is used: the upstreams
are HTTPS, and an in-cluster alias would make the gateway verify the TLS
certificate against the alias instead of the Modal host.

## 2. What blocks each manifest from working

| # | Blocker | Affects | Evidence | Fix (owner) |
|---|---|---|---|---|
| B1 | ~~**`/v1/health/ready` cannot return 200.**~~ **RESOLVED 2026-10-06.** It used to require `rag_file_catalog`, `rag_resource_catalog` and `rag_job_queue` on `app.state`, which only the never-called `configure_rag_services` set, so a pod never became Ready. P2-b rewrote `_readiness_probe`: it now checks the chat and native wiring, the database (`SELECT 1` plus the read-only native schema check) and, only when the isolated library runtime is mounted, the library — and never a model or a GPU. It can return 200. The `rag-assistant/readiness-blocked-by` annotation was removed from `api.yaml`, and the test now asserts its absence. | `api.yaml` | `scr/main.py` `_readiness_probe`; `scr/routes/base.py:27-46` | Done (P2-b). |
| B2 | **Signed `production` auth refuses plain-HTTP service traffic, in both directions,** and both images serve plain HTTP (`uvicorn … --no-proxy-headers`, no TLS options). TLS terminated by a mesh sidecar does not help: the process still sees `http`. So app → gateway and Raven bridge → api calls are refused in `production`. | all four app modes, gateway | `scr/shared/service_auth.py:538-541` (outbound), `:618-622` (inbound); `infrastructure/raven_isolated/api.Dockerfile:25`; `scr/gpu_modal/gateway/Dockerfile` CMD | TLS terminated in the serving process (uvicorn certificate options), or a reviewed change to the transport rule. `RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP=true` is accepted only with environment `isolated` and is not a production option (`docs/env-contract.md` §4). |
| B3 | **`stream-relay` has no entry point in the application image.** The run mode is only a pool-default key; `docs/env-contract.md` §1 names `scr/integrations/streaming/*`, which has no `__main__` (its WebSocket endpoint is served by `api`). The relay that exists is Frappe-side, run by `bench … execute raven_chat_bridge.stream_relay.main`. | `stream-relay.yaml` (held at 0 replicas; its command exits with the reason) | `scr/DB/config.py:31,50`; `infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/stream_relay.py:709-711`; `infrastructure/raven_isolated/bootstrap.sh:323-324` | Decide whether a relay belongs in this image at all. |
| B4 | **The library path cannot run in a `production` environment, by design — and the gate is in the api and the dispatcher, not the worker.** `RAG_LIBRARY_ENABLED=true` is refused unless `RAVEN_SERVICE_AUTH_ENVIRONMENT=isolated` by the api (`initialize_isolated_library_runtime`) and the job-dispatcher (`compose_native_library_context`); `rag-app-config` pins `production`, and `api.yaml` / `job-dispatcher.yaml` do not set the flag, so no library route is mounted and no library job is enqueued. **Corrected 2026-10-06:** this row and `library-worker.yaml` used to say the worker refuses to start; it has no such gate (`run_library_worker_from_environment` reads neither the flag nor the environment as a gate). | `library-worker.yaml` (and the library routes of `api`) | `scr/integrations/library_access.py:652-653`; `scr/integrations/raven_job_service.py:3876-3877`; `docs/env-contract.md` §2, §5.14 | A product decision; not a manifest edit. |
| B5 | ~~**No priority header is sent.**~~ **RESOLVED 2026-10-06.** The worker's embedding client now sends `X-RAG-Priority: batch` as a client default on every call, so the gateway classes ingestion as `batch` and the interactive reserve protects student traffic. | gateway behaviour | `scr/stores/library/worker.py` `build_library_embedding_http_client` → `batch_priority_headers()` (`scr/stores/embeddings/gateway_admission.py`) | Done. |
| B6 | **No resource requests.** No CPU or memory measurement of any process exists, so none is invented. Pods run BestEffort and the CPU HPA cannot compute utilisation. | all; `autoscaling/api-hpa.yaml` | — | Measure, then set. |
| B7 | **Unchosen sizes.** The originals PVC size is a `<DECISION REQUIRED>` string, so an unedited apply is rejected. | `library-worker.yaml` | — | Size from the expected corpus. |
| B8 | **No health endpoint for the dispatcher or the worker.** Neither process serves HTTP; a hung loop is not detected. | `job-dispatcher.yaml`, `library-worker.yaml` | — | Application change, if wanted. |
| B9 | **Secrets and the service-auth keyrings do not exist in any cluster.** | all | §3 | Operator, out of band. |

## 3. Secrets — references only

No manifest contains a secret value, and no `Secret` object is defined here.
Each Deployment references keys by name (`secretKeyRef`, not `optional`), so a
missing key stops the pod with `CreateContainerConfigError` instead of starting
it half-configured. Generate each token with the command in
`docs/env-contract.md` (`python3 -c 'import secrets; print(secrets.token_urlsafe(32))'`).

| Secret | Keys | Used by |
|---|---|---|
| `rag-app-secrets` | `DATABASE_URL`, `RAVEN_CHAT_SERVICE_TOKEN`, `RAVEN_CHAT_CURSOR_SECRET`, `RAVEN_CHAT_REDIS_URL`, `RAVEN_STREAM_REDIS_URL`, `RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL`, `MODEL_GATEWAY_API_KEY`, `RAVEN_BRIDGE_CALLBACK_TOKEN`, `RAVEN_LIBRARY_QDRANT_API_KEY` | api, job-dispatcher, library-worker |
| `rag-app-service-auth` | the signed-auth keyring JSON named by `RAVEN_SERVICE_AUTH_KEYRING_FILE` (`api-runtime.json`) | mounted read-only at `/run/service-auth` |
| `rag-gateway-secrets` | `GATEWAY_API_KEYS`, `MODAL_PROXY_TOKEN`, `MEDMO_SERVER_URL`, `BGE_SERVER_URL`, `RERANKER_SERVER_URL`, `HYBRID_BGE_SERVER_URL`, `RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL` | gateway only — no application process may hold a Modal URL or the proxy token (`docs/env-contract.md` §1) |
| `rag-gateway-service-auth` | `gateway-inbound.json` | gateway, read-only |

`MEDMO_CACHE_SALT_SECRET` was removed from `rag-app-secrets` on 2026-10-06:
no process reads it (its only reader, `scr/stores/llm/medmo_modal_client.py`,
was deleted — `docs/env-contract.md` §7), and `api.yaml` and
`job-dispatcher.yaml` no longer reference the key, so a secret without it no
longer stops those pods with `CreateContainerConfigError`.

The replay Redis must be dedicated (`docs/env-contract.md` §4). The database is
**this project's own** schema — a separate database with no foreign keys into
the university's (CLAUDE.md §1.2) — never the university's.

## 4. The gateway's divisor invariant

Every gateway admission budget is **global** and each replica admits
`floor(global / GATEWAY_REPLICAS)` (`scr/gpu_modal/gateway/config.py:26-46`).
The compose files feed `deploy.replicas` and `GATEWAY_REPLICAS` from one
variable; Kubernetes cannot, so `gateway.yaml` states both and
`test/infrastructure/k8s/test_manifests.py` asserts they are equal. Therefore:

* never `kubectl scale` the gateway and never attach an HPA to it — N pods would
  jointly admit N/2 times the intended GPU load;
* change the count only by editing `spec.replicas` **and** `GATEWAY_REPLICAS`
  in one reviewed change;
* rollouts use `maxSurge: 0`, so three pods of a two-replica gateway never run
  at once.

Probes use `/healthz`, which contacts nothing — not `/readyz`. With upstream
probing on, a kubelet polling `/readyz` keeps a scale-to-zero Modal container
warm and billing; and with every replica's breaker open it would remove every
gateway endpoint, turning fast `503 not-dispatched` refusals into connection
errors nobody can safely requeue. `GATEWAY_READYZ_PROBE_UPSTREAMS` is `false`
for the same cost reason (ADR 0002 §12 R2).

The library worker is the other single-count invariant: `replicas: 1`,
`strategy: Recreate` (a rolling update would briefly run two), no HPA.

## 5. Autoscaling (prepared, not applied)

* **`autoscaling/api-hpa.yaml`** — CPU and requests-per-second for `api` only.
  CPU target, `maxReplicas` and the RPS target are `<DECISION REQUIRED>`
  strings, which the API server rejects. `maxReplicas` is bounded by MariaDB:
  `maxReplicas × 15` connections (api pool 5 + 10) plus the dispatcher's and
  worker's must stay under the server's limit, which is **unknown**.
* **`autoscaling/prometheus-adapter-rules.yaml`** — maps the stage counter
  `rag_stage_events_total{stage="http_request",event="stage_begin"}` to a pods
  metric. The application has no plain request counter; the exporter is opt-in
  and binds loopback by default (`docs/env-contract.md` §4, §5.13).
* **No gateway HPA, no worker HPA** — §4.
* **`autoscaling/gpu-pool/`** — the GPU pool, on Modal. `signals.rules.yml`
  records the leading indicators from the **real SGLang 0.5.19 names**
  (`sglang:num_queue_reqs`, `sglang:token_usage`, `sglang:kv_used_tokens`,
  `sglang:time_to_first_token_seconds`, `sglang:inter_token_latency_seconds`,
  `sglang:num_retracted_requests`) plus the gateway's own TTFT and inter-token
  histograms. `scaling-policy.yaml` holds thresholds as `<DECISION REQUIRED>`.
  **This is inert today:** `max_containers=1, buffer_containers=0` is enforced
  unconditionally (`scr/gpu_modal/query_path_inference/deployment.py:92-93`), so
  there is nothing to scale; nothing scrapes the GPU `/metrics`; and no actuator
  exists. `scaling-policy.yaml` lists, in order, what has to change first. One
  finding applies now: Modal's own concurrency target is `target_inputs = 32`
  (`query_path_inference/config.py:128`), more than five times the ≤ 6
  full-context requests one L4's KV pool can hold (ADR 0001 §2.4).

## 6. Values that are unknown, and how to learn them

| Unknown | Needed for | How to obtain |
|---|---|---|
| CPU and memory per run mode | resource requests, CPU HPA | profile each mode under the load tests in `tools/loadtests/` (paid; not run) |
| MariaDB connection limit of the target deployment | api `maxReplicas` | the operator of that database |
| originals volume size | PVC | expected corpus size |
| api requests/s per pod at the CPU knee | RPS target | the steady-load test |
| `kv_pool_tokens` | GPU `target_inputs` | one cold start (ADR 0002 §8.4) |

## 7. How these were validated — offline only

* `kubectl kustomize infrastructure/k8s/base` and
  `kubectl kustomize infrastructure/k8s/autoscaling`, with `KUBECONFIG=/dev/null`
  — kustomize renders locally and contacts no API server.
* `test/infrastructure/k8s/test_manifests.py` — parses the YAML and asserts the
  invariants above: the gateway divisor, the single-replica worker, no secret
  values, no `:latest`, no stale `readiness-blocked-by` annotation on `rag-api`
  (it asserted the B1 annotation was present until B1 was resolved on
  2026-10-06), every GPU-pool metric name drawn from the exported vocabularies.

`kubectl apply --dry-run=client` was **not** used: even in client mode kubectl
asks an API server for its schema, and no cluster may be contacted.
