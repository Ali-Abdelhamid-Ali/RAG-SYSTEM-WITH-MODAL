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
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile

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


def _run(script: Path, args: list[str], fake: dict[str, object], state: Path, *, semantic_artifact: bool = True, **extra: str):
    # Existing activation tests satisfy the new required public-file contract.
    # Tests of a missing artifact can explicitly opt out; no real image/graph
    # execution is claimed by the fake Docker transport.
    if script == _INSTALL and "--activate" in args and semantic_artifact and "--semantic-tokenizer" not in args:
        artifact = Path(fake["bin"]).parent / "public-tokenizer-fixture.json"
        if not artifact.exists():
            artifact.write_text("public fixture; artifact bytes tested separately", encoding="utf-8")
        args = [*args, "--semantic-tokenizer", str(artifact)]
        extra.setdefault("FAKE_DOCKER_SEMANTIC_ARTIFACT", str(artifact))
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
    "tools/production/prepare_secrets.py",
    "tools/production/semantic_preflight.py",
    "scr/stores/library/ingestion_construction.py",
    "tools/production/backup.sh",
    "tools/production/backup-lib.sh",
    "tools/production/restore.sh",
    "tools/production/qdrant_rebuild.sh",
    "tools/production/archive_logs.sh",
    "infrastructure/production/systemd/rag-log-archive.service",
    "infrastructure/production/systemd/rag-log-archive.timer",
    "infrastructure/production/observability/collector.yml",
    "infrastructure/production/observability/compose.observability.yml",
    "infrastructure/production/observability/config.alloy",
    "infrastructure/production/observability/dashboard-adaptations.json",
    "infrastructure/production/observability/dashboards/cluster-capacity.json",
    "infrastructure/production/observability/dashboards/gpu-llmd.json",
    "infrastructure/production/observability/dashboards/k6.json",
    "infrastructure/production/observability/dashboards/library.json",
    "infrastructure/production/observability/dashboards/mobile-waterfall.json",
    "infrastructure/production/observability/dashboards/overview-slo.json",
    "infrastructure/production/observability/dashboards/questions.json",
    "infrastructure/production/observability/dashboards/queue-dispatcher.json",
    "infrastructure/production/observability/dashboards/rag.json",
    "infrastructure/production/observability/dashboards/raven-waterfall.json",
    "infrastructure/production/observability/dashboards/resources.json",
    "infrastructure/production/observability/dashboards/stores.json",
    "infrastructure/production/observability/loki.yml",
    "infrastructure/production/observability/prometheus.yml",
    "infrastructure/production/observability/provisioning/dashboards/dashboards.yml",
    "infrastructure/production/observability/provisioning/datasources/datasources.yml",
    "infrastructure/production/observability/rules.yml",
    "infrastructure/production/observability/storage.json",
    "infrastructure/production/observability/tempo.yml",
    "infrastructure/production/observability/versions.lock.md",
    "tools/production/observability_up.sh",
    "tools/production/observability_runtime.py",
    "tools/production/observability_probe.py",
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
    # RUNBOOK §2.3 runs the secrets tool from the installed release, which carries no source tree.
    for tool in ("prepare_secrets.py", "backup.sh", "backup-lib.sh", "restore.sh", "qdrant_rebuild.sh"):
        assert (shipped / "tools/production" / tool).read_bytes() == (_ROOT / "tools/production" / tool).read_bytes()
    # RUNBOOK "Observability" runs the overlay and its tools from the installed release (2026-11-29).
    assert (shipped / "infrastructure/production/observability/compose.observability.yml").read_bytes() == (
        _ROOT / "infrastructure/production/observability/compose.observability.yml").read_bytes()
    for tool in ("observability_up.sh", "observability_runtime.py", "observability_probe.py"):
        assert (shipped / "tools/production" / tool).read_bytes() == (_ROOT / "tools/production" / tool).read_bytes()
    # RUNBOOK §5.0 and the systemd unit execute the two entry points directly.
    for entry in ("backup.sh", "restore.sh"):
        assert os.access(shipped / "tools/production" / entry, os.X_OK), entry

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


def _pulls_and_tags(fake: dict[str, object]) -> tuple[list[list[str]], list[list[str]]]:
    calls = _calls(fake)
    return [call for call in calls if call[0] == "pull"], [call for call in calls if call[0] == "tag"]


