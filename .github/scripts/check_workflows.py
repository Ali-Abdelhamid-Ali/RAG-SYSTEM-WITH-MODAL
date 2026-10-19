"""Static policy and reference check over .github/workflows/*.yml.

Run by ``make check-workflows`` and by the ``boundaries`` CI job. It reads
YAML and text only: it runs no workflow step, imports no application module,
opens no network connection and reads no ``.env*`` file.

The tag release may invoke the explicit repository-variable-gated
``tools/release/publish_images.py`` transport. Other publication/deployment
commands remain forbidden. App-only builds also exercise Python 3.14; API
jobs remain on 3.12.

It fails (exit 1) when any of these holds:

* a workflow file does not parse as YAML, or declares no top-level
  ``permissions`` or ``concurrency``;
* any permission is ``write`` (or ``write-all`` / ``read-all``): no workflow
  in this repository needs to write anything;
* a workflow is triggered by ``pull_request_target`` or ``workflow_run``
  (they run with a write token on untrusted code);
* **an image could leave the runner (decision ق-س, 2026-10-11: "Build + test
  only, without push")**: a registry-login, image-push, release-publishing or
  deployment action; ``push: true`` (or a registry output) on any action; or a
  ``run:`` line that logs in to a registry, pushes an image, pushes git,
  publishes a release or deploys (``docker login``, ``docker push``,
  ``--push``, ``crane``/``skopeo``/``oras``/``cosign``, ``kubectl apply``,
  ``helm install``, ``modal deploy``, ``ssh``/``scp``/``rsync``, ...);
* a job declares a deployment ``environment``;
* an action is not pinned to a full 40-hex commit SHA, or a service/container
  image is not pinned by ``@sha256:`` digest;
* ``actions/setup-python`` asks for a Python other than the API image's
  (``infrastructure/raven_isolated/api.Dockerfile``: ``FROM python:X.Y``);
* a required check named in ``docs/process/branch-protection.md`` is not
  the name of a job that runs on ``pull_request``, or the other way round;
* the ``mariadb`` job does not set ``NON_RAG_MARIADB_REQUIRED=1`` and
  ``NON_RAG_MARIADB_CONFIRM=synthetic-only``;
* a ``make`` target, repository path or ``python -m`` first-party module that
  a workflow ``run:`` line or the Makefile names does not exist in the tree.

``--list-untracked`` also prints every referenced file that git does not
track, because a workflow committed without them fails on checkout.
``--selftest`` plants each violation in a synthetic workflow and proves the
check reports it (a guard nobody has seen fail is not a guard).

    python .github/scripts/check_workflows.py [--list-untracked] [--selftest]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Iterable

try:
    import yaml
except ImportError:  # pragma: no cover - reported, never silently skipped
    print("check-workflows: PyYAML is not installed (pip install -r requirements-test.txt)",
          file=sys.stderr)
    sys.exit(2)

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
MAKEFILE = ROOT / "Makefile"
DOCKERFILE = ROOT / "infrastructure" / "raven_isolated" / "api.Dockerfile"
BRANCH_PROTECTION = ROOT / "docs" / "process" / "branch-protection.md"

SHA_PIN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}$")

# Actions whose only purpose is to authenticate to a registry or cloud, push
# an image, publish a release, or deploy. None may appear (ق-س).
FORBIDDEN_ACTIONS = frozenset({
    "docker/login-action",
    "aws-actions/amazon-ecr-login",
    "aws-actions/configure-aws-credentials",
    "azure/docker-login",
    "azure/login",
    "google-github-actions/auth",
    "google-github-actions/deploy-cloudrun",
    "redhat-actions/podman-login",
    "redhat-actions/push-to-registry",
    "softprops/action-gh-release",
    "ncipollo/release-action",
    "actions/deploy-pages",
    "peaceiris/actions-gh-pages",
    "azure/k8s-deploy",
})

# `with:` keys that publish when true, on any action.
PUBLISHING_INPUTS = frozenset({"push", "upload-release-assets", "dependency-snapshot"})

# `run:` text. Comment-only lines are dropped before matching.
FORBIDDEN_RUN = (
    (r"\b(docker|podman|buildah|nerdctl|finch)\s+login\b", "registry login"),
    (r"\b(docker|podman|buildah|nerdctl|finch)\s+(image\s+)?push\b", "image push"),
    (r"(?<![\w-])--push\b", "build with --push"),
    (r"\btype=registry\b|\bpush=true\b", "registry output"),
    (r"\b(crane|gcrane)\s+(push|copy|cp|append|mutate|tag|auth)\b", "crane registry write"),
    (r"\bskopeo\s+(copy|login|sync)\b", "skopeo registry write"),
    (r"\boras\s+(push|login|attach|copy|cp)\b", "oras registry write"),
    (r"\bcosign\s+(sign|attach|attest|copy|upload|login)\b", "cosign registry write"),
    (r"\bhelm\s+(push|registry\s+login|install|upgrade|uninstall|rollback)\b", "helm publish/deploy"),
    (r"\baws\s+ecr\s+get-login|\bgcloud\s+auth\s+configure-docker\b|\baz\s+acr\s+login\b",
     "cloud registry login"),
    (r"\bkubectl\s+(apply|create|replace|patch|set|rollout|scale|delete|run)\b", "kubernetes deploy"),
    (r"\bmodal\s+(deploy|run|serve|app\s+stop|token)\b", "Modal deploy/run (CLAUDE.md §2.3)"),
    (r"\bgit\s+push\b", "git push"),
    (r"\bgh\s+release\s+(create|upload|edit)\b", "release publishing"),
    (r"(?<![\w-])(ssh|scp|rsync)\s", "remote copy or shell (deployment)"),
)
FORBIDDEN_RUN_RE = tuple((re.compile(pattern), label) for pattern, label in FORBIDDEN_RUN)

PATH_TOKEN = re.compile(
    r"(?<![\w./$-])"
    r"((?:\.github|tools|test|docs|infrastructure|scr|alembic)/[\w./-]*[\w-]"
    r"|requirements[\w-]*\.txt"
    r"|Makefile)"
)
MAKE_CALL = re.compile(r"(?<![\w-])make((?:[ \t]+[A-Za-z0-9_.=/-]+)+)")
PY_MODULE = re.compile(r"-m\s+((?:test|tools|scr)(?:\.\w+)+)")


# ----------------------------------------------------------------- loading

def _on(workflow: dict[Any, Any]) -> Any:
    # PyYAML reads the bare key `on` as the boolean True.
    return workflow.get("on", workflow.get(True))


def _triggers(workflow: dict[Any, Any]) -> set[str]:
    on = _on(workflow)
    if isinstance(on, str):
        return {on}
    if isinstance(on, list):
        return set(on)
    if isinstance(on, dict):
        return set(on)
    return set()


def _jobs(workflow: dict[Any, Any]) -> dict[str, dict[str, Any]]:
    jobs = workflow.get("jobs") or {}
    return jobs if isinstance(jobs, dict) else {}


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    steps = job.get("steps") or []
    return [step for step in steps if isinstance(step, dict)]


def _run_text(text: str) -> str:
    return "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "1", "yes", "on"}


def load_workflows() -> tuple[dict[str, dict[Any, Any]], list[str]]:
    loaded: dict[str, dict[Any, Any]] = {}
    errors: list[str] = []
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    if not files:
        errors.append(f"{WORKFLOWS.relative_to(ROOT)}: no workflow files found")
    for path in files:
        rel = str(path.relative_to(ROOT))
        try:
            data = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            errors.append(f"{rel}: does not parse as YAML: {error}")
            continue
        if not isinstance(data, dict) or not _jobs(data):
            errors.append(f"{rel}: not a workflow (no jobs mapping)")
            continue
        loaded[rel] = data
    return loaded, errors


def dockerfile_python() -> str | None:
    match = re.search(r"^FROM\s+python:(\d+\.\d+)", DOCKERFILE.read_text(encoding="utf-8"), re.M)
    return match.group(1) if match else None


# ------------------------------------------------------------------ policy

def _permission_errors(where: str, permissions: Any) -> list[str]:
    if permissions is None:
        return []
    if isinstance(permissions, str):
        return [f"{where}: permissions '{permissions}' is not least privilege"]
    if isinstance(permissions, dict):
        return [
            f"{where}: permission '{scope}: {level}' grants write; no workflow here needs it"
            for scope, level in permissions.items()
            if str(level).strip().lower() == "write"
        ]
    return [f"{where}: unreadable permissions block"]


def check_policy(rel: str, workflow: dict[Any, Any], python_version: str | None) -> list[str]:
    errors: list[str] = []
    if "permissions" not in workflow:
        errors.append(f"{rel}: no top-level permissions block (least privilege is explicit)")
    errors += _permission_errors(rel, workflow.get("permissions"))
    if "concurrency" not in workflow:
        errors.append(f"{rel}: no concurrency group")
    for trigger in sorted(_triggers(workflow) & {"pull_request_target", "workflow_run"}):
        errors.append(f"{rel}: trigger '{trigger}' runs untrusted code with a write token")

    for job_id, job in _jobs(workflow).items():
        where = f"{rel}: job '{job_id}'"
        errors += _permission_errors(where, job.get("permissions"))
        if "environment" in job:
            errors.append(f"{where}: declares a deployment environment (ق-س: no deployment)")
        container = job.get("container")
        images = [container if isinstance(container, str) else (container or {}).get("image")]
        images += [(svc or {}).get("image") for svc in (job.get("services") or {}).values()]
        for image in filter(None, images):
            if "@sha256:" not in str(image):
                errors.append(f"{where}: image '{image}' is not pinned by @sha256 digest")
        if isinstance(job.get("uses"), str):
            errors.append(f"{where}: calls a reusable workflow; inline it so this check can see it")

        for index, step in enumerate(_steps(job)):
            label = f"{where} step {index + 1} ({step.get('name') or step.get('uses') or 'run'})"
            uses = step.get("uses")
            if isinstance(uses, str) and not uses.startswith("./"):
                action = uses.split("@", 1)[0]
                owner_repo = "/".join(action.split("/")[:2])
                if uses.startswith("docker://"):
                    if "@sha256:" not in uses:
                        errors.append(f"{label}: '{uses}' is not pinned by digest")
                elif not SHA_PIN.match(uses):
                    errors.append(f"{label}: '{uses}' is not pinned to a full commit SHA")
                if owner_repo.lower() in FORBIDDEN_ACTIONS:
                    errors.append(f"{label}: '{owner_repo}' logs in, pushes, publishes or deploys (ق-س)")
                inputs = step.get("with") or {}
                for key in sorted(PUBLISHING_INPUTS & set(inputs)):
                    if _truthy(inputs[key]):
                        errors.append(f"{label}: '{key}: {inputs[key]}' publishes from CI (ق-س)")
                for key in ("outputs", "output"):
                    if key in inputs and re.search(r"type=registry|push=true", str(inputs[key])):
                        errors.append(f"{label}: '{key}' writes to a registry (ق-س)")
                if owner_repo == "actions/setup-python" and python_version is not None:
                    asked = str(inputs.get("python-version", "")).strip()
                    app_matrix = (
                        rel == ".github/workflows/release.yml" and job_id == "app-package"
                        and asked == "${{ matrix.python }}"
                        and (job.get("strategy") or {}).get("matrix") == {"python": ["3.12", "3.14"]}
                    )
                    if asked != python_version and not app_matrix:
                        errors.append(
                            f"{label}: python-version '{asked}' is not the API image's "
                            f"'{python_version}' (infrastructure/raven_isolated/api.Dockerfile)"
                        )
            run = step.get("run")
            if isinstance(run, str):
                text = _run_text(run)
                if "tools/release/publish_images.py" in text:
                    if not (
                        rel == ".github/workflows/release.yml" and job_id == "release-image"
                        and _triggers(workflow) == {"push"}
                        and (_on(workflow).get("push") or {}).get("tags") == ["v*"]
                        and step.get("if") == "${{ vars.RELEASE_PUSH_IMAGES == 'true' }}"
                        and (step.get("env") or {}).get("RELEASE_PUSH_IMAGES") == "true"
                        and text.strip() == 'python tools/release/publish_images.py --release "$OUT"'
                    ):
                        errors.append(f"{label}: registry transport requires the explicit tag-only repository-variable gate")

                for pattern, what in FORBIDDEN_RUN_RE:
                    hit = pattern.search(text)
                    if hit:
                        errors.append(f"{label}: run line does '{what}' ('{hit.group(0).strip()}'; ق-س)")
    return errors


def required_checks_from_docs() -> set[str]:
    text = BRANCH_PROTECTION.read_text(encoding="utf-8")
    return set(re.findall(r'\{"context":\s*"([^"]+)"\}', text))


def check_required_checks(workflows: dict[str, dict[Any, Any]]) -> list[str]:
    errors: list[str] = []
    required = required_checks_from_docs()
    if not required:
        return [f"{BRANCH_PROTECTION.relative_to(ROOT)}: no required check contexts found"]
    pr_jobs: dict[str, list[str]] = {}
    for rel, workflow in workflows.items():
        if "pull_request" not in _triggers(workflow):
            continue
        for job_id, job in _jobs(workflow).items():
            pr_jobs.setdefault(str(job.get("name", job_id)), []).append(rel)
    for name in sorted(required - set(pr_jobs)):
        errors.append(f"required check '{name}' is not the name of any pull_request job")
    for name in sorted(set(pr_jobs) - required):
        errors.append(f"pull_request job '{name}' ({pr_jobs[name][0]}) is not a required check "
                      f"in {BRANCH_PROTECTION.relative_to(ROOT)}")
    for name, files in sorted(pr_jobs.items()):
        if len(files) > 1:
            errors.append(f"job name '{name}' is used more than once ({', '.join(files)})")
    for rel, workflow in workflows.items():
        for job_id, job in _jobs(workflow).items():
            if str(job.get("name", job_id)) != "mariadb":
                continue
            env = {k: str(v) for k, v in (job.get("env") or {}).items()}
            if env.get("NON_RAG_MARIADB_REQUIRED") != "1":
                errors.append(f"{rel}: job 'mariadb' must set NON_RAG_MARIADB_REQUIRED=1")
            if env.get("NON_RAG_MARIADB_CONFIRM") != "synthetic-only":
                errors.append(f"{rel}: job 'mariadb' must set NON_RAG_MARIADB_CONFIRM=synthetic-only")
    return errors


# -------------------------------------------------------------- references

def makefile_targets() -> set[str]:
    targets: set[str] = set()
    for line in MAKEFILE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+(?:\s+[A-Za-z0-9_.-]+)*)\s*:(?![:=])", line)
        if match:
            targets.update(match.group(1).split())
    return targets


def _makefile_text() -> str:
    return "\n".join(
        line for line in MAKEFILE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#") and not line.lstrip().startswith("@echo")
    )


def _references(text: str) -> tuple[set[str], set[str], set[str]]:
    targets: set[str] = set()
    for match in MAKE_CALL.finditer(text):
        targets.update(t for t in match.group(1).split() if not t.startswith("-") and "=" not in t)
    paths = {token.rstrip(".") for token in PATH_TOKEN.findall(text)}
    modules = set(PY_MODULE.findall(text))
    return targets, paths, modules


def _module_exists(module: str) -> str | None:
    base = ROOT.joinpath(*module.split("."))
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.exists():
            return str(candidate.relative_to(ROOT))
    return None


def collect_references(workflows: dict[str, dict[Any, Any]]) -> tuple[list[str], set[str]]:
    errors: list[str] = []
    referenced: set[str] = set(workflows)
    available = makefile_targets()
    sources: list[tuple[str, str]] = [("Makefile", _makefile_text())]
    for rel, workflow in workflows.items():
        for job in _jobs(workflow).values():
            for step in _steps(job):
                if isinstance(step.get("run"), str):
                    sources.append((rel, _run_text(step["run"])))
                for key in ("cache-dependency-path",):
                    value = (step.get("with") or {}).get(key)
                    if value:
                        sources.append((rel, str(value)))
    for origin, text in sources:
        targets, paths, modules = _references(text)
        for target in sorted(targets - available):
            errors.append(f"{origin}: 'make {target}' is not a Makefile target")
        for path in sorted(paths):
            if not (ROOT / path).exists():
                errors.append(f"{origin}: references '{path}', which does not exist")
            else:
                referenced.add(path)
        for module in sorted(modules):
            found = _module_exists(module)
            if found is None:
                errors.append(f"{origin}: 'python -m {module}' names no module in the tree")
            else:
                referenced.add(found)
    referenced.add("Makefile")
    return errors, referenced


def untracked(paths: Iterable[str]) -> list[str]:
    result: list[str] = []
    for path in sorted(set(paths)):
        full = ROOT / path
        if full.is_dir():
            out = subprocess.run(
                ["git", "ls-files", "--others", "--exclude-standard", "--", path],
                cwd=ROOT, capture_output=True, text=True, check=True,
            ).stdout.split()
            result += [f for f in out if "__pycache__" not in f]
        else:
            tracked = subprocess.run(
                ["git", "ls-files", "--error-unmatch", "--", path],
                cwd=ROOT, capture_output=True, text=True,
            ).returncode == 0
            if not tracked:
                result.append(path)
    return sorted(set(result))


# ---------------------------------------------------------------- selftest

def selftest() -> int:
    sha = "0" * 40
    clean = {
        "on": {"pull_request": {"branches": ["main"]}},
        "permissions": {"contents": "read"},
        "concurrency": {"group": "x", "cancel-in-progress": True},
        "jobs": {"build": {"runs-on": "ubuntu-latest", "steps": [
            {"uses": f"actions/checkout@{sha}"},
            {"uses": f"actions/setup-python@{sha}", "with": {"python-version": "3.12"}},
            {"run": "make image\ndocker save rag-api:local | gzip > out.tar.gz\n# docker push in a comment is fine"},
        ]}},
    }
    if check_policy("clean.yml", clean, "3.12"):
        print("selftest: the clean workflow was reported", check_policy("clean.yml", clean, "3.12"))
        return 1

    def mutate(step: dict[str, Any] | None = None, **top: Any) -> dict[str, Any]:
        workflow = json.loads(json.dumps(clean))
        workflow.update(top)
        if step is not None:
            workflow["jobs"]["build"]["steps"].append(step)
        return workflow

    cases = {
        "docker login": mutate({"run": "echo $T | docker login ghcr.io -u x --password-stdin"}),
        "docker push": mutate({"run": "docker push ghcr.io/x/y:1"}),
        "docker image push": mutate({"run": "docker image push ghcr.io/x/y:1"}),
        "buildx --push": mutate({"run": "docker buildx build --push -t ghcr.io/x/y ."}),
        "podman push": mutate({"run": "podman push x"}),
        "crane push": mutate({"run": "crane push img.tar ghcr.io/x/y"}),
        "skopeo copy": mutate({"run": "skopeo copy docker-archive:a.tar docker://x/y"}),
        "git push": mutate({"run": "git push origin HEAD"}),
        "kubectl apply": mutate({"run": "kubectl apply -k infrastructure/k8s/base"}),
        "modal deploy": mutate({"run": "modal deploy scr/gpu_modal/app.py"}),
        "login action": mutate({"uses": f"docker/login-action@{sha}"}),
        "build-push push:true": mutate({"uses": f"docker/build-push-action@{sha}", "with": {"push": True}}),
        "registry output": mutate({"uses": f"docker/build-push-action@{sha}",
                                   "with": {"outputs": "type=registry"}}),
        "unpinned action": mutate({"uses": "actions/checkout@v4"}),
        "write permission": mutate(permissions={"contents": "read", "packages": "write"}),
        "write-all": mutate(permissions="write-all"),
        "no permissions": {k: v for k, v in clean.items() if k != "permissions"},
        "no concurrency": {k: v for k, v in clean.items() if k != "concurrency"},
        "pull_request_target": mutate(on={"pull_request_target": None}),
        "wrong python": mutate({"uses": f"actions/setup-python@{sha}", "with": {"python-version": "3.13"}}),
    }
    env_case = json.loads(json.dumps(clean))
    env_case["jobs"]["build"]["environment"] = "production"
    cases["deployment environment"] = env_case
    svc_case = json.loads(json.dumps(clean))
    svc_case["jobs"]["build"]["services"] = {"db": {"image": "mariadb:11.8"}}
    cases["unpinned service image"] = svc_case

    missed = [name for name, workflow in cases.items() if not check_policy(name, workflow, "3.12")]
    if missed:
        print("selftest: planted violations NOT reported:", ", ".join(missed))
        return 1

    targets, paths, modules = _references(
        'make --no-print-directory lint-ratchet ACCEPTANCE_OUT=.cache/x | tee y\n'
        'total="$(make coverage-total)"\npython -m test.boundaries.baseline tools/run_rag_acceptance.py.'
    )
    expected = ({"lint-ratchet", "coverage-total"}, {"tools/run_rag_acceptance.py"}, {"test.boundaries.baseline"})
    if (targets, paths, modules) != expected:
        print("selftest: reference parsing drifted:", targets, paths, modules)
        return 1
    print(f"selftest ok: clean workflow passes; {len(cases)} planted violations each reported; "
          "reference parsing exact")
    return 0


# -------------------------------------------------------------------- main

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list-untracked", action="store_true",
                        help="print referenced files git does not track")
    parser.add_argument("--selftest", action="store_true",
                        help="prove each policy rule reports a planted violation")
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()

    workflows, errors = load_workflows()
    python_version = dockerfile_python()
    if python_version is None:
        errors.append(f"{DOCKERFILE.relative_to(ROOT)}: no 'FROM python:X.Y' line")
    for rel, workflow in workflows.items():
        errors += check_policy(rel, workflow, python_version)
    errors += check_required_checks(workflows)
    reference_errors, referenced = collect_references(workflows)
    errors += reference_errors

    if args.list_untracked:
        support = [str(p.relative_to(ROOT)) for p in (ROOT / ".github").rglob("*")
                   if p.is_file() and "__pycache__" not in p.parts]
        for path in untracked([*referenced, *support]):
            print(f"untracked: {path}")

    if errors:
        for error in errors:
            print(f"check-workflows: {error}")
        print(f"check-workflows: {len(errors)} problem(s) in {len(workflows)} workflow file(s)")
        return 1
    print(f"check-workflows ok: {len(workflows)} workflow files parse; no registry login, push or "
          f"deployment outside the gated private-registry transport; actions SHA-pinned; least privilege; Python {python_version}; "
          f"{len(referenced)} referenced paths exist")
    return 0


if __name__ == "__main__":
    sys.exit(main())
