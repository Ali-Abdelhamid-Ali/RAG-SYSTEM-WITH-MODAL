# Exclusive edit ownership

Source: repo-round4 §7; braces denote alternatives. Longest/more-specific path
wins. Read access is shared. Owning a test does not grant edits to its fixture
or source dependencies. Changes outside ownership are requests, never a small
fix in another package. Orchestrator merges/reviews; implementers do not commit.

| Path | Owner |
|---|---|
| `contracts/assistant_v2/**`, `test/contracts/assistant_v2/**` | WP1 baseline; WP2-CONTRACT owns the Phase-2 revision in this worktree |
| `bridge/raven_chat_bridge/**`, `bridge/{endpoint_contracts,module_boundaries}.json`, `bridge/tests/**` (except distribution test), `test/infrastructure/frappe_raven_chat_bridge/**` | WP2 |
| `scr/**` except `stores/**` and `gpu_modal/**`; `alembic/**`; `test/scr/**` with same exceptions; `test/alembic/**`, `test/api_flow/**` | WP3 |
| `scr/stores/**`, `test/scr/stores/**` | WP4 |
| `scr/gpu_modal/**`, `infrastructure/modal/**`, `test/scr/gpu_modal/**` | WP5 |
| `infrastructure/production/**` except RUNBOOK.md; `infrastructure/{qdrant,monitoring,retrieval}/**`; `tools/production/{backup.sh,restore.sh,prepare_secrets.py}`; `test/infrastructure/production/test_compose.py`; `test/tools/production/{test_backup_restore.py,test_prepare_secrets.py,fake_docker.py,backup-test.compose.yml}`; `test/infrastructure/retrieval/**` | WP6 |
| `.github/**`; root `{pyproject.toml,Makefile,requirements-*.txt,BRIDGE_CANONICAL.md}`; `bridge/{pyproject.toml,MANIFEST.in}`; `bridge/tests/test_distribution_manifest.py`; `infrastructure/images/**`; `tools/release/**`; `tools/production/build_release.sh`; `test/tools/production/{test_release_scripts.py,test_root_bridge_namespace.py,test_bridge_source_parity.py,test_press_root_discovery.py}`; `test/tools/release/**` | WP7 |
| Root `raven_chat_bridge/*`, `infrastructure/frappe_raven_chat_bridge` | WP7 links only; targets still WP2 |
| `bridge/PRESS_INSTALL.md`, `bridge/deploy/**`, `infrastructure/production/RUNBOOK.md`, `tools/production/press_rc2/**`, `tools/press_rollout/**`, `test/tools/production/test_press_rc2_*.py`, `test/infrastructure/production/test_runbook_safety.py`, `test/tools/press_rollout/**` | WP8 |
| `bridge/RAVEN_LINKAGE.md`, `tools/raven_linkage/**`, `test/tools/raven_linkage/**` | WP9 |
| `tools/acceptance_v2/**`, `test/tools/acceptance_v2/**`, `test/end_to_end/**` | WP10 |
| `test/conftest.py` shared root fixture | WP3 single owner recorded here; all other WPs read-only and request changes |
| `pytest.ini` shared test configuration | WP7 single owner recorded here; changes coordinated with WP3 |
| All other paths, including `.agents/**`, `.codex/**`, root boundary/inventory fixtures | Unassigned/read-only; orchestrator sends a scoped ownership decision to WP1 before edits |

WP3 owns **all** SQL models/Alembic, including WP4's text/writer/deletion metadata
and WP5's permit consumption. No duplicate migrations from other WPs. WP2 owns
native DocTypes/locks/Vault; no WP writes directly into native MariaDB remotely.
WP6 owns local inference service; WP4 its clients. WP5 owns gateway/Modal Docker
sources; WP7 assembles/releases those unchanged from one commit. WP1 freezes
ports/models, no service-to-service runtime imports.

Required requests to owners:

* WP2/WP3: implement response signature transport in AUTH.md, exact header/body
  binding, ≤25/1MiB limits, and schema/relational validation; confirm this frozen
  interface before integration. Five DocType names follow the explicit WP1
  request, rather than Work Item/Control State alternatives in the gap map.