@needs_tools
@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_each_vendor_alias_is_the_pins_manifest_for_the_release_platform(repo, fake, platform) -> None:
    """The 2026-10-13 rehearsal: an alias on the multi-platform index failed
    `docker save --platform linux/arm64` ("does not provide the specified
    platform").  The alias now sits on the platform manifest the pin lists."""
    path, commit = repo
    result = _run(_BUILD, [commit, "--repo", str(path), "--platform", platform], fake, Path(fake["build_state"]))  # type: ignore[arg-type]
    assert result.returncode == 0, result.stderr
    manifest = json.loads((path / "dist" / f"release-{commit}" / "release-manifest.json").read_text(encoding="utf-8"))
    assert manifest["platform"] == platform
    third_party = {image["ref"]: image for image in manifest["images"] if image["role"] == "third_party"}
    pulls, tags = _pulls_and_tags(fake)
    assert len(pulls) == len(third_party) == 4
    for pull in pulls:
        assert pull[pull.index("--platform") + 1] == platform
        name, digest = pull[-1].split("@")
        assert ":" not in name.rsplit("/", 1)[-1], f"pulled the tagged index: {pull}"
        assert digest in {image["platform_manifest_digest"] for image in third_party.values()}
    assert {tuple(call[1:]) for call in tags} == {
        (f"{image['pinned'].split('@')[0].rsplit(':', 1)[0]}@{image['platform_manifest_digest']}", ref)
        for ref, image in third_party.items()
    }


@needs_tools
def test_an_image_built_for_another_platform_is_refused(repo, fake) -> None:
    path, commit = repo
    result = _run(
        _BUILD, [commit, "--repo", str(path)], fake, Path(fake["build_state"]),  # type: ignore[arg-type]
        FAKE_DOCKER_BUILD_ARCH="arm64",
    )
    assert result.returncode != 0
    assert "is linux/arm64, not linux/amd64" in result.stderr and "rag-assistant-app:" in result.stderr
    assert not (path / "dist" / f"release-{commit}").exists()
    assert list((path / "dist").iterdir()) == []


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
    # The refusal leaves nothing behind in the checkout, nested paths included.
    assert not (path / "kept").exists()
    nested = _run(
        _BUILD, [commit, "--repo", str(path), "--out", str(path / "a" / "b")], fake, Path(fake["build_state"])
    )
    assert nested.returncode != 0 and "not ignored by git" in nested.stderr
    assert not (path / "a").exists()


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


def _sums_digest(bundle: Path) -> str:
    """What build_release.sh prints and the operator passes to the installer."""
    return hashlib.sha256((bundle / "SHA256SUMS").read_bytes()).hexdigest()


