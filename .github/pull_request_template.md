<!--
TITLE: Conventional Commits with the plan ID, normally as the scope:
  feat(M4.2): upload a lecture PDF to the library
  fix(P11): drop free text from identifiers_only traces
  ci(ق-س): build-only release workflow
The `pr-title` check fails a title with no plan ID (M1, M4.2, P11, P0.8, ق-ل ...).
The title becomes the squash commit on dev/main. One feature or one fix per PR
(CONTRIBUTING.md).
-->

**Plan item:** <!-- the same ID as the title, and the plan line it delivers, e.g. "M4.2 - library upload" -->

**Branch:** <!-- <type>/<plan-id>-<slug>, e.g. feat/M4.2-library-upload -->

## Why

<!-- The problem in one or two sentences, and the plan text or user decision this implements. -->

## What changed

<!-- The behaviour that changed, with file:line for anything a reviewer must look at. -->

## Risk

<!-- What could break, who would notice, and how to roll back.
Write "behaviour-neutral" only if the OpenAPI diff below is empty. -->

## Tests run

<!-- Exact commands and exact numbers, copied from the output. Example:
make lint-ratchet   -> total 351 (baseline 361); unmapped_path 0; private_name_import 0
make test           -> 3486 passed, 228 skipped, 4 xfailed, 0 failed
make test-mariadb   -> 3700 passed, 14 skipped, 4 xfailed, 0 failed; coverage 79.4 %
make check-workflows -> ok (only when .github/ or the Makefile changed)
-->

| Command | Passed | Skipped | xfailed | Failed |
|---|---:|---:|---:|---:|
| `make test` | | | | |
| `make test-mariadb` | | | | |

Ratchet: `make lint-ratchet` total ___ against baseline ___.

New or changed tests that prove this change: <!-- test path::name -->

## Checklist

- [ ] The title carries the plan ID, and this PR delivers exactly one plan item
- [ ] `make lint-ratchet` is green; any baseline change is a hand-merge with each raised `(rule, pair)` explained above
- [ ] `unmapped_path` and `private_name_import` are still 0
- [ ] OpenAPI diff: none, or every changed operation is listed above (both runtime profiles and the standalone chat app)
- [ ] 0 failed in `make test`, and in `make test-mariadb` when the change touches the database, migrations or `test/api_flow`
- [ ] No secrets, `.env*` values or credential files in the diff (`make secret-scan` if unsure)
- [ ] Zero paid model calls were made, and no new code path reaches the model gateway outside a `paid_call_guard` site
- [ ] Nothing connects to the university server or database
- [ ] `CLAUDE.md` updated where this change makes a line in it stale
- [ ] `CHANGELOG.md` `Unreleased` updated for anything a user or operator would notice
