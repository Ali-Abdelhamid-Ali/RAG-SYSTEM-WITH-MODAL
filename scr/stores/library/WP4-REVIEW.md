# WP4 handoff — uncommitted

All authored changes are under scr/stores and test/scr/stores. No delegation,
commit, production DDL, network request or dependency installation was performed.

## Implementation

- tuple_schema.py: nine-field payload, complete tuple tags, schema fingerprints,
  canonical chunk IDs and validated OR-of-AND filters.
- qdrant_boundary.py: sole Qdrant transport, read/write capability separation,
  dense/sparse/scroll/neighbors filters, response revalidation, indexed tenant tag,
  collection/index readiness, bounded upserts and exact filtered readback.
- encrypted_text.py: AES-256-GCM + key IDs + authenticated metadata, immutable
  SQL batch insert/retry, one batch SELECT after authoritative permit consumption,
  expiry <=30 days; no schema creation in production code.
- mediated_writer.py: current tombstone/generation checks, producer slots before
  ciphertext preparation, fenced batches, drain/purge/readback, unresolved network
  writes block purge, all registered schemas/profiles deleted before resume.
- indexing_v2.py: encrypted chunks + local token-batched embeddings + mediated
  publication. retrieval_v2.py: metadata candidates, global hybrid RRF, exact
  neighbors, separate text/rerank operation and server-side tuple citations.
- reindex_v2.py: old-export projection with SQL bindings/digest validation and
  equivalence checking; unproven tokenizer/model pins require re-embedding.
- embeddings/local_retrieval.py: approved-origin local BGE/hybrid/rerank HTTP,
  separate credential, strict model/tokenizer/normalization pins, priorities,
  token-sized document batches, no redirects/retries/remote fallback.
- embeddings/retrieval_cache.py: bounded numeric-only process-local caches,
  tenant/owner/HMAC-query/model/tokenizer/normalization and candidate digest keys,
  <=900s TTL; no answer cache. Cache injection is optional/default OFF.
- library/__init__.py and retrieval_context.py publish the new APIs.

## Retirements and tests

Legacy dense/hybrid Qdrant I/O, plaintext point builders, global unstamped scans,
version/course-only neighbor adapter, old worker index/cleanup/pull/trace paths,
and generation-gateway embedding/rerank dispatch refuse before I/O.
WP4-TEST-RETIREMENTS.md maps every removed legacy assertion to its refusal
replacement. Retained extraction/span/digest/budget/merge/RRF/security assertions
remain. Pure merge tests use already materialized fixture chunks. Callback-era
MariaDB worker tests now run explicit refusals offline; SQL-only tests still
request the real MariaDB harness. No MariaDB claim is based on SQLite.

## Final commands and results

The executable below is the supplied Python 3.12 environment:

```sh
PY='/Users/ibrahimabosham/Developer/Makka college AI/repo/.venv312/bin/python'
"$PY" -m pytest test/scr/stores -q
# 1575 passed, 151 skipped, 5 warnings; skips require disposable MariaDB.
"$PY" -m pytest test/scr/stores/library/test_qdrant_static_boundary.py -q
# 2 passed: full source census + planted raw-call bypass detection.
"$PY" -m pytest test/scr/stores/library/test_qdrant.py test/scr/stores/library/test_hybrid_qdrant.py test/scr/stores/library/test_neighbors.py test/scr/stores/library/test_worker.py test/scr/stores/library/test_pipeline.py test/scr/stores/library/test_qdrant_static_boundary.py -q
# 109 passed, 2 warnings.
"$PY" -m ruff check scr/stores/library/{tuple_schema,qdrant_boundary,encrypted_text,mediated_writer,indexing_v2,retrieval_v2,reindex_v2}.py scr/stores/embeddings/{local_retrieval,retrieval_cache}.py
# All checks passed; nine new production modules, zero findings.
make lint-ratchet lint-ruff lint-imports PY='/Users/ibrahimabosham/Developer/Makka\ college\ AI/repo/.venv312/bin/python' -k
# Overall exit 2: ratchet fails on 16 unmapped import edges for the seven new
# library modules plus existing Bridge in-function-import pair (12 > 5).
# Total ratchet violations 298 vs baseline 300; no baseline was edited.
# Report-only Ruff: 3024 repository findings. Import-linter: 1 kept / 9 broken.
git diff --check
# PASS.
```

Registering the seven module mappings described in WP4-MIGRATION.md in an
in-memory simulation leaves only the pre-existing Bridge ratchet failure.
No inventory or boundary fixture was edited.

## Owner requests / assumptions

WP4-MIGRATION.md specifies the exact WP3 SQL tables/adapters and runner wiring,
WP6 local HTTP/process credential isolation, WP7 direct cryptography dependency
(tested installed version 50.0.2), and unassigned inventory mapping/test references.
WP1 must confirm the full-tuple placement tag, scope hash, provisional pre-text
manifest semantics and retrieval tokenizer pins. The wire models were not changed.
Generation always requires a NEW permit over the final assembled manifest.

Done: scoped tests, static wrapper guard, retirement replacements, encrypted SQL
adapter and migration/DDL specification. Pending external integration: WP3 durable
ledger/permit/purger adapters, WP6 real CPU service/throughput, actual MariaDB and
remote Qdrant crash/drain tests, inventory mapping and pre-existing Bridge gate.