def _reseal(bundle: Path) -> str:
    """Make a tampered bundle self-consistent again, as an attacker would:
    the manifest's images.tar digest and SHA256SUMS are rewritten to match."""
    manifest_path = bundle / "release-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["images_archive"]["sha256"] = hashlib.sha256((bundle / "images.tar").read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    lines = []
    for line in (bundle / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        relative = line.split("  ", 1)[1]
        lines.append(f"{hashlib.sha256((bundle / relative).read_bytes()).hexdigest()}  {relative}\n")
    (bundle / "SHA256SUMS").write_text("".join(lines), encoding="utf-8")
    return _sums_digest(bundle)


def _rewrite_archive_tags(bundle: Path, extra_tag: str) -> None:
    archive = bundle / "images.tar"
    with tarfile.open(archive) as tar:
        entries = json.load(tar.extractfile("manifest.json"))  # type: ignore[arg-type]
    entries[0]["RepoTags"].append(extra_tag)
    payload = json.dumps(entries).encode()
    with tarfile.open(archive, "w") as tar:
        info = tarfile.TarInfo("manifest.json")
        info.size = len(payload)
        tar.addfile(info, io.BytesIO(payload))


@needs_tools
def test_install_loads_copies_and_leaves_current_alone(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _install(bundle, root, fake)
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
    # The UID-10001 observability containers bind-mount these; read-only for everyone, never writable.
    observability = release / "infrastructure/production/observability"
    for path in [observability, *observability.rglob("*"), release / "tools/production/observability_probe.py"]:
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & 0o004 and not mode & 0o222, (path, oct(mode))
    assert not stat.S_IMODE((release / "infrastructure/production/compose.yml").stat().st_mode) & 0o004
    assert len((root / "ops" / "image-ids.txt").read_text(encoding="utf-8").splitlines()) == len(manifest["images"])
    assert not [p for p in (root / "releases").iterdir() if p.name.startswith(".incoming-")]


@needs_tools
@pytest.mark.parametrize("platform", ["linux/amd64", "linux/arm64"])
def test_containerd_build_installs_on_the_same_store_without_retagging(repo, fake, tmp_path, platform) -> None:
    """Attested build indices differ from the single platform saved in the bundle."""
    path, commit = repo
    mode = {"FAKE_DOCKER_CONTAINERD": "1"}
    state_path = Path(fake["build_state"])
    built = _run(_BUILD, [commit, "--repo", str(path), "--platform", platform], fake, state_path, **mode)
    assert built.returncode == 0, built.stderr
    bundle = path / "dist" / f"release-{commit}"
    manifest = json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))
    state_before = json.loads(state_path.read_text(encoding="utf-8"))
    root = _server_root(tmp_path)
    previous = root / "releases" / "previous"
    previous.mkdir()
    (root / "current").symlink_to(previous)
    calls_before = len(_calls(fake))
    same_store = {**fake, "server_state": state_path}
    result = _install(bundle, root, same_store, **mode)
    assert result.returncode == 0, result.stderr
    assert (root / "current").resolve() == previous
    install_calls = _calls(fake)[calls_before:]
    assert [call[0] for call in install_calls].count("load") == 1
    assert {call[0] for call in install_calls} == {"image", "load"}
    for image in manifest["images"]:
        assert state_before["images"][image["ref"]] == image["manifest_digest"]
        assert image["manifest_digest"] != image["config_digest"]
        if image["role"] in {"app", "gateway"}:
            assert image["build_host_image_id"] == image["manifest_digest"]
    state_after = json.loads(state_path.read_text(encoding="utf-8"))
    assert state_after["images"] == state_before["images"], "install must not retag the build host's images"
    builds = [call for call in _calls(fake) if call[0] == "build"]
    assert len(builds) == 2
    assert all("--provenance=false" in call and "--sbom=false" in call for call in builds)


@needs_tools
@pytest.mark.parametrize("tamper", ["changed_file", "unlisted_file", "edited_sums"])
def test_install_refuses_a_bundle_whose_checksums_do_not_hold(repo, fake, tmp_path, tamper) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    expected = _sums_digest(bundle)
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
    result = _install(bundle, root, fake, expect=expected)
    assert result.returncode != 0
    assert "refused" in result.stderr
    assert list((root / "releases").iterdir()) == []
    assert _calls(fake)[calls_before:] == [], "nothing may reach docker before the checksums hold"


def _install(bundle: Path, root: Path, fake, *extra: str, expect: str | None = None, **environment: str):
    """Install a bundle as RUNBOOK.md §2.2 does, with the build machine's sums digest."""
    digest = _sums_digest(bundle) if expect is None else expect
    return _run(
        _INSTALL,
        [str(bundle), "--root", str(root), "--expect-sums-sha256", digest, *extra],
        fake,
        Path(fake["server_state"]),
        **environment,
    )


