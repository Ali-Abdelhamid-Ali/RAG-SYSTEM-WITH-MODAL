# RAG load tests — NOT EXECUTED — requires an approved paid allocation

> **None of these scripts has ever been run, against anything.** They exist so
> that the first approved run measures the right things in the right way. The
> paid budget is spent and its window has expired (CLAUDE.md §2.1); a load test
> pointed at the live GPU would burn what little remains in minutes. Running
> one needs a separately approved, fresh allocation manifest first.
>
> The SLO targets are **not chosen**. Every pass/fail verdict below is
> `<DECISION REQUIRED>` until the user sets it; the scripts print
> "no verdict" rather than inventing a threshold. The canonical markers are in
> `claude-code-system-design-prompt.md` §1.

Design record: `docs/adr/0002-gpu-isolation-and-inference-gateway.md` §11.
`discrete_event_load_model.py` in this directory is a separate synthetic model
and is unrelated to these scripts.

## Files

| File | What it is |
|---|---|
| `locust_steady.py` | Steady load — the knee-finding run. |
| `locust_spike.py` | A sudden spike over a baseline. |
| `locust_ingestion_burst.py` | Bulk ingestion during live chat; checks chat inter-token latency. |
| `locust_gpu_kill.py` | The GPU pool stopped mid-test **by the operator**, then restored. |
| `rag_locust_common.py` | The one Locust user, the load shape and the safeguard wiring. Imports Locust. |
| `rag_loadtest_guard.py` | Pure safeguards and the cost estimate. No Locust, no network. |
| `rag_loadtest_plan.py` | Pure go/no-go decision combining scenario and safeguards. |
| `rag_workload.py` | Pure request synthesis, scenario parameters, response classification. |

The pure modules are tested in `test/tools/loadtests/`. Locust is **not** a
project dependency and is not installed; the Locust-facing files are checked by
parsing them, never by importing them.

## What the scripts target, and why that needs guarding

They drive the **model gateway** (`/v1/embeddings`, `/v1/rerank`,
`/v1/chat/completions`) with a gateway API key in development (Bearer) mode.
Each simulated student asks a question the way the application does: a search
embedding, a rerank of 50 candidates, then a streamed answer of up to 512
tokens.

The gateway is in front of a GPU on Modal that bills by the second, and it is
**not** in front of the serving cost ledger: `scr/model_cost_ledger.py` is
enforced in the application's model clients, and the gateway reserves units only
when `RAVEN_EVALUATION_BUDGET_V2_ENABLED=true`
(`scr/gpu_modal/gateway/app.py:531-532`). A gateway-direct load test reserves
nothing anywhere. Hence the safeguards.

A gateway in signed production mode refuses Bearer keys, so these scripts can
only drive a development-mode gateway or a rig built for testing. That is a
further natural barrier, not a substitute for the ones below.

## Safeguards — all enforced before Locust spawns a user

When Locust imports a scenario file, `install()` evaluates every safeguard,
prints the report (including the cost estimate) and exits with status 2 on any
refusal. Nothing is sent.

