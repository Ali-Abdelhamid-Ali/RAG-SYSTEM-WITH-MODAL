# CI/CD pipeline (owner decision, 2026-11-24)

A push to `main` deploys to production. Everything runs on our own runner on the
production host (`72.60.94.29`), because GitHub-hosted minutes are unavailable on
this account. Nothing is pushed to a registry; the server builds its own release
from the commit, exactly as `tools/production/build_release.sh` does by hand.

## Workflows (`.github/workflows/`)

| file | trigger | what it does |
|---|---|---|
| `checks.yml` | called by the other two | `infrastructure/ci/run_checks.sh`: lint ratchet, workflow policy, secret scan, the whole suite on a disposable MariaDB (0 failed is the bar), inside the CI test image |
| `ci.yml` | push to any branch but `main`; pull requests to `main`/`dev` | `checks.yml` only, never a deploy |
| `deploy.yml` | push to `main`; manual | `checks` → `gpu` (Modal redeploy only when the GPU code changed) → `release` (build on the server, `deploy.sh`) → `e2e` (production end-to-end with the GPU; on failure `rollback.sh` puts back the previous release) |

`make check-workflows` (`.github/scripts/check_workflows.py`) enforces the shape:
read-only permissions, concurrency, no `pull_request_target`/`workflow_run`, no
`secrets.`, actions pinned by commit SHA, `persist-credentials: false`, our runner
only, deploy commands only in `deploy.yml`, `deploy.yml` only on `main`.

## Security boundary: the runner guard

The runner sits beside the university's MariaDB, so the rules that matter live
on the server, root-owned, where a commit cannot change them
(`/opt/rag-assistant/ci/`, installed by `infrastructure/ci/install_runner.sh`):

* `runner_guard.sh` is the runner's pre-job hook. It refuses any job unless the
  repository is `bdcbiz/RAG-SYSTEM-MVP-UNI`, the actor and the triggering actor
  are in `allowed-actors`, the event is push/manual/pull request (never from a
  fork), and `deploy.yml` runs only on `refs/heads/main`.
* The runner user `ghrunner` may run as root exactly three scripts through
  sudoers: `deploy.sh`, `rollback.sh`, `e2e.sh` (the root-owned copies).
* `ghrunner` is in the `docker` group to build images; that is root-equivalent
  on the host, which is why the allowlist is the real gate. Keep it short.

## Server files (`/opt/rag-assistant/ci/`)

| file | purpose |
|---|---|
| `allowed-actors` | GitHub logins allowed to run anything (one per line) |
| `e2e-known-failures` | e2e checks whose failure does not block a deploy, each with a dated reason |
| `modal-profile` | the Modal profile name `gpu_deploy.sh` deploys with (a name, not a secret) |
| `state/previous-release`, `state/live-release` | what `rollback.sh` restores |

## What is not automatic

* A release with a database migration cannot be rolled back by `rollback.sh`
  (it refuses); restore by hand from the labelled backup (RUNBOOK §5).
* A Modal redeploy is not rolled back automatically.
* Coverage is reported, not gated.
