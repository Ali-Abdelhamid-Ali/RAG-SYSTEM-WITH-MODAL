# CLAUDE.md

RAG study assistant for medical students, embedded in Frappe/Raven. Read this before
touching anything. Every claim below is cited to a file, and where a figure is an
estimate rather than a measurement it says so. CLAUDE-MARKER: verified-2026-10-06.

Correct this file when the code moves. A stale line here is worse than a missing one.

---

## 0. Language (the user's standing rule, 2026-10-11)

Every reply, report, question and summary to the user is in **Arabic only**. English
technical terms stay in **English as-is**: code, identifiers, file paths, commands,
product and library names, and standard terms (API, endpoint, commit, PR, CI/CD,
embedding, rerank, Docker, ...). Documents written for the user or their project
manager are Arabic too, unless the user asks otherwise. **Every agent and subagent
writes its reports and messages in Arabic too** (the user's rule, 2026-10-11); code,
paths, commands and technical terms stay English inside the Arabic text.

## 1. Irreversible-harm rules

### 1.1 Never run these git commands

`git clean`, `git checkout --`, `git restore`, `git stash`.

Large parts of this repo are **untracked**, so those commands delete work with no
recovery path:

- `docs/` — 0 files tracked (`git ls-files docs/ | wc -l` → 0).
- `.github/` — 0 files tracked. All three CI workflows are untracked.
- `Makefile` and this file. `MANUAL_TEST_GUIDE.md` and `RAG_IMPLEMENTATION_PLAN.md`
  are **absent from the working tree** (neither tracked nor present, checked
  2026-10-06 with `ls` and `git ls-files`); the surviving copies are in
  `.cache/recovered-20261005/` (`MANUAL_TEST_GUIDE.md.20261004-original`,
  `MANUAL_TEST_GUIDE.md.20261005-2059-latest-surviving`,
  `RAG_IMPLEMENTATION_PLAN.md.20261004-latest-surviving`, with `SHA256SUMS`). Whether
  to restore them is **the user's decision, pending**; do not restore or delete them.
- **10 of the 21 Alembic revisions** are untracked: `20261005_rag_library_core.py`
  through `20261014_local_identity_boundary.py`.
- Whole `scr/` modules: `scr/stores/library/`, `scr/model_cost_ledger.py`,
  `scr/prompt_budget.py`, `scr/operational_metrics.py`, `scr/shared/env_flags.py`,
  `scr/DB/models/rag_library.py`, `scr/integrations/library_*.py`, and ~20 more.
- Most of `test/scr/stores/library/`, `test/scr/test_paid_call_dispatch_sites.py`,
  `test/scr/test_platform_import_isolation.py`, and ~70 other test files.

No commits and no `git add` unless the user asks for them.

**Backups** (decision, this project's operating rule): never beside the original.
**The scratchpad is not durable.** Every scratchpad backup made on 2026-10-05/06 was
wiped by macOS after about three days (found empty on 2026-10-11, e.g. the
library/retrieval pass's OpenAPI "before" snapshot), so the scratchpad is for
throwaway output only. Before editing or deleting a file, copy it to
`.cache/deleted-archive-20261005/<pass>-<date>/pre-change/<original relative path>`,
record it in that pass directory's `MANIFEST.tsv` (kind, tracked|untracked, path,
note), append its hash to `.cache/deleted-archive-20261005/SHA256SUMS`, and finish
with `shasum -c SHA256SUMS` in that directory. **Verify a restore by content marker,
not by size** — a truncated or overwritten file very often has a plausible size.

### 1.2 University assets are read-only

Do not connect to the university's server or database from any session. The reason is
not politeness: making the connection requires reading credentials that must never be
read, and any accidental write to their schema is irreversible. Never print a value
from `.env`, `.env.docker`, `*.runtime.env`, or
`infrastructure/raven_isolated/.service-auth/*.json`.

`docs/integration/README.md:3-5` is the standing statement of this rule, and
`docs/integration/verify_raven_schema.sh` is the read-only fingerprint script
**for the user to run**, never from here (it has a `--selftest` that connects to
nothing).

**Our schema is now a separate database with zero foreign keys into theirs.**
`alembic/versions/20261014_local_identity_boundary.py` dropped **14 foreign keys
across 10 tables** into ERP `tab*` tables (9 `ON DELETE CASCADE`, 2 `SET NULL`,
3 `RESTRICT`) and replaced the 5 implicit InnoDB indexes those keys had created.
A `RESTRICT` reference from our row into `tabUser.name` meant our data could refuse
the university's own `DELETE` of its own user — exactly the change this project is
not permitted to make.

Identity is now resolved **through our API** by the anti-corruption layer in
`scr/integrations/`, at write time, not by InnoDB
(`scr/DB/external_user.py:1-38`). `scr/DB/external_user.py:64-80` keeps
`tabUser` only as reference-only DDL in its own `MetaData`, unreachable from
`Base.metadata`, so it is structurally not an FK target.
`scr/DB/external_user.py:55-58` `is_external_erp_table()` is the single predicate
for "this table is theirs, not ours".

**Raven source patches.** `infrastructure/raven_frontend/patches/` holds **8** patch
files, applied as one concatenated chain against the single reviewed Raven revision
`fac2b927982cd2fb84c032715ebd6e4aafc9ea3f`
(`infrastructure/raven_frontend/apply_raven_bridge_patch.sh:8-13,28-31`; a mismatch
is a hard refusal). **Three of the 8 modify Raven's own backend application code** —
`0001` adds a whitelisted method plus a DocType JSON field, `0003` extends
`send_message_with_attachments`, `0002` republishes `message_edited` with
`after_commit=True` (`docs/integration/01-raven-feature-inventory.md:642-662`; note
that section's heading says "Two" while its body lists three and its closing line
says "all three" — the body is right). The standing decision is to minimise and
document these; each one re-opens on any Raven upgrade.

The bridge itself is a **standalone Frappe app** (`pyproject.toml:21-22`
`[tool.bench] app_name = "raven_chat_bridge"`, with `modules.txt` and `hooks.py`
under `infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/`), which is why
bridge behaviour is added by installing an app rather than by patching Raven again.

---

## 2. Cost rules

These have been the most expensive mistakes in this project.

### 2.1 The paid budget is spent and the window has expired

**The 2026-10-04 evaluation round.** Durable reservations stand at **54 embedding,
2 rerank, 0 answer, 0 auxiliary**, a conservative estimate of **$8.30** against a
**$10.20** aggregate cap (the original $10.00 plus a $0.20 increase the user
approved), leaving at most **$1.90** nominal. That is a reservation ceiling, not
invoice credit (`.cache/paid-round-20261004/answer-increment-final-reconciliation.json`,
`.cache/paid-round-20261004/answer-increment-budget-final.json` — both 54 /
8,300,000 µUSD; `.cache/paid-round-20261004/incremental-approval-20261004-v2.json`
for the $0.20; cross-checked by `.cache/who-runtime-20261004/approval.json`
`prior_round`; `docs/implementation/verification-status.md:17-27`). The allocation
window's **18:39:03Z expiry (2026-10-04) has passed**; preserve it, never reset a
counter. The older figures — 50 / $7.90 / $2.10 left
(`docs/implementation/sections678-local-audit-20261004.md:86-88`,
`docs/implementation/next-round-cost-proposal-20261004.md:87-91`) and 52 / $8.10 —
were snapshots taken before the last two reservations (answer-parity v1 and v2),
not the final state. The outstanding work does not fit the remaining envelope: a
complete restart needs $2.10 (`verification-status.md:42`), and the source-index
ceiling alone is $2.00 (`next-round-cost-proposal-20261004.md:36,92`).

**A second, separately approved round also ran.** The WHO round of 2026-10-04
reserved **760 embedding = $76.00** against its own **$123.40** cap, window
19:17:09Z–21:17:09Z, also expired (`.cache/who-runtime-20261004/allocation-ledger-export.json`,
760 reservations; `.cache/who-runtime-20261004/approval.json`
`reservation_ceiling_micro_usd`; `.cache/who-runtime-20261004/owned-deployment.json`
`gpu_start_at` / `hard_stop_at`). Together the two rounds reserved an estimated
$84.30 — ledger arithmetic, not a bill. **There is no cumulative cap in code**:
`scr/stores/library/evaluation_budget.py` caps each allocation separately (v2
≤ $10.00 at `:148`; v3 WHO ≤ `V3_WHO_MAX_ESTIMATED_MICRO_USD` = $123.40 at `:109`;
rates `V3_WHO_RATES` at `:106` — embedding $0.10, rerank $0.20, answer $0.65). The
serving ledger of §2.2 held no reservation until 2026-10-11 (a read-only audit on
2026-10-06 found no state file); its first and only envelope is the one below.

**A third, separately approved envelope: the serving ledger (2026-10-11).** The user
approved one serving-ledger envelope for the first end-to-end question on the new Modal
account: scope `raven-serving-paid-models-v1`, allocation
`serving-20261011-first-question`, cap **$2.50** (`max_estimated_micro_usd`
2,500,000) across answer, auxiliary, embedding and rerank together (limits 3 / 1 / 6 / 3,
which declare $3.80, so the money cap is what binds), per-call rates copied from
`V3_WHO_RATES` (`scr/stores/library/evaluation_budget.py:106`), window
**2026-10-11T12:47:06Z–15:47:06Z** (3 h; the code allows at most 4 h,
`MAX_LEDGER_WINDOW_SECONDS` at `scr/model_cost_ledger.py:121`). Envelope:
`.cache/serving-ledger/serving-20261011/envelope.json` (mode 0600, gitignored); the
guard writes `envelope.json.state.json` beside it. It is wired **only** through
`infrastructure/raven_isolated/.serving-ledger.runtime.env` (gitignored; it holds
nothing but `RAVEN_MODEL_COST_LEDGER_PATH=/run/raven-serving-ledger/serving-20261011/envelope.json`),
an optional `env_file` of `raven-isolated-api` and `rag-chat-native-dispatcher` in
`infrastructure/raven_isolated/api.compose.yml`, which also bind-mount
`.cache/serving-ledger` at `/run/raven-serving-ledger` so both containers spend one state
file (pinned by `test/infrastructure/raven_isolated/test_api_compose.py`). Without the
env file the variable is unset and every paid call refuses. After 15:47:06Z it refuses
`ledger_expired`; **never edit it to extend or top it up** (the digest binding refuses
that as `ledger_envelope_changed`) — a new window is a new approval with a new
allocation id. **Spent (2026-10-11, first real question): 5 reservations, $2.25 of
$2.50** — 1 embedding ($0.10), 1 rerank ($0.20) and **3 answer-category calls ($1.95)**,
because one native question dispatches the answer *and* a conversation summary *and*
a chat title, each through `MedMoHttpChatClient._completion` and each priced at the
$0.65 answer rate. $0.25 remains, which refuses any further answer call: the envelope
holds exactly one question. Receipt: `.cache/first-question-20261011/receipt.json`.

**Make zero paid model calls outside an approved, active envelope.** A new allocation
needs a separately approved, fresh, reviewable manifest; `docs/implementation/evaluation-allocation-v2.unapproved.template.json`
is a template whose `approval` field literally reads `not-approved`.

### 2.2 The ledger fails closed, and no flag turns it off

`scr/model_cost_ledger.py` is a durable reservation ledger in front of every paid
model call. `configured_ledger_path()` at `:291-306` **raises `PaidCallRefused` when
nothing is configured** — "There is deliberately no permissive branch: a guard that
fails open would create false confidence, which is worse than no guard at all."
`:31-33` states the invariant: no configured ledger, an unreadable or malformed
envelope, an inactive or expired window, or an exhausted cap all refuse, and **there
is no environment variable, flag or argument that turns enforcement off**. A
reservation is never refunded (`:34-38`): cost is committed before dispatch, because
a crash may have happened after the provider billed.

Two ledgers exist and can never be spent against each other: this one binds
`scope == "raven-serving-paid-models-v1"` (`:107`), while
`scr/stores/library/evaluation_budget.py` envelopes declare no `scope` at all.

**Guarded dispatch sites (record, measured 2026-10-06 by `grep -rn 'paid_call_guard(' scr`).**
Six `with paid_call_guard(...)` sites exist, and no other code dispatches a paid call:

| site | category |
|---|---|
| `scr/integrations/raven_chat_service.py:949` `MedMoHttpChatClient._completion` | answer |
| `scr/integrations/raven_chat_service.py:1185` `MedMoHttpChatClient._stream_completion` | answer |
| `scr/stores/library/query_rewriter.py:165` | auxiliary |
| `scr/stores/embeddings/providers/ModalBGEEmbeddingProvider.py:302` | embedding |
| `scr/stores/embeddings/providers/ModalBGEHybridEmbeddingProvider.py:278` | embedding |
| `scr/stores/rerankers/providers/modal_bge_reranker.py:121` | rerank |

`test/scr/test_paid_call_dispatch_sites.py` proves the no-ledger refusal of the
rewriter and both chat-service calls (and that no refusal carries student text);
`test/scr/stores/embeddings/test_batching.py` asserts both embedding providers carry
the guard; the provider mirrors can only dispatch against an explicitly approved test
envelope. **A seventh site, `scr/stores/llm/medmo_modal_client.py` (the legacy
non-stream answer client), was deleted on 2026-10-06** with the legacy RAG controller
path — the only code that ever constructed it — and its guard tests went with it. The
native chat path dispatches only through `MedMoHttpChatClient`. Add a row here, and a
proof, whenever a site is added; never leave a proof for a site that is gone.

### 2.3 The ledger prices calls. Modal bills seconds.

This is the gap that cost money. On **2026-10-05** the Modal app
`rag-interactive-debug-20261005` was up from **12:31 to 18:53 local time (UTC+3;
09:31Z–15:53Z) — roughly six hours** — an interactive debugging session nobody
closed (`docs/modal-runtime-cost-checklist.md:12-42`,
`tools/check_modal_runtime_cost.py:1-19`). Its idle tail, from about 11:48Z on,
issued zero application calls and consumed zero ledger units, and no guard in the
system could have seen it.

**Correction (2026-10-06): the session was not call-free, and no ledger saw any of
it.** Before the idle tail it dispatched paid calls **outside every ledger**: the
serving ledger did not exist yet, and `.cache/interactive-debug-20261005/prepare.py:17,24`
strips every `RAVEN_EVALUATION_*` setting, so the evaluation ledger was not armed
either. Receipts:

- 557 WHO index embedding batches, all HTTP 200
  (`.cache/interactive-debug-20261005/current-state.json` `who_index_batches`;
  `who-v5-progress.json` `upstream_completed`), plus 2 parity embedding batches
  (`launch-receipt.json` `session_counts.parity_embedding_batches`);
- about 11 retrievals, 9–10 answer generations and 1 rewrite
  (`.cache/answer-drift-20261005/representation-receipt.json`: 11 / 9 / 1, last
  written 11:45:17Z);
- one delivered user answer (`current-state.json` `user_Q1_status`).

What that session cost exists only in the Modal bill. Two lessons, not one:

1. **The ledger prices calls; Modal bills seconds.** An idle container costs money
   while consuming zero ledger units — the watchdog below exists for that.
2. **A debug session could dispatch paid calls outside any ledger.** Today every
   paid dispatch site goes through `paid_call_guard` (the §2.2 table), and the
   serving ledger refuses when nothing is configured. Never build a session that
   reaches the model gateway by a path outside those six sites, and never strip
   ledger settings to make one start.

`tools/check_modal_runtime_cost.py` closes the first gap (the guard closes the second).
Run it at startup, before a
test session, and after any interactive Modal work. It is read-only by default and
that default takes no argument; stopping an app requires six independent conditions
to line up (`tools/check_modal_runtime_cost.py:23-40`).

**Exit code 2 is not an all-clear.** `0` = nothing stray, `1` = warning,
`2` = *could not look* — no credentials, API unreachable, missing CLI, unparseable
output (`tools/check_modal_runtime_cost.py:119-121`,
`docs/modal-runtime-cost-checklist.md:56-67`). Nothing was verified; a container may
be billing right now. The tool deliberately has no output that says "nothing is
running" when it merely could not check.

**Warm floor.** `scr/gpu_modal/query_path_inference/config.py:101` sets
`min_containers: int = Field(1, ...)`. While the app is deployed Modal holds that
many L4 containers up regardless of traffic, so it bills with zero application calls.
At the published L4 rate of $0.000222/second that is roughly **$0.80/hour, $19.18/day**
before CPU, RAM or region multiplier — **arithmetic from a public price list checked
2026-10-04, not a bill** (`docs/modal-warm-floor-tradeoff.md:29-33`). `min_containers`
is invisible to `modal app list`, which returns settings for nothing
(`tools/check_modal_runtime_cost.py:47-52`).

**The new account (2026-10-11): scale to zero, one app.** The Modal workspace
`ali-abdelhamid-ali` runs exactly one app, `rag-query-path-inference`, deployed by
`python -m scr.gpu_modal.prepare2 run --yes` with `min_containers=0`,
`buffer_containers=0`, `max_containers=1` and a **300 s** idle scale-down:
`scale_to_zero_overrides` (`scr/gpu_modal/prepare2.py:781-793`) passes
`RAG_QUERY_ALLOW_SCALE_TO_ZERO=true`, `RAG_QUERY_MIN_CONTAINERS=0`,
`RAG_QUERY_BUFFER_CONTAINERS=0` and `RAG_QUERY_SCALEDOWN_WINDOW_SECONDS=300`
(`LIVE_SCALEDOWN_WINDOW_SECONDS` at `:142`) to the deploy subprocess, and
`scale_to_zero_proof` (`:802-833`) refuses the deploy unless the serving code's own
`QueryPathSettings` evaluates to exactly that. Idle, it holds no container; a cold
start is about 4.8 min, and each wake bills start + request + 300 s idle.
**The code defaults did not change**: `config.py:101` is still `Field(1)` and `:115`
`scaledown_window_seconds` is still 600, so a manual `modal deploy` of
`query_path_inference/deployment.py` without prepare2's overrides deploys a warm L4
again. Deploy only through prepare2. The standalone `bge-m3-hybrid-inference` app and
its duplicate weights folder `rag-models:source/bge-m3-hybrid-5617a9f61b028005` (same
BGE-M3 revision as `source/bge-m3`, about 2.1 GiB) were removed from the account;
`/v1/embeddings`, `/v1/hybrid/embeddings` and `/v1/rerank` are all served by the one app
(`scr/gpu_modal/account_names.py:28-43` `INTENTIONALLY_NOT_RECREATED`, `:134-141`
`UNSERVED_PATHS`; `docs/modal-account-migration.md` §4, §6). The gateway takes the
account's endpoint URLs and proxy token from prepare2's two generated files,
`infrastructure/raven_isolated/.modal-endpoints.runtime.env` and
`.modal-proxy-token.runtime.env` (**never open them**), loaded after
`.gateway.runtime.env` (`infrastructure/raven_isolated/api.compose.yml:81-93`).

**A cold start does not fit the student search deadline (measured 2026-10-11).** The
cold start took **289 s** (gateway `/readyz` 503 → 200). The interactive query
embedding has at most 90 s (`DEFAULT_SEARCH_EMBEDDING_TIMEOUT_SECONDS`,
`scr/stores/library/search_pipeline.py:85`, inside the 120 s `SEARCH_DEADLINE_SECONDS`
at `:84`), so a question that arrives while the app is at zero cannot get its
retrieval through on the cold container. The first real question was therefore asked
after waking the app with the gateway's own `/readyz` probe (no ledger unit); warm,
it was delivered in about 10.5 s. Until this is designed (a wake step, a longer
first-request budget, or a warm floor during teaching hours), the first question
after 5 idle minutes should be expected to fail retrieval — inferred from these two
numbers, not measured, because no question was sent to a cold app.

Do not deploy or start anything on Modal outside prepare2, and do not start a local
stack that reaches the gateway without an approved, active serving envelope (§2.1).

---

## 3. Architecture: modular monolith, enforced mechanically

### 3.1 The shape

Six **vertical business slices** — `library`, `retrieval`, `conversation`,
`answering`, `analytics`, `raven` (`test/inventory/non_rag_inventory.py:1562-1571`).
Not technical layers: package-by-layer is the anti-pattern this structure exists to
undo. Siblings must not import each other.

- A module's root is its public API. A component named `_internal`, `_private` or
  `internal` is private and nothing outside the owning slice may import through it
  (`test/inventory/non_rag_inventory.py:1928-1931`; the rule is live now and already
  covers directories P5 has yet to create).
- The **composition root** alone may see every module:
  `ALLOWED_MODULE_EDGES[COMPOSITION_ROOT_MODULE] = frozenset(_MONOLITH_MODULES)`
  (`:1878`). It is `scr/main.py` plus the run-mode entry points (`:1575-1577`); the
  map also places `scr/routes/__init__.py`, `scr/routes/base.py`,
  `scr/integrations/api_documentation.py`, `scr/integrations/raven_job_dispatcher.py`
  and, since 2026-10-06, `scr/integrations/raven_chat_app.py` there (`:1594-1614`).
- Each slice owns its data; DTOs cross boundaries (decision, recorded by the
  repository owner in `docs/implementation/modular-monolith-plan-20261005.md:30`,
  which scopes `contracts/` to "pure DTOs and protocols with no I/O").

**`raven` is identity and the Frappe/Raven anti-corruption layer, and imports no
business slice** (the user's decision, 2026-10-06; `toasty-watching-elephant.md` ق-ي).
Every slice may import it; it imports only itself and `platform` (measured: 13 + 8
edges, 0 to any slice). Its eleven entries are `service_auth.py`,
`frappe_native_reader.py`, `raven_multimodal.py`, `raven_native_history.py`,
`raven_native_source.py`, `raven_persistence.py`, `vision_context_policy.py`,
`scr/stores/access/` and the three `raven_provenance.py` files
(`test/inventory/non_rag_inventory.py:1714-1729`). Identity did **not** become
`platform`. What used to make it import every slice moved out:

- **Wiring → composition root.** `create_raven_chat_app`,
  `initialize_raven_chat_service`, `install_raven_chat_routes` and
  `_install_native_training_pair_provider` left `raven_chat_service.py`;
  `install_native_raven_job_lifecycle` left `frappe_native_reader.py`; the adapter
  `SqlAlchemyNativeConversationStateReader` (raven's `NativeConversationStateReader`
  port over conversation's `ChatMemoryRepository`) left `raven_native_history.py`.
  All are in `scr/integrations/raven_chat_app.py:83,295,300,350,367,420`, with their
  function-body imports hoisted to module level (`:28-80`); `scr/main.py:28-31`
  imports from there.
- **Orchestration → `answering`.** `raven_chat_service.py` (`MedMoHttpChatClient`,
  `_generate_with_telemetry`, `_complete_metadata_with_telemetry`, the
  `/v1/raven/jobs*` routes including acceptance) and `raven_metadata_service.py` were
  re-bucketed, not physically moved (`test/inventory/non_rag_inventory.py:1799-1808`);
  the move into an `answering` package is P5's, like every other entry in the map.
  Every import path is therefore unchanged and no test needed repointing for these
  symbols.
- **The bridge callback destination → `raven`.** `CALLBACK_TOKEN_HEADER`,
  `RavenDeliverySettings` and `_configured_callback_host` moved from
  `raven_job_contract.py` (`answering`) to `scr/integrations/frappe_native_reader.py:38-99`;
  `raven_job_contract.py:16` imports both public names back, so every importer gets the
  same objects (pinned by
  `test/scr/integrations/test_frappe_native_reader.py::test_the_bridge_callback_settings_have_one_home`).

There is **no shim**: a re-export from `raven` of anything in `answering` would
re-close the cycle, so the four importers of the moved wiring were updated instead
(`scr/main.py`, `test/end_to_end/test_native_chat_flow.py`,
`test/scr/integrations/test_environment_bool_parity.py`, and the standalone-app tests,
which moved to the new module's mirror `test/scr/integrations/test_raven_chat_app.py`).

**The writer owns the index** (the user's decision ق-ك, 2026-10-06; finished
2026-10-11). `scr/stores/library/qdrant.py` and `hybrid_qdrant.py` are `library`
(relabelled from `retrieval`, not moved: `test/inventory/non_rag_inventory.py:1747-1754`)
and publish read ports, `LibraryDenseIndexReader` (`scr/stores/library/qdrant.py:403`)
and `LibraryHybridIndexReader` (`scr/stores/library/hybrid_qdrant.py:109`): the
stores' own read signatures (`close`, `verify_ready`, the `search_authorized_*`
methods), no `provision`/`upsert_verified`/`delete_version`. `pipeline.py` was split:
ingestion stays in `library`; query-time search (`LibrarySearchPipeline`,
`HybridLibrarySearchPipeline`, both readiness probes, `SEARCH_PROFILES`,
`_safe_qdrant_read`, `build_library_search_embedding_http_client`) moved verbatim to
`scr/stores/library/search_pipeline.py` (`retrieval`,
`test/inventory/non_rag_inventory.py:1766-1768`), with only its constructor
annotations narrowed to the ports and to `DenseQueryEmbedder`/`HybridQueryEmbedder`
(`search_pipeline.py:54,69`). It imports the library's point-format facts back
(`search_pipeline.py:40`, `dense_point_provenance` and `HYBRID_EMBEDDING_MODEL`);
`pipeline.py:6-9` says so, and the library never imports it
(`test/scr/stores/library/test_search_pipeline.py:599`). `neighbors.py:29` is typed
against the dense port. Importers were repointed, again with no shim: `scr/main.py:39`,
`scr/integrations/raven_job_service.py:3905,3977` (both function-body), and every
test that imported or patched a moved name through `pipeline` (seven tests in
`test/scr/integrations/test_raven_job_service.py` now patch `search_pipeline`, 13
`monkeypatch.setattr` calls; a patch left on `pipeline` would now raise, because
`pipeline` no longer binds those names). `evaluation_runtime.py:39-43`
takes `SEARCH_PROFILE_RECALL` through its existing `retrieval_context` import instead
of a new `qdrant` statement. Behaviour: the rendered OpenAPI is byte-identical (both
runtime profiles 49 operations, the standalone app 15, rendered from a scratch copy of
the tree with the pre-change files overlaid), and
`test_search_pipeline.py::test_search_returns_the_pre_split_rankings_for_fixed_queries`
(`:953`) pins the dense and hybrid rankings, `live` and `recall`, for three fixed
queries on an in-memory Qdrant to the values the pre-split code produced (derived on
that overlay; ids and chunk indexes exact, scores to 1e-6 because local-mode Qdrant
scores in float32). Pre-change copies: `.cache/deleted-archive-20261005/libret-cycle-pass-20261006/pre-change/`
(the state before the split) and `libret-cycle-pass-20261011/pre-change/` (the
half-finished state this pass resumed from).

**`answering` publishes a read model; `conversation` owns its writes** (the user's
decision ق-ل, 2026-10-11). The plan's ownership table gives `rag_chat_jobs` and
`model_runs` to `answering` and feedback and activity to `conversation`
(`toasty-watching-elephant.md:86`), so the analytics files were split by data owner:

- **Read model, `answering`.** `scr/DB/crud/answer_read_model.py` publishes two report
  projections, `accepted_answer_questions` (`:114`) and `native_model_runs` (`:137`),
  SQL subqueries with fixed labelled columns that `crud/analytics.py` composes into its
  own statements (`:185,189,212,219,269,275`), so each aggregate is still one database
  query. It also publishes `AnswerReadModel` (`:63`): `require_delivered_answer` (`:69`)
  locks and verifies the delivered job of a reply, and `is_succeeded_answer_run`
  (`:100`) checks a run binds exactly one question/reply pair. `crud/analytics.py` and
  `crud/native_analytics.py` (`:23,71-81`, training drafts) no longer name `RagChatJob`
  or `ModelRun`.
- **Writes, `conversation`.** `record_event` and `set_feedback` moved from
  `NativeAnalyticsRepository` to `NativeConversationActivityRepository`
  (`scr/DB/crud/conversation_activity.py:75,81,155`; schemas to
  `scr/DB/schemas/conversation_activity.py`). Feedback still needs proof that the reply
  is a delivered answer, a fact `answering` owns, and `answering` already imports
  `conversation`. So the consumer declares the port, `DeliveredAnswerVerifier`
  (`conversation_activity.py:63`, called at `:172`), and `AnswerReadModel` satisfies it
  structurally (`test/scr/DB/crud/test_answer_read_model.py:78`). The composition root
  passes it: `install_chat_metadata_routes(app, delivered_answers=AnswerReadModel)` at
  `scr/main.py:975` and `scr/integrations/raven_chat_app.py:173`. The routes read it
  from `app.state` (`scr/integrations/chat_metadata_api.py:59,223`), and a missing one
  is a 503, not an unchecked write
  (`test_chat_metadata_api.py::test_feedback_without_an_installed_delivered_answer_verifier_fails_closed_as_503`).
- **Model runs and answer evidence, `answering`.** The run writes moved to
  `scr/DB/crud/model_runs.py:48` `ModelRunRepository` (schemas to
  `scr/DB/schemas/model_run.py`). Retrieval provenance and citations moved to
  `scr/DB/crud/native_answer_evidence.py:132` `NativeAnswerEvidenceRepository`.
  `model_telemetry.py:19-20`, `raven_job_service.py:66` and
  `raven_metadata_service.py:13` now import them at module top, as same-slice
  modules (`raven_job_service`'s `native_analytics_factory` keyword is now
  `native_answer_evidence_factory`). `scr/DB/models/model_run.py` and
  `scr/integrations/model_telemetry.py` were **relabelled** `analytics` → `answering`
  by data ownership, not moved. The six new files are mapped at
  `test/inventory/non_rag_inventory.py:1787-1793,1822-1836`.

Measured after it: `answering` and `conversation` import nothing from `analytics`;
`conversation` imports nothing from `answering`; `analytics` imports `answering` only
through `answer_read_model` (2 statements) and `conversation` only for its own reads of
`ChatEvent` (`crud/analytics.py:23`) and `MessageFeedback` (`crud/native_analytics.py:24`).
The only importers of `analytics` are the composition root and two platform package
`__init__`s. Behaviour: the rendered OpenAPI is byte-identical (both runtime profiles
49 operations, the standalone app 15, rendered from a scratch copy with the pre-change
files overlaid). Two MariaDB tests pin the responses, and both were also run on that
pre-change overlay: `test_analytics_reporting.py::test_report_documents_are_byte_identical_to_the_pre_split_repository`
(`:408`, every report section against `analytics_report_golden.json`, produced by the
pre-split repository) and
`test_chat_metadata_api.py::test_metadata_route_responses_are_unchanged_by_the_conversation_writer_move`
(`:433`, every event and feedback arm: 200, 409, 429, 422, 404). Pre-change copies:
`.cache/deleted-archive-20261005/analytics-cycle-pass-20261011/pre-change/`; evidence
(OpenAPI dumps, the overlay run) in `m2-analytics-finish-20261011/evidence/`.

**Correction to a common belief: there IS a shared module.** `PLATFORM_MODULE`
("platform") is technical infrastructure, is **exempt from the independence check**,
and every slice may import it; it may import nothing but itself (`:1572-1574`, `:1876`). It
covers `scr/helper/`, `scr/shared/`, `scr/observability.py`,
`scr/model_cost_ledger.py`, `scr/prompt_budget.py`, `scr/DB/config.py`,
`scr/DB/database.py`, `scr/DB/models/base.py` and others (`:1625-1712`). The rule to
respect is *platform depends on nothing*, not *there is no shared module*.

`scr/gpu_modal/**` is `gpu_service` — separately deployed, **not part of the
monolith**. `scr/controllers/`, `scr/routes/`, `scr/stores/documents/`,
`scr/stores/embeddings/`, `scr/stores/rerankers/` and `scr/stores/Orchestration/`
are `legacy_rag`, a quarantine: it may rot, it may not spread (`:1850-1856`,
`:1883`). (`scr/stores/vectordb/` was the seventh until it was deleted whole on
2026-10-06, §5.9; its prefix left `MODULE_BY_PREFIX` with it. Every file still under
`scr/stores/Orchestration/` is a live memory module mapped explicitly to
`conversation`, so only the directory prefix still says `legacy_rag`.)

**The slice map and the inventory's runtime scope are two different labels.**
Everything left under `scr/stores/embeddings/` and `scr/stores/rerankers/` — both
BGE embedding providers, the BGE reranker, both interfaces, `batching.py`,
`gateway_admission.py` — is live: `scr/main.py`, `scr/stores/library/{pipeline,worker,hybrid_qdrant}.py`
and `raven_job_service.py` import it. Since 2026-10-06 the inventory says so: both
prefixes left `RAG_ONLY_PATH_PARTS` (`test/inventory/non_rag_inventory.py`), are
classified `embedding_gateway_client` / `reranker_gateway_client` (with
`batching.py` → `gateway_batching_policy`, `gateway_admission.py` →
`gateway_admission_contract`), and are `non_rag` scope, so the mirror rule now
applies to them. What it requires: the two `ABC` interfaces are declaration-only
ports (`_is_declaration_port` treats an all-abstract `ABC` like a `Protocol`) and
need no mirror; the three providers, `batching.py` and `gateway_admission.py`
need one and have one (`present_but_behavior_pending` — no authored-symbol
mapping yet); the provider tests were moved to their mirror paths
(`test/scr/stores/embeddings/providers/test_ModalBGE{,Hybrid}EmbeddingProvider.py`,
`test/scr/stores/rerankers/providers/test_modal_bge_reranker.py`). The **slice map
was not changed**: `MODULE_BY_PREFIX` still puts both trees in `legacy_rag`, so
imports of them are still counted under `legacy_quarantine`. Moving them to a
business slice re-buckets ratchet pairs and is a reviewed decision of its own.

The same correction was made later on 2026-10-06 for `scr/routes/{nlp,data,process,project}.py`,
their four schemes and `scr/stores/documents/{__init__,chunker,ingestion_graph,loader_router,safe_web}.py`,
which `RAG_ONLY_PATH_PARTS` still excluded although all are live (`scr/main.py`
mounts the routes through `register_rag_routes`; the library worker reaches
`ingestion_graph`, and through it `loader_router`, `chunker` and `safe_web`, via
`scr/stores/library/semantic_ingestion.py`; `library_api.py` imports `safe_web`).
`RAG_ONLY_SYMBOL_PREFIXES` is now empty: `register_rag_routes`, `scr/routes/uploads.py`
and `scr/routes/schemes/common.py` serve those routes and left with them. They are
`non_rag` scope, classified `library_http_route`, `library_http_contract`,
`shared_http_contract`, `http_route_composition`, `health_route`, `upload_size_guard`,
`document_processing` and `public_web_fetch_guard`. The route and document tests
were already at their mirror paths (`present_but_behavior_pending`); the five schemes
and `scr/routes/__init__.py` had none, so mirrors were authored
(`test/scr/routes/schemes/test_{data,nlp,process,project,common}.py`,
`test/scr/routes/test___init__.py`) and mapped in `AUTHORED_BEHAVIOR_TESTS`.
Only the two separately deployed BGE serving trees under `scr/gpu_modal/` remain
in `RAG_ONLY_PATH_PARTS`. `MODULE_BY_PREFIX` was again not changed.

An **unmapped** path may import nothing (`:1888-1890`) — that is how a missing
`MODULE_BY_PREFIX` entry becomes a visible failure instead of a silent exemption.

### 3.2 The gate: `make lint-ratchet`

A Packwerk `deprecated_references` ratchet. **One rule: a contract's violation count
may never increase.** An existing violation does not fail; a new one does
(`test/boundaries/baseline.py:1-20`).

Enforcement is **per `(rule, module pair)`**, not only on the grand total, so fixing
ten `library -> raven` imports cannot fund ten new `conversation -> analytics` ones
(`test/boundaries/baseline.py:68-100`; proved by
`test/boundaries/test_import_baseline.py::test_a_fix_in_one_pair_cannot_pay_for_a_new_violation_in_another`).

**Measured counts, `make lint-ratchet` re-run 2026-10-11 by the first-question pass
(after the analytics pass, with no `scr/` import change of its own) — current /
recorded baseline (in parentheses: the same figures after the library/retrieval
pass, before the analytics pass). The analytics pass itself measured 351; the one
extra `in_function_first_party_import` (100 → 101) appeared between that
measurement and this one and is inside the baseline's slack:**

| contract | current | baseline (`test/boundaries/import_baseline.json`) |
|---|---:|---:|
| `in_function_first_party_import` | 101 (112) | 104 (116) |
| `module_independence` | 146 (156) | 146 (156) |
| `deep_relative_import` | 46 (49) | 49 (52) |
| `legacy_quarantine` | 24 | 24 |
| `platform_purity` | 18 (17) | 19 (18) |
| `gpu_service_boundary` | 14 | 15 |
| `business_slice_cycle` | **0** (2) | **0** (2) |
| `monolith_package_cycle` | 3 | 4 |
| `unmapped_path` | **0** | **0** |
| `private_name_import` | **0** | **0** |
| **total** | **352** (377) | **361** (387) |

**The analytics pass (ق-ل, 2026-10-11)** broke both remaining cycles (§3.1, §3.3) and
removed 26 (377 → 351). Its baseline update is a hand-merge, not `--write`: exactly
the 22 `(rule, pair)` entries whose count it moved were set to their measured lists,
and the 10 of slack from earlier passes is untouched (the `gpu_service`,
`composition_root -> legacy_rag|platform`, `platform -> library` and
`scr.prompt_budget <-> scr.stores` pairs). The update was written by the pass itself
before it was stopped. M2 re-measured it pair by pair: every touched pair equals the
measurement. Lowered: `business_slice_cycle` `analytics <-> answering` and
`analytics <-> conversation` 1 → 0; `module_independence` `answering -> analytics`
9 → 0, `conversation -> analytics` 6 → 0, `analytics -> raven` 14 → 7,
`analytics -> conversation` 5 → 2, `analytics -> library` 2 → 0,
`analytics -> retrieval` 1 → 0; `in_function_first_party_import`
`answering -> analytics` 5 → 0, `conversation -> analytics` 6 → 0,
`analytics -> conversation` 1 → 0 (the writers are now imported at module top inside
their own slice); `deep_relative_import` `analytics -> analytics` 3 → 2,
`analytics -> answering` 1 → 0, `analytics -> platform` 7 → 6, `analytics -> raven`
1 → 0; `platform_purity` `platform -> analytics` 4 → 3. **Raised, each the same
statement relabelled or moved with its code out of an `analytics` file:**
`module_independence` `answering -> raven` 25 → 36 (3 relabelled: `model_run.py:13`,
`model_telemetry.py:16,18`; 8 moved: `model_runs.py:20,26,29`,
`native_answer_evidence.py:25,27,30`, `schemas/model_run.py:19`,
`answer_read_model.py:39`), `conversation -> raven` 22 → 26
(`conversation_activity.py:31,33,37,40`), `answering -> library` 24 → 26
(`native_answer_evidence.py:23,28`), `answering -> retrieval` 15 → 16
(`native_answer_evidence.py:24`, the `retrieval_result` model);
`deep_relative_import` `answering -> platform` 3 → 4 (`model_run.py:11`, relabelled);
`platform_purity` `platform -> answering` 2 → 4. One of those two is the relabel
(`scr/DB/models/__init__.py:8`). **The other is not a relabel:**
`scr/DB/schemas/__init__.py:7` re-exports the split-out `schemas/model_run.py`, so
the package keeps the `ModelRunStart`/`ModelRunFinish`/... names it always exported.
No module in `scr/`, `test/` or `tools/` imports them through the package, so
dropping the re-export would lower `platform_purity` by 1. That shrinks a package's
public surface, so it is left for review. That is why `platform_purity` is the one
contract whose total rose (+1).

**The library/retrieval pass (2026-10-06, finished 2026-10-11)** broke
`library <-> retrieval` (§3.1, §3.3) and **raised the totals by 3**: the baseline
384 → 387, the measurement 374 → 377. Its baseline update is a hand-merge, not
`--write`: exactly the 13 `(rule, pair)` entries it moved were set to their measured
lists, and the 10 of slack from earlier passes is untouched. Lowered:
`business_slice_cycle` `library <-> retrieval` 1 → 0; `module_independence`
`library -> retrieval` 4 → 0 (`pipeline.py` and `worker.py` importing the two stores,
now intra-`library`); `gpu_service_boundary` `retrieval -> gpu_service` 3 → 2;
`legacy_quarantine` `legacy_rag -> retrieval` 2 → 0 and `retrieval -> legacy_rag` 1 → 0.
**Raised, each the direct consequence of the authorized relabel and split:**
`module_independence` `retrieval -> library` 5 → 13 — three are existing statements
relabelled (`neighbors.py -> qdrant`, `retrieval_context.py -> qdrant`,
`retrieval_context.py -> hybrid_qdrant`), five are the search code's imports, moved
with it from `pipeline.py` to `search_pipeline.py` (`contracts`, `qdrant`,
`hybrid_qdrant`, the `TYPE_CHECKING` `management`, which were intra-`library` or
`library -> retrieval` before, plus the one new `search_pipeline -> pipeline` edge the
reader needs for the writer's point-format facts). That pair is now the sanctioned
direction of ق-ك, but `module_independence` counts every sibling import, so its
total rises 152 → 156. `gpu_service_boundary` `library -> gpu_service` 2 → 3
(`hybrid_qdrant.py -> model_provenance`, relabelled); `legacy_quarantine`
`legacy_rag -> library` 9 → 11 (`routes/nlp.py -> qdrant, hybrid_qdrant`, relabelled)
and `library -> legacy_rag` 9 → 10 (`hybrid_qdrant.py -> ModalBGEHybridEmbeddingProvider`,
relabelled); both of those contracts' totals are unchanged. Re-listed at the same
count (statements re-pointed, `pipeline` → `search_pipeline`/`qdrant`/`hybrid_qdrant`):
`module_independence` `answering -> library` 24 and `answering -> retrieval` 15,
`in_function_first_party_import` `answering -> library` 11 and `answering -> retrieval` 10.

Before it, **the raven pass (2026-10-06)** removed 36 (410 → 374) and broke four cycles
(§3.1, §3.3). Its baseline update is a hand-merge, not `--write`: exactly the 22
`(rule, pair)` entries whose measurement it moved were set to their new measured
lists, and the 10 of slack from earlier passes was left alone. Lowered:
`business_slice_cycle` `analytics|answering|conversation|library <-> raven` 1 → 0 each;
`module_independence` `raven -> analytics` 5 → 0, `raven -> answering` 12 → 0,
`raven -> conversation` 5 → 0, `raven -> library` 2 → 0, `answering -> raven` 28 → 25;
`in_function_first_party_import` `raven -> analytics` 3 → 0, `raven -> answering` 9 → 0,
`raven -> conversation` 4 → 0, `raven -> library` 1 → 0, `raven -> platform` 4 → 0,
`raven -> raven` 2 → 0, `answering -> raven` 15 → 9. **Raised, each the direct
consequence of re-bucketing `raven_chat_service.py` and `raven_metadata_service.py`
into `answering`** (the same import statements, now labelled with their new source
slice): `module_independence` `answering -> analytics` 5 → 9 (`model_telemetry`, three
`native_analytics`), `answering -> conversation` 13 → 14 (`memory_store`),
`answering -> library` 22 → 24 (`library_api`, `native_library`);
`in_function_first_party_import` `answering -> analytics` 2 → 5, `answering ->
answering` 5 → 18 (the six `raven_job_service -> raven_chat_service` imports and seven
others that became intra-slice), `answering -> library` 10 → 11. The wiring's own
function-body imports were hoisted in the composition root, where no cycle can form,
so no `composition_root` pair appears. One edge is not a re-bucket:
`raven_job_contract -> frappe_native_reader` (`answering -> raven`), the inverted
direction of the callback-settings move; that pair still fell, 28 → 25.
`test_import_baseline.py::test_the_baseline_records_the_slice_cycle_figure_and_ratchets_it`
no longer requires the slice count to exceed the package count (3 vs 4 recorded is
below it, by design); it now pins that the headline restates the recorded figure and
that `cycles` mirrors the contract (`test/boundaries/test_import_baseline.py:131-171`).
The generator's headline is now conditional on the same comparison
(`test/inventory/non_rag_inventory.py:2302-2316`).

Before it, P4 left **410** against a baseline of **420**. **P4 (publish interfaces in place, 2026-10-06)**
removed 68 (478 → 410) and lowered only the 15 `(rule, pair)` entries it moved, each
to its exact new measurement; the 10 of slack from earlier passes is untouched.
`business_slice_cycle` 8 → 7: `answering <-> retrieval` is broken — the dense
calibration *derivation* (`derive_development_dense_calibration`, the only raiser of
`EvaluationContractError` there) moved to the evaluation harness that owns the frozen
dataset (`scr/stores/library/evaluation.py:1572`), and the serving verifier
`scr/stores/library/evaluation_calibration.py` now imports nothing first-party and
publishes the proposal constants and digest via `__all__` (`:27`). `in_function` 177 →
124: 21 redundant in-function re-imports of a module already imported at file top and
32 intra-slice ones no cycle needed were hoisted, each module then imported first in a
fresh interpreter (all 147 non-GPU `scr` modules pass); in-function imports a test
patches through the target module (`jobs.native_library_runtime_policy_evidence`,
`scr.observability` setters, `evaluation_calibration`, `native_analytics`,
`RagChatJobWorkerStore`) were deliberately left in place. `module_independence` 186 →
172 is those hoists plus one merged duplicate statement — **14 fewer import statements,
not 14 fewer dependencies**; no sibling dependency was removed except
`retrieval -> answering`. Value sets are declared once as `Literal`s in
`scr/DB/validation.py:36-62` and consumed by `api_contracts.py`, `streaming/contracts.py`,
`DB/schemas/native_library.py`, `raven_chat_service.py` and `raven_analytics_service.py`;
`routes/schemes/common.py:11` `ErrorResponse` is now the canonical `ApiErrorResponse`.
The rendered OpenAPI (both runtime profiles, 49 operations, and the standalone app,
15) is byte-identical before and after. Before P4, the final-leftovers pass removed 1 (479 → 478: the
in-function `AnalyticsRepository` import inside the deleted
`SQLAlchemyModelRunRecorder.bind_native_answer`) and lowered only the one pair it
moved, `in_function_first_party_import [analytics -> analytics]` 20 → 19, measured
per pair immediately before and after its edit. Before it, the orphan cleanup removed 5 (484 → 479, measured on
a scratch copy with only its pre-change files overlaid, which reproduced 484 exactly)
and lowered only the 4 `(rule, pair)` entries it moved, each to its exact new
measurement: `deep_relative_import [legacy_rag -> legacy_rag]` 6 → 2 (one of the four
is this pass's deletion; the other three were slack already sitting in that pair),
`in_function_first_party_import [analytics -> analytics]` 21 → 20, and both
`legacy_quarantine` pairs, `legacy_rag -> raven` 2 → 0 and `raven -> legacy_rag` 1 → 0.
No cycle moved. The count is **moving** while other passes run (another pass was
editing `scr/gpu_modal/**` and `tools/**` at the same time): re-measure rather than
compare. The legacy RAG path retirement before it removed 54 violations
(538 → 484, measured on a scratch copy of the tree with only that pass's pre-change
files overlaid, so concurrent edits cancel out). Its baseline update lowered **only**
the 20 `(rule, pair)` entries that retirement moved, each to its exact new
measurement, plus the one `monolith_package_cycle` entry (`scr.controllers <->
scr.stores`) in the `cycles` lists; the earlier passes' unrecorded slack is preserved.
The legacy-mode retirement before it removed 173 (714 → 541) the same way.
`unmapped_path` and `private_name_import` **must stay at 0** — the ratchet already
forbids them rising, and either one going positive means a slice boundary was crossed
through a private name or an unmapped file.

Regenerate the baseline only after a deliberate, reviewed change:
`.venv/bin/python -m test.boundaries.baseline --write`.

**`lint-ratchet` is the only gate in `.github/workflows/module-boundaries.yml`.**
`lint-ruff` runs with `--exit-zero` and `lint-imports` with a leading `-`, so both
report and neither fails (`Makefile:40-48`). Four `pytest-archon` rules in
`test/boundaries/test_module_boundaries.py:203-246` are `xfail(strict=False)`, so they
print XFAIL today and flip to XPASS the moment a fix lands.

**Defined, committed nowhere, so not in force (CI/CD pass, 2026-10-11).** Six workflow
files exist under `.github/workflows/`. Five run on `pull_request` to `main`/`dev` and
`push` to `main`/`dev`, and their job names are the required checks of
`docs/process/branch-protection.md` (kept stable on purpose, since a rename silently
un-requires a check): `boundaries` (`module-boundaries.yml`: `make lint-ratchet`,
`make test-boundaries` and `make check-workflows` gate; ruff and import-linter only report,
as an artifact); `acceptance`
(`rag-local-acceptance.yml`: the whole suite without MariaDB through
`tools/run_rag_acceptance.py`, `make acceptance`); `api-image` (same file:
`make image image-smoke`, an offline `scr.main` import that also asserts no
`torch`/`modal`/`sentence_transformers`/`FlagEmbedding` in the image); `mariadb`
(`mariadb-baseline.yml`: the whole suite, `test/api_flow` included, on a throwaway
loopback MariaDB with `NON_RAG_MARIADB_REQUIRED=1`, `make test-mariadb`, coverage as a
**report-only** artifact); `secret-scan` (`secret-scan.yml`: gitleaks 8.30.1 pinned by
version and release SHA-256, blocking, PR/push commit ranges plus a weekly whole-history
scan, config `.github/gitleaks.toml`); `pr-title` (`pr-title.yml`: Conventional Commits
plus a plan ID **in the title** — `M1`, `M4.2`, `P11`, `P0.8` or `ق-ل`, normally as the
scope — because the squash-merged title is the commit subject on `main`/`dev`).
`release.yml` runs on `v*` tags: image build, offline smoke, SPDX SBOM, workflow
artifact, and **no push to any registry and no deployment** (decision ق-س).
`.github/scripts/check_workflows.py` (`make check-workflows`, inside `boundaries`)
enforces that statically: it fails on a registry-login, push, publish or deploy action or
`run:` line, `push: true`, a write permission, `pull_request_target`, a deployment
`environment`, an action not pinned to a 40-hex SHA, an image without a digest, a
`setup-python` other than the API image's 3.12, a required check in
`docs/process/branch-protection.md` that no `pull_request` job is named, and any make
target, path or `python -m` module a workflow or the Makefile names that does not exist;
its `--selftest` plants 22 violations and proves each is reported. CI sets `PY=python`
because the Makefile defaults to `.venv/bin/python`. **None of it runs on the remote,
because none is committed** (decision ق-ن: the owner commits). Measured 2026-10-11:
`HEAD` = `origin/dev` = `8d70829`, and no CI file is tracked. `make untracked-deps`
lists every untracked file the workflows and the Makefile name (24 on 2026-10-11:
the six workflows, `Makefile`, the `.github/` support files, `test/boundaries/`,
`tools/dev/provision_non_rag_mariadb.py`, `tools/run_rag_acceptance.py`,
`docs/implementation/local-rag-acceptance.manifest.json`, `docs/process/branch-protection.md`
and others); beyond those, every untracked `scr/`, `test/`, `alembic/versions/`, `tools/`,
`infrastructure/` and `docs/` file the suite imports or reads must be in the same series,
or the checks fail on checkout. Until all of it is committed and the branch protection is
applied, every check is a **local check a developer chooses to run**, not a gate anything
enforces.

### 3.3 The headline finding: the slice cycles left

**0 of the 15 possible business-slice pairs are mutually circular**
(`make lint-report`, 2026-10-11, and re-confirmed by the first-question pass's
`make lint-ratchet` the same day — `business_slice_cycle: 0`, total 352 / baseline 361; `test/boundaries/import_baseline.json` →
`headline_measurement` and `cycles`, both recording 0). It was 9 at P1; the legacy-mode retirement
broke `answering <-> conversation` (8), P4 broke `answering <-> retrieval` (7),
the raven pass broke `analytics <-> raven`, `answering <-> raven`,
`conversation <-> raven` and `library <-> raven` (3), the library/retrieval pass
broke `library <-> retrieval` (2), and the analytics pass broke
`analytics <-> answering` and `analytics <-> conversation` (0). No new cycle appeared.
The slice graph is now acyclic. Every cross-slice edge points down this order:
`analytics` → `answering` → {`conversation`, `retrieval`} → `library` → `raven`
(measured 2026-10-11, statements per direction: `answering -> raven` 36,
`answering -> library` 26, `conversation -> raven` 26, `answering -> retrieval` 16,
`answering -> conversation` 14, `retrieval -> library` 13, `analytics -> raven` 7,
`analytics -> answering` 2, `analytics -> conversation` 2, `library -> raven` 2,
`conversation -> library` 1, `retrieval -> raven` 1; 146 in all, which is the
`module_independence` count). The
monolith-scope package figure is 3 measured, 4 recorded, so the slice count no longer
exceeds it, and the old "the package count understates the problem" headline is
retired. **Later phases are still judged against `business_slice_cycle`, not the
package count**; `test/boundaries/test_import_baseline.py:131-171` now pins that the
recorded headline restates the recorded figure and that `cycles` mirrors the
contract pair by pair. It no longer requires the slice count to stay above the
package count.

**How the four raven cycles were broken** (§3.1): `raven` held two roles. One was the
identity/provenance primitives every slice consumes (`StudentAccessContext`,
`raven_provenance`, `raven_native_source`, `service_auth`). The other was
orchestration that consumed every slice. The orchestration left: the app wiring went
to the composition root (`scr/integrations/raven_chat_app.py`), and the chat service
and job metadata read side went to `answering`. `raven` now has zero edges into any
slice, so each `X <-> raven` pair is one-way.

**How `library <-> retrieval` was broken** (§3.1, ق-ك): the Qdrant stores were
`retrieval` but written by ingestion (`pipeline.py`, `worker.py`, `library`), and
`pipeline.py` held both the writer and the query-time search. The stores became
`library` (the writer owns the index) and publish read ports; the search half of
`pipeline.py` became `search_pipeline.py` in `retrieval`. `library` now has zero edges
into `retrieval` (`test_search_pipeline.py:599` pins it), so the pair is one-way.

**How the two analytics cycles were broken** (§3.1, ق-ل, 2026-10-11).
`analytics <-> answering` had two halves. `analytics` joined `answering`'s
`rag_chat_jobs` directly, and `answering` used `model_telemetry` and `native_analytics`,
which were labelled `analytics` but wrote `answering`'s `model_runs` and retrieval
evidence. The writers moved to their owner (`model_runs.py`, `native_answer_evidence.py`,
the `model_run.py` and `model_telemetry.py` relabels), and the joins now go through
the read model `answering` publishes (`answer_read_model.py`), so `answering -> analytics`
fell 9 → 0. `analytics <-> conversation` was the event and feedback writes to
`conversation`'s tables living in `NativeAnalyticsRepository`. They moved to
`conversation_activity.py`, which checks the delivered answer through its own
`DeliveredAnswerVerifier` port, wired by the composition root, so
`conversation -> analytics` fell 6 → 0 and `conversation` gained no edge to `answering`.

**What is left is debt, not a cycle.** Each remaining sibling import is one-way and
is still counted by `module_independence`. The largest groups are `answering`'s
orchestration reaching `raven`, `library` and `retrieval`, and `retrieval` reading the
library's index ports. `analytics` still reads two `conversation` tables directly
(`ChatEvent` for reports, `MessageFeedback` for training drafts). ق-ل covered only the
`answering` read model, so whether `conversation` should publish one too is open,
and nothing forces it.

### 3.4 The detector sees first-party module edges only

`iter_import_edges` is a pure-AST walker. "Resolution is first-party-by-construction:
a dotted target counts only when it names a module inside the walked set, so
third-party and standard-library imports are ignored without an allowlist"
(`test/inventory/non_rag_inventory.py:1955-1957`). It descends into function bodies
and nested classes, which is the class of violation a runtime import graph or a
top-level-only walker cannot see (`test/boundaries/test_module_boundaries.py:76-133`).

Consequence, stated plainly: **the ratchet is blind to third-party dependencies.**
Its complement is `iter_external_imports` (`test/inventory/non_rag_inventory.py:2080`),
which reports every *non*-first-party import found by the same descent
(`_import_statements`), plus literal `importlib.import_module("x")`/`__import__("x")`
calls. Exactly one rule is built on it today: the ML-runtime guard of §4. Every other
third-party dependency is still unchecked.

---

## 4. The GPU boundary

The application is CPU-only and reaches models **only** through a gateway base URL
read from config: `MODEL_GATEWAY_URL`, an HTTP(S) base URL with no credentials, query
or fragment (`docs/env-contract.md:395`;
`scr/integrations/raven_chat_service.py:421,456-458`;
`scr/stores/embeddings/providers/ModalBGEHybridEmbeddingProvider.py:195,213-219`).

`scr/gpu_modal/**` is separately deployed. The `gpu_service_boundary` contract permits
it to import **exactly two** monolith modules:

```
GPU_PLATFORM_EXEMPTION = {"scr/observability.py", "scr/model_cost_ledger.py"}
```
(`test/inventory/non_rag_inventory.py:1546-1549`, asserted as an exact set in
`test/boundaries/test_module_boundaries.py:184-188`). Anything else `scr/gpu_modal/**`
reaches into the monolith for is a violation (14 measured 2026-10-06 by
`make lint-ratchet`, baseline 15; it fell to 14 when the two legacy Modal RPC
providers were deleted on 2026-10-05).

### The rule, stated precisely

The application image **does** ship `transformers==5.17.0` and `tokenizers==0.23.2`,
by reviewed decision, for tokenizer and chat-template budgeting:
"This is tokenizer/template code only; it neither installs nor downloads torch or
model weights" (`requirements-api.txt:40-43`). So the rule is **no torch, no model
weights, no model execution** — *not* "no inference library".

### The guard that enforces it

`test/boundaries/test_no_ml_runtime_in_application.py` runs in the ordinary pytest
run and fails it. Scope: every module under `scr/` except `scr/gpu_modal/**`.

- **Forbidden at any depth** — module level, function body, nested class method, or a
  literal `importlib.import_module`/`__import__`: `FORBIDDEN_PACKAGES` (`:63`) —
  `torch`, `torchvision`, `torchaudio`, `vllm`, `sglang`, `sentence_transformers`,
  `FlagEmbedding`, `modal`, `flash_attn`, `xformers`, `accelerate`, `bitsandbytes`,
  `qwen_vl_utils`, `onnxruntime`, `tensorrt`. No allowlist exists for these.
- **`transformers`/`tokenizers`** only as explicit `(module, package.Symbol)` pairs in
  `TOKENIZER_ALLOWLIST` (`:96`): `medmo_prompt_tokenizer.py` → `tokenizers.Tokenizer`,
  `transformers.PreTrainedTokenizerFast`; `semantic_ingestion.py` → `tokenizers.Tokenizer`.
  The allowlist must equal the observed set exactly, so a stale entry fails too. A bare
  `import transformers`, a star import, a dynamic import, or a model class
  (`AutoModel*`, `*For<Task>`, `*Model`, `pipeline`) fails even in an allowlisted module.
- **Transitively**: an application module may not load a `scr/gpu_modal/**` module
  (or its ancestor package) that imports a forbidden package at module level.
- Mutation-checked in the same file: torch planted at module level, in a function and
  in a nested class method of a scratch copy of real files each fail; an allowed
  tokenizer import passes in its allowlisted module and fails elsewhere.
- Anti-vacuity floor: `assert len(in_scope) >= 138`
  (`test/boundaries/test_no_ml_runtime_in_application.py:245-256`). 144 files were in
  scope when measured on 2026-10-06; the floor is 144 − 7 + 1, so losing any one of
  the six trees of 7+ files trips it.

What it cannot see: attribute access after an allowed import, a non-literal dynamic
import, and imports made *inside* a third-party package (e.g. `langchain_community`'s
`UnstructuredFileLoader` importing `unstructured`). The former live example,
`scr/stores/llm/providors/medmo_8b_fp8.py`, was deleted on 2026-10-05 together with
`BGERerankerModalProvider.py` and `SentenceTransformerProvider.py`; copies are in
`.cache/deleted-archive-20261005/` (`SHA256SUMS` alongside).

---

## 4a. Outbound traces pass one redaction boundary (P11, 2026-10-06)

Every outbound trace payload goes through `TraceRedactor.redact_trace`
(`scr/trace_redaction.py:727`). A `TraceExporter` (`scr/trace_export.py:312`)
accepts only a `RedactedTrace`, and only that method can build one (`_MINT`,
`:553`).

- **`identifiers_only` is the default and carries no free text**: UUIDs, keyed
  pseudonyms, numbers, UTC timestamps, closed vocabularies
  (`IDENTIFIER_FIELDS`, `:182`). There is deliberately no "id-shaped string"
  kind, because `[A-Za-z0-9._-]+` accepts a one-word question or a file name.
  `full` adds only `FULL_TEXT_FIELDS` (`:252`), and unknown keys are dropped
  in both modes.
- **`full` with a cloud endpoint refuses startup**, even while export is
  disabled (`:361`). The endpoint is cloud unless provably ours: any host
  under `langchain.com`/`langchain.dev`/`langsmith.com` is cloud whatever is
  declared (`:110`), loopback and private IP literals are self-hosted, and
  link-local is cloud (`classify_trace_endpoint`, `:322`).
- **Pseudonyms** are an HMAC of the ERP name, keyed from
  `RAG_TRACE_PSEUDONYM_KEY_FILE` and never rendered by any `repr`.
  `canonical_erp_user_name` (`:476`) strips trailing U+0020 only (§5.6, PAD
  SPACE) and then applies `validate_access_user_id`; case is not folded.
- **One policy.** Keys that `scr/observability.py` knows are validated by its
  new public `safe_field_value` (`scr/observability.py:585`) and may only be
  narrowed, never widened. Do not add a second field policy.
- **The seam never blocks.** `submit_job_completed` is one `put_nowait`, and a
  full queue drops (`scr/trace_export.py:408`). The dispatcher calls it once
  per delivered job, after the receipt commits
  (`scr/integrations/raven_job_service.py:2714,2722`).
- **Export cannot be enabled in this build.** `RAG_TRACE_EXPORT_ENABLED=true`
  refuses at `run_native_dispatcher_from_environment` (`:3525`) until the
  LangSmith dependency (transitive only, unpinned), cloud vs self-hosted, and
  a `JobTraceLoader` (after P4) are decided. With tracing disabled, neither
  factory is called (`scr/trace_export.py:491`).
- The gateway → model hop forwards `traceparent` (`_upstream_headers`,
  `scr/gpu_modal/gateway/app.py:172`).
- **No stored aggregates (ق-أ):** `test/scr/DB/test_no_stored_aggregates.py` is
  a reviewed category for every column. A new column fails until it is
  reviewed there. The field audit and the migration proposal are in
  `docs/implementation/p11-raw-business-events-proposal-20261006.md`.

## 5. Testing traps that produce silent false passes

Each of these made a test lie. Latest measurement (2026-10-11, after the
first-question fixes, §5.14): **3971 passed, 15 skipped, 4 xfailed, 0 failed** with the
MariaDB config and `NON_RAG_MARIADB_REQUIRED=1` (census: 236 `non_rag_mariadb` tests
selected, 232 executed; `test/api_flow` alone 118 passed, 33 of them MariaDB) and **3739 passed, 247
skipped, 4 xfailed, 0 failed** without it; both collect 3990 items. Against the 3621
below, about 93 of the new items are §5.14's; the rest came from the GPU pass that
was running at the same time, so this is not a reconciled delta. Before it (the
GPU/prepare2 and CI passes): **3806 passed** with the MariaDB config and **3599 passed** without it, as
recorded by the passes before the first-question pass. The first-question pass then
added `test/infrastructure/raven_isolated/test_api_compose.py` (22 collected items:
the isolated Compose defaults rendered through the startup validators, §2.1) and
re-measured without MariaDB: **3621 passed, 236 skipped, 4 xfailed, 0 failed**
(3599 + 22). Before that, after the analytics pass (§3.1,
§5.13, 2026-10-11) **3788 passed, 14 skipped, 4 xfailed, 1 failed** with the MariaDB
config and `NON_RAG_MARIADB_REQUIRED=1` (census: 225 `non_rag_mariadb` tests selected;
`test/api_flow` alone 109 passed, 25 of them MariaDB) and **3568 passed, 235 skipped,
4 xfailed, 1 failed** without it. The one failure is not this pass's:
`test/tools/test_run_rag_acceptance.py::test_reviewed_local_manifest_is_gpu_free_and_uses_the_fixed_runner_stages`
expects the literal `tools/run_rag_acceptance.py --execute` in
`.github/workflows/rag-local-acceptance.yml`, and the CI/CD pass running at the same
time moved that call behind `make acceptance` (`Makefile:118`). The rest of the growth
is that pass's and the GPU pass's new tests, so this total is not a reconciled delta.
Before it, after the library/retrieval pass
(§3.1, 2026-10-11) **3700 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB
config and `NON_RAG_MARIADB_REQUIRED=1` (census: 218 `non_rag_mariadb` tests selected;
`test/api_flow` alone 109 passed, 25 of them MariaDB) and **3486 passed, 228 skipped,
4 xfailed, 0 failed** without it — +8 against the raven pass, all in the split
`test_pipeline.py` / `test_search_pipeline.py` pair (66 → 74 collected items: the
read-port, embedder-port, read-only-reach, no-reverse-import and round-trip tests, and
the pinned pre-split rankings). Before it, after the raven pass (§3.1,
2026-10-06): **3692 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB config
(`test/api_flow` 109 passed; of 218 `non_rag_mariadb` tests 214 passed, 4 skipped) and
**3478 passed, 228 skipped, 4 xfailed, 0 failed** without it — +3 against the
3689 / 3475 measured immediately before it: one new identity test in
`test_frappe_native_reader.py` and two `test_library_identity_boundary.py` cases for
the new `raven_chat_app.py`. Older baseline for comparison: the final verification
(2026-10-06, after §5.10 and the housekeeping in §5.12) measured
**3573 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB config and
`NON_RAG_MARIADB_REQUIRED=1` (identical on a second run and on two further pytest-cov
runs, so no flake was seen in four), and **3360 passed, 227 skipped, 4 xfailed,
0 failed** without it; both runs collect the same 3591 items. Of the **217** MariaDB
tests, **213 executed**: the other 4 are in `test/end_to_end/test_library_flow.py`
(`pytestmark` at `:57`) behind explicit opt-ins (`:233` `RAVEN_LIBRARY_REAL_E2E`,
real BGE gateway and Qdrant; `:338,477` `RAVEN_LIBRARY_AUTH_REVIEW`, a dedicated
loopback Qdrant) and skip even with the config. **The census banner still prints
"217 ... tests ran"**, because it counts *selected* marked tests, not executed ones
(`test/conftest.py:161-175`) — 3573 − 3360 = 213 is the real figure. `test/api_flow`
alone on MariaDB: **109 passed** (25 MariaDB tests), both runtimes `native+library`
and `native` rendering 49 operations each with 0 lacking a journey step. Before it,
the final-leftovers pass
(§5.10) measured **3318 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB
config (216 MariaDB tests ran; `test/api_flow` alone 93 passed), and
**3106 passed, 226 skipped, 4 xfailed, 0 failed** without it (the 226 skips are the
216 MariaDB tests plus 10 others). Its +18 against the 3300 below is +17 from its own
new mirror tests (18 collected items, one of them moved from
`test/scr/routes/test_data.py`) and +1 it did not add and did not reconcile
separately. Before it, the orphan cleanup (§5.9)
measured **3300 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB config
(216 MariaDB tests ran; `test/api_flow` alone 93 passed). Its −6 against the 3306 below
is fully its own, reconciled by collecting a pristine-overlay copy of the tree: −5 for
the deleted `test_embeddingprovidorfactory.py`, −2 because
`test/scr/integrations/test_library_identity_boundary.py` parametrizes over every
`scr/stores/access/*.py` file and lost `[request_context.py]` twice, +1 for the new
logger-parity test. Before it, the legacy RAG path retirement (§5.8) measured
**3306 passed, 14 skipped, 4 xfailed, 0 failed** with the MariaDB config (216 MariaDB
tests ran) — its own changes −11 test items, a concurrent `scr/gpu_modal/**` pass the
rest. The earlier figures:

- `.venv/bin/python -m pytest -q` with **no** MariaDB config →
  **3149 passed, 224 skipped, 4 xfailed, 0 failed**; the 224 skips include the 214
  MariaDB tests of §5.1, and the 4 xfails are the `pytest-archon` rules of §3.2.
- The same command **with** `NON_RAG_MARIADB_CONFIG` and
  `NON_RAG_MARIADB_CONFIRM=synthetic-only` (§5.1) →
  **3359 passed, 14 skipped, 4 xfailed, 0 failed**; all 214 MariaDB tests ran.
  `test/api_flow` has no pinned product defect left: the last one,
  `LEGACY_RETIRED_SCHEMA_500`, was resolved by the retirement, and
  `test_90_known_defects.py::test_no_runtime_can_reach_the_retired_projection_schema`
  now guards it.

The earlier 2561 / 194 and 2720 / 200 figures are superseded. The count is **moving**
while other work adds tests: re-measure rather than compare against the number; the
part that must hold is **0 failed**.

### 5.1 `--disable-socket` made the MariaDB set *unrunnable*, not merely unrun

`pytest.ini:4` runs the whole suite with `--disable-socket --allow-unix-socket`. Both
`socket.socket` and `socket.getaddrinfo` are blocked before a TCP driver can reach a
database, so the MariaDB-marked tests could not connect at all — which is why the
suite drifted onto SQLite (`test/conftest.py:229-246`).

**Count: 217** `non_rag_mariadb` tests, measured 2026-10-06 by the census banner of
the final verification (216 after the final-leftovers pass, before
`test/api_flow/test_02_validation.py::test_at_limit_arabic_text_is_stored_through_mariadb`
was added; 214 after the legacy-mode retirement, 217 before it; 185, then 191, on
2026-10-05), not 176. The suite prints the live census itself, so trust the banner
over this number:
`217 of 217 non_rag_mariadb tests DID NOT RUN (no schema configured)`
(`test/conftest.py:161-175`).

To actually run them:

```bash
python tools/dev/provision_non_rag_mariadb.py up
eval "$(python tools/dev/provision_non_rag_mariadb.py env)"
```

They need a harness fixture (`synthetic_mariadb_target`, `synthetic_mariadb_engine`
or `migrated_native_schema`), `NON_RAG_MARIADB_CONFIG` pointing at a **mode-0600**
JSON file, and `NON_RAG_MARIADB_CONFIRM=synthetic-only`.

**How the harness fails closed** — three distinct behaviours, do not conflate them:

1. **No config at all** → every marked test is **skipped** with one explicit reason
   naming the provisioning command, and the census banner prints
   (`test/conftest.py:155-174`). Skipped, not errored.
2. **No config and `NON_RAG_MARIADB_REQUIRED=1`** → collection raises
   `pytest.UsageError` and the run aborts, "refusing to report a run that skipped
   them" (`test/conftest.py:142-151`). The CI workflow file sets this
   (`.github/workflows/mariadb-baseline.yml:48`), but that file is untracked and so
   runs nowhere yet (§3.2).
3. **A config but no `NON_RAG_MARIADB_CONFIRM=synthetic-only`** → every marked test
   raises `pytest.UsageError` at fixture setup (`test/conftest.py:200-201`), i.e.
   **one error per marked test (217 at last count) that is not a real failure.** Set
   the variable.

A test **marked** `non_rag_mariadb` that requests none of the harness fixtures is a
collection-time `UsageError`, because it "would assert against no database and still
pass, which is worse than having no test, because it looks like coverage"
(`test/conftest.py:104-107,130-140`). A test that requests a harness fixture *without*
the marker is marked automatically (`:118-124`).

The loopback allowance lives on the fixture that needs it, never in `addopts`: it
re-enables sockets, restricts `connect()` to the loopback forms plus the one
disposable container name, and restores the block on teardown
(`test/conftest.py:228-255`).

### 5.2 MariaDB is the target. An entire defect class is invisible on SQLite.

SQLite "enforces no foreign keys by default, ignores declared VARCHAR lengths,
applies none of the Alembic migrations and has none of the row triggers the
migrations create — so the suite accepted rows production rejects"
(`.github/workflows/mariadb-baseline.yml:4-10`, repeated at
`test/scr/stores/library/test_core.py:20-28`).

Concretely:

- **Triggers.** MariaDB enforces complete native provenance on `model_runs` and
  `retrieval_results` with `BEFORE INSERT/UPDATE` triggers created by the Alembic
  revisions; a native row without `raven_provenance_key` is rejected with SQLSTATE
  45000. SQLite has no triggers, so the old fixture stored rows production refuses
  (`test/scr/stores/library/test_evaluation_ui_evidence.py:150-156`). The
  22-row-shapes figure quoted in session notes is **not reproducible from the code**;
  what is verifiable is that `test/scr/stores/library/test_core.py` (30 collected
  tests) moved wholesale off SQLite onto the migrated MariaDB head.
- **Foreign keys** need a per-connection `PRAGMA foreign_keys=ON` on SQLite — see
  `test/scr/DB/models/test_user_memory_fact.py:88` for the one fixture that still
  uses SQLite and therefore has to set it.

### 5.3 MariaDB's native `uuid` type does not sort in UUID byte order

`ORDER BY <uuid>` is **not** Python `sorted()` or `min()`. MariaDB's native `uuid`
type rearranges the UUID time fields, so its sort order differs from big-endian byte
order. The old SQLite fixture stored the same column as `CHAR(32)`, where the two
orders coincide — so an assertion that depended on it was an artifact of the fixture,
not a property of the code (`test/scr/stores/library/test_core.py:552-562`). Assert
*that exactly one row wins*, never *which*.

### 5.4 FastAPI 0.142 defers `include_router`

Measured on this application: a shallow walk of `app.routes` sees **0** entries with a
path and only `_IncludedRouter` placeholders whose `.path` is `None`, against **49**
operations in the rendered schema (53 while the four retired local-development
routes were mounted, 54 until the dead `/v1/nlp/generate` route was removed, both
on 2026-10-06). The isolated standalone app sees 0 against **15**
(14 paths — count operations, not paths)
(`test/scr/test_main.py:977-996`,
`test/scr/integrations/test_raven_chat_app.py:286-318`).

A naive route-presence assertion **passes on an empty set**.

**The rule:** scan the **rendered schema** (`app.openapi()`), and assert the scan
matched a non-zero count — `_assert_the_scan_matched_something(..., minimum=N)` is the
second line of defence, so a future refactor that reintroduces a shallow walk fails
loudly instead of going vacuous. If you must flatten `app.routes`, follow
`original_router` recursively (`test/scr/test_main.py:1397-1412`).

### 5.5 A `TestClient` *is* an `httpx.Client`

So the repo's network-proofing fixtures break it. Drive enforcement tests at **ASGI
level** instead (`test/scr/test_main.py:1416-1421`,
`test/scr/integrations/test_raven_chat_app.py:109-114`,
`test/scr/integrations/test_service_auth_pre_parse.py:6`).

In a file whose clients run through `httpx.MockTransport`, a blanket autouse fixture
that replaces `send` breaks them. **Put such tests in a separate file.** Both
`test/scr/test_paid_call_dispatch_sites.py:16-22` and
`test/scr/test_platform_import_isolation.py:28-31` exist as separate files for exactly
this reason, and say so.

**Never add a global autouse ledger fixture to `test/conftest.py`.** It declares no
autouse fixture on purpose: "it must never install a process-wide paid-call
allocation: a global ledger envelope here would silently permit paid dispatch for
every test in the suite" (`test/conftest.py:11-13`).

### 5.6 `utf8mb4_unicode_ci` ignores trailing spaces

Stored identities are `VARCHAR(140) COLLATE utf8mb4_unicode_ci`
(`scr/DB/external_user.py:72-74`, asserted at
`test/scr/DB/test_alembic_ownership.py:106`). That collation's comparison **ignores
trailing spaces**, so `"student "` and `"student"` are **one identity to every index
and every `WHERE` clause** and **two distinct strings to Python**. A trailing space is
not cosmetic; it is a second identity in Python and the same one in the database
(`scr/stores/access/identity_retirement.py:95-97`,
`scr/integrations/library_access.py:520`,
`test/scr/integrations/test_library_access.py:234-238`,
`test/infrastructure/frappe_raven_chat_bridge/raven_chat_bridge/test_native_reader.py:221`).

### 5.7 Native persistence is the only mode (legacy mode retired 2026-10-06)

The non-native ("legacy projection") mode could not serve any Alembic revision —
`chats`/`messages` are dropped at the head and `20261002` refuses to reach the head
with the flag false — and was retired, with the local-anonymous development chat
that wrote into the same projection. Rules that follow:

- **`RAVEN_NATIVE_PERSISTENCE_ENABLED` can only confirm native mode.** Unset or
  `1`/`true`/`yes`/`on` start; `0`/`false`/`no`/`off` and any unrecognised value are
  refused at startup by `scr/integrations/raven_persistence.py:require_native_persistence_mode`,
  which the API (`initialize_raven_chat_service`), the standalone chat app and both
  dispatcher entry points call first. The variable was kept so an environment file
  that still says `false` fails loudly rather than starting native silently. The
  truthy set is pinned to the migration gate's by parsing the applied revision
  (`test/scr/integrations/test_environment_bool_parity.py`).
- **`RAVEN_CHAT_ENABLE_LOCAL_ANONYMOUS=1|true` is refused at startup** in every auth
  mode (`scr/main.py:_local_anonymous_requested`). A developer `.env` that still
  enables it now stops the API; remove the line.
- `ChatNotFound` and `DevSessionOwner` live in `scr/DB/crud/ownership.py` (platform).
  `scr/DB/models/{chat,messages}.py` and `RetiredBase` **stay**, for one reason only:
  `alembic/env.py:34-36` imports `Chat` and `Message` by name, and Alembic files are
  frozen. No application module reads them since §5.8. Remove them only in the change
  that removes that import.
- Every deleted file is in `.cache/deleted-archive-20261005/` at its original path,
  with pre-change copies of every edited file under `legacy-mode-pass-20261006/` and
  a tracked/untracked `MANIFEST.tsv`.

Traps this retirement exposed:

- **A removed helper can be live through an in-function import of a *name*.**
  `raven_job_service._generate_with_telemetry` does
  `from scr.integrations.raven_chat_service import _generate_with_telemetry as ...`
  inside its body, so deleting the chat-service helper broke native generation while
  every unit test stayed green; only `test/end_to_end/test_native_chat_flow.py`
  caught it. Check names, not just modules, with an AST pass over every
  `ImportFrom` at any depth before deleting a symbol.
- **`pytest.raises(Exception)` around `anyio.fail_after` outside an event loop is
  vacuous**: it catches `NoEventLoopError` before the code under test runs. The old
  `test_the_legacy_dispatcher_refuses_to_start_on_the_retired_projection_schema`
  passed that way.
- **`scr.main` runs `load_dotenv()` at import**, so `test/scr/test_main.py` once
  mounted the local routes whenever the developer's `.env` enabled them: an
  operation count that depends on an untracked file. Scrub or pin every variable a
  composition test reads.

### 5.8 The legacy RAG path is retired (2026-10-06)

The path used when no library runtime is mounted — the `else` branches of
`scr/routes/{data,project,process}.py` and the `scr/controllers/` data, project and
process controllers they called — is gone, with its retrieval graph
(`Orchestration/graph.py`), telemetry (`llm/rag_telemetry.py`,
`Orchestration/retrieval_telemetry.py`), answer client (`llm/medmo_modal_client.py`,
`llm/prompts.py`) and `vectordb/provision.py`. Rules that follow:

- **Every `/v1/data/*`, `/v1/admin/academic-resources*` and `/v1/processes/*` route
  goes through `resolve_library_actor`.** With no runtime mounted that is the canonical
  503 `library_not_configured`, after the signature check and before a body byte is
  read. The one exception is the private download, which answers 404 `not_found`
  before resolving an actor. `test/api_flow/_journey.py:library_off` pins both.
- **`scr/controllers/basecontroller.py` stays and is live**: it is `DomainError` and
  its subclasses, which `scr/main.py` maps to the envelope and `library_api.py`,
  `library_access.py` and the routes raise (`request_context.py` was a fourth raiser
  until §5.9 deleted it). Only its `BaseController` helper class went.
- **Request fields only the legacy branches read are gone**: `chat_id` from
  `WebIngestRequest` (`extra="forbid"`, so a body still carrying it is a 422) and from
  the `/v1/data/documents` form; `resource_type`, `course_offering_id`, `published`,
  `exam_id` from the admin upload form (unknown multipart fields are ignored). The
  bridge (`library_actions.py`) sends none of them, and every one of these routes
  requires the bridge-only signature.
- **Every `"legacy"` identity source is gone from `scr/integrations/api_contracts.py`
  and `RavenTrainingDraftRequest`.** `source` is required and native-only on the memory
  and training-draft requests. A `source="legacy"` training draft — or one omitting
  `source`, which defaulted to it — used to answer **500** (`ProgrammingError` from the
  dropped `chats` table); it is now the canonical 422
  (`test_90_known_defects.py::test_a_legacy_training_draft_is_a_422_not_a_500_at_the_migrated_head`).
- **Claims and reconciliation are native-only.** `RagChatJobRepository.claim_next_*`
  refuse `native_only` other than `True`; `AnalyticsRepository` refuses any
  projection-sourced model run instead of querying a dropped table.
- The orphans this pass left outside its file ownership were removed by §5.9.
  `RAG_PLATFORM_DOMAIN` and `MEDMO_CACHE_SALT_SECRET` are read by nothing under `scr/`,
  `scr/gpu_modal/**` included. Both now appear only as no-longer-read names in
  `.env*.example` comments and `docs/env-contract.md` §7; the compose and k8s
  wiring of `MEDMO_CACHE_SALT_SECRET` was removed by §5.10.

### 5.9 The orphans of §5.7 and §5.8 are deleted (2026-10-06)

Proved unreachable with `iter_import_edges` run over the **whole** repository (not
only `_source_paths()`, which skips `test/` and `alembic/`), an AST pass resolving
every `ImportFrom` name at any depth against what the target module defines, and a
text sweep for string targets, `getattr` names, CI, Docker, compose and scripts:

- **Deleted:** `scr/stores/Orchestration/{retriever,graph_state}.py`; all of
  `scr/stores/vectordb/` (interface, factory, enums, Qdrant provider — the directory
  is gone, so `scr.stores.vectordb` no longer even imports as a namespace package);
  `scr/stores/embeddings/embeddingprovidorfactory.py` (and its mirror
  `test_embeddingprovidorfactory.py`); `scr/stores/rerankers/reranker_factory.py`;
  `scr/stores/access/request_context.py`; from `backend_client.py`, the
  `FileCatalog`/`ResourceCatalog`/`IngestionJobQueue` protocols, their record types and
  `ChatContext`; `ModelRunRecorder.bind_answer` (Protocol, null and SQLAlchemy
  recorders) together with `AnalyticsRepository.finalize_model_run_answer`; and the
  `"legacy"` arm of `chat_memory_api._fact_response`. **Kept and live:**
  `StudentAccessContext`, `ChatMessage`, the memory modules in `Orchestration/`, both
  embedding providers, the reranker provider and both interfaces.
- Archive: `.cache/deleted-archive-20261005/` at each original path, pre-change copies
  under `orphan-cleanup-pass-20261006/`, `MANIFEST.tsv` with tracked status,
  `SHA256SUMS` appended and verified with `shasum -c`.

Traps this pass exposed:

- **A package `__init__` re-export keeps a dead module on the live import path.**
  `scr/stores/access/__init__.py` re-exported `request_context`, so every
  `from scr.stores.access.backend_client import StudentAccessContext` — in twenty `scr/`
  modules — executed `request_context` and loaded `scr.controllers.basecontroller`
  and FastAPI with it. A walker query for "who imports `request_context`" answers
  only `__init__.py`; a dead module behind a re-export looks live. `rerankers/__init__.py`
  did the same for `reranker_factory`. Edit the `__init__` in the same change.
- **A dynamic lookup by name is invisible to every import walker.**
  `raven_job_service._bind_model_answer` called `getattr(recorder, "bind_answer", None)`.
  It had no caller (so removing `bind_answer` made it a no-op, not a crash), and only
  a text search found it. The leftovers pass removed it later on 2026-10-06
  (`.cache/deleted-archive-20261005/leftovers-pass-20261006/MANIFEST.tsv`); its twin
  `_reconcile_raven_answer_bind` (`getattr(recorder, "reconcile_raven_answer_binds")`,
  no caller) went in §5.10. The same `getattr` in
  `RavenJobDispatcher._reconcile_native_receipt_binds_once`
  (`scr/integrations/raven_job_service.py:2411`) is live and stays.
- **A name list a test iterates can go vacuous silently.** `PROJECT_LOGGERS` in
  `test/alembic/test_env_logging.py` held four loggers nothing creates
  (`rag.retrieval_telemetry`, `rag.model_telemetry`, `raven.local_chat_orchestration`,
  `raven.local_dev_chat`). `logging.getLogger` makes a missing name on demand, after
  `fileConfig` ran, so its `disabled is False` check passed on a logger never at risk.
  `test_project_loggers_are_exactly_the_named_loggers_in_scr` now pins the tuple to the
  literal `getLogger(...)` calls under `scr/` by set equality (mutation-checked both
  ways).
- **An anti-vacuity floor is not a drift alarm.** Deleting nine dead files took the ML
  runtime guard's scan from 153 to 144 files and tripped
  `assert len(in_scope) >= 150`. The floor went to 100, then to 138 with its derivation
  in a comment (§4), because 100 would have let all of `scr/integrations` vanish.

Left in place, with the reason:

- `scr/DB/models/{chat,messages}.py` and `RetiredBase`: `alembic/env.py:34-37` imports
  `Chat` and `Message` by name (the walker finds no other importer outside the models
  package and its own tests). Changing what Alembic's metadata sees can change
  autogenerate against applied history; remove them only with that import.
- `ModelInvocation.triggering_message_id` (`scr/integrations/model_telemetry.py:73`,
  refused for a native run at `:86`, persisted by `write` at `:175`); nothing passes
  it any more. `answer_message_id` was removed by the leftovers pass.
- Done since: the eight `scr/helper` settings only the legacy path consumed
  (`QDRANT_{PRIVATE,MATERIALS,EXAMS}_COLLECTION`, `RAG_{PRIVATE,MATERIAL,EXAM}_FINAL_TOP_K`,
  `RAG_RETRIEVAL_TOP_K`, `RAG_MAX_CHUNK_CHARACTERS`) left `scr/helper/__init__.py`
  (leftovers pass) and the examples (§5.10), and are in `docs/env-contract.md` §7
  with `EMBEDDING_PROVIDER` and `RERANKER_PROVIDER`; `pyproject.toml` no longer names
  `scr.stores.vectordb`.
- Done since (last-fixes pass, 2026-10-06): `RAG_HISTORY_TOKEN_BUDGET`,
  `RAG_CONTEXT_TOKEN_BUDGET` and `DIRECT_SELECTED_TEXT_TOKEN_BUDGET`, read by
  `scr/helper/__init__.py` but consumed by nothing (no reference in `scr/`, `test/`,
  `tools/`, `infrastructure/`, compose or Dockerfiles, by name or as an attribute of
  `scr.helper`), left `scr/helper/__init__.py` and `.env.example`, and are in
  `docs/env-contract.md` §7.
- `test/inventory/non_rag_coverage_report.json` is a dated measurement ("444 passed"),
  not generator output; it already held rows for 22 files earlier passes deleted and no
  pass rewrites it. The final verification wrote a new dated file beside it instead,
  `test/inventory/non_rag_coverage_report-20261006.json`, generated by
  `test/inventory/non_rag_coverage.py` from a branch-coverage MariaDB run
  (`--cov=scr --cov=infrastructure --cov=tools`). `non_rag_inventory.json` *is* generator output: regenerate it with
  `.venv/bin/python -m test.inventory.non_rag_inventory > test/inventory/non_rag_inventory.json`.

### 5.10 Final leftovers (2026-10-06)

- **Deleted** (each proved dead by a text search over `scr/`, `test/`, `tools/` and
  `infrastructure/` for the name, string and `getattr` forms included):
  `raven_job_service._reconcile_raven_answer_bind` (no caller) and
  `bind_native_answer` on the `ModelRunRecorder` Protocol, `NullModelRunRecorder` and
  `SQLAlchemyModelRunRecorder` (only a test called it). Its test also exercised the
  live `start`/`finish`, so it was kept and renamed
  `test_recorder_start_and_finish_commit_in_separate_transactions`; a native answer is
  bound only by `reconcile_native_answer`. `AnalyticsRepository.bind_native_model_run_answer`
  stays: its own reconcile methods call it.
- **Unwired:** `MEDMO_CACHE_SALT_SECRET` (read by nothing, `scr/gpu_modal/**` included)
  left `infrastructure/raven_isolated/{api,evaluation}.compose.yml` (a required
  `RAVEN_ISOLATED_CACHE_SALT_SECRET`) and the `rag-app-secrets` references in
  `infrastructure/k8s/base/{api,job-dispatcher}.yaml`. No test asserted that wiring.
- **Docs:** the eight dead settings left `.env.example` for `docs/env-contract.md` §7;
  stale citations in `infrastructure/qdrant/compose.yaml`, `infrastructure/qdrant/README.md`,
  `infrastructure/modal/README.md` and `tools/loadtests/rag_workload.py` now name what the
  code reads.
- **Inventory:** the live routes and document modules left `RAG_ONLY_PATH_PARTS` (§3.1).
- Archive: pre-change copies under
  `.cache/deleted-archive-20261005/final-leftovers-pass-20261006/pre-change/`,
  `MANIFEST.tsv` beside them, `SHA256SUMS` appended and verified with `shasum -c`.

Trap this pass exposed:

- **An authored-test mapping is evidence of a test, not of reachability.**
  `SQLAlchemyModelRunRecorder.bind_native_answer` was listed in
  `AUTHORED_BEHAVIOR_TESTS`, so the inventory showed it as tested behaviour although
  no production code called it. "Covered" and "live" are separate questions; ask the
  second with a caller search before trusting the first.
- **An exclusion list hides live code from the rule it exempts.** The routes and
  document modules sat in `RAG_ONLY_PATH_PARTS` after the legacy branches they were
  excluded for were gone, so the mirror rule never looked at them. Re-check an
  exclusion whenever the reason for it is deleted.

### 5.11 Every `/v1/chats*` request is gated before a body byte is read

`scr/integrations/service_auth.py:498` intercepts `/v1/chats` and every
`/v1/chats/...` path **unconditionally** (purpose `CHAT_METADATA`), like every other
route family in `_route_policy`. Inside the gate, `_require_credential_headers`
(`:503-518`) checks *presence* of the credential headers — both RFC 9421 headers in
signed mode, the bearer in the explicit development mode — and is called at `:381`,
before `_read_limited_body` first awaits `receive` at `:389`. A caller with no
credential therefore gets a 401 and never has its body read or decoded. The only
operations reachable without a credential are the **4 health GETs**
(`/v1/health/live`, `/v1/health/ready`, `/v1/health/chat/live`,
`/v1/health/chat/ready`), pinned by set equality (`_UNGATED_OPERATIONS`,
`test/scr/test_main.py:1223-1228`) in
`test/scr/test_main.py::test_no_rendered_operation_reaches_body_parsing_without_a_credential`.

### 5.12 Final verification (2026-10-06)

- **Inventory keys are now checked as well as their tests.**
  `test/inventory/test_non_rag_inventory.py::test_every_authored_behavior_key_names_a_symbol_the_inventory_still_finds`
  fails on any `AUTHORED_BEHAVIOR_TESTS` key that names no inventoried
  `path:qualname` (and on an `authored_module_tests` key that is not a file). It found
  three: the file key `infrastructure/frappe_raven_chat_bridge/setup.py` (already in
  `AUTHORED_MODULE_TESTS`; removed), `RavenNativeJobLifecycle.revalidate` (renamed to
  the real `revalidate_delivery_source`) and `RequestObservabilityMiddleware.dispatch`
  (the middleware is pure ASGI; `__call__` was already mapped; removed). Mutation-checked:
  re-adding each one, emptying the table, or adding a non-file module key each fails.
  `validate_raven_identifier` is mapped; `MAX_RAVEN_IDENTIFIER_LENGTH` is a module
  constant, which `_iter_symbols` does not record, so it has no key (its test pins it
  to 255). `missing_required_mirror` is 0 in the regenerated `non_rag_inventory.json`.
- **Trap: a test that never ran on MariaDB was failing.**
  `test_at_limit_arabic_text_is_stored_through_mariadb` renamed a chat right after
  `j.bootstrap`, and a rename is a 404 until the chat's typed `conversation_state` row
  exists (`raven_native_history.py:156-177`); the first UI `open` event creates it
  (`scr/DB/crud/conversation_activity.py:218-240`, `_lock_native_conversation_bucket`,
  in `native_analytics.py` until the analytics pass). The test now records that event first.
  Note the asymmetry for review: `GET /v1/chats/{id}` answers 200 with `title: null`
  on the same chat.

### 5.13 The analytics pass, stopped and finished (ق-ل, 2026-10-11)

The pass was stopped mid-way, and M2 finished it rather than roll it back (§3.1, §3.3).
State on resumption, measured before any edit: the code, tests, `MODULE_BY_PREFIX` and
the ratchet baseline were done and green (`make lint-ratchet` 351 / 361,
`business_slice_cycle` 0). `test/inventory/non_rag_inventory.json` had not been
regenerated, CLAUDE.md had not been updated, and the full suite had 3 failures, all
from the CI/CD and GPU passes running at the same time. Pre-change copies:
`.cache/deleted-archive-20261005/analytics-cycle-pass-20261011/`; M2's own copies and
evidence: `m2-analytics-finish-20261011/` (`MANIFEST.tsv`, `SHA256SUMS` verified with
`shasum -c`).

Traps this pass exposed:

- **Green is not finished.** A stopped pass can leave every test passing and the
  ratchet green while generated artifacts are stale. No test compares
  `non_rag_inventory.json` with the generator's output, so only regenerating it shows
  the drift. Regenerate and diff it whenever a pass resumes.
- **Expected values typed into a test do not prove "unchanged".** The
  event/feedback test (`test/scr/integrations/test_chat_metadata_api.py:433`) asserts
  hand-written expected values. They count as before/after evidence only because the same
  scripted run was also executed against the pre-change code. That ran on a scratch copy
  with the pre-change files overlaid and the new files removed, adapting only the two
  names whose API changed (`install_chat_metadata_routes(app)`, the clock module).
  The analytics report test (`test_analytics_reporting.py:408`) needs no such step,
  because its golden file was produced by the pre-split repository.
- **Moving code between slices raises pairs while totals fall.** Every statement that
  moves with its code is re-labelled with its new source slice, so a correct split
  raises pairs such as `answering -> raven` 25 → 36. Hand-merge per pair and name each
  moved statement (§3.2). A package `__init__` that re-exports a split-out module is a
  new statement, not a relabel. Here it is `platform -> answering`, from
  `scr/DB/schemas/__init__.py:7`.
- **Editing `non_rag_inventory.py` moves every CLAUDE.md citation below the edit.**
  Adding the two GPU classification lines shifted the slice-map citations in §3.1 by
  +5. Re-anchor citations with `grep -n` after the edit, not before. §3.4 (`:1955-1957`,
  now 2018-2020; `:2080`, now 2143) and §4 (`:1546-1549`, now 1588-1591) were already
  stale and are outside this pass's sections.
- **Ports keep the base class the route maps.** The metadata routes map
  `PermissionError` to 404 and `ValueError` to 409/429/422
  (`scr/integrations/chat_metadata_api.py`). So `DeliveredAnswerNotFound`
  (`scr/DB/crud/answer_read_model.py:50`) and the renamed `ConversationActivity*`
  errors keep those bases (`test_conversation_activity.py:106`). The MariaDB
  equality test's undelivered and edited-answer arms (404) would fail if they did not.
### 5.14 First-question fixes (2026-10-11)

The first real question on the new Modal account was delivered
(`.cache/first-question-20261011/receipt.json`) and exposed six defects; this pass
fixed them without touching `scr/gpu_modal/**`. Pre-change copies:
`.cache/deleted-archive-20261005/first-question-fixes-20261011/` (`MANIFEST.tsv`,
`SHA256SUMS` verified with `shasum -c`). The rendered OpenAPI (both runtimes, 49
operations; the standalone app, 15) is byte-identical before and after. `make
lint-ratchet` is unchanged at 352 / 361 (`business_slice_cycle`, `unmapped_path`,
`private_name_import` all 0).

- **Cold start.** `scr/integrations/model_gateway_readiness.py` (new, `answering`) asks
  `GET <MODEL_GATEWAY_URL>/readyz`: no body, no credential, no student text, no ledger
  unit. It is not a paid call, but it can wake a scale-to-zero Modal app, which bills
  seconds (§2.3). The dispatcher (`RavenJobDispatcher._defer_for_cold_model`,
  `raven_job_service.py:2727`) reschedules an answer job while the gateway reports its
  upstream `not_ready` behind a closed circuit. It holds no worker, owner slot or lease
  while waiting, the wait never counts as a provider rejection, and the stream gets one
  `snapshot` with `state="starting"`. The current frontend renders an unknown state as
  "Thinking…", because the Raven patches were not changed. The wait is bounded by
  `RAVEN_JOB_MODEL_COLD_START_BUDGET_SECONDS` (default 360, max 480, 0 = off) from the
  job's first claim, and the pre-dispatch (900 s) and library (600 s) deadlines still
  fence it.
- **Wake-on-open.** A committed chat `open` event calls the composition root's
  `app.state.chat_conversation_opened` (`chat_metadata_api.py:159`,
  `raven_chat_app.py:359`). It sends one readiness request per conversation per
  `RAVEN_CHAT_WAKE_ON_OPEN_COOLDOWN_SECONDS` (default 300), as a singleflight, at most
  once per global interval. `RAVEN_CHAT_WAKE_ON_OPEN=false` turns it off.
- **Failure notice.** A terminally `failed` answer now delivers a closed Arabic notice
  (`raven_job_contract.py:169-183`) through the same signed callback, with the same
  deterministic reply name and wire shape, so the bridge needs no change. The job stays
  `failed`, and the callback-confirmed name goes into `raven_reply_message_id`. Claims
  are fenced and limited to a one-hour window (`jobs.py:43-50,984`). There is no new
  column: an abandoned notice moves `available_at` past the window. The notice is
  excluded from later prompts and summaries, like a superseded reply
  (`_failure_notice_reply_message_ids`, mutation-checked). A failed reply's decision
  is `none`, never `pending`. Excluded kinds: `stale_source`, `delivery_source_gone`,
  `native_source_stale`, `cancelled`. `uncertain` is not terminal and gets no notice.
- **Hybrid by default.** `library.activate.compose.yml` now defaults
  `RAVEN_LIBRARY_HYBRID_ENABLED` to `true` and `RAVEN_LIBRARY_INGEST_INDEX_PROFILE` to
  `hybrid-v1`. `api-start.sh:31` always loads the reviewed, literal-only
  `library.hybrid.policy.activate.compose.yml` last. The dense-calibration overlay is
  loaded only on `RAVEN_ISOLATED_QUERY_POLICY=dense`, instead of the hybrid overlay
  rather than beside it, and is now a dense-only runtime. The code default in
  `scr/shared/env_flags.py` is still `false`, and the dense path stays (M4.1).
- **Paid calls per question.** Title and summary completions are priced `auxiliary`
  (`raven_chat_service.py:763,985`; a category that does not match the run's kind is
  refused before admission). §2.2's table row for `_completion` should now read
  "answer / auxiliary"; that section is outside this pass. The title was already once
  per conversation (deterministic job id). The summary now runs only when
  `native_summary_compaction_needed` (`raven_job_service.py:702`) holds: the
  unsummarized history exceeds half of `RAVEN_CHAT_MEMORY_TOKEN_BUDGET` (same
  conservative counter), or it would fill the history page. Otherwise
  `skip_native_summary_if_fenced` (`jobs.py:924`) resolves it with no model call.
  Measured in `test/api_flow/test_60_first_question_fixes.py`: before, 3 `answer`;
  after, the first question costs 1 `answer` + 1 `auxiliary`, and a follow-up costs
  1 `answer`.
- **Qdrant boot order.** A one-shot `raven-library-qdrant-init`
  (`library.activate.compose.yml:35`) runs `python -m scr.stores.library.worker
  --provision-qdrant` (`worker.py:679,713`). It only creates what is absent and has
  no delete path. The API, the dispatcher and the worker wait for it to complete. The
  API's `verify_ready` stays read-only.
- **`RAVEN_CHAT_MAX_NEW_TOKENS`** refusal (`raven_chat_service.py:500`) now names
  `RAVEN_ISOLATED_MAX_NEW_TOKENS` and the maximum (512), and never the value.

Traps this pass exposed:

- **An api_flow "no gateway call" assertion counted every request to the host.** The
  readiness GET is not a model call; `test_40_fail_closed.py` now counts only model
  paths, and `FakeGateway` answers `/readyz` unsigned.
- **`settle()` treated `failed` as at rest.** A failed answer with a due notice is
  now busy until the notice is delivered or abandoned (`test/api_flow/_harness.py`).
- **Summary tests drove a two-message history.** With the threshold, such a history
  never reaches the model. The three tests that exercise the summary call now set
  `memory_token_budget=1` so compaction is due, rather than asserting a call that
  production no longer makes.
- **Concurrent pass.** The regenerated `non_rag_inventory.json` shows 2
  `missing_required_mirror`: `scr/gpu_modal/query_path_inference/{snapshot_lifecycle,startup_timeline}.py`,
  which the GPU pass created during this one. Neither is this pass's.

 that repeatedly paid off

- **Use the enforcement code itself as the test oracle**, so documentation and
  enforcement cannot drift. `test/boundaries/test_module_boundaries.py` imports
  `ALLOWED_MODULE_EDGES`, `BUSINESS_MODULES` and `GPU_PLATFORM_EXEMPTION` from the
  enforcement module and asserts against them;
  `test/boundaries/test_import_baseline.py:106` asserts
  `set(baseline["contracts"]) == set(BOUNDARY_RULES)`.
- **Prefer a set equality over a count.** A count is a drift alarm that a legitimate
  new route trips, and it says nothing about correctness. See
  `test/scr/test_main.py:703-705,748,1363` for exact-set assertions over the rendered
  schema. Use a minimum-count guard only as the anti-vacuity backstop of §5.4.
- **Mutation-check a guard** by neutralising it and showing the tests fail. The
  parametrised-mutation form is in the repo:
  `test/scr/test_model_cost_ledger.py:127-141,418-430` mutates one envelope or state
  field per case and asserts the specific refusal.
- **Mirror with a parse test rather than importing across a boundary** when the import
  would break a contract. `test/scr/DB/models/test_user_memory_fact.py:70-72` rebuilds
  the MariaDB trigger predicate by `ast`-parsing the Alembic revision's source, proves
  the rebuild is the text the revision actually ships, and then asserts the SQLite
  `CHECK` is the *same* predicate rather than a weaker summary.
- **A subprocess is the only honest check for an import cycle.** By the time an
  in-process test runs, collection has already warmed `sys.modules`, so the suite stays
  green while a module is unimportable on its own
  (`test/scr/test_platform_import_isolation.py:1-36`).

---

## 7. Commands

```bash
make lint-ratchet     # THE lint gate: boundary violation count may never increase
make lint-report      # print measured counts, cycles, in-function imports
make lint             # all lint checks; only the ratchet can fail
make baseline         # regenerate import_baseline.json (reviewed changes only)
make test             # whole suite, MariaDB tests skip; bar is 0 failed; counts move (§5)
make test-mariadb     # whole suite on the disposable MariaDB (§5.1), coverage report only
make acceptance       # whole suite through the reviewed offline runner (activate .venv)
make image image-smoke  # build the API image, import scr.main offline, assert no ML runtime
make secret-scan      # gitleaks over git history, same config as CI (needs gitleaks)
make check-workflows  # workflows parse; no registry login/push/deploy (ق-س); SHA pins; paths exist
make untracked-deps   # files the workflows/Makefile name that git does not track yet
make ci               # lint + check-workflows + test: the minimum before asking for review
.venv/bin/python tools/check_modal_runtime_cost.py         # read-only; exit 2 ≠ OK
```

All of `make lint*` and `make check-workflows` is static analysis: nothing imports an
application module, reads settings, opens a database, starts a compose stack, or
reaches a paid provider (`Makefile:17-21`). No target deploys, pushes or makes a paid
call. CI runs the same targets; contribution rules (branch `<type>/<plan-id>-<slug>`,
Conventional Commits with the plan ID in the PR title, one feature per PR, squash
merge, and the owner's exact commit-and-PR steps) are in `CONTRIBUTING.md`, in Arabic.
