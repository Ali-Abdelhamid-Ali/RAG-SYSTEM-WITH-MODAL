"""Startup contracts owned by the isolated API launcher."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
API_START = (ROOT / "infrastructure/raven_isolated/api-start.sh").read_text(encoding="utf-8")
API_COMPOSE = (ROOT / "infrastructure/raven_isolated/api.compose.yml").read_text(encoding="utf-8")


def test_auth_runtime_file_selects_signed_activation_overlay() -> None:
    assert '-f "$here/api.compose.yml" -f "$here/auth.activate.compose.yml" "$@"' in API_START
    assert 'auth.compose.yml' not in API_START


def test_library_runtime_requires_signed_overlay_and_uses_explicit_profile() -> None:
    assert 'library activation requires signed auth' in API_START
    assert '-f "$here/library.activate.compose.yml"' in API_START
    assert API_START.count('--profile library "$@"') == 2


def test_optional_library_policy_overlay_is_loaded_only_from_its_private_runtime_file() -> None:
    assert '.library.policy.runtime.env' in API_START
    assert '-f "$here/library.policy.activate.compose.yml"' in API_START
    assert '-f "$here/library.hybrid.policy.activate.compose.yml"' in API_START


# ---------------------------------------------------------------------------
# Behaviour, not text: the launcher is run against a stub ``docker`` that only
# records its argument vector.  No compose project, container or private file
# is touched; the runtime files below are empty synthetic stand-ins.
# ---------------------------------------------------------------------------


def _run_launcher(tmp_path, *, files: tuple[str, ...], env: dict[str, str] | None = None):
    import os
    import shutil
    import stat
    import subprocess

    from uuid import uuid4

    tmp_path = tmp_path / uuid4().hex
    stack = tmp_path / "raven_isolated"
    stack.mkdir(parents=True)
    shutil.copy(ROOT / "infrastructure/raven_isolated/api-start.sh", stack / "api-start.sh")
    for name in files:
        (stack / name).write_text("", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    record = tmp_path / "docker-argv"
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\nprintf "%s\\n" "$@" > "{record}"\n', encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    environment = {"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin", **(env or {})}
    completed = subprocess.run(
        ["bash", str(stack / "api-start.sh"), "up", "-d"],
        env=environment, capture_output=True, text=True, timeout=30, check=False,
    )
    argv = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    overlays = [Path(argv[index + 1]).name for index, value in enumerate(argv) if value == "-f"]
    return completed, overlays


_LIBRARY_RUNTIME = (".api.runtime.env", ".auth.runtime.env", ".library.runtime.env")


def test_an_active_library_starts_with_the_hybrid_policy_last_by_default(tmp_path) -> None:
    completed, overlays = _run_launcher(tmp_path, files=_LIBRARY_RUNTIME)
    assert completed.returncode == 0, completed.stderr
    assert overlays == [
        "api.compose.yml", "auth.activate.compose.yml", "library.activate.compose.yml",
        "library.hybrid.policy.activate.compose.yml",
    ]


def test_the_dense_policy_file_alone_no_longer_selects_the_dense_policy(tmp_path) -> None:
    """The first-question conflict: its mere presence used to stack dense first."""

    completed, overlays = _run_launcher(tmp_path, files=(*_LIBRARY_RUNTIME, ".library.policy.runtime.env"))
    assert completed.returncode == 0, completed.stderr
    assert "library.policy.activate.compose.yml" not in overlays
    assert overlays[-1] == "library.hybrid.policy.activate.compose.yml"


def test_the_dense_policy_is_an_explicit_opt_in_that_replaces_hybrid(tmp_path) -> None:
    completed, overlays = _run_launcher(
        tmp_path, files=(*_LIBRARY_RUNTIME, ".library.policy.runtime.env"),
        env={"RAVEN_ISOLATED_QUERY_POLICY": "dense"},
    )
    assert completed.returncode == 0, completed.stderr
    assert overlays[-1] == "library.policy.activate.compose.yml"
    assert "library.hybrid.policy.activate.compose.yml" not in overlays


def test_the_dense_opt_in_without_its_private_file_and_an_unknown_policy_refuse(tmp_path) -> None:
    completed, overlays = _run_launcher(
        tmp_path, files=_LIBRARY_RUNTIME, env={"RAVEN_ISOLATED_QUERY_POLICY": "dense"},
    )
    assert completed.returncode == 64 and overlays == []
    assert "requires .library.policy.runtime.env" in completed.stderr
    completed, overlays = _run_launcher(
        tmp_path, files=_LIBRARY_RUNTIME, env={"RAVEN_ISOLATED_QUERY_POLICY": "Dense"},
    )
    assert completed.returncode == 64 and overlays == []
    assert "must be hybrid or dense" in completed.stderr


def test_api_container_healthcheck_is_chat_liveness_not_dependency_readiness() -> None:
    api = API_COMPOSE.split("  raven-isolated-api:\n", 1)[1].split(
        "\n  rag-chat-native-dispatcher:", 1
    )[0]
    healthcheck = api.split("    healthcheck:\n", 1)[1].split("    ports:\n", 1)[0]

    assert "http://127.0.0.1:8080/v1/health/chat/live" in healthcheck
    assert "/v1/health/chat/ready" not in healthcheck
    assert "/v1/health/ready" not in healthcheck
