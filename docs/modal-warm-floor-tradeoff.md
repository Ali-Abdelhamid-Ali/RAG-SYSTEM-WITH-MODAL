# The warm-container floor on `rag-query-path-inference`

This records a cost exposure, the reason the floor that causes it was pinned,
and the one explicit way to opt out of it. It is a configuration document; it
authorises no deployment and no paid call.

## 1. The exposure

`scr/gpu_modal/query_path_inference/config.py` declares
`min_containers: int = Field(1, ...)`. `min_containers` is a Modal autoscaler
**floor**, not a reaction to load: while the app is deployed, Modal keeps that
many containers up regardless of traffic. The container holds an L4, so the app
bills continuously, **even with zero application calls**. (The 2026-10-05 debug
session `rag-interactive-debug-20261005` is the case in point for its idle tail
only: before that tail it did dispatch paid calls, with no ledger configured —
see `docs/modal-runtime-cost-checklist.md` §1 and CLAUDE.md §2.3, corrected
2026-10-06.)

Two things make this easy to miss.

* `modal app list` shows tasks, not settings. An app sitting at the floor looks
  like any other deployed app, and an app at zero tasks hides its floor
  entirely. `tools/check_modal_runtime_cost.py` reports this limitation
  explicitly, and `docs/modal-runtime-cost-checklist.md` §3 records it.
* `scr/model_cost_ledger.py` guards paid **calls**. A container that is merely
  up consumes no ledger units while costing money, so an exhausted-looking
  ledger and a growing bill are entirely compatible.

At the published L4 rate used elsewhere in this repository — $0.000222/second,
GPU-only, checked 2026-10-04 (`docs/implementation/unified-rag-plan.md`) — a
warm floor costs roughly **$0.80/hour, $19.18/day** before CPU, RAM or any
region multiplier. These are arithmetic from a public price list, not a bill.

## 2. Why the floor was pinned, and what that pin actually protected

`deployment.py:server_options` originally hard-required the tuple `(1, 1, 0)`
and rejected every override. Reading the surrounding intent, that one check was
carrying two claims of very different strength.

**`max=1`, `buffer=0` is a real invariant.** One L4 co-hosts SGLang (MedMo 8B
FP8) plus a BGE-M3 embedder plus a BGE reranker inside a single Uvicorn worker.
`QueryPathSettings` separately validates `uvicorn_workers == 1` and
`sglang_tensor_parallel_size == 1`, and the one-off diagnostic app is pinned to
`min_containers=0` with the comment that it "must never reserve a second warm
L4 alongside the serving server". A ceiling above one replica, or any buffer
replica, breaks that design. This is refused unconditionally and was not
touched.

**`min=1` is a deliberate serving choice, not an invariant.** The evidence that
it is a preference rather than a protected constraint:

* `scr/gpu_modal/query_path_inference/README.md` lists
  `min/max/buffer_containers` = `1 / 1 / 0` under "Change only after", with the
  gate "**A cost and saturation review**" — the floor was pinned *pending* a
  cost review, which is precisely the review this document performs.
* The field's own description says "fixed at one **pending measurements**", and
  the module docstring says "These are starting values supplied by the user,
  not measured capacity claims."
* `server_options`' own comment distinguishes "Generic settings remain
  reusable; this accepted deployment **profile** does not" — the check was
  guarding an accepted deployment profile, an approval artefact.
* Decisively, **no warm-container latency receipt depends on it.**
  `QueryPathSettings.runtime_measurement_requirements()` still lists "Measure
  cold-start duration before asserting `startup_timeout_seconds` is
  sufficient", and `validate_runtime_measurements` reports "cold-start duration
  remains unmeasured". No acceptance manifest, receipt or evidence document in
  `docs/` or `.cache/` requires a warm container. The latency figures in
  `RAG_IMPLEMENTATION_PLAN.md` that *are* marked warm-only (415/561 ms;
  832/1,685 ms) are development **retrieval** measurements, and the plan
  explicitly **excludes** its cold observations from those percentiles rather
  than relying on a warm floor to prevent them.

So the floor protects a student from a cold model load. That is a real concern,
but it is a latency preference with an unmeasured magnitude — not a readiness,
fencing or evidence invariant. The enforcement was therefore kept and the
*cost* made explicit and opt-in, rather than the pin being flipped.

## 3. The opt-out

Two settings, which must agree:

```
RAG_QUERY_ALLOW_SCALE_TO_ZERO=true
RAG_QUERY_MIN_CONTAINERS=0
```

`RAG_QUERY_ALLOW_SCALE_TO_ZERO` accepts **exactly** `true` or `false`
(case-insensitive, surrounding whitespace stripped), mirroring
`scr/shared/env_flags.strict_boolean`. Any other spelling refuses to start.

`server_options` enforces all of the following, before Modal registers the app:

