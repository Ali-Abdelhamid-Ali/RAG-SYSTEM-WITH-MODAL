# Medical College Study Assistant

A retrieval-augmented study assistant for medical college students, available through Raven and the mobile app.

`Python 3.12` · `FastAPI` · `MariaDB` · `Qdrant` · `Modal` · `MIT License`

- [Overview and features](#1-overview)
- [Architecture and question flow](#3-architecture)
- [Design decisions](#5-key-design-decisions)
- [Local development and checks](#7-getting-started-local)
- [CI/CD and operations](#9-cicd)
- [Configuration and measurements](#11-configuration)
- [Security, contributing, and license](#13-security)

> [!NOTE]
> Production is running. As of 2026-11-25, CI/CD has been built and tested on the host, but its self-hosted runner has not been registered, so queued workflows cannot yet run.

## 1. Overview

The assistant helps students study the college's material using retrieval-augmented generation (RAG). A student can choose a course, lesson, or personal file, then ask a question in text or with an image. For a sourced answer, the assistant identifies the sources actually cited in the answer. A question without selected material uses the model's own knowledge.

Raven and mobile use the same underlying use cases. Raven operates through the college's existing Frappe site; the mobile app uses the assistant API. The application keeps search, access checks, conversation state, and delivery separate from GPU inference.

## 2. Features

### For students

- Ask questions about course material or selected lessons and personal files.
- Ask without material for an answer from the model's own knowledge.
- Send an image question on either channel; image questions use a separate model path.
- See numbered citations and pages for sources cited in an answer.
- Upload and manage personal course files with access scoped to the student.
- Continue a conversation; Raven threads have their own memory and material selection.
- Receive a preparation notice while a cold or busy GPU is being made ready.

### Channels

| Channel | Interaction |
| --- | --- |
| Raven | The assistant reads its own direct messages through the existing member API and responds through REST. |
| Mobile | The app uses `/v1/assistant/*`, authenticates the student, and selects material in its own screens. |

On mobile, material selection can target a course, an explicit selection of lessons and personal files, or no material. Mobile supports conversations, turn status and history, course and lesson discovery, and personal file operations. A selection of lessons and files searches only those selected items.

### Raven commands

| Command | Purpose |
| --- | --- |
| `/دروس` | List lessons. |
| `/درس` | Select a lesson. |
| `/ملفاتي` | List personal files. |
| `/ملف` | Select a personal file. |
| `/امسح` | Delete a personal file. |

Commands are handled before conversation memory and model inference. Mobile uses its own selection screens and does not accept chat commands. Quality and feature changes are intended to reach both channels together, with this command exception (2026-11-10).

## 3. Architecture

```mermaid
flowchart LR
    Student[Student] --> Raven[Raven on Frappe]
    Student --> Mobile[Mobile app]
    Raven <-->|REST polling and replies| Inbox[Raven inbox]
    Mobile -->|/v1/assistant| API[FastAPI]
    Inbox --> API
    API --> DB[(MariaDB)]
    API --> Redis[(Redis)]
    Dispatcher[Dispatcher] --> DB
    Dispatcher --> Qdrant[(Qdrant)]
    Worker[Library worker] --> DB
    Worker --> Qdrant
    Dispatcher --> Gateway[Private model gateway]
    Worker --> Gateway
    Gateway --> GPU[Modal GPU: MedMO-8B-Next, BGE-M3, reranker]
```

| Component | Responsibility |
| --- | --- |
| Raven and Frappe | Existing student channel and college identity and course context. |
| Mobile app | Student interface using the assistant API. |
| API | Validates requests and exposes assistant operations. |
| Raven inbox | Polls the assistant's accessible direct messages and delivers replies through Frappe REST. |
| Dispatcher | Claims queued questions, coordinates retrieval and generation, and delivers results. |
| Library worker | Processes and indexes library material, waiting for model readiness when necessary. |
| MariaDB | Durable application data, including jobs and library state. |
| Redis | Shared state and coordination, including temporary mobile image storage. |
| Qdrant | Vector search for indexed library material. |
| Gateway | Private interface between CPU application services and model inference. |
| Modal GPU | Co-resident MedMO-8B-Next generation, BGE-M3 embeddings, and reranking. |

### Modular monolith

The backend is a modular monolith with six business slices: `library`, `retrieval`, `conversation`, `answering`, `analytics`, and `raven`. Sibling slices do not import each other. Shared `platform` imports no slice. The composition root and entry points may see all slices. Slice cycles must remain zero.

Dependencies on external systems sit behind consumer-owned interfaces. Adapters are wired at the composition root, and cross-boundary data has explicit schemas. The application image is CPU-only; model calls go through the gateway. `make lint-ratchet` prevents boundary violations from increasing.

## 4. How a question is answered

```mermaid
flowchart TD
    Ask[Student question] --> Analysis[Turn analysis]
    Analysis --> Route{Question route}
    Route -->|Study with material| Search[Hybrid retrieval: weighted dense and sparse fusion]
    Search --> Rerank[Rerank and apply relevance floor 0.1]
    Rerank --> Prompt[Build answer prompt]
    Prompt --> Generate[Generate answer]
    Generate --> Cite[Collect cited sources]
    Cite --> Deliver[Deliver answer]
    Route -->|No material| Model[Model knowledge]
    Model --> Deliver
    Route -->|Image| Image[Prepare image and text]
    Image --> Vision[Image model path]
    Vision --> Deliver
    Route -->|Social or unclear| Direct[Appropriate direct route]
    Direct --> Deliver
```

Turn analysis supplies structured routing information before retrieval. For sourced questions, BGE-M3 dense and sparse results are combined with weighted fusion, then reranked. The default relevance floor is 0.1; hits below it do not enter the prompt. A configured calibration artifact can take precedence. Source references in the response are tied to citations actually used.

An image question takes the image path without search, selected material, or conversation memory. The deployed MedMO-8B-Next does not read images reliably, as measured on 2026-11-16. The owner decided to keep images on Next temporarily and revisit the choice later. The production end-to-end check records the four-image answer as a known failure.

When the GPU is cold or busy, accepted work waits in the durable dispatcher queue for up to eight minutes from acceptance. This includes GPU wake-up; it is not an open HTTP connection held for the entire wait. After the deadline, the normal failure response is delivered. The library worker separately waits for verified model readiness when embedding encounters a cold model.

## 5. Key design decisions

Dates identify the decision or measurement, not an assurance that every historical experiment is currently deployed.

| Decision | Why | Date |
| --- | --- | --- |
| Keep Raven unchanged | The college has not approved changes to Raven; existing capabilities define the channel. | 2026-10-29 |
| Poll Raven and reply through REST | Webhooks cannot filter the assistant's direct messages and would receive all site messages. | 2026-10-29 |
| Retire the bridge approach | The owner chose REST-only production integration and stopped work on the old bridge. | 2026-11-03 |
| One assistant API for mobile | Mobile and future web clients share use cases; Raven is another channel. | 2026-11-03 |
| Keep the API off the public internet | Access is restricted through the private gateway and approved network path. | 2026-11-03 |
| Hybrid retrieval only | The release standardized the library on one hybrid index profile. | 2026-11-08 |
| Weighted dense and sparse fusion | Cross-language lexical matching is weaker; weighted BGE-M3 fusion favors dense matching. | 2026-11-05 |
| Apply a reranker floor of 0.1 | Measured unrelated excerpts scored below the matching examples; weak hits should not enter the prompt. | 2026-11-03 |
| Analyze turns before retrieval | Structured model output routes study questions, follow-ups, social turns, and unclear requests. | 2026-11-05 |
| Avoid hard-coded interpretation of student wording | Meaning-dependent decisions belong to structured model output; code routes on enums and structural facts. | 2026-11-05 |
| Share the student rate limit | A single limit applies across Raven and mobile: 10 questions per five minutes. | 2026-11-05 |
| Wait for a cold GPU | Durable queued work avoids failing immediately while a model starts or capacity is unavailable. | 2026-11-01 |
| Scale to zero | Avoid paying for a warm GPU during idle periods; deployment overrides must be applied through `prepare2`. | 2026-11-01 |
| Use MedMO-8B-Next | The owner selected the Next checkpoint and replaced the old model. | 2026-11-16 |
| Use measured `nx-d` text sampling | On Next, greedy text settings improved citation and echo behavior relative to the model-card settings in the measured comparison. | 2026-11-17 |
| Keep images on MedMO-8B-Next temporarily | The deployed model does not read images reliably, as measured on 2026-11-16; the owner chose to revisit the model choice later. | 2026-11-16 |
| Separate image questions from history | A previous image answer was copied into a later image answer; image requests use their own context. | 2026-11-03 |
| Keep old library versions until replacements are verified | A failed new index must not interrupt answers from the existing version. | 2026-11-10 |
| Sync the LMS daily | Check for changes once a day and re-embed only files whose listing changed. | 2026-11-04 |
| Use a modular monolith | Clear boundaries, interfaces, and swappable adapters keep changes localized. | 2026-10-29 |
| Test against MariaDB | SQLite can hide foreign-key, trigger, and length defects. | 2026-10-29 |

## 6. Repository layout

```text
.
├── LICENSE                   MIT license
├── Makefile                  Local and CI quality-gate entry points
├── requirements-api.txt      API runtime dependencies
├── .github/                  Workflow definitions and pipeline documentation
├── architecture/             Detailed architecture: 14 function-by-function flows, file catalogues, modular-monolith plan
├── infrastructure/           CI, local backend, production (Compose + observability overlay), Kubernetes
├── scr/                      Backend application and GPU implementation
│   ├── DB/                   Database models and operations
│   ├── controllers/          Application controllers
│   ├── gpu_modal/            Gateway, model serving, and GPU preparation
│   ├── integrations/         Channel and external-system adapters
│   ├── models/               Database and API schemas
│   ├── routes/               HTTP routes
│   ├── shared/               Shared contracts, settings, and prompts
│   └── stores/               Storage, retrieval, orchestration, and providers
├── test/                     Automated checks and tests
└── tools/                    Development, production, and operational tools
    ├── load/                 k6 suite, stateful Raven/Frappe and GPU fakes, question bank, sampler and analyzer
    ├── cluster/              k3s/k3d cluster orchestration (local and server-shadow, not applied)
    └── production/           Release build/install, backup/restore, observability overlay tools
```

The [architecture folder](architecture/README.md) documents every tracked file and traces each flow function by function, with the `path:line` of every function it passes through.

## 7. Getting started (local)

The local backend can run without Raven or Frappe. It uses Python 3.12, a local virtual environment, and Docker for infrastructure. The API, dispatcher, and worker run as host processes. OCR on the host also needs Poppler and Tesseract with language data.

Use the local backend helper from the repository root:

```bash
python tools/dev/local_backend.py init
python tools/dev/local_backend.py up
python tools/dev/local_backend.py migrate
python tools/dev/local_backend.py seed
python tools/dev/local_backend.py api
```

Run the dispatcher and worker in separate terminals:

```bash
python tools/dev/local_backend.py dispatcher
python tools/dev/local_backend.py worker
```

Use `python tools/dev/local_backend.py token` to obtain a development token, and `python tools/dev/local_backend.py down` to stop local infrastructure. The helper's `token` command supports selecting a development user. The API's Scalar interface is available at the local API's `/scalar` path. Local development identity and authentication are restricted to development.

In Scalar, submit `POST /v1/assistant/ask` and inspect the result with `GET /v1/assistant/turns/{request_id}`. The local configuration allows larger test documents than production; it does not change production defaults.

### Environment names

The example environment file contains settings for service authentication, database connections, the model gateway, document limits, and observability. Representative non-secret names are:

- `RAVEN_SERVICE_AUTH_MODE`
- `RAVEN_SERVICE_AUTH_ENVIRONMENT`
- `DATABASE_CONNECTION_MODE`
- `DB_POOL_SIZE`
- `DB_MAX_OVERFLOW`
- `MEDMO_CONTEXT_LENGTH`
- `MEDMO_DEFAULT_MAX_NEW_TOKENS`
- `MAX_IMAGE_BYTES`
- `MAX_UPLOAD_BYTES`
- `MAX_PDF_PAGES`
- `RAG_CHUNK_TOKENS`
- `RAG_CHUNK_OVERLAP_TOKENS`
- `QDRANT_TIMEOUT_SECONDS`
- `BGE_MAX_LENGTH`
- `RAG_METRICS_ENABLED`
- `RAG_TRACE_EXPORT_ENABLED`

Consult the example environment file and the relevant typed settings for the complete configuration. Supply credentials through the approved local or deployment mechanism, never in committed files.

## 8. Testing and quality gates

The Makefile is the shared entry point for local and CI checks.

| Command | Purpose |
| --- | --- |
| `make lint-ratchet` | Enforce the boundary baseline without allowing violations to rise. |
| `make test` | Run the suite; MariaDB-specific tests skip when a disposable database is not configured. |
| `make test-mariadb` | Run the suite against a configured disposable MariaDB; missing configuration fails rather than silently skipping it. |
| `make check-workflows` | Check workflow policy and exercise the policy check's self-test. |
| `make secret-scan` | Scan committed history with redacted output. |
| `make ci` | Run lint, workflow policy, and tests before review. |

The test bar is **0 failed**. Provision a disposable database with `python tools/dev/provision_non_rag_mariadb.py up`, obtain its environment with the helper's `env` command, and set `NON_RAG_MARIADB_CONFIRM` to `synthetic-only` before `make test-mariadb`. Use synthetic data only. Coverage is reported, not gated.

For route tests, inspect `app.openapi()` because router inclusion is deferred. New files must be mapped in the inventory, and slice cycles must remain zero. The ratchet baseline changes only after review.

## 9. CI/CD

The owner decision of 2026-11-24 defines a self-hosted pipeline. The server builds a release from the commit; it does not publish an image to a registry.

| Workflow | Trigger and role |
| --- | --- |
| `checks.yml` | Reusable checks: ratchet, workflow policy, secret scan, and the full suite on disposable MariaDB. |
| `ci.yml` | Branch pushes and pull requests to `dev` or `main`; checks only. |
| `deploy.yml` | Push to `main` or manual dispatch: checks, conditional GPU deployment, release, then production end-to-end checks. |

A root-owned pre-job guard checks the repository, allowed actors, event, fork status, and deployment branch. The runner can invoke only the designated root-owned deployment, rollback, and end-to-end scripts through its privileged rules. Docker membership is root-equivalent, so the allowlist is a critical boundary.

An unexpected end-to-end failure triggers rollback to the previous release. Known failures are recorded with a dated reason; the listed exception is the four-image answer. Automatic rollback refuses a database migration: an operator must restore the labelled backup. Modal deployments are not rolled back automatically.

On 2026-11-25 the host-side check run reported **9592 passed, 0 failed**, workflow policy pass, and a clean secret scan. The runner was not registered as of that date; production is running, but the automated workflows remain queued until registration. See the [CI/CD pipeline](.github/PIPELINE.md) for the full contract.

## 10. Deployment and operations

> [!WARNING]
> Production deployment requires explicit owner approval. Production writes require a recent backup and a rollback path.

Production uses release bundles built by `tools/production/build_release.sh` and installed by `tools/production/install_release.sh`. The deployment process verifies the bundle, stops writers, takes a labelled backup, applies migrations when needed, activates the release, and starts services in the documented order.

Backups cover MariaDB, Qdrant, and original files consistently. Restore and rollback procedures, including the migration exception, are documented in the [production runbook](infrastructure/production/RUNBOOK.md). Use that runbook for actual operations rather than treating this overview as a deployment procedure.

Modal deployment uses `prepare2` only. It prepares model volumes and applies the approved scale-to-zero overrides; do not deploy the inference module directly. `python -m scr.gpu_modal.prepare2 plan` describes the plan. A run can contact Modal and incur cost, so follow the owner approval and operating rules. Run `tools/check_modal_runtime_cost.py` after Modal work. See the [GPU guide](scr/gpu_modal/README.md) for details; where it differs from this README, the newer decisions here apply.

### Kubernetes and load testing (2026-11-25)

Production still runs on docker compose. Kubernetes manifests are ready under [infrastructure/k8s](infrastructure/k8s): a Kustomize base, opt-in components (security with restricted Pod Security, NetworkPolicies, External Secrets and Kyverno policies; autoscaling with KEDA/HPA, VPA and PDBs; cost; observability with PrometheusRules; stateful data; llm-d GPU serving with an `InferencePool` and endpoint picker over SGLang), and overlays `dev`, `staging`, `prod*` and `gpu-llm-d`. `bash infrastructure/k8s/tools/validate.sh` renders every overlay offline and runs kubeconform, kube-linter and the manifest tests; it fails on an empty render. Nothing is applied to a cluster without the owner's decision.

The k6 suite lives in [tools/load/k6](tools/load/k6) (smoke, contract, load, stress, spike, soak, burst). It targets localhost unless `RAG_K6_ALLOW_REMOTE=1`. Measured on 2026-11-25 on the local load rig (fake Frappe and fake Modal), running this branch's image after migrating the rig's populated database to `20261125_int_delivery_cursor`: contract 25/25 checks, load 119/119 answered, stress (3 to 12 questions per second) 809/809 answered with p95 7.3 seconds and no HTTP errors. These figures validate the API contract and the new code under load, not GPU capacity; the rig's fake Frappe covers the mobile path only. See [the results](tools/load/k6/results/2026-11-25-local-rig/RESULTS.ar.md).

### Observability, load testing and orchestration (2026-11-29)

- **Observability on Compose.** `infrastructure/production/observability/compose.observability.yml` adds Prometheus, Grafana, Loki, Tempo, the OpenTelemetry Collector (tail sampling: errors and slow traces kept), Grafana Alloy (container logs, read-only, no Docker socket) and the MariaDB/Redis exporters. Limits total under 2 CPU and 4 GiB. Only `127.0.0.1` ports are published; Grafana is reached over `tailscale serve`, with no new public port and no firewall change. `tools/production/observability_up.sh prepare|up|check|rollback` runs it after a fresh backup. The application exports `rag_*` metrics (stage durations, HTTP RED per route template, job transitions, Frappe, named SQL queries, Qdrant, Redis) and OTLP traces with one span per stage. Prometheus multiprocess mode (`RAG_METRICS_MULTIPROC_DIR`) lets the API keep 4 Uvicorn workers and the gateway 3. Everything is off by default in `compose.yml`; the overlay turns it on.
- **Load testing.** `tools/load/k6` covers 37 of the 41 OpenAPI operations (the other 4 are excluded with a recorded reason, enforced by `test_route_coverage.py`) through mobile, Raven, admin, data, chats, gateway and health journeys, and scenarios from smoke to `breakpoint`, `capacity-steps`, `burst-3500`, `soak`, `chaos` and `recovery`. Raven is driven through a stateful fake (`tools/load/fakes/fake_frappe.py`, Raven 3 shapes, site-timezone stamps) and the GPU through `fake_modal.py` with a modelled L40S (`FAKE_LATENCY=modelled`). `tools/load/question_bank` builds thousands of distinct questions from the indexed excerpts of chosen courses; a run stops rather than repeat a question. `tools/load/sampler.py` and `analyze.py` judge the breaking point on server-side timing (accepted to completed), not client timing.
- **Kubernetes.** Overlays `local-k3s` (k3d on a laptop, fakes included) and `server-shadow` (k3s beside Compose with no students) and `components/observability-stack` are prepared and statically validated with `tools/cluster`. Running k3s on the production server is deferred by the owner; the code stays.
- **AWS.** Branch `orchestration-on-aws` holds Terraform (VPC, EKS, Karpenter, RDS MariaDB, ElastiCache Valkey, S3/EFS/ECR/KMS, Pod Identity, Tailscale connectivity), an Argo CD platform layer and the `aws-prod` overlay with llm-d on L40S (`g6e`). Terraform validate, tflint and Checkov (351 passed, 0 failed, 24 justified skips) pass. No AWS account exists yet; nothing is planned or applied.

## 11. Configuration

Each module owns a typed settings schema with defaults, validation, and one environment variable name per value. Settings are read at the edge and passed into logic. Limits, timeouts, model identifiers, and feature flags are configuration rather than scattered literals.

Examples recorded in the project decisions:

| Setting | Default or specified value | Purpose and date |
| --- | --- | --- |
| `RAVEN_LIBRARY_MIN_RERANK_RELEVANCE` | `0.1` | Reranker relevance floor, 2026-11-03. |
| `RAVEN_JOB_QUEUE_MAX_WAIT_SECONDS` | `480` | Maximum accepted question wait, 2026-11-01. |
| `RAG_LMS_SYNC_INTERVAL_SECONDS` | `86400` | Daily LMS sync, 2026-11-04. |
| `RAVEN_LMS_CHANGE_POLL_ENABLED` | `false` | Modified poller off by default, 2026-11-04. |
| `RAVEN_LIBRARY_MODEL_READY_TTL_SECONDS` | `120` | Fresh verified readiness for worker GPU claims, 2026-11-08. |
| `RAVEN_HISTORY_ASSISTANT_MAX_WORDS` | `80` | Condensed earlier assistant answers, 2026-11-05. |
| `RAVEN_CHAT_ANSWER_MIN_TOKENS` | `48` | Study-answer minimum, 2026-11-08. |
| `RAVEN_CHAT_ANSWER_TEMPERATURE` | `0` | Measured greedy text setting, 2026-11-17. |
| `RAVEN_INBOX_REPLY_IN_NEW_THREAD` | `false` | Optional new-thread behavior, locally built and off by default, 2026-11-09. |
| `RAG_METRICS_ENABLED` / `RAG_METRICS_BIND` / `RAG_METRICS_PORT` | `false` / `127.0.0.1` / `9108` | Private Prometheus exporter; the observability overlay enables it, 2026-11-29. |
| `RAG_METRICS_MULTIPROC_DIR` | empty | Prometheus multiprocess directory (tmpfs) so several Uvicorn workers share one exporter, 2026-11-29. |
| `RAG_OTEL_EXPORT` / `RAG_OTEL_SAMPLE_RATIO` | `off` / `1.0` | OTLP trace export to the collector; the collector does tail sampling, 2026-11-29. |

Deployment overrides can differ from code defaults. In particular, the 2026-11-08 release set the search query source to both while its code default was question only. Check the active configuration and current decisions before changing behavior.

## 12. Measured performance

### GPU baseline: 2026-11-24

The baseline used one L40S container, 18,000 distinct library-derived questions across 148 courses, real retrieval and one generated answer per question. It excluded turn analysis, attachment questions, and summaries. Each concurrency step ran for 180 seconds. These are measurements of that workload, not a general capacity guarantee.

| Concurrent requests | Questions per second | p50 seconds | p95 seconds | Errors |
| ---: | ---: | ---: | ---: | ---: |
| 15 | 2.76 | 4.7 | 12.1 | 0 |
| 33 | 3.40 | 8.4 | 18.6 | 1 |
| 63 | 3.56 | 13.9 | 46.4 | 0 |
| 96 | 3.73 | 15.9 | 76.5 | 0 |
| 129 | 3.78 | 19.7 | 118.9 | 1 |
| 192 | 4.18 | 52.1 | 70.1 | 0 |
| 255 | 4.54 | 69.1 | 85.7 | 0 |

The owner's capacity criterion was p95 at most 10 seconds. It was not met even at 15 concurrent requests, placing measured capacity under that criterion below 2.8 questions per second. The observed absolute throughput approached 4.5 questions per second.

The measured bottleneck was the KV cache: utilization reached 0.87–0.88 from the 96-concurrent step, with about 45 requests running and the internal queue reaching 209. The roughly 165,882-token pool divided by roughly 3,300 tokens per request implies about 48 simultaneous requests. Retrieval p50 remained below 0.8 seconds. The report also estimates a separate prefill constraint near 3.3 questions per second under those prompt conditions; it requires confirmation after KV improvements. The full baseline report is internal and is not published in the repository.

### Quality measurements

- On 2026-11-08, the combined query source improved Recall at 5 from 0.791 to 0.884 in the Sudan evaluation, with 12 wins and 4 losses.
- Harness² round 1, recorded in the project decisions, used 201 labelled cases: a turn-analysis change raised recall from 89.9% to 95.3%, and a language-rule change reduced echo from 3 of 200 to zero.
- On 2026-11-17, a blind 200-case judge comparison scored `nx-d` at 1.641 versus 1.631 for the comparison settings; 56 answers were better, 56 worse, and 88 tied. Invented facts occurred in 13 versus 17 answers.
- On 2026-11-19, two local changes raised a judged mean from 1.602 to 1.659 and reduced inventions from 21 to 15 across 205 development cases. Held-out recall rose from 90.2% to 92.4%. These were local measurements, not a claim of deployment.

## 13. Security

- Keep credentials and secrets out of Git and reports.
- Service-to-service authentication uses service signing and a replay store where configured.
- The model gateway and application API use private network paths.
- Student file access is scoped to the owner and course; students cannot delete public course material.
- Do not use browser or desktop computer control for project operations. Follow the human-operated handoff where such interaction is necessary.
- Production changes need owner approval, a current backup, and a rollback path.

## 14. Contributing

Work locally on `mvp-0.0.2`, then use the reviewed branch flow through `dev` to `main`. Never force-push. Update `main` only on the owner’s instruction, using the same commits as `dev` after verification by fast-forward. Ask the owner before a push. Once the runner is registered, any push to `main` triggers production deployment.

For each change:

1. Keep the feature within its business slice and expose a small public API.
2. Define consumer-owned interfaces for external dependencies; wire adapters at the composition root.
3. Make providers swappable without changing business callers.
4. Use typed, validated settings and shared vocabularies instead of repeated literals.
5. Validate HTTP, queue, stored JSON, and cross-slice data with explicit schemas.
6. Keep requests stateless and work idempotent, bounded, and safe across processes.
7. Give modules one responsibility, reuse shared logic, and test behavior near its implementation.
8. Keep the boundary ratchet from rising, maintain zero slice cycles, and update the inventory for new files.
9. Run the applicable quality gates and review the resulting changes before requesting a merge.

### Maintainers

BDC

## 15. License

This project is licensed under the MIT License. See [LICENSE](LICENSE).
