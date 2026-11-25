"""Static policy check over .github/workflows/*.yml (owner, 2026-11-24: clean CI/CD).

The pipeline runs on our own runner on the production host; a push to main
deploys. This check keeps that shape. It reads YAML and text only: it runs no
step, imports no application module and opens no network connection.

It fails (exit 1) when any of these holds:

* a workflow does not parse, or has no top-level ``permissions`` or
  ``concurrency``; any permission is other than ``read``/``none``;
* a trigger is ``pull_request_target`` or ``workflow_run``;
* a workflow reads ``secrets.`` (the runner holds what it needs on the server);
* an action is not pinned to a full 40-hex commit SHA, or a reusable workflow
  is not a local ``./.github/workflows/*.yml`` that exists;
* ``actions/checkout`` does not set ``persist-credentials: false``;
* a job runs anywhere but our runner (``self-hosted`` + ``rag-prod``);
* a deploy command (``deploy.sh``, ``rollback.sh``, ``e2e.sh``,
  ``gpu_deploy.sh``, ``build_release.sh``, ``prepare2``, ``modal deploy``,
  ``docker push``, ``ssh``/``scp``/``rsync``) appears outside ``deploy.yml``;
* ``deploy.yml`` is triggered by anything but a push to ``main`` and
  ``workflow_dispatch``; any other workflow is triggered by a push to ``main``;
* a repository path or ``make`` target a ``run:`` line names does not exist.

The runner's own guard (infrastructure/ci/runner_guard.sh, root-owned on the
server) is the security boundary; this check keeps the files honest.

    python .github/scripts/check_workflows.py [--list-untracked] [--selftest]
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ".github/workflows"
DEPLOY_WORKFLOW = "deploy.yml"
RUNNER_LABELS = {"self-hosted", "rag-ci"}
SHA = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
DEPLOY_COMMANDS = re.compile(
    r"(deploy\.sh|rollback\.sh|e2e\.sh|gpu_deploy\.sh|build_release\.sh|prepare2|modal\s+deploy|docker\s+push"
    r"|(^|\s)(ssh|scp|rsync)\s)"
)
PATH_TOKEN = re.compile(r"(?<![\w./$-])((?:infrastructure|tools|scr|\.github|test)/[\w./-]+)")
MAKE_TARGET = re.compile(r"\bmake\s+(?:PY=\S+\s+)?([\w-]+)")


def _triggers(document: dict) -> dict:
    # YAML 1.1 reads the bare key `on` as True.
    raw = document.get("on", document.get(True))
    if isinstance(raw, str):
        return {raw: None}
    if isinstance(raw, list):
        return {name: None for name in raw}
    return raw or {}


def _make_targets(root: Path) -> set[str]:
    text = (root / "Makefile").read_text(encoding="utf-8")
    return set(re.findall(r"^([\w-]+):", text, re.MULTILINE))


def check(root: Path = ROOT) -> list[str]:
    problems: list[str] = []
    files = sorted((root / WORKFLOWS).glob("*.yml"))
    if not files:
        return [f"{WORKFLOWS}: no workflow"]
    targets = _make_targets(root)
    for path in files:
        name = path.name
        text = path.read_text(encoding="utf-8")
        try:
            document = yaml.safe_load(text)
        except yaml.YAMLError as error:
            problems.append(f"{name}: does not parse ({error.__class__.__name__})")
            continue
        if not isinstance(document, dict):
            problems.append(f"{name}: not a mapping")
            continue
        permissions = document.get("permissions")
        if not isinstance(permissions, dict):
            problems.append(f"{name}: no top-level permissions mapping")
        else:
            for scope, value in permissions.items():
                if value not in ("read", "none"):
                    problems.append(f"{name}: permission {scope}: {value}")
        if "concurrency" not in document:
            problems.append(f"{name}: no concurrency")
        triggers = _triggers(document)
        for bad in ("pull_request_target", "workflow_run"):
            if bad in triggers:
                problems.append(f"{name}: trigger {bad}")
        if "secrets." in text:
            problems.append(f"{name}: reads secrets")
        push = triggers.get("push") or {}
        pushes_main = "push" in triggers and "main" in (push.get("branches") or []) if isinstance(push, dict) else False
        if name == DEPLOY_WORKFLOW:
            if set(triggers) != {"push", "workflow_dispatch"} or (push.get("branches") if isinstance(push, dict) else None) != ["main"]:
                problems.append(f"{name}: must run only on a push to main and workflow_dispatch")
        elif pushes_main:
            problems.append(f"{name}: a push to main may only start {DEPLOY_WORKFLOW}")
        for job_id, job in (document.get("jobs") or {}).items():
            where = f"{name}:{job_id}"
            if "uses" in job:
                ref = str(job["uses"])
                if not (ref.startswith("./.github/workflows/") and (root / ref[2:]).is_file()):
                    problems.append(f"{where}: reusable workflow {ref} is not a local file")
                continue
            labels = job.get("runs-on")
            labels = {labels} if isinstance(labels, str) else set(labels or [])
            required = {"self-hosted", "rag-prod" if name == DEPLOY_WORKFLOW else "rag-ci"}
            forbidden = "rag-ci" if name == DEPLOY_WORKFLOW else "rag-prod"
            if not required <= labels or forbidden in labels:
                problems.append(f"{where}: runs-on must include {sorted(required)} and exclude {forbidden}")
            for step in job.get("steps") or []:
                uses = step.get("uses")
                if uses:
                    if not SHA.match(str(uses)):
                        problems.append(f"{where}: action {uses} is not pinned to a commit SHA")
                    if str(uses).startswith("actions/checkout@") and (step.get("with") or {}).get("persist-credentials") is not False:
                        problems.append(f"{where}: checkout must set persist-credentials: false")
                run = step.get("run")
                if not isinstance(run, str):
                    continue
                if name != DEPLOY_WORKFLOW and DEPLOY_COMMANDS.search(run):
                    problems.append(f"{where}: deploy command outside {DEPLOY_WORKFLOW}")
                for token in PATH_TOKEN.findall(run):
                    token = token.rstrip(".,;:'\")")
                    if not (root / token).exists():
                        problems.append(f"{where}: {token} does not exist")
                for target in MAKE_TARGET.findall(run):
                    if target not in targets:
                        problems.append(f"{where}: make target {target} does not exist")
    return problems


def referenced_paths(root: Path = ROOT) -> set[str]:
    paths: set[str] = set()
    for path in (root / WORKFLOWS).glob("*.yml"):
        paths.add(f"{WORKFLOWS}/{path.name}")
        for token in PATH_TOKEN.findall(path.read_text(encoding="utf-8")):
            paths.add(token.rstrip(".,;:'\")"))
    return {p for p in paths if (root / p).exists()}


def untracked(root: Path = ROOT) -> list[str]:
    tracked = set(subprocess.run(["git", "ls-files"], cwd=root, capture_output=True, text=True, check=True).stdout.split())
    return sorted(p for p in referenced_paths(root) if (root / p).is_file() and p not in tracked)


_GOOD = """
name: ci
on:
  push:
    branches-ignore: [main]