| Configuration | Result |
| --- | --- |
| default (`min=1`, gate off) | accepted — the serving profile, unchanged |
| `min=0`, gate **off** | refused: the floor cannot be dropped silently |
| `min=0`, gate **on** | accepted — the non-serving profile |
| `min=1`, gate **on** | refused: a half-applied opt-out would still bill |
| any `max≠1` or `buffer≠0` | refused unconditionally, gate or no gate |

Nothing in the repository currently sets any `RAG_QUERY_*` variable — no compose
file, env file, or deploy script. The declared defaults are what actually run,
which means **the serving profile with its warm floor remains the default** and
scale-to-zero only happens where an operator deliberately sets both values.

## 4. What scaling to zero costs

This is the trade-off the opt-out buys, stated so it is visible rather than
implied.

**Cold start is unmeasured on this stack.** The first request after the app
scales to zero pays container scheduling, image pull, volume mount, SGLang
weight load for MedMo 8B FP8, and the co-resident BGE-M3 and reranker loads.
The nearest evidence in the repository is `RAG_IMPLEMENTATION_PLAN.md`'s
70.610-second cold retrieval observation and 160,791 ms first cold index;
`startup_timeout_seconds` is budgeted at 900. A cold start of 70–160 s is the
honest expectation, and it may be worse — it has not been measured here.

Consequences an operator should expect:

* **A student would wait through that load.** `end_to_end_timeout_seconds` is
  600 s and `llm_timeout_seconds` 600 s, so a cold start is unlikely to time the
  request out, but 70–160 s before the first token is not a serving experience.
  This is the reason the floor is the default for actual serving.
* **The gateway's cold-start retry becomes the normal case.** See §5.
* **Idle cost does not vanish; it becomes bursty.** `scaledown_window_seconds`
  defaults to 600, so after the last request the container stays up ten more
  minutes — about $0.13 per burst at the published rate. Consecutive requests
  inside that window reuse the warm container and pay no cold start. Lowering
  the window (minimum 2 s) trades more cold starts for less idle.
* **The arithmetic strongly favours zero for a non-serving phase.** A warm
  floor costs the equivalent of roughly 540 cold starts per day
  (86,400 s ÷ 160 s). Below that request volume — and a repair-and-testing phase
  is nowhere near it — scale-to-zero is cheaper, and at zero traffic it is the
  difference between $19/day and $0.

**Guidance.** Enable the gate for repair, testing and any paused phase: there is
no student to protect and the warm floor is pure loss. Disable it — the default
— for any student-facing serving deployment, and treat the cold-start
measurement in `runtime_measurement_requirements()` as a prerequisite before
anyone argues the floor is unnecessary for serving too.

## 5. Interaction with the gateway's cold-start retry

`scr/gpu_modal/gateway/app.py` retries upstream 503s inside a
`cold_start_retry_budget_seconds` window (default **300 s**) for up to
`cold_start_retry_max_attempts` (default **24**) attempts. The **budget** is
the operative bound: the backoff schedule exhausts 300 s before attempt 23 can
be dispatched, so the nominal 24 overstates what is reachable (§5.1). If
scaling to zero makes cold starts routine, this path stops being an exception.
It behaves differently per route, and the ledger consequences differ.

* **Generation is never retried.** Both chat-completion dispatch sites pass
  `retry_upstream_503=False`, because a POST that may have begun work cannot be
  safely repeated. A cold start therefore surfaces on the generation path as the
  readiness gate's bounded wait, not as repeated generations. Good.
* **The readiness probe under-counts.** `_MedMoReadinessGate.ensure_ready`
  reserves one ledger unit up front (`attempt=1`) and then calls
  `_evaluation_allocation(..., attempt=None)` on each subsequent loop pass,
  which revalidates the allocation but **reserves nothing**. So every readiness
  GET the 300 s window allows — up to `cold_start_retry_max_attempts` nominally,
  fewer in practice because the budget runs out first (§5.1) — is dispatched
  against a single reserved unit. The probes are cheap health GETs, so the money
  is in the GPU runtime they wait on, which the ledger does not measure at all.
* **Embeddings, hybrid embeddings and rerank are charged at most twice.**
  `relay_json` defaults to `retry_upstream_503=True`, and
  `_post_with_cold_start_retry` follows the two-charge policy documented at
  `DISPATCH_CHARGE`: one `dispatch` unit committed before the first upstream
  request, and one `cold-start` unit committed before the first *retry* — the
  container boot that the first 503 proved is running — and never another,
  however many further attempts the backoff window allows. One student-visible
  embedding or rerank call that lands on a cold container therefore commits **at
  most 2 ledger units**, not one per attempt. `_evaluation_allocation` is still
  consulted on every pass, so the approved allocation is revalidated before
  every upstream request even when that pass commits nothing new.

  This supersedes an earlier reading recorded in this document, kept because the
  conclusion drawn from it is addressed in §5.1: reservation **per attempt**
  meant one cold start could consume up to `cold_start_retry_max_attempts`
  units, exhaust the category cap and block legitimate dispatch. That is no
  longer how the path is priced.

