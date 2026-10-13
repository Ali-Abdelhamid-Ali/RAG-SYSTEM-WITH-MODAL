"""tools/production/{build,install}_release.sh (M13 P2): the release bundle.

The scripts run end to end against ``fake_docker.py`` (no daemon, no network,
no registry) and a throwaway git repository whose single commit carries the
production files, so these tests prove what the scripts do with what they are
given: the bundle comes from the commit (not the working tree), the manifest
has its shape, a tampered bundle is refused before anything is loaded or
copied, and ``current`` moves only on ``--activate`` after the preflight.
The static half pins what the scripts may never contain (prune, rm outside
their own directories, registry verbs) and what compose.yml now promises
(no build on the server, never a pull of our tags).
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys

import pytest
import yaml

_ROOT = Path(__file__).parents[3]
_TOOLS = _ROOT / "tools" / "production"
_BUILD = _TOOLS / "build_release.sh"
_INSTALL = _TOOLS / "install_release.sh"
_PRODUCTION = _ROOT / "infrastructure" / "production"
_COMPOSE_TEXT = (_PRODUCTION / "compose.yml").read_text(encoding="utf-8")
_COMPOSE = yaml.safe_load(_COMPOSE_TEXT)
_RUNBOOK = (_PRODUCTION / "RUNBOOK.md").read_text(encoding="utf-8")
_BASH_BLOCKS = "\n".join(re.findall(r"```bash\n(.*?)```", _RUNBOOK, re.DOTALL))
_FAKE_DOCKER = Path(__file__).with_name("fake_docker.py")
_BASH = shutil.which("bash")
_GIT = shutil.which("git")
_MAKE = shutil.which("make")
_HEAD = "20261019_head"
_PINNED = re.compile(r"\$\{(RAG_[A-Z0-9_]+_IMAGE):-([^}@]+@sha256:[0-9a-f]{64})\}")

needs_tools = pytest.mark.skipif(
    not (_BASH and _GIT and _MAKE), reason="bash, git and make are needed to run the release scripts"
)


# --- harness ---------------------------------------------------------------


def _scrubbed_environment(**extra: str) -> dict[str, str]:
    keep = {"PATH", "TMPDIR", "LANG", "LC_ALL"}
    environment = {key: value for key, value in os.environ.items() if key in keep}
    environment.update(extra)
    return environment


@pytest.fixture
def fake(tmp_path: Path) -> dict[str, object]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{_FAKE_DOCKER}" "$@"\n', encoding="utf-8")
    docker.chmod(0o755)
    log = tmp_path / "docker-calls.jsonl"
    return {
        "bin": bin_dir,
        "docker": docker,
        "log": log,
        "build_state": tmp_path / "build-host-images.json",
        "server_state": tmp_path / "server-images.json",
    }


def _calls(fake: dict[str, object]) -> list[list[str]]:
    log = Path(fake["log"])  # type: ignore[arg-type]
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _run(script: Path, args: list[str], fake: dict[str, object], state: Path, **extra: str):
    environment = _scrubbed_environment(
        PATH=f"{fake['bin']}{os.pathsep}{os.environ.get('PATH', '')}",
        DOCKER=str(fake["docker"]),
        PYTHON=sys.executable,
        FAKE_DOCKER_LOG=str(fake["log"]),
        FAKE_DOCKER_STATE=str(state),
        **extra,
    )
    return subprocess.run(
        [_BASH, str(script), *args], env=environment, capture_output=True, text=True, timeout=120, check=False
    )


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [_GIT, "-C", str(repo), "-c", "user.name=release-test", "-c", "user.email=release-test@invalid",
         "-c", "commit.gpgsign=false", *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


_REPO_FILES = (
    "infrastructure/production/compose.yml",
    "infrastructure/production/RUNBOOK.md",
    "infrastructure/production/.env.production.example",
    "infrastructure/production/secrets.example/app.env.example",
    "infrastructure/production/secrets.example/gateway.env.example",
    "infrastructure/production/secrets.example/qdrant.env.example",
    "infrastructure/production/secrets.example/langsmith.env.example",
    "infrastructure/production/compose.build.yml",
    "tools/production/build_release.sh",
    "tools/production/install_release.sh",
    "Makefile",
)


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    """A git repository with one commit carrying the real production files."""
    repo = tmp_path / "repo"
    for relative in _REPO_FILES:
        target = repo / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(_ROOT / relative, target)
    for dockerfile in ("infrastructure/raven_isolated/api.Dockerfile", "scr/gpu_modal/gateway/Dockerfile"):
        (repo / dockerfile).parent.mkdir(parents=True, exist_ok=True)
        (repo / dockerfile).write_text("FROM scratch\n", encoding="utf-8")
    (repo / ".gitignore").write_text("dist/\n", encoding="utf-8")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "release fixture")
    return repo, _git(repo, "rev-parse", "HEAD")


def _build(repo: tuple[Path, str], fake: dict[str, object]) -> Path:
    path, commit = repo
    result = _run(_BUILD, [commit, "--repo", str(path)], fake, Path(fake["build_state"]))  # type: ignore[arg-type]
    assert result.returncode == 0, result.stderr
    bundle = path / "dist" / f"release-{commit}"
    assert result.stdout.strip() == str(bundle.resolve())
    return bundle


def _server_root(tmp_path: Path) -> Path:
    root = tmp_path / "opt-rag-assistant"
    for name in ("releases", "config", "ops"):
        (root / name).mkdir(parents=True)
    return root


# --- build_release.sh --------------------------------------------------------


@needs_tools
def test_the_bundle_is_built_from_the_commit_with_its_manifest_and_sums(repo, fake) -> None:
    path, commit = repo
    # An uncommitted change must not reach the release.
    (path / "infrastructure/production/RUNBOOK.md").write_text("working tree edit\n", encoding="utf-8")
    bundle = _build(repo, fake)

    manifest = json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema"] == "rag-assistant-release/1"
    assert manifest["commit"] == commit
    assert re.fullmatch(r"\d{4}\.\d{2}\.\d{2}", manifest["commit_date"])
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", manifest["created_at"])
    assert manifest["platform"] == "linux/amd64"
    assert manifest["alembic_head"] == _HEAD
    assert manifest["library_gate_ready"] is True
    assert manifest["smoke"] == {"app": "offline_import_smoke_ok", "gateway": "gateway_import_smoke_ok"}

    by_env = {image["env"]: image for image in manifest["images"]}
    tag = f"{manifest['commit_date']}-{commit[:12]}"
    assert by_env["RAG_APP_IMAGE"]["ref"] == f"rag-assistant-app:{tag}"
    assert by_env["RAG_GATEWAY_IMAGE"]["ref"] == f"rag-assistant-gateway:{tag}"
    pinned = dict(_PINNED.findall(_COMPOSE_TEXT))
    third_party = {image["env"]: image for image in manifest["images"] if image["role"] == "third_party"}
    assert set(third_party) == set(pinned) == {
        "RAG_MARIADB_IMAGE", "RAG_REDIS_IMAGE", "RAG_QDRANT_IMAGE", "RAG_ALPINE_IMAGE",
    }
    for env, image in third_party.items():
        digest = pinned[env].split("@sha256:")[1]
        assert image["pinned"] == pinned[env]
        assert image["ref"].startswith("localhost/rag-assistant-vendor/")
        assert image["ref"].endswith("-" + digest[:12])
    for image in manifest["images"]:
        assert re.fullmatch(r"sha256:[0-9a-f]{64}", image["config_digest"]), image

    # The files the server gets come from the commit, and the build overlay is not one of them.
    shipped = bundle / "files"
    assert (shipped / "infrastructure/production/RUNBOOK.md").read_bytes() == (_ROOT / "infrastructure/production/RUNBOOK.md").read_bytes()
    assert not (shipped / "infrastructure/production/compose.build.yml").exists()
    assert not (shipped / "scr").exists()
    assert (shipped / "tools/production/install_release.sh").exists()

    sums = dict(
        reversed(line.split("  ", 1)) for line in (bundle / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    )
    every_file = {
        str(p.relative_to(bundle)) for p in bundle.rglob("*") if p.is_file() and p.name != "SHA256SUMS"
    }
    assert set(sums) == every_file
    for relative, digest in sums.items():
        assert hashlib.sha256((bundle / relative).read_bytes()).hexdigest() == digest, relative
    assert manifest["images_archive"]["sha256"] == sums["images.tar"]
    assert set(manifest["files"]) == {name for name in sums if name.startswith("files/")}

    calls = _calls(fake)
    builds = [call for call in calls if call[0] == "build"]
    assert len(builds) == 2 and all(call[call.index("--platform") + 1] == "linux/amd64" for call in builds)
    assert not [call for call in calls if call[0] in {"push", "login", "system", "volume", "rmi"}]
    saves = [call for call in calls if call[0] == "save"]
    assert len(saves) == 1, "one archive for every image"
    # No unfinished output or temporary export is left behind.
    assert sorted(p.name for p in (path / "dist").iterdir()) == [bundle.name]


@needs_tools
def test_an_existing_release_directory_is_never_overwritten(repo, fake) -> None:
    path, commit = repo
    bundle = _build(repo, fake)
    before = (bundle / "SHA256SUMS").read_bytes()
    again = _run(_BUILD, [commit, "--repo", str(path)], fake, Path(fake["build_state"]))
    assert again.returncode != 0 and "never overwritten" in again.stderr
    assert (bundle / "SHA256SUMS").read_bytes() == before


@needs_tools
def test_an_output_directory_inside_the_checkout_must_be_ignored(repo, fake) -> None:
    path, commit = repo
    result = _run(_BUILD, [commit, "--repo", str(path), "--out", str(path / "kept")], fake, Path(fake["build_state"]))
    assert result.returncode != 0 and "not ignored by git" in result.stderr
    assert not [call for call in _calls(fake) if call[0] == "build"]


@needs_tools
def test_a_failed_gate_probe_refuses_and_leaves_no_partial_bundle(repo, fake) -> None:
    path, commit = repo
    result = _run(_BUILD, [commit, "--repo", str(path)], fake, Path(fake["build_state"]), FAKE_DOCKER_GATE="0")
    assert result.returncode != 0 and "library gate" in result.stderr
    assert list((path / "dist").iterdir()) == []


# --- install_release.sh ------------------------------------------------------


def _ship(bundle: Path, tmp_path: Path) -> Path:
    """Copy the bundle as an operator would (to another disk)."""
    shipped = tmp_path / "upload" / bundle.name
    shutil.copytree(bundle, shipped)
    return shipped


@needs_tools
def test_install_loads_copies_and_leaves_current_alone(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _run(_INSTALL, [str(bundle), "--root", str(root)], fake, Path(fake["server_state"]))
    assert result.returncode == 0, result.stderr
    install_calls = _calls(fake)[calls_before:]
    assert {call[0] for call in install_calls} == {"load", "image"}, "the server never builds, pulls or starts"
    release = root / "releases" / commit
    assert result.stdout.strip() == str(release.resolve())
    assert not (root / "current").exists() and not (root / "current").is_symlink()

    manifest = json.loads((release / "release-manifest.json").read_text(encoding="utf-8"))
    release_env = (release / "infrastructure/production/release.env").read_text(encoding="utf-8")
    values = dict(line.split("=", 1) for line in release_env.splitlines() if line and not line.startswith("#"))
    assert values == {image["env"]: image["ref"] for image in manifest["images"]}
    assert (release / "infrastructure/production/compose.yml").exists()
    assert (release / "tools/production/install_release.sh").exists()
    assert not (release / "images.tar").exists()
    assert not stat.S_IMODE((release / "infrastructure/production/compose.yml").stat().st_mode) & 0o222
    assert len((root / "ops" / "image-ids.txt").read_text(encoding="utf-8").splitlines()) == len(manifest["images"])
    assert not [p for p in (root / "releases").iterdir() if p.name.startswith(".incoming-")]


@needs_tools
@pytest.mark.parametrize("tamper", ["changed_file", "unlisted_file", "edited_sums"])
def test_install_refuses_a_bundle_whose_checksums_do_not_hold(repo, fake, tmp_path, tamper) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    if tamper == "changed_file":
        compose = bundle / "files/infrastructure/production/compose.yml"
        compose.write_text(compose.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    elif tamper == "unlisted_file":
        (bundle / "files/extra.sh").write_text("echo hi\n", encoding="utf-8")
    else:
        sums = bundle / "SHA256SUMS"
        sums.write_text(sums.read_text(encoding="utf-8").replace("  images.tar", "  ../images.tar"), encoding="utf-8")
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _run(_INSTALL, [str(bundle), "--root", str(root)], fake, Path(fake["server_state"]))
    assert result.returncode != 0
    assert "refused" in result.stderr
    assert list((root / "releases").iterdir()) == []
    assert _calls(fake)[calls_before:] == [], "nothing may reach docker before the checksums hold"


def _install(bundle: Path, root: Path, fake, *extra: str, **environment: str):
    return _run(_INSTALL, [str(bundle), "--root", str(root), *extra], fake, Path(fake["server_state"]), **environment)


@needs_tools
def test_activate_switches_current_only_after_the_preflight(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    release = root / "releases" / commit

    no_database = _install(bundle, root, fake, "--activate")
    assert no_database.returncode != 0 and "mariadb-rag" in no_database.stderr
    assert not (root / "current").is_symlink()

    behind = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB="20261017_older")
    assert behind.returncode != 0 and "migrate" in behind.stderr
    assert not (root / "current").is_symlink()

    no_gate = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB=_HEAD, FAKE_DOCKER_GATE="0")
    assert no_gate.returncode != 0 and "library_gate_ready" in no_gate.stderr
    assert not (root / "current").is_symlink()

    wrong_head = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB=_HEAD, FAKE_DOCKER_HEAD="other_head")
    assert wrong_head.returncode != 0 and "Alembic head" in wrong_head.stderr
    assert not (root / "current").is_symlink()

    ready = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB=_HEAD)
    assert ready.returncode == 0, ready.stderr
    assert (root / "current").is_symlink()
    assert Path(os.readlink(root / "current")) == release.resolve()
    log = (root / "ops" / "activations.log").read_text(encoding="utf-8").splitlines()
    assert len(log) == 1 and log[0].split("\t")[1:] == ["none", str(release.resolve())]
    # The database password is read inside the container, never on the command line.
    (exec_call,) = {json.dumps(call) for call in _calls(fake) if call[0] == "exec"}
    assert "/run/secrets/mariadb_root_password" in exec_call and "rag_alembic_version" in exec_call


@needs_tools
def test_an_installed_release_can_be_reactivated_for_a_rollback(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    assert _install(bundle, root, fake).returncode == 0
    release = root / "releases" / commit
    without_activate = _run(_INSTALL, [str(release), "--root", str(root)], fake, Path(fake["server_state"]))
    assert without_activate.returncode != 0 and "--activate" in without_activate.stderr
    rollback = _run(
        _INSTALL, [str(release), "--root", str(root), "--activate"], fake, Path(fake["server_state"]), FAKE_DOCKER_DB=_HEAD
    )
    assert rollback.returncode == 0, rollback.stderr
    assert Path(os.readlink(root / "current")) == release.resolve()


@needs_tools
def test_an_installed_release_that_was_edited_is_refused(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    assert _install(bundle, root, fake).returncode == 0
    release = root / "releases" / commit
    release_env = release / "infrastructure/production/release.env"
    release_env.chmod(0o644)
    release_env.write_text(release_env.read_text(encoding="utf-8") + "RAG_APP_IMAGE=evil:1\n", encoding="utf-8")
    result = _run(
        _INSTALL, [str(release), "--root", str(root), "--activate"], fake, Path(fake["server_state"]), FAKE_DOCKER_DB=_HEAD
    )
    assert result.returncode != 0 and "checksum mismatch" in result.stderr
    assert not (root / "current").is_symlink()


@needs_tools
def test_a_current_that_is_not_a_symlink_is_never_replaced(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    root = _server_root(tmp_path)
    (root / "current").mkdir()
    result = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB=_HEAD)
    assert result.returncode != 0 and "not a symlink" in result.stderr
    assert (root / "current").is_dir() and not (root / "current").is_symlink()


# --- static guarantees ---------------------------------------------------------

_SCRIPTS = (_BUILD, _INSTALL)
_FORBIDDEN = (
    r"\bprune\b",
    r"docker\"?\s+system\b|\"\$DOCKER\"\s+system\b",
    r"\bvolume\s+rm\b",
    r"\brmi\b",
    r"\bimage\s+rm\b",
    r"\bdown\s+-v\b",
    r"\bpush\b",
    r"\blogin\b",
    r"rm\s+-[a-zA-Z]*r[a-zA-Z]*\s+/(\s|$)",
    r"\bgit\s+(clean|stash|restore|checkout|push)\b",
    r"\breboot\b",
    r"\bapt(-get)?\s",
)


def _code_lines(path: Path) -> list[str]:
    return [line for line in path.read_text(encoding="utf-8").splitlines() if not line.lstrip().startswith("#")]


@pytest.mark.parametrize("script", _SCRIPTS, ids=lambda p: p.name)
def test_the_scripts_contain_no_destructive_or_registry_command(script: Path) -> None:
    code = "\n".join(_code_lines(script))
    for pattern in _FORBIDDEN:
        assert re.search(pattern, code) is None, (script.name, pattern)


def test_the_installer_removes_nothing() -> None:
    code = "\n".join(_code_lines(_INSTALL))
    assert re.search(r"(^|[\s;&|(])rm\s", code) is None
    assert "os.remove" not in code and "rmtree" not in code and "unlink" not in code


def test_the_builder_removes_only_its_own_directories() -> None:
    lines = [line for line in _code_lines(_BUILD) if re.search(r"(^|[\s;&|(])rm\s", line)]
    assert lines == ['      if [ -n "$1" ] && [ -d "$1" ]; then rm -rf -- "$1"; fi ;;']
    text = _BUILD.read_text(encoding="utf-8")
    guard = text.split("remove_own_dir() {", 1)[1].split("\n}", 1)[0]
    assert '"$work" | "$partial")' in guard


@pytest.mark.parametrize("script", _SCRIPTS, ids=lambda p: p.name)
def test_the_scripts_are_strict_executable_bash(script: Path) -> None:
    text = script.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "\nset -Eeuo pipefail\n" in text
    assert os.access(script, os.X_OK)
    if _BASH:
        result = subprocess.run([_BASH, "-n", str(script)], capture_output=True, text=True, check=False)
        assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("script", _SCRIPTS, ids=lambda p: p.name)
def test_shellcheck_finds_nothing_when_it_is_installed(script: Path) -> None:
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.skip("shellcheck is not installed")
    result = subprocess.run([shellcheck, "-x", str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout


def test_the_installer_project_name_is_the_compose_project() -> None:
    assert f"\nPROJECT={_COMPOSE['name']}\n" in _INSTALL.read_text(encoding="utf-8")


def test_both_scripts_probe_the_library_gate_the_code_has() -> None:
    probes = {
        "library_access.py": "def require_library_deployment_environment",
        "raven_job_service.py": "require_library_deployment_environment()",
    }
    for module, needle in probes.items():
        assert needle in (_ROOT / "scr" / "integrations" / module).read_text(encoding="utf-8")
        for script in _SCRIPTS:
            text = script.read_text(encoding="utf-8")
            assert f"'{needle}'" in text and f"/app/scr/integrations/{module}" in text, (script.name, module)


# --- compose.yml and the RUNBOOK -----------------------------------------------


def test_the_server_compose_never_builds_or_pulls_our_images() -> None:
    for name, service in _COMPOSE["services"].items():
        assert "build" not in service, name
    for name in ("api", "dispatcher", "library-worker", "qdrant-init", "migrate", "gateway"):
        assert _COMPOSE["services"][name]["pull_policy"] == "never", name
    assert "build:" not in _COMPOSE_TEXT


def test_the_local_build_overlay_keeps_building_both_images() -> None:
    overlay = yaml.safe_load((_PRODUCTION / "compose.build.yml").read_text(encoding="utf-8"))
    assert overlay["services"] == {
        "api": {"build": {"context": "../..", "dockerfile": "infrastructure/raven_isolated/api.Dockerfile"}},
        "gateway": {"build": {"context": "../..", "dockerfile": "scr/gpu_modal/gateway/Dockerfile"}},
    }
    for dockerfile in ("infrastructure/raven_isolated/api.Dockerfile", "scr/gpu_modal/gateway/Dockerfile"):
        assert (_ROOT / dockerfile).is_file()


def test_every_third_party_image_is_a_digest_pin_a_release_can_override() -> None:
    for name, service in _COMPOSE["services"].items():
        image = service["image"]
        if image.startswith(("${RAG_APP_IMAGE:?", "${RAG_GATEWAY_IMAGE:?")):
            continue
        assert _PINNED.fullmatch(image), f"{name}: {image}"


def test_release_bundles_are_ignored_by_git() -> None:
    assert _GIT is not None
    result = subprocess.run(
        [_GIT, "-C", str(_ROOT), "check-ignore", "-q", "dist/release-0000000000000000000000000000000000000000/images.tar"],
        check=False,
    )
    assert result.returncode == 0


def test_the_runbook_installs_releases_and_never_builds_on_the_server() -> None:
    assert re.search(r"(^|\s)dc build\b", _BASH_BLOCKS) is None
    assert "git clone" not in _BASH_BLOCKS
    assert "install_release.sh" in _BASH_BLOCKS and "--activate" in _BASH_BLOCKS
    assert "build_release.sh" in _BASH_BLOCKS
    # dcr reads the operator's values first and the release's own image tags
    # last (a later --env-file wins), and dc is dcr on current.
    (dcr,) = re.findall(r"^dcr\(\) \{.*?; \}$", _BASH_BLOCKS, re.MULTILINE | re.DOTALL)
    values = dcr.index("--env-file /opt/rag-assistant/config/.env.production")
    tags = dcr.index('--env-file "$r/infrastructure/production/release.env"')
    assert values < tags
    assert '-f "$r/infrastructure/production/compose.yml"' in dcr
    assert re.search(r"^dc\(\) \{ dcr /opt/rag-assistant/current \"\$@\"; \}$", _BASH_BLOCKS, re.MULTILINE)
    # install_release.sh writes release.env where dcr reads it.
    assert '"$staging/infrastructure/production/release.env"' in _INSTALL.read_text(encoding="utf-8")