* WP3: `scr/shared/service_auth.py` route/purpose caps and standalone auth wheel
  version for v2; existing canonical signature profile stays unchanged. Add SQL
  idempotency/part/cursor fields to the appropriate existing ledgers and the four
  tables in DDL.sql. Supply PermitConsumer to WP4/WP5.
* WP4: exact tuple OR-of-ANDs everywhere, encrypted text port and mediated writer
  fences; send all actual dependency metadata to WP3 assembler.
* WP5: bounded InferenceRequest adapter at `/v1/chat/completions`, consume the
  authoritative permit after admission, compare approved deployment/pins and
  prompt digest; return sealed result through trusted sealer, no prompt logging.
* WP7: package this contract as a versioned standalone dependency/schema artifact
  for backend/gateway/bridge; never copy `scr` into bench. Include `pydantic>=2,<3`
  for runtime and `jsonschema>=4.18,<5` for contract-test environment (missing in
  supplied venv at implementation start). No network install performed by WP1.
* Every removal owner: replace legacy success-path assertions with route-refused/
  absent-method tests and preserve security denial semantics (see retirement map).

These are implementation dependencies, not claims that another WP has already
accepted or implemented the contract. Live regions/workspace/keys belong to the
operator; all golden fixture secrets/identities are explicitly TEST-only.

## Phase-2 contract handoff

FINAL-ARCHITECTURE-v2 §6 supersedes the historical A₀-only feature scope.
WP2-CONTRACT owns only the two contract/test directories above and does not
grant any Phase-2 consumer overlapping runtime filesystem ownership. Historical
WP2 (Bridge rewrite) and WP2-CONTRACT are distinct packages. Full schema/consumer
and refusal mapping: [PHASE2.md](PHASE2.md).

| Consumer | Contract dependency / required acceptance |
|---|---|
| WP2-DELETE | private resource generation/TTL, image lifecycle, fact revocation; fence/drain/purge/restore before PRIVATE opens |
| WP2-PRIVATE | owner/version PDF descriptor and explicit capability, exact selection tuples; cross-owner read/select/search/delete and no existence disclosure |
| WP2-IMAGE | exact File revision, source/sanitized digest, byte/pixel caps and sanitization; separate approved class/model support; PRIVATE infrastructure first |
| WP2-UX | native immutable selection revision/CAS, course/chapter/lesson/private IDs, thread binding; native history display does not imply prompt history |
| WP2-SOURCES | gated source tuple/version/digest and full manifest provenance; titles/excerpts stay out of cards/realtime |
| WP2-MEMORY | bounded history/summary window, approved owner/thread fact graph, TTL/revocation; DELETE + UX first |
| WP2-FEEDBACK | resulting owner/thread/source/selection/answer revisions; no text export; reaction protocol remains separately owned |
| WP2-DIAG | closed refusals and dependency metadata; native operator/target authorization, no foreign existence or prompt export |
| WP2-STREAM | complete dependency hash and live gates for all actual inputs; streaming itself remains absent from this revision |

Requests to existing runtime owners before use:

* Bridge (`bridge/raven_chat_bridge/v2_models.py`, `control.py`, `policy.py`,
  `files.py`, `library_actions.py`, `vault.py`): negotiate revision and flags,
  derive owners/threads natively, resolve selection hierarchy with revision CAS,
  apply fresh dependency gates and authenticate the new hash through Vault/AAD.
* Backend (`scr/exchange/service.py`, `library.py`, `scr/runner/contracts.py`,
  `prompt.py`, `dispatcher.py`, plus WP3-owned SQL/Alembic): add coordinated typed
  adapters and durable source/selection/TTL/revocation/generation ledgers; keep
  unknown revisions refused and DELETE gating PRIVATE launch.
* Gateway (`scr/gpu_modal/gateway/**`): negotiate Phase-2 manifest/inference
  schema, consume fresh permits against the full new hash, preserve byte/token
  caps, and refuse unapproved image/private classes/model inputs without fallback.
* Release owner (`tools/release/export_app_repo.py` and dependency/schema
  artifacts): package the reviewed revision and regenerate coordinated runtime
  snapshots only when adapters land; contracts in this worktree enable nothing.
