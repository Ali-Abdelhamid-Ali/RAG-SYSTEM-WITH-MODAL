# Branch protection and repository settings

The settings below make the CI checks binding. They live in GitHub, not in
this repository, so **the repository owner applies them**; no agent can, and
none should. Apply them only after the commit series that adds the workflows
and every file they need has reached `dev` and `main` (section 5), or every
PR will be blocked by checks that cannot pass.

Repository: `bdcbiz/RAG-SYSTEM-MVP-UNI`. Protected branches: `main`, `dev`.

## 1. Required status checks

These are the job names. GitHub matches a required check by the job's
`name`, so they are kept stable on purpose; renaming one silently un-requires
it until the setting is updated.

| Required check | Workflow file | Runs on | Fails when |
|---|---|---|---|
| `boundaries` | `.github/workflows/module-boundaries.yml` | PR to `main`/`dev`, push to `main`/`dev` | the boundary ratchet rises; a boundary/inventory test fails; `make check-workflows` finds a registry login, image push or deployment (ق-س), an unpinned action, a write permission, or a missing make target or path. ruff and import-linter only report |
| `acceptance` | `.github/workflows/rag-local-acceptance.yml` | same | the whole suite without MariaDB has a failure |
| `api-image` | `.github/workflows/rag-local-acceptance.yml` | same | the API image does not build, or `scr.main` does not import offline, or torch/modal is in the image |
| `mariadb` | `.github/workflows/mariadb-baseline.yml` | same | the whole suite, `test/api_flow` included, has a failure on MariaDB, or the MariaDB set did not run (`NON_RAG_MARIADB_REQUIRED=1`). Coverage is uploaded and never fails it |
| `secret-scan` | `.github/workflows/secret-scan.yml` | same, plus weekly and manual whole-history scans | gitleaks 8.30.1 finds a secret in the scanned commits |
| `pr-title` | `.github/workflows/pr-title.yml` | PR to `main`/`dev` only | the title is not Conventional Commits, or carries no plan ID (`M1`, `M4.2`, `P11`, `P0.8`, `ق-ل`) |

Not required (it never runs on a PR): `release-image` in
`.github/workflows/release.yml`, on `v*` tags.

`make check-workflows` keeps this table honest: it fails if a required
context in the JSON of section 2 is not the name of a `pull_request` job, or
a `pull_request` job is not listed there.

Every PR workflow uses a concurrency group with `cancel-in-progress` for
pull requests (a newer push supersedes the older run); runs on pushes to
`main`/`dev` are never cancelled, so every merged commit keeps a complete
record. `pr-title` always cancels in progress.

## 2. Ruleset for `main` and `dev`

Settings → Rules → Rulesets → New branch ruleset:

- **Name**: `protect-main-dev`; **Enforcement**: Active.
- **Target branches**: include `main` and `dev` (by name).
- **Bypass list**: empty. (Adding the owner here re-opens direct pushes.)
- **Restrict deletions**: on.
- **Block force pushes**: on.
- **Require linear history**: on.
- **Require a pull request before merging**: on
  - Required approvals: **decision for the owner** (see section 6). `0` keeps
    the PR and every check mandatory for a single maintainer; `1` needs a
    second reviewer to exist.
  - Dismiss stale pull request approvals when new commits are pushed: on.
  - Require conversation resolution before merging: on.
  - Allowed merge methods: **Squash** only.
- **Require status checks to pass**: on
  - Require branches to be up to date before merging: on.
  - Add the six checks of section 1, each with source "GitHub Actions".

The same ruleset through the API, for the owner to run with their own `gh`
login (it changes settings; review it before running):

```bash
gh api --method POST repos/bdcbiz/RAG-SYSTEM-MVP-UNI/rulesets --input - <<'JSON'
{
  "name": "protect-main-dev",
  "target": "branch",
  "enforcement": "active",
  "conditions": {"ref_name": {"include": ["refs/heads/main", "refs/heads/dev"], "exclude": []}},
  "rules": [
    {"type": "deletion"},
    {"type": "non_fast_forward"},
    {"type": "required_linear_history"},
    {"type": "pull_request", "parameters": {
      "required_approving_review_count": 0,
      "dismiss_stale_reviews_on_push": true,
      "require_code_owner_review": false,
      "require_last_push_approval": false,
      "required_review_thread_resolution": true,
      "allowed_merge_methods": ["squash"]}},
    {"type": "required_status_checks", "parameters": {
      "strict_required_status_checks_policy": true,
      "required_status_checks": [
        {"context": "boundaries"}, {"context": "acceptance"}, {"context": "api-image"},
        {"context": "mariadb"}, {"context": "secret-scan"}, {"context": "pr-title"}]}}
  ]
}
JSON
```

## 3. Tag ruleset for releases

Settings → Rules → Rulesets → New tag ruleset: name `protect-release-tags`,
target tags matching `v*`, rules **Restrict creations** (only users on the
bypass list, i.e. the owner, may create a release tag), **Restrict updates**,
**Restrict deletions**, **Block force pushes**.

## 4. Repository settings

- **General → Pull Requests**: allow squash merging only (untick merge
  commits and rebase merging); default squash message "Pull request title
  and description"; tick "Automatically delete head branches".
