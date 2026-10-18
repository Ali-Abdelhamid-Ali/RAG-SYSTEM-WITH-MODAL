# WP6 integration contract / requests

These are required owner changes outside WP6; no such source was edited here.

* **WP3** `scr/integrations/raven_job_dispatcher.py`, `scr/main.py`, and service
  auth composition: preserve `dispatcher` service name; one-way typed control
  and files only, no native calls or credentials. Read purpose files at
  `/run/secrets/{control,files,results,replay}.json` as appropriate; dispatcher
  additionally reads `/run/secrets/gateway.json`. The records have key_id,
  purpose, site, base64 secret, status, not_after. Purpose names are
  `control/files/results/vault/gateway/replay`; align with WP1 before merge.
  SQL URL remains in service-specific database.env. Wire runtime OFF flags to
  actual refusal, including no trace feedback/history/facade/stream/cache.
* **WP4** `scr/stores/library/sandbox.py`: implement the no-network/no-secret
  entry point reading `/var/lib/rag-sandbox/input` and writing job-scoped
  `/var/lib/rag-sandbox/output`; no SQL/Qdrant/retrieval clients in this process.
  API/trusted coordinator stages bounded per-job inputs into the input volume.
* **WP4** `scr/stores/library/mediated_writer.py`: trusted executable, default
  durable queue loop; only Qdrant client with `/run/secrets/qdrant-write.key`.
  API/dispatcher use `/run/secrets/qdrant-read.key`; add these loaders in their
  composition (`*_FILE` settings can be aligned to the mounts at merge time).
  Provision indexes via this writer, not an independent write-credential init.
  Enforce pseudonymous complete tuple schema, live permits, encrypted text,
  tombstone checks/drain/fencing and 30-day active-store expiry.
* **WP4 + WP3** the writer supports
  `--restore-reconcile --journal /run/rag-dr/tombstones.jsonl`. The append-only
  external JSONL journal has contiguous `sequence` starting at 1 and opaque
  `resource_ref` (ASCII alnum/_/-, <=128 chars), plus owner-defined version,
  deletion/generation and timestamp fields. Durably replicate a tombstone
  before acknowledging deletion. Never journal source text/PII. During replay,
  provision if absent, fence/drain stale producers, reapply deletions to SQL,
  Qdrant, originals/chunks/results/evidence/queues, reconcile/readback. Exit 0
  only after completion, stdout exactly one JSON object:
  `{"journal_sha256":"<sha256 of exact current bytes>","sequence":N,
  "reconciled":true,"writers_drained":true,"readback_verified":true}`.
  stderr is metadata-only. Nonzero/malformed/stale receipt keeps startup
  blocked. Consumers recheck SQL tombstones and live policy on every operation;
  startup markers do not substitute for that gate. Race-safe journal snapshots
  and compaction require a separate ADR; no truncation/compaction is allowed now.
* **WP4 clients** use `https://retrieval:8443` and the internal CA. Contracts:
  `bge-m3`, `bge-m3-hybrid`, `bge-reranker-v2-m3`, unchanged `/v1/embeddings`,
  `/v1/hybrid/embeddings`, `/v1/rerank`. Indexing sets
  `X-Retrieval-Priority: batch`; query defaults to `interactive`. Max512 tokens
  per inference; clients must chunk explicitly. No unknown priority fallback.
* **WP5** `scr/gpu_modal/gateway/config.py`: load `MODAL_PROXY_TOKEN_FILE`.
  Permit-enforcing generation uses the approved university Modal manifest;
  retrieval URLs are local HTTPS. No deployer tokens in runtime. Header-based
  batch priority must be preserved when relaying indexing, or WP4 calls the
  local retrieval endpoint directly. GPU overlay keeps indexing on CPU.
* **WP7** `tools/production/build_release.sh`, `infrastructure/images/**`:
  package `infrastructure/production/{dr.py,runtime_guard.py}`, retrieval code
  and all new compose config. Build retrieval Dockerfile with a reviewed
  PYTHON_IMAGE digest, a generated complete `requirements.lock` and offline
  `wheelhouse/` from requirements.in; produce SBOM/security scan/image digest.
  No lock or wheel hashes were invented in the network-disabled WP6 sandbox.
