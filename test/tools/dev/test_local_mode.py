"""Local mode guards, using source Compose and synthetic metadata only."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import stat
import subprocess

import pytest
import yaml

from tools.dev import local_mode as mode


COMPOSE = Path(__file__).resolve().parents[3] / "infrastructure/production/compose.yml"
CANARY = "synthetic-secret-must-never-appear"


@pytest.fixture(autouse=True)
def no_processes(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("mode tool must not start processes")
    monkeypatch.setattr(subprocess, "Popen", forbidden)


def rendered(root, university, semantic_tokenizer):
    """Synthetic normalized config; this is not an actual Compose validation."""
    value = yaml.safe_load(COMPOSE.read_text())
    for spec in value["services"].values():
        for env in spec.get("env_file", []):
            env["path"] = str(root / "secrets" / env["path"].rsplit("/", 1)[1])
            if env.get("required") is True:
                del env["required"]  # Shape observed in actual Compose config output.
        if university and "RAVEN_LMS_SYNC_ENABLED" in spec.get("environment", {}):
            spec["environment"]["RAVEN_LMS_SYNC_ENABLED"] = "false"
        mounts = []
        for entry in spec.get("volumes", []):
            if isinstance(entry, dict):
                mount = deepcopy(entry)
                mount["source"] = semantic_tokenizer
                mounts.append(mount)
                continue
            if entry.endswith(":ro"):
                entry, readonly = entry[:-3], True
            else:
                readonly = False
            origin, target = entry.rsplit(":", 1)
            kind = "bind" if origin.startswith("${") else "volume"
            if kind == "bind":
                origin = str(root / "secrets/optional")
            mounts.append({"type": kind, "source": origin, "target": target, "read_only": readonly})
        if mounts:
            spec["volumes"] = mounts
    for key, spec in value["secrets"].items():
        spec["file"] = str(root / "secrets/files" / spec["file"].rsplit("/", 1)[1])
        spec["name"] = "rag-assistant_" + key
    if university:
        for key, spec in value["volumes"].items():
            spec["name"] = key.replace("rag-", "rag-university-local-", 1)
    return value


@pytest.fixture
def setup(tmp_path):
    root = tmp_path.resolve()
    contract = mode.make_contract(COMPOSE, str(root / "fixture"), str(root / "university"),
                                  str(root / "university/compose.merged.yml"),
                                  str(root / "fixture/releases" / ("a" * 40) / "infrastructure/production/release.env"),
                                  semantic_tokenizer=str(root / "public/tokenizer.json"))
    fixture = rendered(root / "fixture", False, contract["semantic_tokenizer"])
    university = rendered(root / "university", True, contract["semantic_tokenizer"])
    return contract, university, fixture


def invocation_for(contract, effective):
    values = contract["backup_variables"]
    return {"schema": "rag-local-mode-invocation/1", "producer": "authorized-operator", "exit_code": 0,
            "argv": ["compose", "-p", "rag-assistant", "--project-directory",
                     str(Path(values["RAG_COMPOSE_FILE"]).parent),
                     "--env-file", values["RAG_ENV_FILE"], "--env-file", values["RAG_RELEASE_ENV"],
                     "-f", values["RAG_COMPOSE_FILE"], "--profile", "*",
                     "config", "--no-env-resolution", "--format", "json"],
            "effective_sha256": hashlib.sha256(json.dumps(effective, sort_keys=True,
                                                          separators=(",", ":")).encode()).hexdigest()}


def validate(setup, runtime=None):
    contract, university, fixture = setup
    return mode.check(COMPOSE, contract, university, fixture, contract["backup_variables"],
                      invocation_for(contract, university), runtime)


def snapshot(setup, *, running=False, university=False, service="api"):
    contract, candidate, fixture = setup
    config = candidate if university else fixture
    container = {
        "labels": {"com.docker.compose.project": "rag-assistant", "com.docker.compose.service": service},
        "state": {"Running": running, "Status": "running" if running else "exited"},
        "mounts": [{"Type": "volume", "Name": config["volumes"][m["source"]]["name"],
                    "Destination": m["target"], "RW": not m.get("read_only", False)}
                   for m in config["services"][service]["volumes"]],
    }
    if university:
        container["labels"]["com.docker.compose.project.config_files"] = contract["backup_variables"]["RAG_COMPOSE_FILE"]
    return {"schema": "rag-local-mode-runtime/1", "project": "rag-assistant",
            "complete_project_listing": True, "observed_at": datetime.now(timezone.utc).isoformat(),
            "containers": [container]}


def test_static_isolation_does_not_claim_runtime_readiness(setup):
    result = validate(setup)
    assert result["static_ready"] is True
    assert result["runtime_ready"] is False
    assert result["service_health_verified"] is False
    assert result["volume_count"] == 11


def test_detect_distinguishes_fixture_university_and_mixed(setup):
    _, uni, fixture = setup
    assert mode.detect(COMPOSE, fixture) == "fixture"
    assert mode.detect(COMPOSE, uni) == "university"
    uni["volumes"]["rag-api-tls"] = fixture["volumes"]["rag-api-tls"]
    assert mode.detect(COMPOSE, uni) == "mixed_or_unknown"
    with pytest.raises(mode.ModeError, match="university_volume_mapping_invalid"):
        validate(setup)


@pytest.mark.parametrize("service", mode.SYNC_SERVICES)
def test_every_sync_capable_service_is_closed(setup, service):
    setup[1]["services"][service]["environment"]["RAVEN_LMS_SYNC_ENABLED"] = "true"
    with pytest.raises(mode.ModeError, match="sync_not_disabled"):
        validate(setup)


@pytest.mark.parametrize("mutation,code", [
    (lambda c: c["services"]["api"]["env_file"].append({"path": "/fixture/app.env"}), "env_file_reference"),
    (lambda c: c["services"]["api"]["environment"].update(DATABASE_URL=CANARY), "unexpected_environment"),
    (lambda c: c["services"]["keys-init"]["volumes"][-1].update(source="/fixture/optional"), "mount_source"),
    (lambda c: c["services"]["api"]["volumes"][0].update(source="rag-api-tls"), "mount_source"),
    (lambda c: c["services"]["api"].update(ports=[]), "published_ports"),
    (lambda c: c["networks"]["backend"].update(name="new-network"), "network_topology"),
    (lambda c: c["secrets"]["api_keyring"].update(file="/fixture/api-runtime.json"), "secret_file"),
    (lambda c: c["volumes"]["rag-mariadb-data"].update(driver_opts={"device": "/fixture"}), "volume_driver"),
    (lambda c: c["services"]["api"].update(volumes_from=["fixture-container"]), "extra_mounts"),
    (lambda c: c.update(configs={"unexpected": {"file": "/fixture/data"}}), "extra_config_mounts"),
])
def test_cross_mode_or_topology_changes_fail_closed(setup, mutation, code):
    mutation(setup[1])
    with pytest.raises(mode.ModeError, match=code):
        validate(setup)


def test_fixture_cannot_point_at_university_secret_files(setup):
    setup[2]["services"]["api"]["env_file"] = deepcopy(setup[1]["services"]["api"]["env_file"])
    with pytest.raises(mode.ModeError, match="fixture_env_file"):
        validate(setup)


@pytest.mark.parametrize("side", [1, 2])
@pytest.mark.parametrize("key,value", [
    ("RAVEN_LIBRARY_QDRANT_URL", "http://fixture-qdrant:6333"),
    ("RAVEN_CHAT_REDIS_URL", "redis://fixture-redis:6379/2"),
    ("RAVEN_LIBRARY_ORIGINAL_ROOT", "/fixture/originals"),
])
def test_literal_environment_cannot_cross_modes_even_with_matching_invocation_hash(setup, side, key, value):
    setup[side]["services"]["api"]["environment"][key] = value
    contract, uni, fixture = setup
    # Recomputed evidence accurately binds the changed JSON; the source literal guard must reject it.
    evidence = invocation_for(contract, uni)
    with pytest.raises(mode.ModeError, match="literal_environment_changed"):
        mode.check(COMPOSE, contract, uni, fixture, contract["backup_variables"], evidence)


def test_interpolated_operator_values_are_not_frozen_by_literal_guard(setup):
    environment = mode.source(COMPOSE)["services"]["api"]["environment"]
    key = next(k for k, v in environment.items() if "$" in str(v) and k != "RAVEN_LMS_SYNC_ENABLED")
    for config in setup[1:]:
        config["services"]["api"]["environment"][key] = "synthetic-operator-selection"
    assert validate(setup)["static_ready"] is True


def test_literal_environment_uses_compose_string_semantics(setup):
    for config in setup[1:]:
        config["services"]["qdrant"]["environment"]["QDRANT__TELEMETRY_DISABLED"] = True
    assert validate(setup)["static_ready"] is True


@pytest.mark.parametrize("key", ["RAG_ORIGINALS_VOLUME", "RAG_LMS_REPORTS_VOLUME", "RAG_BACKUP_DIR",
                                 "RAG_COMPOSE_FILE", "RAG_RELEASE_ENV"])
def test_backup_cannot_fall_back_to_fixture_defaults(setup, key):
    contract, uni, fixture = setup
    backup = dict(contract["backup_variables"], **{key: "fixture-default"})
    with pytest.raises(mode.ModeError, match="backup_variables_mismatch"):
        mode.check(COMPOSE, contract, uni, fixture, backup, invocation_for(contract, uni))


@pytest.mark.parametrize("mutation", [
    lambda r: r.update(exit_code=1),
    lambda r: r.update(effective_sha256="0" * 64),
    lambda r: r["argv"].__setitem__(10, "/fixture/base-compose.yml"),
    lambda r: r["argv"].__setitem__(8, "/fixture/other-release.env"),
    lambda r: r["argv"].remove("--no-env-resolution"),
    lambda r: r["argv"].remove("--profile"),
    lambda r: r["argv"].__setitem__(12, "restore"),
])
def test_invocation_must_bind_actual_compose_and_ordered_env_files(setup, mutation):
    contract, uni, fixture = setup
    evidence = invocation_for(contract, uni)
    mutation(evidence)
    with pytest.raises(mode.ModeError, match="invocation_evidence_mismatch"):
        mode.check(COMPOSE, contract, uni, fixture, contract["backup_variables"], evidence)


def test_missing_invocation_or_backup_pointer_is_rejected(setup):
    contract, uni, fixture = setup
    with pytest.raises(mode.ModeError, match="invocation_evidence_mismatch"):
        mode.check(COMPOSE, contract, uni, fixture, contract["backup_variables"], {})
    backup = dict(contract["backup_variables"])
    del backup["RAG_RELEASE_ENV"]
    with pytest.raises(mode.ModeError, match="backup_variables_mismatch"):
        mode.check(COMPOSE, contract, uni, fixture, backup, invocation_for(contract, uni))


def trace_enabled(setup):
    spec = setup[1]["services"]["dispatcher"]
    spec["environment"]["RAG_TRACE_VERIFICATION_RECEIPT_DIR"] = "/run/rag-trace-receipts"
    spec["tmpfs"].append("/run/rag-trace-receipts:rw,noexec,nosuid,size=64m,mode=0700,uid=10001,gid=10001")


def test_trace_pair_is_supported_without_a_general_env_or_tmpfs_allowance(setup):
    assert validate(setup)["trace_receipts_enabled"] is False
    trace_enabled(setup)
    result = validate(setup)
    assert result["trace_receipts_enabled"] is True
    assert result["runtime_ready"] is False
    assert result["readiness_scope"] == "stopped_project_isolation_boundary"


@pytest.mark.parametrize("mutation,code", [
    (lambda s: s["tmpfs"].pop(), "tmpfs_contract_mismatch"),
    (lambda s: s["environment"].pop("RAG_TRACE_VERIFICATION_RECEIPT_DIR"), "tmpfs_contract_mismatch"),
    (lambda s: s["environment"].update(RAG_TRACE_VERIFICATION_RECEIPT_DIR="/wrong"), "trace_receipt_directory"),
    (lambda s: s["tmpfs"].__setitem__(-1, "/run/rag-trace-receipts:rw,size=128m"), "tmpfs_contract_mismatch"),
    (lambda s: s["tmpfs"].append("/another:rw,size=64m"), "tmpfs_contract_mismatch"),
])
def test_trace_contract_rejects_missing_pair_or_changed_options(setup, mutation, code):
    trace_enabled(setup)
    mutation(setup[1]["services"]["dispatcher"])
    with pytest.raises(mode.ModeError, match=code):
        validate(setup)


def test_trace_environment_is_not_allowed_on_api(setup):
    setup[1]["services"]["api"]["environment"]["RAG_TRACE_VERIFICATION_RECEIPT_DIR"] = "/run/rag-trace-receipts"
    with pytest.raises(mode.ModeError, match="unexpected_environment_keys"):
        validate(setup)


def test_runtime_trace_mount_metadata_is_checked_and_not_health(setup):
    trace_enabled(setup)
    runtime = snapshot(setup, university=True, service="dispatcher")
    container = runtime["containers"][0]
    # Retain all three real dispatcher volumes, including originals, plus trace tmpfs.
    container["mounts"].append(
        {"Type": "tmpfs", "Destination": "/run/rag-trace-receipts", "RW": True, "Source": ""})
    assert validate(setup, runtime)["runtime_ready"] is True
    assert validate(setup, runtime)["service_health_verified"] is False
    assert validate(setup, runtime)["runtime_trace_mount_verified"] is True
    assert validate(setup, runtime)["langsmith_ready"] is False
    container["mounts"][-1]["RW"] = False
    with pytest.raises(mode.ModeError, match="runtime_tmpfs_mismatch"):
        validate(setup, runtime)
    container["mounts"].pop()
    result = validate(setup, runtime)
    assert result["runtime_ready"] is True
    assert result["trace_receipts_configured"] is True
    assert result["runtime_trace_mount_verified"] is False
    assert result["runtime_trace_mount_evidence"] == "unknown"
    assert result["langsmith_ready"] is False


def test_all_profiles_only_bind_config_evidence_not_backup_variables(setup):
    contract, uni, _ = setup
    assert len(uni["services"]) == 14
    assert uni["services"]["retirement"]["profiles"] == ["retirement"]
    assert uni["services"]["retirement"]["read_only"] is True
    assert len(uni["volumes"]) == 11
    assert invocation_for(contract, uni)["argv"][11:14] == ["--profile", "*", "config"]
    assert not any("profile" in key.lower() for key in contract["backup_variables"])
    for service in ("keys-init", "originals-init", "migrate", "retirement"):
        changed = deepcopy(setup)
        del changed[1]["services"][service]
        with pytest.raises(mode.ModeError, match="service_set_changed"):
            validate(changed)


def test_required_true_default_and_explicit_false_preserve_reference_semantics(setup):
    for config in setup[1:]:
        entries = [entry for service in config["services"].values() for entry in service.get("env_file", [])]
        assert any("required" not in entry for entry in entries)
        assert any(entry.get("required") is False for entry in entries)
        for entry in entries:
            entry.setdefault("required", True)
    assert validate(setup)["static_ready"] is True
    optional = next(entry for service in setup[1]["services"].values()
                    for entry in service.get("env_file", []) if entry.get("required") is False)
    del optional["required"]
    with pytest.raises(mode.ModeError, match="env_file_reference_mismatch"):
        validate(setup)


@pytest.mark.parametrize("invalid", [None, "app.env", [{"path": "/safe", "required": "true"}],
                                     [{"path": "/safe", "required": 1}], [{"path": 1}],
                                     [{"path": "/safe", "format": "raw"}], ["/safe"]])
@pytest.mark.parametrize("side", [1, 2])
def test_env_file_normalization_rejects_unknown_keys_and_types(setup, invalid, side):
    setup[side]["services"]["api"]["env_file"] = invalid
    with pytest.raises(mode.ModeError, match="env_file_shape_invalid"):
        validate(setup)


@pytest.mark.parametrize("mutation", [
    lambda m: m.update(Type="bind"),
    lambda m: m.update(Destination="/wrong"),
    lambda m: m.update(RW=False),
])
def test_observed_trace_mount_still_requires_exact_type_target_and_rw(setup, mutation):
    trace_enabled(setup)
    runtime = snapshot(setup, university=True, service="dispatcher")
    container = runtime["containers"][0]
    mount = {"Type": "tmpfs", "Destination": mode.TRACE_DIRECTORY, "RW": True}
    mutation(mount)
    container["mounts"].append(mount)
    with pytest.raises(mode.ModeError, match="runtime_(?:tmpfs|mount_count)_mismatch"):
        validate(setup, runtime)


def test_runtime_university_mounts_need_same_merged_compose_pointer(setup):
    runtime = snapshot(setup, university=True)
    runtime["containers"][0]["labels"]["com.docker.compose.project.config_files"] = "/fixture/base.yml"
    with pytest.raises(mode.ModeError, match="runtime_compose_pointer_mismatch"):
        validate(setup, runtime)


def test_runtime_readiness_requires_complete_fresh_stopped_project(setup):
    assert validate(setup, snapshot(setup))["runtime_ready"] is True
    assert validate(setup, snapshot(setup, running=True))["runtime_ready"] is False
    assert validate(setup, snapshot(setup, running=True, university=True))["runtime_ready"] is False
    incomplete = snapshot(setup)
    incomplete["complete_project_listing"] = False
    with pytest.raises(mode.ModeError, match="snapshot_incomplete"):
        validate(setup, incomplete)
    stale = snapshot(setup)
    stale["observed_at"] = (datetime.now(timezone.utc) - timedelta(minutes=6)).isoformat()
    with pytest.raises(mode.ModeError, match="snapshot_stale"):
        validate(setup, stale)


def test_runtime_rejects_crossed_volume_and_host_mounts(setup):
    mixed = snapshot(setup)
    mixed["containers"][0]["mounts"][0]["Name"] = "rag-university-local-app-secrets"
    with pytest.raises(mode.ModeError, match="runtime_mixed_mounts"):
        validate(setup, mixed)
    wrong = snapshot(setup)
    wrong["containers"][0]["mounts"][0] = {"Type": "bind", "Source": "/fixture/secrets",
                                           "Destination": "/run/rag-secrets", "RW": False}
    with pytest.raises(mode.ModeError, match="runtime_mount_source"):
        validate(setup, wrong)


def test_prepare_is_deterministic_new_only_and_does_not_touch_secret_paths(setup, tmp_path, capsys):
    contract, _, _ = setup
    out = tmp_path / "new-artifacts"
    argv = ["--compose", str(COMPOSE), "prepare", "--fixture-root", contract["fixture_root"],
            "--university-root", contract["university_root"], "--output-dir", str(out),
            "--merged-compose", contract["backup_variables"]["RAG_COMPOSE_FILE"],
            "--release-env", contract["backup_variables"]["RAG_RELEASE_ENV"],
            "--semantic-tokenizer", contract["semantic_tokenizer"]]
    assert mode.main(argv) == 0
    assert not Path(contract["university_root"]).exists()
    assert stat.S_IMODE(out.stat().st_mode) == 0o700
    assert stat.S_IMODE((out / "mode.json").stat().st_mode) == 0o600
    overlay = (out / "university.override.yml").read_text()
    assert overlay == mode.override_text(COMPOSE, contract)
    assert "!override" in overlay  # Replaces references, never merges fixture app.env.
    assert not re.search(r"^\s*(?:networks|ports|ipam):", overlay, re.MULTILINE)
    before = {p.name: p.read_bytes() for p in out.iterdir()}
    assert mode.main(argv) == 2
    assert before == {p.name: p.read_bytes() for p in out.iterdir()}
    assert CANARY not in capsys.readouterr().out


def test_overlapping_or_symlinked_mode_roots_are_rejected(tmp_path):
    root = tmp_path.resolve()
    merged = str(root / "another/compose.yml")
    release = str(root / "releases" / ("a" * 40) / "infrastructure/production/release.env")
    with pytest.raises(mode.ModeError, match="mode_roots_overlap"):
        mode.make_contract(COMPOSE, str(root), str(root / "nested"), merged, release)
    (root / "alias").symlink_to(root, target_is_directory=True)
    with pytest.raises(mode.ModeError, match="path_not_canonical"):
        mode.make_contract(COMPOSE, str(root / "alias"), str(root / "another"), merged, release)


def test_unsafe_compose_and_unpinned_release_pointers_are_rejected(setup):
    contract = setup[0]
    with pytest.raises(mode.ModeError, match="merged_compose_not_mode_owned"):
        mode.make_contract(COMPOSE, contract["fixture_root"], contract["university_root"],
                           str(COMPOSE), contract["backup_variables"]["RAG_RELEASE_ENV"])
    with pytest.raises(mode.ModeError, match="release_env_not_pinned_release"):
        mode.make_contract(COMPOSE, contract["fixture_root"], contract["university_root"],
                           contract["backup_variables"]["RAG_COMPOSE_FILE"],
                           contract["fixture_root"] + "/current/release.env")


def test_nested_secret_symlink_cannot_alias_fixture_files(setup):
    contract, _, _ = setup
    secrets = Path(contract["university_root"]) / "secrets"
    secrets.mkdir(parents=True)
    fixture = Path(contract["fixture_root"])
    fixture.mkdir()
    (secrets / "app.env").symlink_to(fixture / "app.env")
    with pytest.raises(mode.ModeError, match="path_not_canonical"):
        validate(setup)


def test_cli_rejection_never_echoes_materialized_secrets(setup, tmp_path, capsys):
    contract, uni, fixture = setup
    uni["services"]["api"]["environment"]["DATABASE_URL"] = CANARY
    inputs = {"contract": contract, "effective-json": uni, "fixture-json": fixture,
              "backup-variables-json": contract["backup_variables"], "invocation-json": invocation_for(contract, uni)}
    argv = ["--compose", str(COMPOSE), "check"]
    for key, value in inputs.items():
        path = tmp_path / (key + ".json")
        path.write_text(json.dumps(value))
        argv += ["--" + key, str(path)]
    assert mode.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.err == "unexpected_environment_keys\n"
    assert CANARY not in captured.out + captured.err


@pytest.mark.parametrize("change", [{"source": "/wrong.json"}, {"read_only": False}, {"target": "/wrong"}, {"bind": {"create_host_path": True}}])
def test_tokenizer_actual_mount_must_match_explicit_contract(setup, change):
    mount = setup[1]["services"]["library-worker"]["volumes"][0]
    mount.update(change)
    with pytest.raises(mode.ModeError, match="mount_(?:source|target)_mismatch"):
        validate(setup)


def test_semantic_contract_requires_explicit_canonical_path_and_preserves_legacy(tmp_path):
    root = tmp_path.resolve()
    args = (COMPOSE, str(root/"fixture"), str(root/"university"), str(root/"university/merged.yml"), str(root/"releases"/("a"*40)/"infrastructure/production/release.env"))
    with pytest.raises(mode.ModeError, match="semantic_tokenizer_required"):
        mode.make_contract(*args)
    with pytest.raises(mode.ModeError, match="path_not_canonical"):
        mode.make_contract(*args, semantic_tokenizer="relative.json")
    data = yaml.safe_load(COMPOSE.read_text())
    data["services"]["library-worker"]["volumes"] = [m for m in data["services"]["library-worker"]["volumes"] if isinstance(m,str)]
    old = root/"legacy.yml"; old.write_text(yaml.safe_dump(data))
    legacy = mode.make_contract(old, *args[1:])
    assert "semantic_tokenizer" not in legacy


@pytest.mark.parametrize("key,value", [("read_only",False),("bind",{"create_host_path":True}),("source","/unapproved.json"),("target","/unapproved")])
def test_source_long_form_only_reviewed_tokenizer_is_allowed(tmp_path,key,value):
    data=yaml.safe_load(COMPOSE.read_text())
    data["services"]["library-worker"]["volumes"][0][key]=value
    source=tmp_path/"changed.yml";source.write_text(yaml.safe_dump(data))
    root=tmp_path.resolve()
    with pytest.raises(mode.ModeError,match="source_long_mount_not_approved"):
        mode.make_contract(source,str(root/"fixture"),str(root/"university"),str(root/"university/merged.yml"),str(root/"releases"/("a"*40)/"infrastructure/production/release.env"),semantic_tokenizer=str(root/"public.json"))


@pytest.mark.parametrize("service", ["dispatcher", "retirement"])
@pytest.mark.parametrize("mutation", ["wrong_original_volume", "read_only_original", "writable_secrets"])
def test_new_service_mounts_remain_exact_and_secrets_read_only(setup, service, mutation):
    runtime = snapshot(setup, university=True, service=service)
    mounts = runtime["containers"][0]["mounts"]
    originals = next(row for row in mounts if row["Destination"] == "/var/lib/raven-library/originals")
    secrets = next(row for row in mounts if row["Destination"] == "/run/rag-secrets")
    assert originals["RW"] is True and secrets["RW"] is False
    assert validate(setup, runtime)["runtime_ready"] is True
    if mutation == "wrong_original_volume":
        originals["Name"] = setup[0]["volumes"]["rag-mobile-images"]
    elif mutation == "read_only_original":
        originals["RW"] = False
    else:
        secrets["RW"] = True
    with pytest.raises(mode.ModeError, match="runtime_mount_source_mismatch"):
        validate(setup, runtime)