**Net effect on ledger accuracy.** The ledger counts reservations, not cost. It
still cannot see container runtime — the exposure this document exists for —
and the readiness path still under-counts. What changed is the direction that
mattered for money: the two-charge policy prices a cold start as exactly one
extra unit, which is nearer to what Modal bills than either per-attempt
reservation or silence. Scaling to zero does not make the ledger wrong where it
was right; it widens a gap that was already there in one direction and closes
one in the other. One consequence remains worth acting on, and it is not in this
file's ownership:

* reserving per readiness probe, or declaring probes explicitly free, would make
  the under-count deliberate rather than incidental.

It lives in `scr/gpu_modal/gateway/**`, which this change does not own; it is
reported, not applied.

### 5.1 Superseded: lowering `GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS`

This document previously argued, in §5 above, for lowering
`GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS` from its default of 24 in order to bound
the embedding/rerank over-count. **That argument no longer holds.** It is
recorded here rather than deleted because the attempt ceiling still looks like a
cost lever to anyone reading the retry loop for the first time, and because the
reason it is not one is the whole substance of the correction.

1. **The attempt count is no longer the cost lever.** Exposure is bounded by the
   two-charge policy in `scr/gpu_modal/gateway/app.py`: one `dispatch` unit plus
   at most one `cold-start` surcharge, so one logical gateway request commits
   **at most 2 ledger units regardless of how many retries run**. It previously
   committed up to one per attempt — up to N. Lowering the ceiling now buys
   bounded *waiting*, not bounded spend.
2. **Attempts 23 and 24 were never reachable.** `app.py` sleeps
   `min(2 ** (attempt - 1), 16, remaining)` between attempts, so the wait
   accumulates 1, 2, 4, 8, 16, 16, … seconds. Against the 300 s
   `cold_start_retry_budget_seconds` default, 287 s of pure waiting has elapsed
   before attempt 22 is dispatched, and the budget expires during the wait that
   follows it — with **zero** upstream latency counted. The budget, not the
   attempt ceiling, is the real bound; 24 merely overstates it.

**Why 24 was nevertheless kept, rather than trimmed to the reachable range.**
The ceiling is load-bearing in the opposite direction: it must not stop the
sequence before a real cold start has finished. The nearest cold observations in
this repository are 70.610 s and 160.791 s (`RAG_IMPLEMENTATION_PLAN.md`, quoted
in §4). **Neither is a measured cold start on this stack** —
`validate_runtime_measurements` still reports cold-start duration as unmeasured
— so this is a sample of two numbers recorded for something else entirely.
Cumulative backoff first passes 160.791 s between **159 s and 175 s** of
accumulated waiting: 159 s is the last dispatch a ceiling of 14 would permit and
175 s the last a ceiling of 15 would. So a ceiling at or below 14 would turn that
exact observed cold start into a student-visible failure, and the first ceilings
that clear it (15, 16, 17) leave only **9 %, 19 % and 29 %** headroom over it.
Trimming a ceiling that costs nothing to raise, against evidence that thin, buys
a failure mode and no saving.

> `scr/gpu_modal/gateway/config.py` records the same two thresholds — 159 s and
> 175 s, and the same 9–29 % headroom range — as attempts 13 and 14 and ceilings
> 14–16. Attempt *n* is dispatched after *n−1* sleeps, so by the dispatch-time
> convention that file's own attempt-22 figure uses, 159 s is attempt 14 and
> 175 s is attempt 15; its labels in that one sentence are one low. The seconds,
> the headroom percentages and the conclusion are unaffected. Reported here, not
> reconciled: that file is not owned by this change, and the behaviour it
> describes — the default of 24 — is correct.

**Why the pinned `24` in the deployment files was left alone.**
`.env.example` and `scr/gpu_modal/docker-compose.yml` both pin
`GATEWAY_COLD_START_RETRY_MAX_ATTEMPTS=24`, which equals the code default.
Lowering the code default would therefore have changed nothing in any
deployment that uses those files, while making the documented default disagree
with what the files inject — an inert change that desynchronises the contract.

## The ledger is opt-in (M4.12, 2026-10-12)

The owner decided on 2026-10-12, choosing verbatim «مفيش ledger في أي مكان»
("no ledger anywhere"), that `scr/model_cost_ledger.py` no longer refuses when
nothing is configured. With `RAVEN_MODEL_COST_LEDGER_PATH` unset, every paid
call runs unmetered and is only counted (`rag_paid_calls_total{category,site,ledger_mode}`
and the `paid_call` log event); a configured envelope is still enforced and
fails closed. No cap remains in code, so the Modal workspace budget
(Billing → Budgets) is the only money guard, and
`tools/check_modal_runtime_cost.py` is still required after any Modal work.
Everything above about idle seconds applies unchanged: the counter, like the
ledger, sees calls, not seconds.
