import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

from tools.run_rag_acceptance import STAGES, run, validate_manifest


ROOT = Path(__file__).resolve().parents[2]


def test_script_path_invocation_imports_the_project_package_without_pythonpath() -> None:
    environment = dict(os.environ)
    environment.pop("PYTHONPATH", None)
    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "run_rag_acceptance.py"), "--help"],
        cwd=ROOT,
        env=environment,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_reviewed_local_manifest_is_gpu_free_and_uses_the_fixed_runner_stages() -> None:
    value = json.loads((ROOT / "docs/implementation/local-rag-acceptance.manifest.json").read_text())
    manifest = validate_manifest(value)
    assert tuple(stage["name"] for stage in manifest["stages"]) == STAGES
    assert all(not stage["calls_paid_service"] and not stage["mutates_data"] for stage in manifest["stages"])
    assert all("gpu" not in " ".join(stage["command"]).lower() for stage in manifest["stages"])
    quality = next(stage for stage in manifest["stages"] if stage["name"] == "quality")
    assert quality["run"] is False
    assert "user-requested OCR quality validation" in quality["skip_reason"]
    workflow = (ROOT / ".github/workflows/rag-local-acceptance.yml").read_text()
    assert "docker image inspect" in workflow
    assert 'python-version: "3.12"' in workflow
    assert "build-input-sha256.txt" in workflow


def _workflow_jobs() -> dict:
    import yaml  # a missing parser must fail this guard, never skip it

    return yaml.safe_load((ROOT / ".github/workflows/rag-local-acceptance.yml").read_text())["jobs"]


def _job(jobs: dict, name: str) -> dict:
    matches = [job for job_id, job in jobs.items() if job.get("name", job_id) == name]
    assert len(matches) == 1, f"exactly one job must be named {name!r}"
    return matches[0]


def _run_lines(job: dict) -> list[str]:
    return [step["run"].strip() for step in job["steps"] if isinstance(step.get("run"), str)]