@needs_tools
def test_a_bundle_is_installed_only_against_the_digest_the_build_printed(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    missing = _run(_INSTALL, [str(bundle), "--root", str(root)], fake, Path(fake["server_state"]))
    assert missing.returncode != 0 and "--expect-sums-sha256" in missing.stderr
    wrong = _install(bundle, root, fake, expect="0" * 64)
    assert wrong.returncode != 0 and "not the bundle that was built" in wrong.stderr
    malformed = _install(bundle, root, fake, expect="ABC")
    assert malformed.returncode != 0 and "64 lowercase hex" in malformed.stderr
    assert list((root / "releases").iterdir()) == []
    assert _calls(fake)[calls_before:] == []


@needs_tools
def test_a_self_consistent_but_rebuilt_bundle_is_refused(repo, fake, tmp_path) -> None:
    """A swapped install_release.sh with resealed sums verifies against itself; the
    digest recorded on the build machine is what refuses it."""
    bundle = _ship(_build(repo, fake), tmp_path)
    built = _sums_digest(bundle)
    script = bundle / "files/tools/production/install_release.sh"
    script.write_text(script.read_text(encoding="utf-8") + "# tampered\n", encoding="utf-8")
    _reseal(bundle)
    root = _server_root(tmp_path)
    result = _install(bundle, root, fake, expect=built)
    assert result.returncode != 0 and "not the bundle that was built" in result.stderr
    assert list((root / "releases").iterdir()) == []


@needs_tools
def test_an_archive_tag_the_manifest_does_not_name_is_refused_before_load(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _rewrite_archive_tags(bundle, "rag-assistant-app:2026.01.01-000000000000")
    digest = _reseal(bundle)
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _install(bundle, root, fake, expect=digest)
    assert result.returncode != 0 and "images.tar tags are not the manifest images" in result.stderr
    assert "rag-assistant-app:2026.01.01-000000000000" in result.stderr
    assert not [call for call in _calls(fake)[calls_before:] if call[0] == "load"]
    assert list((root / "releases").iterdir()) == []


@needs_tools
@pytest.mark.parametrize("role", ["app", "gateway", "third_party"])
def test_a_tag_that_already_names_another_image_is_never_retagged(repo, fake, tmp_path, role) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    manifest = json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))
    vendor = next(image["ref"] for image in manifest["images"] if image["role"] == role)
    server_state = Path(fake["server_state"])  # type: ignore[arg-type]
    server_state.write_text(json.dumps({"images": {vendor: "sha256:" + "e" * 64}}), encoding="utf-8")
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _install(bundle, root, fake)
    assert result.returncode != 0 and "would retag" in result.stderr and vendor in result.stderr
    assert not [call for call in _calls(fake)[calls_before:] if call[0] == "load"]
    assert json.loads(server_state.read_text(encoding="utf-8"))["images"] == {vendor: "sha256:" + "e" * 64}
    assert list((root / "releases").iterdir()) == []


@needs_tools
@pytest.mark.parametrize("change", ["alias", "pin"])
def test_a_third_party_image_must_be_the_alias_of_the_compose_pin(repo, fake, tmp_path, change) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    manifest_path = bundle / "release-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    image = next(image for image in manifest["images"] if image["env"] == "RAG_MARIADB_IMAGE")
    if change == "alias":
        image["ref"] = image["ref"].rsplit("-", 1)[0] + "-" + "0" * 12
    else:
        # A pin that compose.yml does not carry, with its own matching alias.
        image["pinned"] = image["pinned"].split("@sha256:")[0] + "@sha256:" + "0" * 64
        image["ref"] = image["ref"].rsplit("-", 1)[0] + "-" + "0" * 12
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    digest = _reseal(bundle)
    root = _server_root(tmp_path)
    calls_before = len(_calls(fake))
    result = _install(bundle, root, fake, expect=digest)
    assert result.returncode != 0 and "RAG_MARIADB_IMAGE" in result.stderr
    assert ("not the alias of its pin" if change == "alias" else "is not the default compose.yml pins") in result.stderr
    assert _calls(fake)[calls_before:] == []


@needs_tools
def test_a_rerun_writes_the_rollback_record_once(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    root = _server_root(tmp_path)
    assert _install(bundle, root, fake).returncode == 0
    record = (root / "ops" / "image-ids.txt").read_text(encoding="utf-8")
    rows = len(json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))["images"])
    assert len(record.splitlines()) == rows
    # A refused --activate (no database yet) and a plain re-run add nothing.
    assert _install(bundle, root, fake, "--activate").returncode != 0
    assert _install(bundle, root, fake).returncode == 0
    # Images gone from the server: the re-run loads them again, still adds no row.
    Path(fake["server_state"]).unlink()  # type: ignore[arg-type]
    calls_before = len(_calls(fake))
    again = _install(bundle, root, fake)
    assert again.returncode == 0, again.stderr
    assert [call[0] for call in _calls(fake)[calls_before:]].count("load") == 1
    assert (root / "ops" / "image-ids.txt").read_text(encoding="utf-8") == record


