# CI/CD pipeline (owner decision, 2026-11-24)

A push to `main` deploys to production. Checks run on a dedicated test runner; deployment jobs run on the production runner. Nothing is pushed to a registry; the server builds its own release
from the commit, exactly as `tools/production/build_release.sh` does by hand.

## Workflows (`.github/workflows/`)

| file | trigger | what it does |
|---|---|---|
| `checks.yml` | called by the other two | `infrastructure/ci/run_checks.sh`: lint ratchet, workflow policy, secret scan, the whole suite on a disposable MariaDB (0 failed is the bar), inside the CI test image |
| `ci.yml` | push to any branch but `main`; pull requests to `main`/`dev` | `checks.yml` only, never a deploy |
| `deploy.yml` | push to `main`; manual | `checks` → `release` (build first, then prepare GPU and deploy) → `e2e`; rollback refuses until the required earlier GPU revision is restored |

`make check-workflows` (`.github/scripts/check_workflows.py`) enforces the shape:
read-only permissions, concurrency, no `pull_request_target`/`workflow_run`, no
`secrets.`, actions pinned by commit SHA, `persist-credentials: false`, our runner
only, deploy commands only in `deploy.yml`, `deploy.yml` only on `main`.

## Security boundary: the runner guard

Each runner has a root-owned pre-job hook on its own host
(`/opt/rag-assistant/ci/`, installed by `infrastructure/ci/install_runner.sh`):

* `runner_guard.sh` is the runner's pre-job hook. It refuses any job unless the
  repository is `bdcbiz/RAG-SYSTEM-MVP-UNI`, the actor and the triggering actor
  are in `allowed-actors`, the event is push/manual/pull request (never from a
  fork), and `deploy.yml` runs only on `refs/heads/main`.
* The runner user `ghrunner` may run as root exactly three scripts through
  sudoers: `deploy.sh`, `rollback.sh`, `e2e.sh` (the root-owned copies).
* `ghrunner` is in the `docker` group to build images; that is root-equivalent
  on its own host. Keep the test host isolated from production.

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

## Runner separation

Install `install_runner.sh ci <url> <sha256>` on a dedicated test host with no
production Docker access, credentials, network mounts, or sudo deployment rules.
Install `install_runner.sh prod <url> <sha256>` on the production host. The
root-owned hook fixes each runner role; `rag-ci` runs checks and `rag-prod` runs
only the top-level deploy workflow on main. Both require the actor and
triggering actor and reject fork pull requests based on the event payload.
Remove any old runner registered with the wrong label before enabling these.

## Gateway process budget

Production Compose starts one gateway container with `uvicorn --workers N` and
feeds that same `RAG_GATEWAY_WORKERS` value to the admission divisor. Each
worker checks the supervisor's explicit `--workers` argument against the
configured divisor during lifespan startup. Uvicorn's supervisor owns worker
creation and replacement: a worker that has not started or has exited cannot
admit traffic, so temporarily having fewer than N workers cannot exceed the
budget. This argument is sufficient only for the approved Compose topology:
run one gateway container, do not use `docker compose --scale`, do not launch
additional servers in the container, and do not bypass the Compose command.
The check does not count live OS processes and does not detect those unsupported
topologies; they require a shared admission counter instead.

## GPU revision recovery

Before enabling this workflow, an operator must verify the GPU commit currently
deployed to Modal and put its 40-character SHA in root-owned `ci/state/live-gpu`.
The pipeline records the revision for each application release. A pending
`gpu-transition` means the outcome is unknown and blocks automatic deployment
and rollback; an operator must inspect Modal, restore or verify the previous GPU
revision, update `live-gpu`, and remove the marker. Rollback records its required
revision in `rollback-required-gpu` and refuses while the live revision differs.
No rollback script deploys Modal. A failed app deployment after a GPU change
leaves writers stopped until the operator restores the previous GPU revision.
