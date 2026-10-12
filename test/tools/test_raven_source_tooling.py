"""The reviewed Raven pin must stay single-sourced, and the refusal must stay.

`.cache/raven-source` is a gitignored host cache, so a clean clone has nothing
at the path `infrastructure/raven_isolated/compose.yml` mounts.
`tools/dev/fetch_raven_source.sh` is the explicit, network-using step that
produces it.  These checks hold that arrangement in place: one place records
the revision, the fetch is never implicit, and an unreviewed revision is still
rejected.

Nothing here opens a network connection.  The only subprocess calls are the
script's own `pin` and `verify` modes, both of which are documented as
network-free, and `fetch` is never invoked.
"""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools/dev/fetch_raven_source.sh"
BOOTSTRAP_PATH = ROOT / "infrastructure/raven_isolated/bootstrap.sh"
BOOTSTRAP = BOOTSTRAP_PATH.read_text(encoding="utf-8")
COMPOSE = (ROOT / "infrastructure/raven_isolated/compose.yml").read_text(encoding="utf-8")
CACHE = ROOT / ".cache/raven-source"


def _declared_pin() -> str:
    match = re.search(r"^raven_ref=([0-9a-f]{40})$", BOOTSTRAP, re.MULTILINE)
    assert match is not None, "bootstrap.sh must declare a 40-hex raven_ref"
    return match.group(1)


def test_the_fetch_tool_exists_and_is_executable() -> None:
    assert SCRIPT.is_file()
    assert SCRIPT.stat().st_mode & 0o111, "the documented step must be runnable"


def test_the_pin_is_recorded_in_exactly_one_place() -> None:
    """The tool must not carry its own copy of the revision to drift from."""

    source = SCRIPT.read_text(encoding="utf-8")
    pin = _declared_pin()
    assert pin not in source, "the tool must read the pin from bootstrap.sh, not repeat it"
    assert "s/^raven_ref=" in source


def test_the_tool_reports_the_same_pin_bootstrap_enforces() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "pin"], cwd=ROOT, capture_output=True, text=True, timeout=60
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == _declared_pin()


def test_bootstrap_still_refuses_an_unreviewed_revision() -> None:
    """The value of the pin is the rejection; a fetch tool must not soften it."""

    assert 'actual_raven_ref=$(git -C "$source_root" rev-parse HEAD)' in BOOTSTRAP
    assert 'if [ "$actual_raven_ref" != "$raven_ref" ]; then' in BOOTSTRAP
    assert "cached Raven revision is not the reviewed pin" in BOOTSTRAP
    assert "exit 72" in BOOTSTRAP


def test_bootstrap_fetches_nothing_and_names_the_explicit_step_when_the_cache_is_absent() -> None:
    """An operator who believes a start is offline must not trigger a fetch."""

    guard = BOOTSTRAP[: BOOTSTRAP.index("if [ ! -f .isolated-raven-source-copied ]")]
    assert 'if [ ! -d "$source_root/.git" ]; then' in guard
    assert "tools/dev/fetch_raven_source.sh" in guard
    assert "exit 79" in guard
    # No git remote operation against the Raven source anywhere in bootstrap.
    for line in BOOTSTRAP.splitlines():
        if "$source_root" in line:
            assert not re.search(r"git -C \"\$source_root\" (fetch|clone|pull|remote)", line), line


def test_compose_still_mounts_the_cache_read_only_and_says_where_it_comes_from() -> None:
    assert "../../.cache/raven-source:/workspace/raven-source:ro" in COMPOSE
    mount_comment = COMPOSE[: COMPOSE.index("../../.cache/raven-source")]
    assert "fetch_raven_source.sh" in mount_comment