@needs_tools
def test_a_bundle_rerun_refuses_an_installed_copy_that_was_edited(repo, fake, tmp_path) -> None:
    bundle = _ship(_build(repo, fake), tmp_path)
    _path, commit = repo
    root = _server_root(tmp_path)
    assert _install(bundle, root, fake).returncode == 0
    release = root / "releases" / commit
    release_env = release / "infrastructure/production/release.env"
    release_env.chmod(0o644)
    release_env.write_text(release_env.read_text(encoding="utf-8") + "RAG_APP_IMAGE=evil:1\n", encoding="utf-8")
    result = _install(bundle, root, fake, "--activate", FAKE_DOCKER_DB=_HEAD)
    assert result.returncode != 0 and "checksum mismatch" in result.stderr
    assert not (root / "current").is_symlink()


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
    with_digest = _run(
        _INSTALL, [str(release), "--root", str(root), "--activate", "--expect-sums-sha256", "a" * 64],
        fake, Path(fake["server_state"]), FAKE_DOCKER_DB=_HEAD,
    )
    assert with_digest.returncode != 0 and "INSTALLED.sha256" in with_digest.stderr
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


def test_the_installer_removes_only_its_private_option_file_directory() -> None:
    code = "\n".join(_code_lines(_INSTALL))
    deletes = [line for line in code.splitlines() if re.search(r"(?<![-\w])rm\s", line)]
    assert deletes == ["trap 'rm -rf \"$d\"' EXIT"]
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
    # SHELLCHECK names a binary off PATH (e.g. the one in the shellcheck-py
    # wheel); REQUIRE_SHELLCHECK=1 turns a missing shellcheck into a failure,
    # so a run that must lint the scripts cannot pass by skipping.
    shellcheck = os.environ.get("SHELLCHECK") or shutil.which("shellcheck")
    if shellcheck is None:
        if os.environ.get("REQUIRE_SHELLCHECK") == "1":
            pytest.fail("REQUIRE_SHELLCHECK=1 but no shellcheck was found (set SHELLCHECK or install it)")
        pytest.skip("shellcheck is not installed (REQUIRE_SHELLCHECK=1 makes this a failure)")
    result = subprocess.run([shellcheck, "-x", str(script)], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout


def test_the_gateway_smoke_imports_what_the_gateway_image_runs() -> None:
    """fake_docker.py prints gateway_import_smoke_ok for any program, so the
    end-to-end tests do not prove this smoke; this pins what it imports to the
    gateway's own modules and to every scr module its Dockerfile copies."""
    text = _BUILD.read_text(encoding="utf-8")
    (program,) = re.findall(r"^gateway_smoke_program='(.*)'$", text, re.MULTILINE)
    compile(program, "gateway_smoke_program", "exec")
    imported = set(re.findall(r'"([a-z_][a-z0-9_.]*)"', program.split("import_module(m) for m in (", 1)[1].split(")]", 1)[0]))
    gateway = {f"gateway.{p.stem}" for p in (_ROOT / "scr/gpu_modal/gateway").glob("*.py") if p.stem != "__init__"}
    assert gateway <= imported, sorted(gateway - imported)
    dockerfile = (_ROOT / "scr/gpu_modal/gateway/Dockerfile").read_text(encoding="utf-8")
    copied = {
        source[: -len(".py")].replace("/", ".")
        for source in re.findall(r"^COPY .* (scr/\S+\.py) /app/", dockerfile, re.MULTILINE)
    }
    assert copied and copied <= imported, sorted(copied - imported)
    # Before the review fix the smoke only ran find_spec("gateway.app"), which
    # loads gateway/__init__.py and nothing it imports.
    assert 'find_spec("gateway.app")' not in program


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


def test_the_server_compose_never_builds_or_pulls_any_image() -> None:
    # Ours come from the release archive; so do the third-party aliases, and a
    # missing alias must stop `up` rather than send compose to a registry.
    for name, service in _COMPOSE["services"].items():
        assert "build" not in service, name
        assert service["pull_policy"] == "never", name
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
    # The bundle's installer runs only after SHA256SUMS matches the build
    # machine's digest and every file, the installer itself, matches SHA256SUMS.
    (install,) = re.findall(r"^.*bash files/tools/production/install_release\.sh.*$", _BASH_BLOCKS, re.MULTILINE)
    assert '--expect-sums-sha256 "$sums"' in install
    chain = _BASH_BLOCKS[: _BASH_BLOCKS.index(install)]
    digest_check = chain.rindex("printf '%s  SHA256SUMS\\n' \"$sums\" | sha256sum --check --strict - &&")
    file_check = chain.rindex("sha256sum --check --strict --quiet SHA256SUMS &&")
    assert digest_check < file_check
    between = chain[file_check:]
    assert between.rstrip().endswith("&&") and between.count("\n") == 1, "the checks and the installer are one && chain"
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


@pytest.mark.parametrize("query_exit", [0, 7])
@pytest.mark.parametrize("source", ["installer", "runbook-revision", "runbook-dump", "runbook-restore"])
def test_mariadb_clients_use_private_options_and_clean_up_on_failure(tmp_path: Path, query_exit: int, source: str) -> None:
    install = _INSTALL.read_text(encoding="utf-8")
    script = install.split("MARIADB_REVISION_SCRIPT <<'SH'", 1)[1].split("\nSH\n", 1)[0]
    script = script.split("\n", 1)[1]  # discard the heredoc command's || true
    prelude = (_TOOLS / "backup-lib.sh").read_text().split("MARIADB_PRELUDE <<'SH'", 1)[1].split("\nSH\n", 1)[0]
    prelude = prelude.split("\n", 1)[1]
    assert script.startswith(prelude + "\n")
    if source != "installer":
        examples = re.findall(r"'(set -eu\n[^']*--defaults-extra-file[^']*)'", _RUNBOOK)
        assert len(examples) == 3
        script = examples[["runbook-revision", "runbook-dump", "runbook-restore"].index(source)]
    for forbidden in ("MYSQL_PWD", "--password", " -p$"):
        assert forbidden not in install and forbidden not in _RUNBOOK
    synthetic_password = "synthetic-test-password-123456"
    # Keep this regression hostile even when pytest uses a simple /tmp base.
    secret_dir = tmp_path / "synthetic secret's folder"
    secret_dir.mkdir()
    secret = secret_dir / "test-password"
    secret.write_text(synthetic_password, encoding="utf-8")
    secret.chmod(0o600)
    script = script.replace("/run/secrets/mariadb_root_password", shlex.quote(str(secret)))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    report = tmp_path / "observed.json"
    client = bin_dir / "mariadb"
    client.write_text(f"#!{Path(sys.executable).resolve()}\n" +
        "import json, os, pathlib, stat, sys\n"
        "options = pathlib.Path(sys.argv[1].split('=', 1)[1])\n"
        "password = 'synthetic-test-password-123456'\n"
        "result = {'mode': stat.S_IMODE(options.stat().st_mode), 'path': str(options),\n"
        "          'contents_ok': options.read_text() == '[client]\\nuser=root\\npassword=\"' + password + '\"\\n',\n"
        "          'argv_safe': all(password not in arg for arg in sys.argv),\n"
        "          'env_safe': all(password not in value for value in os.environ.values())}\n"
        "pathlib.Path(os.environ['OBSERVED']).write_text(json.dumps(result))\n"
        "print('20261019_head')\n"
        "sys.exit(int(os.environ['QUERY_EXIT']))\n", encoding="utf-8")
    client.chmod(0o755)
    dump_client = bin_dir / "mariadb-dump"
    dump_client.write_bytes(client.read_bytes())
    dump_client.chmod(0o755)
    # Exercise production option-file quoting and EXIT cleanup with this path too.
    scratch = tmp_path / "option file's scratch"
    scratch.mkdir()
    result = subprocess.run(["/bin/sh", "-c", script], capture_output=True, text=True,
        env=_scrubbed_environment(PATH=str(bin_dir) + os.pathsep + os.environ["PATH"],
            TMPDIR=str(scratch), MARIADB_DATABASE="synthetic_database", OBSERVED=str(report), QUERY_EXIT=str(query_exit)))
    assert result.returncode == query_exit, result.stderr
    observed = json.loads(report.read_text())
    assert observed["mode"] == 0o600
    assert observed["contents_ok"] and observed["argv_safe"] and observed["env_safe"]
    assert not Path(observed["path"]).exists()
    assert not list(scratch.iterdir())
    assert synthetic_password not in result.stdout + result.stderr
