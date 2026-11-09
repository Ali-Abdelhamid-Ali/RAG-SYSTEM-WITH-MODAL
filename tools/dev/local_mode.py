"""Prepare/check local data isolation without Docker, credentials, or activation.

Use the existing production Compose file and existing project/network/port setup.
``prepare`` writes NEW local artifacts only; it never generates secret values.
``check`` consumes JSON from ``compose --profile '*' config --no-env-resolution --format json``
captured privately by an authorized operator. Never pass resolved env-file data.
Runtime readiness additionally requires a complete, fresh State/Mounts/Labels
snapshot from that operator. It means isolation readiness, never service health.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys
from typing import Any

import yaml

VOLUME_KEYS = frozenset({
    "rag-mariadb-data", "rag-redis-data", "rag-auth-replay-data",
    "rag-qdrant-data", "rag-qdrant-snapshots", "rag-library-originals",
    "rag-lms-sync-reports", "rag-app-secrets", "rag-api-tls", "rag-gateway-secrets",
    "rag-mobile-images",
})
SYNC_SERVICES = ("api", "dispatcher", "library-worker", "migrate")
TRACE_DIRECTORY = "/run/rag-trace-receipts"
TRACE_ENVIRONMENT = "RAG_TRACE_VERIFICATION_RECEIPT_DIR"
TRACE_TMPFS = TRACE_DIRECTORY + ":rw,noexec,nosuid,size=64m,mode=0700,uid=10001,gid=10001"


class ModeError(ValueError):
    """Fixed diagnostic code only: no config values in errors."""


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise ModeError(code)


def _path(value: str) -> Path:
    p = Path(value)
    _require(p.is_absolute() and p == p.resolve(), "path_not_canonical")
    return p


def _apart(first: Path, second: Path) -> bool:
    return first != second and first not in second.parents and second not in first.parents


def source(compose: Path) -> dict[str, Any]:
    """Read the public source Compose, never a deployed config or env file."""
    data = yaml.safe_load(compose.read_text(encoding="utf-8"))
    _require(isinstance(data, dict), "source_invalid")
    _require(set(data.get("volumes", {})) == VOLUME_KEYS, "source_volume_set_changed")
    _require(all(v == {"name": k.replace("rag-", "rag-assistant-", 1)}
                 for k, v in data["volumes"].items()), "source_volume_mapping_changed")
    _require(data.get("name") == "rag-assistant", "source_project_changed")
    return data


def make_contract(compose: Path, fixture_root: str, university_root: str,
                  merged_compose: str, release_env: str, semantic_tokenizer: str | None = None) -> dict[str, Any]:
    base = source(compose)
    fixture, university = _path(fixture_root), _path(university_root)
    _require(_apart(fixture, university), "mode_roots_overlap")
    merged, release = _path(merged_compose), _path(release_env)
    _require(university in merged.parents and merged.suffix in {".yml", ".yaml"},
             "merged_compose_not_mode_owned")
    _require(release.name == "release.env" and release.parent.name == "production" and
             release.parent.parent.name == "infrastructure" and
             re.fullmatch(r"[0-9a-f]{40}", release.parent.parent.parent.name) is not None,
             "release_env_not_pinned_release")
    for root in (fixture, university):
        for name in ("config", "secrets", "backups", "evaluation", "receipts"):
            _path(str(root / name))
    tokenizer_mounts = [item for spec in base["services"].values()
                        for item in spec.get("volumes", []) if isinstance(item, dict)]
    for item in tokenizer_mounts:
        _tokenizer_mount(item)
    _require(not tokenizer_mounts or isinstance(semantic_tokenizer, str) and bool(semantic_tokenizer),
             "semantic_tokenizer_required")
    if semantic_tokenizer is not None:
        _path(semantic_tokenizer)
    volumes = {k: k.replace("rag-", "rag-university-local-", 1)
               for k in sorted(base["volumes"])}
    return {
        "schema": "rag-local-mode/1", "mode": "university", "project": base["name"],
        "source_sha256": hashlib.sha256(compose.read_bytes()).hexdigest(),
        **({"semantic_tokenizer": semantic_tokenizer} if semantic_tokenizer is not None else {}),
        "fixture_root": str(fixture), "university_root": str(university),
        "volumes": volumes, "sync_enabled": False,
        "host_paths": {name: str(university / name) for name in
                       ("config", "secrets", "backups", "evaluation", "receipts")},
        "backup_variables": {
            "RAG_ROOT": str(university), "RAG_BACKUP_DIR": str(university / "backups"),
            "RAG_ENV_FILE": str(university / "config/.env.production"),
            "RAG_COMPOSE_FILE": str(merged), "RAG_RELEASE_ENV": str(release),
            "RAG_COMPOSE_PROJECT": base["name"],
            "RAG_ORIGINALS_VOLUME": volumes["rag-library-originals"],
            "RAG_LMS_REPORTS_VOLUME": volumes["rag-lms-sync-reports"],
        },
    }


def _contract(compose: Path, contract: dict[str, Any]) -> dict[str, Any]:
    expected = make_contract(compose, contract["fixture_root"], contract["university_root"],
                             contract["backup_variables"]["RAG_COMPOSE_FILE"],
                             contract["backup_variables"]["RAG_RELEASE_ENV"], contract.get("semantic_tokenizer"))
    _require(contract == expected, "contract_mismatch")
    return source(compose)


class _ReplaceList(list):
    """Compose !override prevents appending fixture env references."""


class _Dumper(yaml.SafeDumper):
    pass


_Dumper.add_representer(_ReplaceList, lambda d, v: d.represent_sequence("!override", v))


def _env_files(spec: dict[str, Any], secret_root: str) -> list[dict[str, Any]]:
    return [{"path": secret_root + "/" + item["path"].rsplit("/", 1)[1],
             "required": item.get("required", True)} for item in spec.get("env_file", [])]


def _normalized_env_files(items: Any) -> list[dict[str, Any]]:
    """Compose omits required:true; accept only this documented default shape."""
    _require(isinstance(items, list), "env_file_shape_invalid")
    result = []
    for item in items:
        _require(isinstance(item, dict) and set(item) <= {"path", "required"} and
                 isinstance(item.get("path"), str) and
                 type(item.get("required", True)) is bool, "env_file_shape_invalid")
        result.append({"path": item["path"], "required": item.get("required", True)})
    return result


def override_text(compose: Path, contract: dict[str, Any]) -> str:
    base = _contract(compose, contract)
    secret_root = contract["host_paths"]["secrets"]
    services: dict[str, Any] = {}
    for name, spec in base["services"].items():
        patch: dict[str, Any] = {}
        if "env_file" in spec:
            patch["env_file"] = _ReplaceList(_env_files(spec, secret_root))
        if name in SYNC_SERVICES:
            patch["environment"] = {"RAVEN_LMS_SYNC_ENABLED": "false"}
        if name == "keys-init":
            patch["volumes"] = _ReplaceList([
                "rag-app-secrets:/out/app", "rag-api-tls:/out/api-tls",
                "rag-gateway-secrets:/out/gateway",
                {"type": "bind", "source": secret_root + "/optional",
                 "target": "/source/optional", "read_only": True},
            ])
        if patch:
            services[name] = patch
    result = {"services": services,
              "volumes": {k: {"name": v} for k, v in contract["volumes"].items()},
              "secrets": {k: {"file": secret_root + "/files/" + v["file"].rsplit("/", 1)[1]}
                          for k, v in base["secrets"].items()}}
    return yaml.dump(result, Dumper=_Dumper, sort_keys=True)


def detect(compose: Path, effective: dict[str, Any]) -> str:
    base = source(compose)
    mapping = {k: v.get("name") for k, v in effective.get("volumes", {}).items()}
    fixture = {k: v["name"] for k, v in base["volumes"].items()}
    university = {k: k.replace("rag-", "rag-university-local-", 1) for k in fixture}
    if mapping == fixture:
        return "fixture"
    if mapping == university:
        return "university"
    return "mixed_or_unknown"


def _tokenizer_mount(item: dict[str, Any]) -> None:
    _require(item == {
        "type": "bind",
        "source": "${RAG_BGE_TOKENIZER_FILE:?absolute versioned public tokenizer file required}",
        "target": "/run/rag-public/bge-m3-tokenizer.json",
        "read_only": True,
        "bind": {"create_host_path": False},
    }, "source_long_mount_not_approved")


def _mounts(spec: dict[str, Any], secret_root: str,
            semantic_tokenizer: str | None = None) -> dict[str, tuple[str, str, bool]]:
    expected = {}
    for item in spec.get("volumes", []):
        if isinstance(item, dict):
            _tokenizer_mount(item)
            _require(isinstance(semantic_tokenizer, str) and bool(semantic_tokenizer),
                     "semantic_tokenizer_required")
            _path(semantic_tokenizer)
            expected[item["target"]] = ("bind", semantic_tokenizer, True)
            continue
        parts = item.rsplit(":", 2)
        if parts[-1] in {"ro", "rw"}:
            raw, target, mode = parts
        else:
            raw, target = item.rsplit(":", 1)
            mode = "rw"
        kind = "volume" if raw in VOLUME_KEYS else "bind"
        expected[target] = (kind, raw if kind == "volume" else secret_root + "/optional", mode == "ro")
    return expected


def _trace_contract(name: str, base: dict[str, Any], current: dict[str, Any]) -> bool:
    keys = set(base.get("environment", {}))
    trace = name == "dispatcher" and TRACE_ENVIRONMENT in current.get("environment", {})
    if trace:
        keys.add(TRACE_ENVIRONMENT)
        _require(current["environment"][TRACE_ENVIRONMENT] == TRACE_DIRECTORY,
                 "trace_receipt_directory_mismatch")
    _require(set(current.get("environment", {})) == keys, "unexpected_environment_keys")
    wanted_tmpfs = list(base.get("tmpfs", [])) + ([TRACE_TMPFS] if trace else [])
    _require(current.get("tmpfs", []) == wanted_tmpfs, "tmpfs_contract_mismatch")
    return trace


def _environment_text(value: Any) -> str:
    _require(type(value) in (str, int, float, bool), "environment_value_invalid")
    return str(value).lower() if type(value) is bool else str(value)


def _check_static(compose: Path, contract: dict[str, Any], effective: dict[str, Any],
                  fixture: dict[str, Any], backup: dict[str, Any]) -> dict[str, Any]:
    base = _contract(compose, contract)
    _require(detect(compose, fixture) == "fixture", "fixture_volume_mapping_invalid")
    _require(detect(compose, effective) == "university", "university_volume_mapping_invalid")
    _require(effective.get("name") == fixture.get("name") == contract["project"], "project_changed")
    _require(set(effective.get("services", {})) == set(base["services"]), "service_set_changed")
    _require(set(fixture.get("services", {})) == set(base["services"]), "fixture_service_set_invalid")
    _require(effective.get("networks") == fixture.get("networks"), "network_topology_changed")
    _require(not effective.get("configs"), "extra_config_mounts_forbidden")
    for name, spec in base["services"].items():
        current, old = effective["services"][name], fixture["services"][name]
        _require(not any(current.get(key) for key in ("configs", "devices", "volumes_from")),
                 "extra_mounts_forbidden")
        _require(current.get("network_mode") == old.get("network_mode"), "service_network_mode_changed")
        _require(current.get("ports", []) == old.get("ports", []), "published_ports_changed")
        _require(current.get("networks", {}) == old.get("networks", {}), "service_networks_changed")
        _trace_contract(name, spec, current)
        _trace_contract(name, spec, old)
        for key, value in spec.get("environment", {}).items():
            literal = _environment_text(value)
            if "$" in literal:
                continue  # Operator-selected site/authority values are outside this guard.
            wanted = "false" if name in SYNC_SERVICES and key == "RAVEN_LMS_SYNC_ENABLED" else literal
            _require(_environment_text(current["environment"][key]) == wanted and
                     _environment_text(old["environment"][key]) == literal,
                     "literal_environment_changed")
        if name in SYNC_SERVICES:
            _require(current["environment"].get("RAVEN_LMS_SYNC_ENABLED") == "false", "sync_not_disabled")
        wanted_env = _env_files(spec, contract["host_paths"]["secrets"])
        for item in wanted_env + _env_files(spec, contract["fixture_root"] + "/secrets"):
            _path(item["path"])
        _require(_normalized_env_files(current.get("env_file", [])) == wanted_env, "env_file_reference_mismatch")
        _require(_normalized_env_files(old.get("env_file", [])) == _env_files(spec, contract["fixture_root"] + "/secrets"),
                 "fixture_env_file_reference_mismatch")
        expected = _mounts(spec, contract["host_paths"]["secrets"], contract.get("semantic_tokenizer"))
        mounts = current.get("volumes", [])
        _require(len(mounts) == len(expected), "mount_count_mismatch")
        seen = set()
        for mount in mounts:
            target = mount.get("target")
            _require(target in expected and target not in seen, "mount_target_mismatch")
            seen.add(target)
            kind, origin, readonly = expected[target]
            if target == "/run/rag-public/bge-m3-tokenizer.json":
                _require(mount.get("bind") == {"create_host_path": False}, "mount_source_mismatch")
            _require((mount.get("type"), mount.get("source"), mount.get("read_only", False)) ==
                     (kind, origin, readonly), "mount_source_mismatch")
    _require(set(effective.get("secrets", {})) == set(base["secrets"]), "secret_reference_set_changed")
    for name, spec in base["secrets"].items():
        wanted = contract["host_paths"]["secrets"] + "/files/" + spec["file"].rsplit("/", 1)[1]
        _path(wanted)
        _path(contract["fixture_root"] + "/secrets/files/" + spec["file"].rsplit("/", 1)[1])
        _require(effective["secrets"][name] == {"name": contract["project"] + "_" + name, "file": wanted},
                 "secret_file_reference_mismatch")
        _require(fixture.get("secrets", {}).get(name, {}).get("file") ==
                 contract["fixture_root"] + "/secrets/files/" + spec["file"].rsplit("/", 1)[1],
                 "fixture_secret_file_reference_mismatch")
    optional = fixture["services"]["keys-init"].get("volumes", [])
    _require(any(m.get("type") == "bind" and m.get("target") == "/source/optional" and
                 m.get("source") == contract["fixture_root"] + "/secrets/optional"
                 for m in optional), "fixture_bind_reference_mismatch")
    for item in effective["volumes"].values():
        _require(set(item) <= {"name", "labels"}, "volume_driver_or_external_forbidden")
    _require(backup == contract["backup_variables"], "backup_variables_mismatch")
    return base


def _runtime_mounts(base: dict[str, Any], contract: dict[str, Any], container: dict[str, Any],
                    trace_enabled: bool, fixture_trace_enabled: bool) -> bool | None:
    service = container["labels"]["com.docker.compose.service"]
    mounts = container.get("mounts")
    _require(isinstance(mounts, list), "runtime_mounts_missing")
    fixture_names = {v["name"] for v in base["volumes"].values()}
    university_names = set(contract["volumes"].values())
    names = {m.get("Name") for m in mounts if m.get("Type") == "volume"}
    _require(names <= fixture_names | university_names, "runtime_unknown_volume")
    _require(not (names & fixture_names and names & university_names), "runtime_mixed_mounts")
    university = bool(names & university_names)
    root = contract["university_root"] if university else contract["fixture_root"]
    mapping = contract["volumes"] if university else {k: v["name"] for k, v in base["volumes"].items()}
    expected = _mounts(base["services"][service], root + "/secrets", contract.get("semantic_tokenizer"))
    if university:
        _require(container["labels"].get("com.docker.compose.project.config_files") ==
                 contract["backup_variables"]["RAG_COMPOSE_FILE"], "runtime_compose_pointer_mismatch")
    # Mounts may omit tmpfs. When present it proves target/type/RW only.
    # Options are bound to the captured effective config through invocation evidence.
    trace_mounts = [m for m in mounts if m.get("Type") == "tmpfs"]
    tracing = service == "dispatcher" and (trace_enabled if university else fixture_trace_enabled)
    targets = {entry.partition(":")[0] for entry in base["services"][service].get("tmpfs", [])}
    if tracing:
        targets.add(TRACE_DIRECTORY)
    observed = set()
    for trace_mount in trace_mounts:
        destination = trace_mount.get("Destination")
        _require(destination in targets and destination not in observed and trace_mount.get("RW") is True
                 and trace_mount.get("Source", "") == "" and trace_mount.get("Name", "") == "",
                 "runtime_tmpfs_mismatch")
        observed.add(destination)
    mounts = [m for m in mounts if m.get("Type") != "tmpfs"]
    for key in base["services"][service].get("secrets", []):
        expected["/run/secrets/" + key] = ("bind", root + "/secrets/files/" +
                                         base["secrets"][key]["file"].rsplit("/", 1)[1], True)
    _require(len(mounts) == len(expected), "runtime_mount_count_mismatch")
    seen = set()
    for mount in mounts:
        target = mount.get("Destination")
        _require(target in expected and target not in seen, "runtime_mount_target_mismatch")
        seen.add(target)
        kind, origin, readonly = expected[target]
        value = mount.get("Name") if kind == "volume" else mount.get("Source")
        wanted = mapping[origin] if kind == "volume" else origin
        _require(type(mount.get("RW")) is bool and
                 (mount.get("Type"), value, mount["RW"]) == (kind, wanted, not readonly),
                 "runtime_mount_source_mismatch")
    return TRACE_DIRECTORY in observed if tracing and university else None


def _check_invocation(contract: dict[str, Any], effective: dict[str, Any],
                      invocation: dict[str, Any]) -> None:
    """Require operator-captured evidence; JSON alone cannot prove its env pointers."""
    values = contract["backup_variables"]
    expected = ["compose", "-p", values["RAG_COMPOSE_PROJECT"], "--project-directory",
                str(Path(values["RAG_COMPOSE_FILE"]).parent), "--env-file", values["RAG_ENV_FILE"],
                "--env-file", values["RAG_RELEASE_ENV"], "-f", values["RAG_COMPOSE_FILE"],
                "--profile", "*", "config", "--no-env-resolution", "--format", "json"]
    digest = hashlib.sha256(json.dumps(effective, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    _require(invocation == {"schema": "rag-local-mode-invocation/1", "argv": expected,
                            "exit_code": 0, "effective_sha256": digest,
                            "producer": "authorized-operator"}, "invocation_evidence_mismatch")


def check(compose: Path, contract: dict[str, Any], effective: dict[str, Any],
          fixture: dict[str, Any], backup: dict[str, Any], invocation: dict[str, Any],
          runtime: dict[str, Any] | None = None) -> dict[str, Any]:
    base = _check_static(compose, contract, effective, fixture, backup)
    _check_invocation(contract, effective, invocation)
    trace_enabled = TRACE_ENVIRONMENT in effective["services"]["dispatcher"].get("environment", {})
    fixture_trace_enabled = TRACE_ENVIRONMENT in fixture["services"]["dispatcher"].get("environment", {})
    result = {"mode": "university", "static_ready": True, "runtime_ready": False,
              "service_health_verified": False, "volume_count": len(VOLUME_KEYS),
              "sync_enabled": False, "runtime_reason": "snapshot_not_supplied",
              "readiness_scope": "stopped_project_isolation_boundary",
              "trace_receipts_enabled": trace_enabled, "trace_receipts_configured": trace_enabled,
              "runtime_trace_mount_verified": False,
              "runtime_trace_mount_evidence": "unknown" if trace_enabled else "not_configured",
              "langsmith_ready": False, "invocation_evidence_verified": True}
    if runtime is None:
        return result
    _require(runtime.get("schema") == "rag-local-mode-runtime/1" and
             runtime.get("complete_project_listing") is True and
             runtime.get("project") == contract["project"], "runtime_snapshot_incomplete")
    _require(isinstance(runtime.get("containers"), list), "runtime_snapshot_invalid")
    observed = datetime.fromisoformat(runtime.get("observed_at", ""))
    _require(observed.tzinfo is not None and
             0 <= (datetime.now(timezone.utc) - observed).total_seconds() <= 300,
             "runtime_snapshot_stale")
    blocked = False
    trace_observations = []
    for container in runtime["containers"]:
        labels, state = container.get("labels", {}), container.get("state", {})
        _require(labels.get("com.docker.compose.project") == contract["project"] and
                 labels.get("com.docker.compose.service") in base["services"], "runtime_labels_invalid")
        _require(type(state.get("Running")) is bool and state.get("Status") in
                 {"created", "running", "paused", "restarting", "removing", "exited", "dead"}, "runtime_state_invalid")
        trace_observed = _runtime_mounts(base, contract, container, trace_enabled, fixture_trace_enabled)
        if trace_observed is not None:
            trace_observations.append(trace_observed)
        if state["Running"] or state["Status"] not in {"exited", "created"}:
            blocked = True
    if trace_observations and all(trace_observations):
        result.update(runtime_trace_mount_verified=True, runtime_trace_mount_evidence="observed_mounts")
    if blocked:
        result["runtime_reason"] = "project_containers_not_stopped"
        return result
    result.update(runtime_ready=True, runtime_reason="complete_project_stopped")
    return result


def _json(path: str) -> dict[str, Any]:
    p = Path(path)
    _require(p.stat().st_size <= 4 * 1024 * 1024, "input_too_large")
    value = json.loads(p.read_text(encoding="utf-8"))
    _require(isinstance(value, dict), "input_not_object")
    return value


def _new_file(path: Path, data: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(data)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--fixture-root", required=True)
    prepare.add_argument("--university-root", required=True)
    prepare.add_argument("--merged-compose", required=True)
    prepare.add_argument("--release-env", required=True)
    prepare.add_argument("--semantic-tokenizer", help="Explicit canonical absolute public tokenizer path; required by semantic Compose")
    prepare.add_argument("--output-dir", required=True, type=Path)
    detection = sub.add_parser("detect")
    detection.add_argument("--effective-json", required=True)
    checks = sub.add_parser("check")
    for option in ("contract", "effective-json", "fixture-json", "backup-variables-json", "invocation-json"):
        checks.add_argument("--" + option, required=True)
    checks.add_argument("--runtime-json")
    args = parser.parse_args(argv)
    try:
        if args.action == "prepare":
            contract = make_contract(args.compose, args.fixture_root, args.university_root,
                                     args.merged_compose, args.release_env, args.semantic_tokenizer)
            overlay = override_text(args.compose, contract)
            args.output_dir.mkdir(mode=0o700, parents=False, exist_ok=False)
            _new_file(args.output_dir / "mode.json", json.dumps(contract, indent=2, sort_keys=True) + "\n")
            _new_file(args.output_dir / "university.override.yml", overlay)
            result = {"prepared": True, "static_ready": False, "runtime_ready": False}
        elif args.action == "detect":
            result = {"mode": detect(args.compose, _json(args.effective_json)), "runtime_ready": False}
        else:
            result = check(args.compose, _json(args.contract), _json(args.effective_json),
                           _json(args.fixture_json), _json(args.backup_variables_json),
                           _json(args.invocation_json),
                           _json(args.runtime_json) if args.runtime_json else None)
        print(json.dumps(result, sort_keys=True))
        return 0
    except ModeError as exc:
        print(str(exc), file=sys.stderr)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, yaml.YAMLError):
        print("invalid_input_or_output", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