* **WP8** `infrastructure/production/RUNBOOK.md`,
  `tools/production/{owned_stack.py,owned_port_guard.py,install_release.sh}`:
  replace retired db-server-host topology and service/volume/network inventory
  with README.md/compose.yml; refuse activation before external tombstone
  readback and tailnet/firewall verification. The old owned lifecycle tooling
  does not understand this stack and must not activate it. Own journal
  replication, backup schedules/expiry, encrypted scratch and VM acceptance.

The bootstrap vault key is generated only in `bench/vault.json`, never in
`keys/` or runtime. After verified native transfer, remove `bench/` and use
`prepare_secrets.py --no-bench` thereafter. A missing exported vault key is not
silently regenerated. Native vault rotation/backup belongs to WP2/8.

Additional merge requests:
* **WP5** `scr/gpu_modal/gateway/app.py::_upstream_headers` (the header builder at
  the current line179): do not forward the Modal runtime Bearer credential to
  local retrieval URLs; preserve only route-appropriate internal metadata and
  the explicit batch priority header.
* **WP7** `test/tools/production/{test_release_scripts.py,test_rc2_build_release.py}`:
  recognize retrieval as a third first-party built image. Current build_release
  rejects RAG_RETRIEVAL_IMAGE as an unknown third-party image, causing35 new
  cross-WP failures in the broad gate (32 release tests +3 obsolete semantic
  preflight assertions; baseline has80 common failures, plus2 archive-context
  failures). Update `test_semantic_preflight.py` (unassigned in WP scope) to
  prove retired networked library startup is absent and sandbox has no secret,
  rather than require the removed LMS sync worker/tokenizer binding.
* **Orchestrator/WP8** `tools/production/backup-lib.sh` (outside WP6 ownership):
  update WRITER_SERVICES to `api dispatcher library-worker mediated-writer`
  and INDEX_WRITER_SERVICE to `mediated-writer`. WP6 scripts currently override
  running_writers and pause all data writers, so obsolete constants cannot
  silently omit the trusted writer. Consolidate these overrides when adopting
  the new deployment lifecycle.

## INTEGRATION-1 resolution

The runtime now uses strict WP3 keyring projections from `runtime_secrets.py`,
not bootstrap family seeds. API receives inbound jobs/chat-metadata/library-admin,
response-only result-write, cursor and parts-AES mounts. Dispatcher receives only
gateway signing, text-AES and read-only Qdrant/retrieval credentials. Gateway
uses `scr.runner.gateway_app:create_app --factory`, SQL permit CAS and the
separate sealing key. `bench/answer-vault.keyring` is its explicit native decrypt
export; copy it through the operator's secure channel, then remove `bench/`.
Never substitute request-signing keys for that keyring. Missing existing cipher
or purpose seeds refuse regeneration on restart.

Operators must supply `RAG_ASSISTANT_PIN_MANIFEST_FILE` (pins/deployment) and
`RAG_RETRIEVAL_CLIENT_MANIFEST_FILE`. The latter has `approved_origin`,
`embedding`/`reranker` LocalPins and an exhaustive `index_schemas` list. Each
retrieval model digest is SHA256 of canonical compact sorted JSON of its pinned
artifact-file map; tokenizer digest is that map's `tokenizer.json` digest.
Retrieval startup compares those pins against the fully verified model manifest.
The writer refuses unknown `assistant_*` collections outside that registry.
No production account/region/artifact hashes are invented in this repository.

The networkless sandbox and durable writer coordinator are executable. Catalog
and part staging is pushed only; source digest is rechecked before sandbox
staging. Publication uses producer slots before text encryption/embedding and
checks native tombstones/job fences before final SQL completion. Unknown sends
block drain across restarts. Restore replays the native contiguous journal and
purges dependent results/parts/registered vector profiles; missing catalog tuple
bindings refuse reconciliation. Live SQL/Qdrant crash/restore commissioning is
still required; offline doubles are not proof of MariaDB lock behavior.

`tools/production/{build,install}_release.sh`, v1 student simulation, pull LMS
sync, browser console, streaming probes and LangSmith verification are retired.
Use `tools/release` for physical app/OCI artifacts and `tools/press_rollout` for
Press plans; `test/end_to_end/a0_retirements.json` records replacement coverage.
