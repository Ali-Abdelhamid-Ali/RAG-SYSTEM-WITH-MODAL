"""The production runner's pre-job guard (owner, 2026-11-24).

The guard is the security boundary of the self-hosted runner on the production
host: only this repository, only allowlisted accounts, and the deploy workflow
only on main.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
GUARD = ROOT / "infrastructure/ci/runner_guard.sh"
REPO = "bdcbiz/RAG-SYSTEM-MVP-UNI"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required")


def _run(tmp_path: Path, **overrides: str) -> subprocess.CompletedProcess:
    allowlist = tmp_path / "allowed-actors"
    allowlist.write_text("# owners\nAli-Abdelhamid-Ali\n\n")
    env = {
        "PATH": "/usr/bin:/bin",
        "RAG_CI_ALLOWLIST": str(allowlist),
        "GITHUB_REPOSITORY": REPO,
        "GITHUB_ACTOR": "Ali-Abdelhamid-Ali",
        "GITHUB_TRIGGERING_ACTOR": "Ali-Abdelhamid-Ali",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/deploy.yml@refs/heads/main",
    }
    env.update(overrides)
    return subprocess.run(["bash", str(GUARD)], env=env, capture_output=True, text=True)


def test_an_allowlisted_push_to_main_may_deploy(tmp_path: Path) -> None:
    result = _run(tmp_path)
    assert result.returncode == 0, result.stderr
    assert "accepted" in result.stdout


def test_a_ci_run_on_a_branch_is_accepted(tmp_path: Path) -> None:
    result = _run(tmp_path, RAG_CI_RUNNER_ROLE="ci", GITHUB_REF="refs/heads/feature",
                  GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/ci.yml@refs/heads/feature")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"GITHUB_ACTOR": "someone-else"}, "not on the allowlist"),
        ({"GITHUB_TRIGGERING_ACTOR": "someone-else"}, "triggering actor"),
        ({"GITHUB_REPOSITORY": "other/repo"}, "repository"),
        ({"GITHUB_EVENT_NAME": "pull_request_target"}, "event"),
        ({"GITHUB_EVENT_NAME": "pull_request",
          "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/ci.yml@refs/pull/1/merge"}, "identity"),
        ({"GITHUB_REF": "refs/heads/feature",
          "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/deploy.yml@refs/heads/feature"}, "deploy outside main"),
        ({"GITHUB_REF": "refs/heads/feature"}, "deploy on refs/heads/feature"),
        ({"GITHUB_WORKFLOW_REF": "other/repo/.github/workflows/x.yml@refs/heads/main"}, "workflow"),
        ({"GITHUB_ACTOR": ""}, "not on the allowlist"),
    ],
)
def test_everything_else_is_refused(tmp_path: Path, overrides: dict, reason: str) -> None:
    result = _run(tmp_path, **overrides)
    assert result.returncode != 0
    assert reason in result.stderr


def test_a_missing_allowlist_refuses(tmp_path: Path) -> None:
    result = _run(tmp_path, RAG_CI_ALLOWLIST=str(tmp_path / "missing"))
    assert result.returncode != 0 and "no allowlist" in result.stderr


def test_an_allowlist_comment_is_not_an_account(tmp_path: Path) -> None:
    result = _run(tmp_path, GITHUB_ACTOR="#", GITHUB_TRIGGERING_ACTOR="#")
    assert result.returncode != 0


def test_every_ci_script_parses() -> None:
    for script in sorted((ROOT / "infrastructure/ci").glob("*.sh")):
        assert subprocess.run(["bash", "-n", str(script)], capture_output=True).returncode == 0, script.name


def test_production_runner_refuses_non_deploy_workflow(tmp_path: Path) -> None:
    result = _run(tmp_path, RAG_CI_RUNNER_ROLE="prod",
                  GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/ci.yml@refs/heads/feature")
    assert result.returncode != 0


@pytest.mark.parametrize("head", ["fork/repo", "", None])
def test_ci_runner_rejects_fork_or_missing_pull_request_identity(tmp_path: Path, head: str | None) -> None:
    import json
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"repo": {"full_name": head}}}}))
    result = _run(tmp_path, RAG_CI_RUNNER_ROLE="ci", GITHUB_EVENT_NAME="pull_request",
                  GITHUB_EVENT_PATH=str(event), GITHUB_REF="refs/pull/1/merge",
                  GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/ci.yml@refs/pull/1/merge")
    assert result.returncode != 0


def test_missing_triggering_actor_is_refused(tmp_path: Path) -> None:
    assert _run(tmp_path, GITHUB_TRIGGERING_ACTOR="").returncode != 0


def test_ci_runner_accepts_same_repository_pull_request(tmp_path: Path) -> None:
    import json
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"repo": {"full_name": REPO}}}}))
    result = _run(tmp_path, RAG_CI_RUNNER_ROLE="ci", GITHUB_EVENT_NAME="pull_request",
                  GITHUB_EVENT_PATH=str(event), GITHUB_REF="refs/pull/1/merge",
                  GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/ci.yml@refs/pull/1/merge")
    assert result.returncode == 0, result.stderr
