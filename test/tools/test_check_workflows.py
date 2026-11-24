"""The workflow policy (owner, 2026-11-24: clean CI/CD, a push to main deploys)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_spec = importlib.util.spec_from_file_location("check_workflows", ROOT / ".github/scripts/check_workflows.py")
check_workflows = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_workflows)


def test_the_repository_workflows_pass_the_policy() -> None:
    assert check_workflows.check() == []


def test_the_selftest_reports_every_planted_violation() -> None:
    assert check_workflows.selftest() == 0


def test_only_three_workflows_and_deploy_only_from_main() -> None:
    names = sorted(path.name for path in (ROOT / ".github/workflows").glob("*.yml"))
    assert names == ["checks.yml", "ci.yml", "deploy.yml"]
    import yaml

    deploy = yaml.safe_load((ROOT / ".github/workflows/deploy.yml").read_text())
    triggers = deploy.get("on", deploy.get(True))
    assert triggers["push"]["branches"] == ["main"] and set(triggers) == {"push", "workflow_dispatch"}
    assert list(deploy["jobs"]) == ["checks", "gpu", "release", "e2e"]
    rollback = deploy["jobs"]["e2e"]["steps"][-1]
    assert rollback["if"] == "failure()" and "rollback.sh" in rollback["run"]
