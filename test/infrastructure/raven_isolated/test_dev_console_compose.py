"""Contracts for the dev signing console overlay and its launcher.

The overlay is parsed, never rendered by Docker; the launcher is run against a
stub ``docker`` that only records its argument vectors.  No container, compose
project or private file is touched.
"""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path
from uuid import uuid4

import yaml

ROOT = Path(__file__).resolve().parents[3]
STACK = ROOT / "infrastructure/raven_isolated"
OVERLAY_TEXT = (STACK / "dev-console.compose.yml").read_text(encoding="utf-8")
OVERLAY = yaml.safe_load(OVERLAY_TEXT)
SERVICES = OVERLAY["services"]


def test_every_service_is_behind_the_dev_console_profile() -> None:
    assert set(SERVICES) == {"raven-dev-console-init", "raven-dev-console", "raven-dev-console-ingress"}
    assert all(service["profiles"] == ["dev-console"] for service in SERVICES.values())


def test_only_the_ingress_publishes_and_only_to_loopback_18090() -> None:
    published = {name: service.get("ports") for name, service in SERVICES.items() if service.get("ports")}
    assert published == {"raven-dev-console-ingress": ["127.0.0.1:18090:18090"]}


def test_the_console_listens_on_a_private_socket_and_never_on_tcp() -> None:
    console = SERVICES["raven-dev-console"]
    assert console["command"] == [
        "python", "-m", "tools.dev_console", "serve", "--uds", "/run/dev-console/socket/console.sock",
    ]
    assert "ports" not in console and "expose" not in console
    assert console["networks"] == ["raven-isolated"]
    assert OVERLAY["networks"]["raven-isolated"] == {"external": True, "name": "raven-isolated"}


def test_the_ingress_is_alone_on_its_own_network_and_forwards_only_to_the_socket() -> None:
    ingress = SERVICES["raven-dev-console-ingress"]
    assert ingress["networks"] == ["raven-dev-console-ui"]
    assert OVERLAY["networks"]["raven-dev-console-ui"] == {"name": "raven-dev-console-ui"}
    members = [name for name, service in SERVICES.items() if "raven-dev-console-ui" in (service.get("networks") or [])]
    assert members == ["raven-dev-console-ingress"]
    assert ingress["command"] == ["python", "-m", "tools.dev_console", "ingress"]
    assert ingress["environment"]["RAVEN_DEV_CONSOLE_INGRESS"] == "dedicated-network-only"
    assert not any("service-auth" in volume for volume in ingress["volumes"])


def test_only_the_three_bridge_signing_keyrings_are_mounted_and_never_created_on_the_host() -> None:
    init = SERVICES["raven-dev-console-init"]
    assert init["network_mode"] == "none"
    binds = [volume for volume in init["volumes"] if isinstance(volume, dict)]
    assert sorted(volume["source"] for volume in binds) == [
        "./.service-auth/bridge-admin.json",
        "./.service-auth/bridge-library.json",
        "./.service-auth/bridge-outbound.json",
    ]
    assert all(volume["read_only"] is True and volume["bind"]["create_host_path"] is False for volume in binds)
    assert "api-runtime.json" not in OVERLAY_TEXT and "gateway-inbound" not in OVERLAY_TEXT
    script = " ".join(init["command"])
    assert "chmod 0600" in script and "chown 10001:10001" in script and "install -d -m 0700" in script
    console = SERVICES["raven-dev-console"]
    assert "raven-dev-console-keys:/run/dev-console/service-auth:ro" in console["volumes"]


def test_the_console_runs_hardened_and_reads_targets_from_the_private_runtime_values() -> None:
    for name in ("raven-dev-console", "raven-dev-console-ingress"):
        service = SERVICES[name]
        assert service["read_only"] is True
        assert service["cap_drop"] == ["ALL"]
        assert service["security_opt"] == ["no-new-privileges:true"]
        assert "../../tools/dev_console:/app/tools/dev_console:ro" in service["volumes"]
    environment = SERVICES["raven-dev-console"]["environment"]
    assert environment["RAVEN_DEV_CONSOLE_API_URL"] == "http://rag-chat-api:8080"
    assert environment["RAVEN_DEV_CONSOLE_QDRANT_URL"] == "${RAVEN_ISOLATED_LIBRARY_QDRANT_URL:-}"
    assert environment["RAVEN_DEV_CONSOLE_DATABASE_URL"] == "${RAVEN_ISOLATED_DATABASE_URL:-}"


