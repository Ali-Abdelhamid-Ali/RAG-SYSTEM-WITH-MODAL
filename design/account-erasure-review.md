# Account erasure candidate — review only

This branch ports the locally reviewed account-erasure candidate to its authoritative repository. It is not ready to merge or deploy and does not establish complete account erasure.

## Provenance and validation

- Base: main `f02f2afb797fc9b8edcbb8793899d5c952e06b98`.
- All 294 Python files in the previously captured deployed-source manifest match this base byte for byte. This is not a fresh production-state check.
- The 39 captured Alembic Python files also match. Add the 11 new revisions as an overlay; do not replace historical migrations. The resulting revision graph has one head and no missing parent.
- Initial port: 35 existing source files modified, 50 new source modules, no source deletion. Tests are portable under `test/account_erasure`.
- Local validation: 419 tests passed and 47 pytest subtests passed, with 47 MariaDB tests explicitly skipped because no disposable schema is configured. Network sockets and dotenv/LangSmith tracing were disabled. This total includes the earlier candidate and regression test counts; do not add those counts together.
- New source, migrations and tests remain at or below 150 lines. Some existing modified files exceed that limit; existing responsibilities were preserved rather than split during a provenance-only port.

Reproduce in an environment with the repository's test dependencies:

```sh
PYTHON_DOTENV_DISABLED=1 LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false \
EYE_COLLEGE_SOURCE=/absolute/path/to/eye_college \
python -m pytest test/account_erasure \
  test/scr/stores/access/test_identity_retirement.py \
  test/scr/integrations/assistant_mobile/test_files.py \
  test/scr/stores/library/test_storage.py \
  test/scr/test_main.py test/scr/integrations/test_raven_chat_app.py \
  test/scr/stores/library/test_worker.py test/scr/stores/library/test_core.py -q
```

`EYE_COLLEGE_SOURCE` is the local reviewed college app checkout for two cross-service contract tests. Without it those tests are explicitly skipped. The root pytest configuration blocks network sockets. SQLite, temporary bytes, ASGI test clients, subprocesses, synthetic signatures and fake external stores do not prove live MariaDB/Redis/Qdrant/Frappe concurrency or production behavior.

## What the candidate supplies

Identity-epoch binding for new work, scoped checkpoint ownership, durable upload/image reservations, a retirement operation/subject ledger, signed OAuth-revocation acknowledgement logic, cleanup progress and receipts, known Raven-message manifests, and recovery helpers for interrupted cleanup. The college-side companion remains Draft eye_college PR 156.

## Confirmed merge/deployment blockers

1. The signed `/v1/admin/oauth-revocations` route is now installed in both real application factories, independently of the shared app legacy-bridge flag. It atomically records an operation, subject fence and revocation receipt, then returns `revocation_acknowledged` with the exact body hash. Blocking SQL runs in the thread pool. The historical `/v1/admin/identity-retirements` endpoint authenticates then returns 410 without SQL; callers must explicitly migrate to the new contract. The old lower-level SQL helper remains internal compatibility code, not a route to complete erasure.
2. Although the revocation receiver is mounted, the coordinator and SQL finalizer are not connected as a complete production workflow. The coordinator deliberately stops at `legacy_evidence_pending`; it must not report completion or release the subject based only on the current receipts.
3. Ordinary request behavior changes before cleanup is invoked. The HTTP barrier is configured from the existing originals-root setting; new epoch/schema requirements affect private requests, uploads and jobs. The native job dispatcher now requires a real shared originals root. Validate both application factories, normal clients and all participating processes before activation.
4. New tables/columns require reviewed migrations before any affected runtime runs. There is no automatic migration or schema creation in this branch. No migration has been run on production.
5. Legacy unbound records, historical checkpoints/images, jobless Raven inventory, final identity/operation PII scrubbing and external trace retention remain incomplete. Do not infer ownership merely from a user name or creation time.
6. Production volume identity, configuration, database concurrency, authenticated worker wiring and real account acceptance are not proven by the local tests.

## Source decisions

The repository's existing SQL purge, library storage cleanup and signed service-auth implementation are the primary compatibility sources. The candidate preserves historical data that lacks attribution rather than claiming its deletion. New identity scoping uses explicit evidence.