def _make_dry_run(target: str, variables: dict[str, str]) -> list[str]:
    """What `make <target>` truly runs, resolved by make itself and never executed.

    `make -n` prints the recipe with every variable expanded and runs nothing,
    so the test checks the command CI executes, not a string that happens to
    appear in the workflow or the Makefile.
    """
    make = shutil.which("make")
    assert make, "make is required: CI calls every check through the Makefile"
    result = subprocess.run(
        [make, "--no-print-directory", "-n", target, *(f"{k}={v}" for k, v in variables.items())],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    return shlex.split(result.stdout.replace("\\\n", " "))


def test_the_acceptance_job_runs_the_fixed_runner_through_make_acceptance() -> None:
    job = _job(_workflow_jobs(), "acceptance")
    env = {key: str(value) for key, value in job["env"].items()}
    # The workflow calls exactly `make acceptance`, with no override that could
    # swap the runner, the manifest or the interpreter on the command line.
    assert "make acceptance" in _run_lines(job)
    command = _make_dry_run("acceptance", {"PY": env["PY"], "ACCEPTANCE_OUT": env["ACCEPTANCE_OUT"]})
    assert command == [
        "python", "tools/run_rag_acceptance.py", "--execute",
        "--manifest", "docs/implementation/local-rag-acceptance.manifest.json",
        "--output", ".cache/ci-rag-acceptance",
    ]


def test_the_api_image_job_builds_and_smokes_offline_through_make() -> None:
    job = _job(_workflow_jobs(), "api-image")
    runs = _run_lines(job)
    assert "make image" in runs and "make image-smoke" in runs
    assert runs.index("make image") < runs.index("make image-smoke")
    # The job names its own image (so the Makefile default is not what CI
    # builds); a fixed tag stands in for `${{ github.sha }}` in the dry run.
    assert str(job["env"]["IMAGE"]).startswith("rag-local-acceptance:")
    image = "rag-local-acceptance:dry-run"
    build = _make_dry_run("image", {"IMAGE": image})
    assert build[:5] == ["docker", "build", "--file", "infrastructure/raven_isolated/api.Dockerfile", "--tag"]
    smoke = _make_dry_run("image-smoke", {"IMAGE": image})
    assert smoke[:5] == ["docker", "run", "--rm", "--network", "none"]
    assert "--read-only" in smoke
    assert smoke[smoke.index("--entrypoint") + 1:smoke.index("--entrypoint") + 3] == ["python", image]
    assert "offline_import_smoke_ok" in smoke[-1] and "import scr.main" in smoke[-1]


def manifest(tmp_path):
    return {"environment": "isolated-local", "budget_path": str(tmp_path / "budget.json"),
            "stages": [{"name": name, "command": [name], "timeout_seconds": 60,
                        "mutates_data": False, "calls_paid_service": False} for name in STAGES],
            "cleanup_command": ["stop-owned-app"]}


@pytest.mark.parametrize("failure", ["exit", "timeout", "interrupt"])
def test_failure_stops_downstream_and_always_cleans_up(tmp_path, failure):
    calls = []

    def runner(command, **kwargs):
        calls.append(command[0])
        assert "RAVEN_EVALUATION_BUDGET_PATH" not in kwargs["environment"]
        if command == ["models"]:
            if failure == "timeout":
                raise subprocess.TimeoutExpired(command, 60)
            if failure == "interrupt":
                raise KeyboardInterrupt
            return 1
        return 0

    if failure == "interrupt":
        with pytest.raises(KeyboardInterrupt):
            run(manifest(tmp_path), tmp_path / "output", runner=runner)
    else:
        assert run(manifest(tmp_path), tmp_path / "output", runner=runner)["status"] == "failed"
    assert calls == ["contracts", "models", "stop-owned-app"]
    result = json.loads((tmp_path / "output/result.json").read_text())
    assert result["stages"][1]["attempted"] is True
    assert result["stages"][1]["executed"] is True


def test_stage_launch_error_is_reported_and_preserves_artifact_directory(tmp_path):
    calls = []

    def runner(command, **kwargs):
        calls.append(command[0])
        if command == ["models"]:
            raise FileNotFoundError("missing executable")
        return 0

    output = tmp_path / "output"
    result = run(manifest(tmp_path), output, runner=runner)

    assert result["status"] == "failed"
    assert result["stages"][1] == {
        "name": "models", "attempted": True, "executed": False, "mutates_data": False,
        "calls_paid_service": False, "log_path": "models.log", "status": "error",
        "exit_code": None, "error_type": "FileNotFoundError", "duration_ms": pytest.approx(0, abs=100),
    }
    assert calls == ["contracts", "models", "stop-owned-app"]
    persisted = json.loads((output / "result.json").read_text())
    assert persisted["artifact_directory"] == str(output)
    assert persisted["stages"][1]["error_type"] == "FileNotFoundError"
    assert all(not stage["attempted"] and not stage["executed"] for stage in persisted["stages"][2:])


def test_stage_report_carries_explicit_execution_declarations(tmp_path):
    value = manifest(tmp_path)
    value["stages"][0]["mutates_data"] = True
    value["data_mutation_approved"] = True
    value["stages"][1].update(calls_paid_service=True, budget_approved=True)
    _approve_test_allocation(value, tmp_path)

    result = run(value, tmp_path / "output", runner=lambda *args, **kwargs: 0)

    assert result["status"] == "passed"
    assert result["stages"][0]["executed"] is True
    assert result["stages"][0]["attempted"] is True
    assert result["stages"][0]["mutates_data"] is True
    assert result["stages"][1]["calls_paid_service"] is True


def test_only_a_paid_stage_receives_the_manifest_budget_path(tmp_path):
    value = manifest(tmp_path)
    value["stages"][1].update(calls_paid_service=True, budget_approved=True)
    _approve_test_allocation(value, tmp_path)
    seen = {}

    def runner(command, **kwargs):
        seen[command[0]] = kwargs["environment"].get("RAVEN_EVALUATION_BUDGET_PATH")
        return 0

    assert run(value, tmp_path / "output", runner=runner)["status"] == "passed"
    assert seen["contracts"] is None
    assert seen["models"] == str((tmp_path / "budget.json").resolve())


def test_mutating_stage_cannot_run_without_explicit_rollout_approval(tmp_path):
    value = manifest(tmp_path)
    value["stages"][0]["mutates_data"] = True
    calls = []

    with pytest.raises(ValueError, match="data_mutation_approved"):
        run(value, tmp_path / "output", runner=lambda command, **kwargs: calls.append(command))

    assert calls == []
    assert not (tmp_path / "output").exists()


def test_timeout_is_recorded_in_persisted_report(tmp_path):
    def runner(command, **kwargs):
        if command == ["contracts"]:
            raise subprocess.TimeoutExpired(command, 60)
        return 0

    output = tmp_path / "output"
    result = run(manifest(tmp_path), output, runner=runner)

    assert result["status"] == "failed"
    assert result["stages"][0] == {
        "name": "contracts", "attempted": True, "executed": True, "mutates_data": False,
        "calls_paid_service": False, "log_path": "contracts.log", "status": "timeout",
        "exit_code": None, "error_type": "TimeoutExpired", "duration_ms": pytest.approx(0, abs=100),
    }
    assert all(not stage["attempted"] and not stage["executed"] for stage in result["stages"][1:])
    assert json.loads((output / "result.json").read_text())["stages"][0]["status"] == "timeout"


@pytest.mark.parametrize("field, supplied", [
    ("mutates_data", None),
    ("calls_paid_service", None),
    ("calls_paid_service", "false"),
])
def test_stage_effect_declarations_must_be_explicit_booleans(tmp_path, field, supplied):
    value = manifest(tmp_path)
    if supplied is None:
        del value["stages"][0][field]
    else:
        value["stages"][0][field] = supplied

    with pytest.raises(ValueError, match=field):
        validate_manifest(value)


@pytest.mark.parametrize("timeout", [True, False])
def test_timeout_must_be_an_integer_not_a_boolean(tmp_path, timeout):
    value = manifest(tmp_path)
    value["stages"][0]["timeout_seconds"] = timeout

    with pytest.raises(ValueError, match="bounded timeout"):
        validate_manifest(value)


def test_paid_stage_cannot_run_without_explicit_budget_approval(tmp_path):
    value = manifest(tmp_path)
    value["stages"][0]["calls_paid_service"] = True
    calls = []

    with pytest.raises(ValueError, match="budget_approved"):
        run(value, tmp_path / "output", runner=lambda command, **kwargs: calls.append(command))

    assert calls == []
    assert not (tmp_path / "output").exists()


def test_reordered_or_missing_stages_are_refused(tmp_path):
    value = manifest(tmp_path)
    value["stages"].reverse()
    with pytest.raises(ValueError, match="fixed order"):
        validate_manifest(value)


@pytest.mark.parametrize("models_command, expected_status, expected_executed", [
    ([sys.executable, "-c", "raise SystemExit(7)"], "failed", True),
    (["definitely-not-an-acceptance-executable"], "error", False),
])
def test_actual_subprocess_failure_preserves_artifacts_and_skips_later_stages(
        tmp_path, models_command, expected_status, expected_executed):
    first_marker = tmp_path / "contracts-ran"
    skipped_marker = tmp_path / "later-ran"
    cleanup_marker = tmp_path / "cleanup-ran"
    value = manifest(tmp_path)
    value["stages"][0]["command"] = [
        sys.executable, "-c", f"from pathlib import Path; Path({str(first_marker)!r}).write_text('ran')",
    ]
    value["stages"][1]["command"] = models_command
    for stage in value["stages"][2:]:
        stage["command"] = [
            sys.executable, "-c", f"from pathlib import Path; Path({str(skipped_marker)!r}).write_text('ran')",
        ]
    value["cleanup_command"] = [
        sys.executable, "-c", f"from pathlib import Path; Path({str(cleanup_marker)!r}).write_text('ran')",
    ]

    output = tmp_path / "output"
    result = run(value, output)

    assert first_marker.read_text() == "ran"
    assert not skipped_marker.exists()
    assert cleanup_marker.read_text() == "ran"
    assert result["status"] == "failed"
    assert result["stages"][1]["attempted"] is True
    assert result["stages"][1]["executed"] is expected_executed
    assert result["stages"][1]["status"] == expected_status
    assert (output / "contracts.log").exists()
    assert (output / "models.log").exists()
    assert (output / "cleanup.log").exists()
    persisted = json.loads((output / "result.json").read_text())
    assert persisted["stages"][1]["status"] == expected_status
    assert all(not stage["attempted"] for stage in persisted["stages"][2:])


def test_cleanup_interrupt_writes_report_before_reraising(tmp_path):
    def runner(command, **kwargs):
        if command == ["stop-owned-app"]:
            raise KeyboardInterrupt
        return 0

    output = tmp_path / "output"
    with pytest.raises(KeyboardInterrupt):
        run(manifest(tmp_path), output, runner=runner)

    persisted = json.loads((output / "result.json").read_text())
    assert persisted["status"] == "incomplete"
    assert persisted["cleanup"] == "failed"
    assert persisted["cleanup_error_type"] == "KeyboardInterrupt"


def test_stage_interrupt_and_cleanup_failure_both_leave_a_report(tmp_path):
    def runner(command, **kwargs):
        if command == ["contracts"]:
            raise KeyboardInterrupt
        if command == ["stop-owned-app"]:
            raise PermissionError("cleanup denied")
        return 0

    output = tmp_path / "output"
    with pytest.raises(KeyboardInterrupt):
        run(manifest(tmp_path), output, runner=runner)

    persisted = json.loads((output / "result.json").read_text())
    assert persisted["stages"][0]["status"] == "error"
    assert persisted["stages"][0]["attempted"] is True
    assert persisted["stages"][0]["executed"] is True
    assert persisted["cleanup"] == "failed"
    assert persisted["cleanup_error_type"] == "PermissionError"


def _approve_test_allocation(value, tmp_path):
    from datetime import datetime, timezone, timedelta
    import json
    now=datetime.now(timezone.utc)
    path=tmp_path / "approved-v2.json"
    data={"version":2,"allocation_id":"test-fixture","approval":"explicitly-approved","policy_digest":"a"*64,"historical_ledger_sha256":"b"*64,"starts_at":(now-timedelta(seconds=1)).isoformat(),"expires_at":(now+timedelta(hours=1)).isoformat(),"limits":{"answer":1,"auxiliary":0,"embedding":1,"rerank":1},"estimated_micro_usd_per_call":{"answer":1,"auxiliary":1,"embedding":1,"rerank":1},"max_estimated_micro_usd":100,"auxiliary_key_ids":[]}
    from hashlib import sha256
    history=tmp_path / 'historical-v1.json';history.write_text(json.dumps({'version':1,'limit':60,'attempts':[]}));history.chmod(0o600)
    data['historical_ledger_path']=str(history);data['historical_ledger_sha256']=sha256(history.read_bytes()).hexdigest()
    path.write_text(json.dumps(data));path.chmod(0o600)
    value["allocation_path"]=str(path);value["policy_digest"]="a"*64
    value["paid_cleanup_reviewed"]=True;value["cleanup_stops_gpu"]=True


def test_paid_deadline_caps_timeout_and_cleanup_runs(tmp_path):
    import json,subprocess
    from datetime import datetime,timezone,timedelta
    value=manifest(tmp_path)
    value['stages'][1].update(calls_paid_service=True,budget_approved=True)
    _approve_test_allocation(value,tmp_path)
    path=Path(value['allocation_path']);allocation=json.loads(path.read_text())
    allocation['expires_at']=(datetime.now(timezone.utc)+timedelta(seconds=2)).isoformat();path.write_text(json.dumps(allocation))
    called=[]
    def runner(command,**kwargs):
        called.append(command[0])
        if command[0]=='models':
            assert 0<kwargs['timeout']<=2
            raise subprocess.TimeoutExpired(command,kwargs['timeout'])
        return 0
    result=run(value,tmp_path/'deadline-result',runner=runner)
    assert result['stages'][1]['status']=='timeout'
    assert not result['stages'][2]['attempted']
    assert called[-1]==value['cleanup_command'][0]
    assert result['cleanup']=='passed'


def test_expired_paid_allocation_never_dispatches_child(tmp_path):
    import json
    from datetime import datetime,timezone,timedelta
    value=manifest(tmp_path)
    value['stages'][1].update(calls_paid_service=True,budget_approved=True)
    _approve_test_allocation(value,tmp_path)
    path=Path(value['allocation_path']);allocation=json.loads(path.read_text())
    now=datetime.now(timezone.utc);allocation['starts_at']=(now-timedelta(hours=1)).isoformat();allocation['expires_at']=(now-timedelta(seconds=1)).isoformat();path.write_text(json.dumps(allocation))
    called=[]
    def runner(command,**kwargs):called.append(command[0]);return 0
    result=run(value,tmp_path/'expired-result',runner=runner)
    assert 'models' not in called
    assert result['stages'][1]['executed'] is False
    assert result['stages'][1]['error_type']=='BudgetRefused'
    assert called[-1]==value['cleanup_command'][0]


def test_paid_cleanup_declaration_is_mandatory(tmp_path):
    value=manifest(tmp_path)
    value['stages'][1].update(calls_paid_service=True,budget_approved=True)
    with pytest.raises(ValueError,match='reviewed GPU-stopping'):
        validate_manifest(value)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process signal contract")
def test_real_sigterm_runs_owned_cleanup_and_preserves_failure_report(tmp_path):
    import os, signal, time
    value = manifest(tmp_path)
    started = tmp_path / "started"
    cleaned = tmp_path / "cleaned"
    value["stages"][0]["command"] = [sys.executable, "-c", f"from pathlib import Path; import time,os; Path({str(started)!r}).write_text(str(os.getpid())); time.sleep(30)"]
    value["cleanup_command"] = [sys.executable, "-c", f"from pathlib import Path; Path({str(cleaned)!r}).write_text('done')"]
    source = tmp_path / "manifest.json"; source.write_text(json.dumps(value))
    output = tmp_path / "receipt"
    code = "import json; from pathlib import Path; from tools.run_rag_acceptance import run; run(json.loads(Path(%r).read_text()),Path(%r))" % (str(source),str(output))
    proc = subprocess.Popen([sys.executable, "-c", code], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 10
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(.02)
        assert started.exists()
        os.kill(proc.pid, signal.SIGTERM)
        assert proc.wait(timeout=10) != 0
        assert cleaned.read_text() == "done"
        # The runner waited/reaped its owned child, not merely wrote cleanup.
        with pytest.raises(ProcessLookupError):
            os.kill(int(started.read_text()), 0)
        with pytest.raises(ProcessLookupError):
            os.killpg(int(started.read_text()), 0)
        report = json.loads((output / "result.json").read_text())
        assert report["status"] == "failed" and report["cleanup"] == "passed"
        assert report["stages"][0]["executed"] is True
        assert report["stages"][1]["attempted"] is False
    finally:
        if proc.poll() is None:
            proc.kill(); proc.wait()
        if started.exists():
            try:
                os.killpg(int(started.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass


def test_runner_restores_sigterm_handler_and_supports_non_main_thread(tmp_path):
    import signal
    from concurrent.futures import ThreadPoolExecutor
    previous = signal.getsignal(signal.SIGTERM)
    result = run(manifest(tmp_path), tmp_path / "main", runner=lambda *a, **k: 0)
    assert result["status"] == "passed"
    assert signal.getsignal(signal.SIGTERM) == previous
    with ThreadPoolExecutor(max_workers=1) as pool:
        result = pool.submit(run, manifest(tmp_path), tmp_path / "thread", runner=lambda *a, **k: 0).result()
    assert result["status"] == "passed"
    assert signal.getsignal(signal.SIGTERM) == previous