| # | Safeguard | Variable |
|---|---|---|
| 1 | **Explicit target.** No default anywhere; the Locust user class has no `host`. | `RAG_LOADTEST_TARGET` (base URL, no path, no credentials) |
| 2 | **Modal-looking targets refused** — any host label containing `modal` — unless a *second* confirmation repeats the exact host name. A boolean would be too easy to leave set. | `RAG_LOADTEST_CONFIRM_MODAL_HOST=<that host>` |
| 3 | **Separate acknowledgement**, an exact phrase. Required for *every* target, including localhost: the target check cannot see through a gateway to the paid GPU behind it. | `RAG_LOADTEST_ACKNOWLEDGE=I-HAVE-AN-APPROVED-PAID-ALLOCATION` |
| 4 | **Bounded duration and a cost ceiling.** The run time must be declared, and must equal Locust's `--run-time`; the operator declares the most the run may spend, and the run is refused if the estimate's upper end exceeds it. | `RAG_LOADTEST_RUN_TIME_SECONDS`, `RAG_LOADTEST_MAX_COST_USD` |
| 5 | **Estimated cost printed before starting** (below). | — |
| 6 | **University assets are never a target**, with no override (CLAUDE.md §1.2). | — |
| 7 | **`--host` must equal the declared target** (checked at Locust's `init`, again at `test_start`), and the run must be **`--headless`**: the web UI could change the host after the check. | — |
| 8 | **Every decision is a required parameter.** Think time, user counts and burst shape have no defaults; a missing one refuses the run and names itself. | see below |
| 9 | The API key is required and **never printed**. | `RAG_LOADTEST_GATEWAY_API_KEY` |
| 10 | **The scripts never stop, start or deploy anything.** The GPU-kill scenario tells the operator when to act. | — |

### The cost estimate

Modal bills container-seconds, not calls (CLAUDE.md §2.3), so the estimate is
wall-clock based:

```
GPU-seconds (low)  = (run time + scale-down window) x GPU containers
GPU-seconds (high) = low + 160.791 s x GPU containers      (cold start, upper observation)
USD                = GPU-seconds x $0.000222               (L4, GPU only)
```

| Input | Value | Source |
|---|---|---|
| L4 price | $0.000222/s, GPU only, checked 2026-10-04 | `docs/implementation/unified-rag-plan.md:296` — **price-list arithmetic, not a bill** |
| scale-down window | 600 s (override `RAG_LOADTEST_SCALEDOWN_WINDOW_SECONDS`) | `scr/gpu_modal/query_path_inference/config.py:115` |
| GPU containers | 1 (override `RAG_LOADTEST_GPU_CONTAINERS`) | `max_containers=1` enforced, `deployment.py:92-93` |
| cold start | 70.610 s and 160.791 s, **not measured for this purpose** | `docs/modal-warm-floor-tradeoff.md` §4 |

**Not included:** Modal CPU and memory (the container's request is not
configured, so unknown), any region multiplier, the warm floor's own continuous
cost outside the run (about $0.80/hour while deployed), and the gateway,
application, database and Redis infrastructure. The figure is a floor on what a
run costs, not a forecast.

## Scenarios and their parameters

Common to all: `RAG_LOADTEST_THINK_TIME_SECONDS` — the mean of an exponential
think time, **`<DECISION REQUIRED: think time>`**; the brief's 120 s is an
illustration and is not a default. `RAG_LOADTEST_PROFILE` = `evidence`
(default) or `ceiling`. `RAG_LOADTEST_HISTORY_MESSAGES` = 0..20 (default 0;
how much history real questions carry is **unknown**). `RAG_LOADTEST_SEED`
(default 20261005). `RAG_LOADTEST_QUESTION_FILE` (default: the evaluation
fixture).

| Scenario | Required parameters |
|---|---|
| steady | `RAG_LOADTEST_USERS`, `RAG_LOADTEST_SPAWN_RATE` |
| spike | `RAG_LOADTEST_BASE_USERS`, `RAG_LOADTEST_SPAWN_RATE`, `RAG_LOADTEST_SPIKE_USERS`, `RAG_LOADTEST_SPIKE_AT_SECONDS`, `RAG_LOADTEST_SPIKE_WINDOW_SECONDS` (`<DECISION REQUIRED: burst window>`), `RAG_LOADTEST_SPIKE_HOLD_SECONDS` |
| ingestion_burst | steady's, plus `RAG_LOADTEST_INGESTION_USERS`, `RAG_LOADTEST_INGESTION_AT_SECONDS`, `RAG_LOADTEST_INGESTION_DURATION_SECONDS`, `RAG_LOADTEST_INGESTION_PRIORITY` (`batch` or `absent`), optional `RAG_LOADTEST_INGESTION_HYBRID` |
| gpu_kill | steady's, plus `RAG_LOADTEST_KILL_AT_SECONDS`, `RAG_LOADTEST_RESTORE_AT_SECONDS` |

**Ingestion priority — run it both ways.** No application code sends
`X-RAG-Priority` today (ADR 0002 §4), so the library worker's traffic is
classed `interactive`. `absent` reproduces that; `batch` exercises the gateway's
reserve. The difference between the two runs is the value of the one-line fix.

**GPU kill — what the run will reveal.** After the upstream stops, a chat
request first meets the gateway's readiness gate. A transport-level failure is
retried inside the cold-start budget — up to `GATEWAY_COLD_START_RETRY_BUDGET_SECONDS`
(300 s) — before a `503 not-dispatched` (`scr/gpu_modal/gateway/app.py:798-824`),
and concurrent requests wait on the same singleflight lock. So the first
failures may be slow, and the breaker (5 consecutive failures, then 30 s open)
only makes refusals fast after that. How fast the outage becomes fast refusals
is exactly what this scenario measures; no number is predicted here. Restoring
a stopped Modal app is a cold start, which is paid.

## Realistic workload — what is evidence and what is not

| Element | Value | Status |
|---|---|---|
| Questions | the 30 prompts of `test/evaluation/ophthalmology_questions.v1.json`, 25..109 bytes | real text, but curated evaluation questions — **not a student question log**, which does not exist |
| Context | chunks of 600..2,058 bytes, up to 5 kept inside an 8,000-byte budget | `docs/implementation/retrieval-quality-offline-20261005.md` §3-4 — an **8-chunk development corpus**; the mechanism (keep 5, byte budget binds) is the production one |
| Rerank window | 50 candidates | `rerank_top_k_in`, `query_path_inference/config.py:206` |
| Answer | `max_tokens` 512, streamed | `scr/prompt_budget.py:120` |
| Ingestion batch | 16 texts | `scr/stores/library/chunk_provenance.py:29` |
| `ceiling` profile | a 7,552-byte prompt | bytes ≥ tokens (`scr/prompt_budget.py:189-206`), so ≤ 7,552 tokens; the true token count is lower and **unknown without the tokenizer** |
| Prompt tokens | read back from each response's `usage` | requested with `stream_options.include_usage`; SGLang 0.5.19 support **to verify** on the first run |
| Think time distribution | exponential | a modelling choice; the mean is a decision |

Each request is classified by the gateway's documented contract:
`ok`, `refused_not_dispatched` (429/503 with `X-RAG-Dispatch-State:
not-dispatched` — requeue-safe, the graceful outcome), `upstream_error` (other
5xx — ambiguous), `client_error`. TTFT is measured to the first content-bearing
SSE event and inter-token latency as gaps between content events — the same
definitions as the gateway's own histograms
(`scr/gpu_modal/gateway/telemetry.py:152-168,240-246`).

## Running one, once approved

1. Approved allocation in hand; `tools/check_modal_runtime_cost.py` run first
   (exit 2 is **not** an all-clear).
2. A separate virtual environment with Locust installed (not the project's).
3. All variables above exported; then, from the repository root:

```bash
locust -f tools/loadtests/locust_steady.py --headless \
    --host "$RAG_LOADTEST_TARGET" --run-time "${RAG_LOADTEST_RUN_TIME_SECONDS}s"
```

Run a single Locust process (no master/worker split): the per-phase summary is
collected in-process. Afterwards, run `tools/check_modal_runtime_cost.py` again
and stop anything the run left warm.

## SLO targets — `<DECISION REQUIRED>`

| Verdict | Variable | Marker |
|---|---|---|
| TTFT p95 | `RAG_LOADTEST_SLO_TTFT_P95_SECONDS` | `<DECISION REQUIRED: TTFT p95 target>` |
| inter-token latency p99 | `RAG_LOADTEST_SLO_ITL_P99_SECONDS` | `<DECISION REQUIRED: inter-token latency p99 target>` |
| interactive error rate | `RAG_LOADTEST_SLO_ERROR_RATE` (fraction) | `<DECISION REQUIRED: error rate target>` |

Unset means the summary prints the measured percentiles and "no verdict".
