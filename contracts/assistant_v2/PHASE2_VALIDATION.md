# WP2-CONTRACT validation receipt

2026-10-21; Python 3.12; assistant-v2-phase2-v1. All capabilities default off.

## Reviewed scope

The contract revision lives in `contracts/assistant_v2/**` and
`test/contracts/assistant_v2/**`. The user additionally authorized the two
integration fixes: `scr/gpu_modal/gateway/assistant_v2.py` synchronizes the
legacy PromptManifest refusal validator; `test/scr/stores/library/test_encrypted_text.py`
replaces retired private extended-profile acceptance with refusal before permit
use or SQL reads. No tests were deleted or skipped to obtain a green result.
No stray files, secrets or new absolute local paths are included.

## Commands and results

`PY` denotes the supplied shared Python 3.12 virtualenv executable.

```sh
"$PY" -m contracts.assistant_v2.generate_schemas
"$PY" -m contracts.assistant_v2.vectors.build_phase2_vectors
git diff --exit-code -- contracts/assistant_v2/schemas contracts/assistant_v2/vectors/phase2.json
"$PY" -m pytest test/contracts/assistant_v2 test/scr/shared/test_service_auth.py test/scr/stores/library/test_encrypted_text.py test/scr/gpu_modal/gateway/test_permits.py -q
"$PY" -m pytest -q
"$PY" -m ruff check contracts/assistant_v2 test/contracts/assistant_v2 scr/gpu_modal/gateway/assistant_v2.py test/scr/stores/library/test_encrypted_text.py
make "PY=$PY" lint-ratchet
git diff --check
git diff --cached | gitleaks stdin --no-banner --redact --config .github/gitleaks.toml
```

* Deterministic generation: 23 schemas plus the Phase-2 vector file reproduce;
  generated diff clean, including all newly staged files. All thirteen baseline
  schemas and baseline vector files remain unchanged.
* Targeted contract/authentication, gateway and encrypted-text regressions:
  **386 passed**, zero failures. Contract/authentication subset: **319 passed**.
* Full suite: **5088 passed, 279 skipped, 3 xfailed, 1 xpassed, 6 warnings,
  4 subtests passed**, zero failures, in 302.44s. The 261 MariaDB tests did not
  run without a disposable schema; remaining skips require external fixtures.
* Scoped Ruff: **0 findings**. Boundary ratchet: **105 / baseline 105**.
* Whitespace: clean. Complete staged-diff Gitleaks scan: **0 findings**.
  The new vector uses an explicit synthetic zero tokenizer pin rather than
  copying the baseline synthetic digest that triggered generic-api-key. No
  scanner allowlist was changed; real runtime pins are unaffected.
* Reporting-only import-linter in the initial review: **2 kept / 8 broken**
  in runtime modules; the enforced boundary count remains unchanged.

The initial review found two integration failures. Both are fixed in the
user-authorized files above; full-suite success is from the final source.
The initial sandbox/index/network blockers were lifted before landing.

## Consumer handoff and limits

See PHASE2.md and OWNERSHIP.md for exact owner/file requests: coordinated native
transport/permit/result/Vault adapters, durable version/TTL/revocation ledgers,
full-hash authorization, approved image/model support and release snapshots.
DELETE/restore acceptance must precede PRIVATE launch. This contract opens no
runtime feature and does not claim a deployment or live acceptance.

DoD: ✔ additive revision and schemas; ✔ independent default-off capabilities;
✔ scoped inputs and bounded retention; ✔ complete dependency/revocation hashes;
✔ positive/negative vectors; ✔ legacy refusal replacement and gateway parity;
✔ deterministic generation; ✔ full local suite; ✔ Ruff/ratchet/secrets/whitespace.
Remote CI and PR/merge outcome are reported separately in the landing report.