- SQLAlchemy transaction/savepoint ownership: https://docs.sqlalchemy.org/en/21/orm/session_transaction.html#using-savepoint
- LangGraph thread-scoped checkpoint persistence: https://docs.langchain.com/oss/python/langgraph/persistence

No production deletion, route activation, scheduler activation, migration, Build or Deploy was performed for this port. Do not treat this document or a green test run as authorization to activate it.

## CI boundary for this review

The existing pull-request workflow builds an API image. The initial Draft commit uses `[skip ci]` so this review does not start that Build; no workflow settings or permissions are changed. All repository workflows are push/pull_request or manual, with release limited to version tags; no pull_request_target workflow was present in the reviewed base. Required checks may remain pending and this Draft is not mergeable on the strength of the local tests. A future authorized validation must run the required checks before merge.

GitHub's documented skip behavior: https://docs.github.com/en/actions/how-tos/manage-workflow-runs/skip-workflow-runs

## Mounted receipt acceptance

The real shared and standalone factories accept signed ADMIN receipts and preserve one operation/subject/receipt across independently signed retries. Tests prove exact body digest, wrong purpose and tampered body rejection, nonce replay rejection, conflicting identity rejection, clean failures for missing runtime/schema, and authenticated legacy refusal without calling SQL purge. The receipt confirms the sender assertion; it cannot independently prove that the sender revoked OAuth. The college sender must commit revocation and its outbox first. No cleanup worker or final completion is started by this endpoint.

## Explicit local cleanup-worker connection

`run_retirement_cleanup_batch` composes the existing retirement cycle and LibraryWorker under one live exclusive token. It requires a committed revocation receipt and exact active subject before cleanup. A separate `allowed_cleanup_job_ids` contract limits library claims to cleanup jobs only; the existing index/reindex allowlist semantics remain unchanged. No scheduler or cleanup HTTP endpoint was added.

Eligibility filters the matching private owner/epoch/resource/version and due pending or expired-lease jobs before applying the limit. Tests cover a lower-ID deferred/actively leased job followed by ready work, so it cannot hide ready work behind the limit. Shared, legacy and other-owner originals remain; unrelated index/LMS jobs are not claimed. Failed SQL completion after unlink retries idempotently while the subject remains fenced. Closed or forged barrier tokens are refused before cycle effects.

The limit bounds library job claims only. Existing upload, image and semantic/checkpoint scans are not globally bounded by it, and no overall time or transaction-size guarantee is made. Live MariaDB concurrency and full-store completion remain unproven. The explicit function is not activated on production; the coordinator still reports pending legacy evidence rather than complete.

A cross-service test now uses the actual college RevocationDelivery, SignedAdminHTTP and AdminRevocationSigner against the real standalone assistant app, with temporary SQLite and synthetic keys. It checks durable receipt/idempotency and that a wrong response reference/hash is refused even with HTTP 200. It does not prove OAuth revocation or a real Frappe commit.

## Mounted known-Raven-reference exchange

Both actual application factories now install signed ADMIN POST routes `/v1/admin/raven-manifest` and `/v1/admin/raven-removal-receipts`, independently of the legacy bridge flag. They reuse the existing configured retirement barrier and refuse missing runtime/barrier/schema with fixed unavailable errors. Export and receipt SQL execute away from the ASGI event loop. This does not enable any cleanup scheduler or replace the old 410 refusal.

The actual college RavenManifestClient and RavenRemovalDelivery exchange paged job-reference manifests and signed receipts with both actual ASGI factories in local tests. The page limit bounds response items, not the total underlying manifest scan. A receipt covers only known physical/unclassified references, never all Raven content or whole-account erasure. Historical/jobless content remains unresolved; the captured Raven source lacks enough Raven User lifecycle evidence to infer a historical account epoch from membership/name/timestamp alone.

After a real local SQL-finalizer pass, an independently signed retry of the identical prior acknowledgement is accepted from the stored receipt without reconstructing deleted job rows. This requires the same operation binding, active subject, manifest digest and exact original body hash; it creates or changes no receipt. A newly valid same-site ADMIN key may authenticate the retry without overwriting the original receipt metadata. Changed bytes/owner/epoch/digest, reused nonce, missing receipt or a released subject are refused. This is not final account completion and does not release the fence.
