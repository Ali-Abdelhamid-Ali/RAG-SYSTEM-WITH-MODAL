"""Sequential isolated acceptance runner; no shell, hidden retries or default paid work.

The private manifest supplies reviewed command argument lists for five fixed
stages and one GPU cleanup command. Each child must enforce the shared answer
budget before dispatch. A failed stage prevents all subsequent stages.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import threading

# Invocation from CI uses this file path (``python tools/run_rag_acceptance.py``),
# which otherwise puts only ``tools/`` on ``sys.path`` in a minimal container.
# Keep the runner self-contained while resolving the reviewed project package.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scr.stores.library.evaluation_budget import approved_allocation

STAGES = ("contracts", "models", "raven", "quality", "report")
STAGE_DECLARATIONS = ("mutates_data", "calls_paid_service")


def _command(value):
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x for x in value):
        raise ValueError("commands must be nonempty argument lists")
    return value


def validate_manifest(value):
    if not isinstance(value, dict):
        raise ValueError("manifest must be an object")
    if value.get("environment") != "isolated-local":
        raise ValueError("only isolated-local is supported")
    stages = value.get("stages")
    if not isinstance(stages, list) or not all(isinstance(row, dict) for row in stages):
        raise ValueError("stages must be a list of objects")
    if tuple(row.get("name") for row in stages) != STAGES:
        raise ValueError("all five stages are required in fixed order")
    for row in stages:
        _command(row.get("command"))
        if "run" in row and not isinstance(row["run"], bool):
            raise ValueError("stage run flag must be boolean when supplied")
        if type(row.get("timeout_seconds")) is not int or not 1 <= row["timeout_seconds"] <= 7200:
            raise ValueError("each stage needs a bounded timeout")
        for declaration in STAGE_DECLARATIONS:
            if not isinstance(row.get(declaration), bool):
                raise ValueError(f"each stage must explicitly declare {declaration}")
        if row["calls_paid_service"] and row.get("budget_approved") is not True:
            raise ValueError("paid stages require an explicit budget_approved flag")
    if any(row["mutates_data"] for row in stages) and value.get("data_mutation_approved") is not True:
        raise ValueError("mutating stages require an explicit data_mutation_approved flag")
    _command(value.get("cleanup_command"))
    if any(row["calls_paid_service"] and row.get("run", True) for row in stages):
        if value.get("paid_cleanup_reviewed") is not True or value.get("cleanup_stops_gpu") is not True:
            raise ValueError("paid stages require reviewed GPU-stopping cleanup declarations")
        if Path(value["cleanup_command"][0]).name in {"true", "echo", "printf"}:
            raise ValueError("paid cleanup must be a reviewed GPU stop command")
    if not isinstance(value.get("budget_path"), str) or not value["budget_path"].strip():
        raise ValueError("shared budget path is required")
    return value


def _run(command, *, timeout, environment, output):
    started = False
    try:
        with output.open("x", encoding="utf-8") as log:
            output.chmod(0o600)
            process = subprocess.Popen(command, env=environment, stdout=log, stderr=subprocess.STDOUT,
                                       start_new_session=True)
            started = True
            try:
                return process.wait(timeout=timeout)
            except BaseException:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()
                raise
    except BaseException as error:
        error._acceptance_child_started = started
        raise


def _terminate_runner(signum, frame):
    """Let normal finally cleanup run; SIGKILL/host loss remain uncatchable."""
    raise SystemExit(128 + signum)


def run(manifest, destination: Path, *, runner=_run):
    # Python allows signal handlers only in the main thread. Imported threaded
    # callers retain process-wide signal ownership; do not alter SIGINT.
    main_thread = threading.current_thread() is threading.main_thread()
    previous = signal.getsignal(signal.SIGTERM) if main_thread else None
    if main_thread:
        signal.signal(signal.SIGTERM, _terminate_runner)
    try:
        return _run_manifest(manifest, destination, runner=runner)
    finally:
        if main_thread:
            signal.signal(signal.SIGTERM, previous)


def _run_manifest(manifest, destination: Path, *, runner=_run):
    validate_manifest(manifest)
    destination.mkdir(mode=0o700, parents=True, exist_ok=False)
    environment = dict(os.environ)
    budget_path = str(Path(manifest["budget_path"]).resolve())
    stage_reports = [{
        "name": stage["name"],
        "attempted": False,
        "executed": False,
        "mutates_data": stage["mutates_data"],
        "calls_paid_service": stage["calls_paid_service"],
        "status": "not_run",
        "exit_code": None,
        "log_path": stage["name"] + ".log",
    } for stage in manifest["stages"]]
    report = {
        "started_at": datetime.now(timezone.utc).isoformat(),
        "artifact_directory": str(destination),
        "stages": stage_reports,
        "status": "running",
    }
    try:
        for stage, stage_report in zip(manifest["stages"], stage_reports):
            if stage.get("run", True) is False:
                stage_report["skip_reason"] = stage.get("skip_reason", "disabled by reviewed manifest")
                continue
            started = time.monotonic()
            stage_report["attempted"] = True
            dispatch_started = False
            try:
                stage_environment = dict(environment)
                stage_timeout = stage["timeout_seconds"]
                # Offline-only stages must not inherit a stale paid-evaluation
                # ledger from a developer shell. A reviewed paid stage alone
                # receives the manifest's explicit budget path.
                if stage["calls_paid_service"]:
                    stage_environment["RAVEN_EVALUATION_BUDGET_PATH"] = budget_path
                    allocation_path = Path(manifest.get("allocation_path", budget_path)).resolve()
                    policy_digest = manifest.get("policy_digest", "")
                    allocation, _ = approved_allocation(allocation_path, policy_digest=policy_digest)
                    remaining = (datetime.fromisoformat(allocation["expires_at"]) - datetime.now(timezone.utc)).total_seconds()
                    if remaining <= 0:
                        raise ValueError("approved allocation expired before stage dispatch")
                    stage_timeout = min(stage_timeout, remaining)
                    stage_report["allocation_deadline"] = allocation["expires_at"]
                    stage_environment["RAVEN_EVALUATION_ALLOCATION_PATH"] = str(allocation_path)
                    stage_environment["RAVEN_EVALUATION_POLICY_DIGEST"] = policy_digest
                    stage_environment["RAVEN_EVALUATION_BUDGET_V2_ENABLED"] = "true"
                else:
                    stage_environment.pop("RAVEN_EVALUATION_BUDGET_PATH", None)
                    for name in ("RAVEN_EVALUATION_ALLOCATION_PATH", "RAVEN_EVALUATION_POLICY_DIGEST", "RAVEN_EVALUATION_BUDGET_V2_ENABLED"):
                        stage_environment.pop(name, None)
                dispatch_started = True
                code = runner(stage["command"], timeout=stage_timeout, environment=stage_environment,
                              output=destination / (stage["name"] + ".log"))
                stage_report["executed"] = True
                status = "passed" if code == 0 else "failed"
            except subprocess.TimeoutExpired:
                code, status = None, "timeout"
                stage_report["executed"] = True
                stage_report["error_type"] = "TimeoutExpired"
            except BaseException as error:
                stage_report["executed"] = getattr(error, "_acceptance_child_started", dispatch_started and not isinstance(error, (FileNotFoundError, PermissionError)))
                stage_report.update({"status": "error", "exit_code": None,
                                     "error_type": type(error).__name__})
                stage_report["duration_ms"] = round((time.monotonic() - started) * 1000)
                report["status"] = "failed"
                if not isinstance(error, Exception):
                    raise
                break
            stage_report.update({"status": status, "exit_code": code,
                                 "duration_ms": round((time.monotonic() - started) * 1000)})
            if status != "passed":
                report["status"] = "failed"
                break
        else:
            report["status"] = "passed"
    finally:
        cleanup_error = None
        try:
            cleanup_environment = dict(environment)
            cleanup_environment.pop("RAVEN_EVALUATION_BUDGET_PATH", None)
            for name in ("RAVEN_EVALUATION_ALLOCATION_PATH", "RAVEN_EVALUATION_POLICY_DIGEST", "RAVEN_EVALUATION_BUDGET_V2_ENABLED"):
                cleanup_environment.pop(name, None)
            cleanup = runner(manifest["cleanup_command"], timeout=60, environment=cleanup_environment,
                             output=destination / "cleanup.log")
            report["cleanup"] = "passed" if cleanup == 0 else "failed"
        except BaseException as error:
            cleanup_error = error
            report["cleanup"] = "failed"
            report["cleanup_error_type"] = type(error).__name__
        if report["cleanup"] != "passed" or report["status"] == "running":
            report["status"] = "incomplete"
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        target = destination / "result.json"
        with target.open("x") as stream:
            target.chmod(0o600)
            json.dump(report, stream, indent=2)
        if cleanup_error is not None and not isinstance(cleanup_error, Exception):
            raise cleanup_error
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--execute", action="store_true")
    args = parser.parse_args()
    manifest = validate_manifest(json.loads(args.manifest.read_text()))
    if not args.execute:
        print(json.dumps({"status": "validated_only", "stages": list(STAGES)}))
        return 0
    result = run(manifest, args.output)
    print(json.dumps(result))
    return 0 if result["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