- **Actions → General**:
  - Actions permissions: "Allow bdcbiz, and select non-bdcbiz, actions and
    reusable workflows" with "Allow actions created by GitHub" ticked and
    `anchore/sbom-action@*` added. Every action in this repository is pinned
    to a full commit SHA.
  - Workflow permissions: "Read repository contents and packages
    permissions"; leave "Allow GitHub Actions to create and approve pull
    requests" unticked. Each workflow also declares its own least privilege.
  - Fork pull request workflows: require approval for all outside
    collaborators.
- **Code security**: enable Dependabot alerts. GitHub secret scanning and
  push protection are free on public repositories and need GitHub Secret
  Protection on a private organisation repository; the `secret-scan`
  workflow is the gate either way.
- **Environments**: none is needed. The `Release` workflow pushes nothing
  (decision ق-س), so there is no registry credential and no `release`
  environment to protect.

## 5. Before the checks can pass on GitHub

**Update 2026-10-11 (M3.1, M3.2).** The CI files, the `Makefile` and the
`scr/`, `test/`, `tools/` and `alembic/` files listed below are in the PR
stack since M3.1, and M3.2 un-ignores the four `docs/` files the checks read
by path: this file, `docs/implementation/local-rag-acceptance.manifest.json`,
`docs/modal-warm-floor-tradeoff.md` and `docs/implementation/unified-rag-plan.md`.
On the M3.2 branch `make untracked-deps` prints nothing. The rest of `docs/`
stays ignored: a clean clone showed that no test, workflow or script opens it
(`docs/env-contract.md` and the others are cited only in comments and
docstrings), and `test/boundaries/test_tracked_inputs.py` keeps it that way.
The paragraph and tables below are the measurement taken before those PRs,
kept as history.

Measured 2026-10-11: `HEAD` and `origin/dev` are both `8d70829`, and none of
the CI files is tracked. A workflow committed without the files it names
fails on checkout, so the commit series must include all of them.
`make untracked-deps` prints the current list; on 2026-10-11 it was:

| Needed by | Untracked file |
|---|---|
| every job | the six files under `.github/workflows/`, `Makefile` |
| `boundaries` | `.github/scripts/check_workflows.py`, `test/boundaries/{__init__,baseline,report,test_import_baseline,test_module_boundaries,test_no_ml_runtime_in_application}.py`, `test/boundaries/import_baseline.json`, `docs/process/branch-protection.md` (its JSON is the required-check oracle), `test/inventory/non_rag_coverage_report-20261006.json` |
| `mariadb` | `tools/dev/provision_non_rag_mariadb.py`, `test/tools/test_non_rag_mariadb_harness.py` |
| `acceptance` | `tools/run_rag_acceptance.py`, `docs/implementation/local-rag-acceptance.manifest.json` |
| `secret-scan` | `.github/gitleaks.toml`, `.github/.gitleaksignore` |
| the PR form | `.github/pull_request_template.md` |

Beyond those direct references, the suite and the image need every untracked
file they import or read. Counted 2026-10-11 with
`git ls-files --others --exclude-standard` (no `__pycache__`): `scr/` 87,
`test/` 237, `alembic/versions/` 10, `tools/` 22, `infrastructure/` 50,
`docs/` 66 (tests read `docs/env-contract.md` and other docs by path), plus
`CLAUDE.md`, `CONTRIBUTING.md` and `CHANGELOG.md` at the root. The order of
the series is the commit plan's job (`docs/process/commit-plan-20261011.{md,json}`
in the plan, under decision ق-ن; it did not exist yet when this file was
written). Agents prepare it; the owner commits.

Apply section 2 only after that series has reached `dev`, and run
`make ci` and `make check-workflows` on the final tree first.

## 6. Decisions left to the owner

- **Required approvals** (0 or 1): depends on whether a second reviewer exists.
- **CODEOWNERS**: none is committed, because the GitHub user or team to
  name is not recorded anywhere. With a `CODEOWNERS` file, also tick "Require review
  from Code Owners".
- **Coverage gate**: the `mariadb` job reports coverage and never fails on
  it. The last measurement (2026-10-06, branch coverage on MariaDB, the
  201 non-RAG inventory files in `test/inventory/non_rag_coverage_report-20261006.json`;
  re-derived 2026-10-11 from that file's per-file summaries) is
  **79.37 %** combined line+branch (82.77 % of 31,252 statements, 68.90 % of
  10,166 branches; the 170 `scr/` files alone 83.45 %). The CI figure covers
  all of `scr/`, `infrastructure/` and `tools/`, so it will differ.
  **Proposed gate: 78 %** (the measured 79.37 % rounded down, minus 1 point
  of headroom), added as `--cov-fail-under=78` to `make test-mariadb` only
  after the first green `mariadb` run on GitHub confirms the CI total is at
  or above it; if the CI total is lower, use that total rounded down minus 1
  instead. Then raise it as a ratchet, never lower it.
- **Registry push**: none, by decision ق-س. Revisiting it means adding a
  separate publish job behind a protected `release` environment with
  `packages: write`, which is a new, reviewed decision.
- **The plan file**: plan IDs refer to the project plan, which today lives
  outside the repository. Contributors without that file can only trace a
  plan ID through `CLAUDE.md`; committing a copy of the plan is the owner's call.
