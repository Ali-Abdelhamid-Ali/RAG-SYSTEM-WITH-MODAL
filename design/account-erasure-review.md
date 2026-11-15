# Account erasure candidate — review only

This branch ports the locally reviewed account-erasure candidate to its authoritative repository. It is not ready to merge or deploy and does not establish complete account erasure.

## Provenance and validation

- Base: main `f02f2afb797fc9b8edcbb8793899d5c952e06b98`.
- All 294 Python files in the previously captured deployed-source manifest match this base byte for byte. This is not a fresh production-state check.
- The 39 captured Alembic Python files also match. Add the 11 new revisions as an overlay; do not replace historical migrations. The resulting revision graph has one head and no missing parent.
- Candidate: 35 existing source files modified, 50 new source modules, no source deletion. Tests are portable under `test/account_erasure`.
- Local validation: 241 tests passed, zero skipped, plus 35 pytest subtests, with network sockets disabled and dotenv/LangSmith tracing disabled. This total includes the 184 candidate tests; do not add those counts together.
- New source, migrations and tests remain at or below 150 lines. Some existing modified files exceed that limit; existing responsibilities were preserved rather than split during a provenance-only port.

Reproduce in an environment with the repository's test dependencies:

```sh
PYTHON_DOTENV_DISABLED=1 LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false \
EYE_COLLEGE_SOURCE=/absolute/path/to/eye_college \
python -m pytest test/account_erasure \
  test/scr/stores/access/test_identity_retirement.py \
  test/scr/integrations/assistant_mobile/test_files.py \
  test/scr/stores/library/test_storage.py -q
```

`EYE_COLLEGE_SOURCE` is the local reviewed college app checkout for two cross-service contract tests. Without it those tests are explicitly skipped. The root pytest configuration blocks network sockets. SQLite, temporary bytes, ASGI test clients, subprocesses, synthetic signatures and fake external stores do not prove live MariaDB/Redis/Qdrant/Frappe concurrency or production behavior.

## What the candidate supplies

Identity-epoch binding for new work, scoped checkpoint ownership, durable upload/image reservations, a retirement operation/subject ledger, signed OAuth-revocation acknowledgement logic, cleanup progress and receipts, known Raven-message manifests, and recovery helpers for interrupted cleanup. The college-side companion remains Draft eye_college PR 156.

## Confirmed merge/deployment blockers

1. The old `/v1/admin/identity-retirements` route is still mounted and performs the old SQL purge without the new lifecycle. It accepts a different body and returns `applied`; this is not the new signed acknowledgement contract and cannot prove physical erasure.
2. The new revocation receiver, coordinator and SQL finalizer are not connected as a complete production workflow. The coordinator deliberately stops at `legacy_evidence_pending`; it must not report completion or release the subject based only on the current receipts.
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