permissions:
  contents: read
concurrency:
  group: x
jobs:
  checks:
    runs-on: [self-hosted, linux, rag-ci]
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1
        with:
          persist-credentials: false
      - run: make lint-ratchet
"""

_VIOLATIONS = {
    "permissions": ("contents: read", "contents: write"),
    "concurrency": ("concurrency:\n  group: x\n", ""),
    "pull_request_target": ("push:\n    branches-ignore: [main]", "pull_request_target:"),
    "secrets": ("make lint-ratchet", "echo ${{ secrets.X }}"),
    "pinned": ("checkout@3d3c42e5aac5ba805825da76410c181273ba90b1", "checkout@v4"),
    "persist-credentials": ("persist-credentials: false", "persist-credentials: true"),
    "runs-on": ("[self-hosted, linux, rag-ci]", "ubuntu-latest"),
    "deploy command": ("make lint-ratchet", "sudo /opt/rag-assistant/ci/deploy.sh x y"),
    "push to main": ("branches-ignore: [main]", "branches: [main]"),
    "missing path": ("make lint-ratchet", "bash infrastructure/ci/no_such_file.sh"),
    "missing make target": ("make lint-ratchet", "make no-such-target"),
}


def selftest() -> int:
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / WORKFLOWS).mkdir(parents=True)
        (root / "Makefile").write_text("lint-ratchet:\n\techo ok\n", encoding="utf-8")
        workflow = root / WORKFLOWS / "ci.yml"
        workflow.write_text(_GOOD, encoding="utf-8")
        if check(root):
            print(f"selftest: the clean workflow was refused: {check(root)}", file=sys.stderr)
            return 1
        for label, (old, new) in _VIOLATIONS.items():
            assert old in _GOOD, label
            workflow.write_text(_GOOD.replace(old, new, 1), encoding="utf-8")
            if not check(root):
                print(f"selftest: violation not reported: {label}", file=sys.stderr)
                return 1
    print(f"check_workflows selftest: {len(_VIOLATIONS)} planted violations all reported")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument("--list-untracked", action="store_true")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.list_untracked:
        for path in untracked():
            print(path)
        return 0
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print(f"check_workflows: {len(list((ROOT / WORKFLOWS).glob('*.yml')))} workflows pass the policy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