def test_the_console_image_never_replaces_the_api_image_and_nothing_depends_on_the_api() -> None:
    assert SERVICES["raven-dev-console"]["image"] == "raven-dev-console:latest"
    assert SERVICES["raven-dev-console-ingress"]["image"] == "raven-dev-console:latest"
    assert "raven-isolated-api:latest" not in OVERLAY_TEXT
    assert all("depends_on" not in service for service in SERVICES.values())
    assert "k8s" not in yaml.safe_dump(OVERLAY)


def _run(tmp_path, *, files: tuple[str, ...], action: str = "up"):
    base = tmp_path / uuid4().hex
    stack = base / "raven_isolated"
    (stack / ".service-auth").mkdir(parents=True)
    for name in ("api-start.sh", "dev-console.sh"):
        shutil.copy(STACK / name, stack / name)
    for name in files:
        (stack / name).write_text("", encoding="utf-8")
    bin_dir = base / "bin"
    bin_dir.mkdir()
    record = base / "docker-argv"
    docker = bin_dir / "docker"
    docker.write_text(f'#!/bin/sh\nprintf "%s " "$@" >> "{record}"\nprintf "\\n" >> "{record}"\n', encoding="utf-8")
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    completed = subprocess.run(
        ["bash", str(stack / "dev-console.sh"), action],
        env={"PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin"},
        capture_output=True, text=True, timeout=30, check=False,
    )
    calls = record.read_text(encoding="utf-8").splitlines() if record.exists() else []
    return completed, calls


_RUNTIME = (
    ".api.runtime.env", ".auth.runtime.env", ".library.runtime.env",
    ".service-auth/bridge-outbound.json", ".service-auth/bridge-library.json", ".service-auth/bridge-admin.json",
)


def test_up_layers_the_overlay_on_api_start_and_never_touches_other_services(tmp_path) -> None:
    completed, calls = _run(tmp_path, files=_RUNTIME)
    assert completed.returncode == 0, completed.stderr
    assert len(calls) == 3
    for call in calls:
        assert call.startswith("compose --env-file ")
        assert "dev-console.compose.yml --profile dev-console" in call
        assert "library.hybrid.policy.activate.compose.yml" in call
    assert calls[0].rstrip().endswith("build raven-dev-console")
    assert calls[1].rstrip().endswith("run --rm --no-deps raven-dev-console-init")
    assert calls[2].rstrip().endswith("up -d --no-deps --force-recreate raven-dev-console raven-dev-console-ingress")
    assert "http://127.0.0.1:18090/docs" in completed.stdout


def test_down_removes_only_the_console_services(tmp_path) -> None:
    completed, calls = _run(tmp_path, files=_RUNTIME, action="down")
    assert completed.returncode == 0, completed.stderr
    assert [call.rstrip().split("--profile dev-console ", 1)[1] for call in calls] == [
        "rm --stop --force raven-dev-console raven-dev-console-ingress",
    ]


def test_signed_mode_and_every_bridge_keyring_are_required_before_docker_runs(tmp_path) -> None:
    completed, calls = _run(tmp_path, files=tuple(name for name in _RUNTIME if name != ".auth.runtime.env"))
    assert completed.returncode == 64 and calls == []
    assert "signed mode" in completed.stderr
    completed, calls = _run(tmp_path, files=tuple(name for name in _RUNTIME if not name.endswith("bridge-admin.json")))
    assert completed.returncode == 64 and calls == []
    assert "prepare_service_auth_keyrings.py" in completed.stderr


def test_an_unknown_action_is_refused(tmp_path) -> None:
    completed, calls = _run(tmp_path, files=_RUNTIME, action="exec")
    assert completed.returncode == 64 and calls == []