@pytest.mark.skipif(not (CACHE / ".git").is_dir(), reason="no local .cache/raven-source to verify")
def test_verify_mode_confirms_the_local_cache_without_network() -> None:
    result = subprocess.run(
        ["bash", str(SCRIPT), "verify"], cwd=ROOT, capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no network used" in result.stdout
    assert _declared_pin() in result.stdout


def test_the_offline_wheel_builder_resolves_nothing_from_the_network() -> None:
    builder = ROOT / "tools/dev/build_raven_offline_wheels.sh"
    assert builder.is_file() and builder.stat().st_mode & 0o111
    source = builder.read_text(encoding="utf-8")
    assert "--no-index" in source and "--no-build-isolation" in source
    # Exactly one wheel may exist, or bootstrap's offline check calls it
    # "missing or ambiguous" and refuses to install.
    assert "-delete" in source
    gpu_free = (ROOT / "infrastructure/raven_isolated/gpu-free.bench.compose.yml").read_text(encoding="utf-8")
    assert "../../.cache/raven-offline-wheels:/workspace/offline-auth-wheels:ro" in gpu_free


OFFLINE_WHEELS = ROOT / ".cache/raven-offline-wheels"


@pytest.mark.skipif(not any(OFFLINE_WHEELS.glob("raven_service_auth-*-py3-none-any.whl")),
                    reason="no local .cache/raven-offline-wheels service-auth wheel to compare")
def test_the_local_offline_wheel_matches_the_service_auth_source() -> None:
    """The same comparison `bootstrap.sh` makes before it installs the wheel.

    A change to `scr/shared/*.py` without a rerun of
    `tools/dev/build_raven_offline_wheels.sh` leaves a stale wheel, and the
    offline gpu-free bench then stops at boot with "offline service-auth
    wheel does not match mounted source".  The bootstrap tests replace the
    wheel directory with a temporary one, so only this check sees the real
    cache.  It reads local files only.
    """

    import zipfile

    source = ROOT / "scr/shared"
    wheels = list(OFFLINE_WHEELS.glob("raven_service_auth-*-py3-none-any.whl"))
    assert len(wheels) == 1, f"bootstrap refuses a missing or ambiguous wheel: {sorted(w.name for w in wheels)}"
    assert "source.glob(\"*.py\")" in BOOTSTRAP and "does not match mounted source" in BOOTSTRAP
    with zipfile.ZipFile(wheels[0]) as wheel:
        expected = {"raven_service_auth/" + path.name: path.read_bytes() for path in source.glob("*.py")}
        actual = {name: wheel.read(name) for name in wheel.namelist()
                  if name.startswith("raven_service_auth/") and name.endswith(".py")}
    stale = sorted(name for name in expected.keys() | actual.keys() if expected.get(name) != actual.get(name))
    assert not stale, f"rerun tools/dev/build_raven_offline_wheels.sh; stale wheel members: {stale}"


@pytest.mark.skipif(not any(OFFLINE_WHEELS.glob("raven_service_auth-*-py3-none-any.whl")),
                    reason="no local .cache/raven-offline-wheels service-auth wheel to compare")
def test_the_local_offline_wheel_declares_the_source_dependencies() -> None:
    """The byte comparison above sees only `*.py` members, not METADATA.

    A wheel built before a `scr/shared/pyproject.toml` dependency change
    (e.g. `redis>=5,<7` -> `redis>=5,<8` in M13 B3) passes it, and its stale
    `Requires-Dist` then disagrees with the source (`pip check` complains, and
    an install that resolves dependencies would downgrade the bench's redis).
    Rerun `tools/dev/build_raven_offline_wheels.sh` when this fails.
    """

    import tomllib
    import zipfile

    from packaging.requirements import Requirement

    def normalized(values) -> set[tuple[str, str, str]]:
        parsed = (Requirement(value) for value in values)
        return {(req.name.lower().replace("_", "-"), str(req.specifier), str(req.marker or "")) for req in parsed}

    project = tomllib.loads((ROOT / "scr/shared/pyproject.toml").read_text(encoding="utf-8"))["project"]
    wheels = list(OFFLINE_WHEELS.glob("raven_service_auth-*-py3-none-any.whl"))
    assert len(wheels) == 1
    with zipfile.ZipFile(wheels[0]) as wheel:
        [metadata_name] = [name for name in wheel.namelist() if name.endswith(".dist-info/METADATA")]
        metadata = wheel.read(metadata_name).decode("utf-8")
    headers = metadata.split("\n\n", 1)[0].splitlines()
    declared = [line.split(":", 1)[1].strip() for line in headers if line.startswith("Requires-Dist:")]
    version = [line.split(":", 1)[1].strip() for line in headers if line.startswith("Version:")]

    assert version == [project["version"]]
    assert normalized(declared) == normalized(project["dependencies"]), (
        "rerun tools/dev/build_raven_offline_wheels.sh; the wheel's Requires-Dist is stale"
    )
