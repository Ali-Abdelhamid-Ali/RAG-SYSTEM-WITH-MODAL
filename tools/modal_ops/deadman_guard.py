#!/usr/bin/env python3
"""Host-side Modal dead-man guard. Only operational metadata is persisted."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import math
import os
import shlex
import stat
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path

PRICES = {"L4": 1.3986, "L40S": 3.4146}
CPU_MEMORY_PER_HOUR = 4 * 0.0473 + 32 * 0.008
STOP_SECONDS = 900
STOP_RETRY = 30
RPC_TIMEOUT = 20
MAX_FILE_BYTES = 100_000


def utc(now):
    return datetime.fromtimestamp(now, UTC).isoformat()


def read_json(path):
    with path.open("rb") as stream:
        if os.fstat(stream.fileno()).st_size > MAX_FILE_BYTES:
            raise ValueError("metadata_too_large")
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("metadata_too_large")
    return json.loads(data)


def save_json(path, value):
    """Create with 0600 before writing; replace atomically on the same filesystem."""
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(value, stream, allow_nan=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)


def load_credentials(path, environment):
    """Parse assignments, never source shell code or inherit a Modal profile."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "r") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("env_file_requires_0600")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError("env_file_too_large")
        data = stream.read(MAX_FILE_BYTES + 1)
    if len(data) > MAX_FILE_BYTES:
        raise ValueError("env_file_too_large")
    credentials = {}
    for line in data.splitlines():
        words = shlex.split(line, comments=True)
        if words[:1] == ["export"]:
            words = words[1:]
        for word in words:
            key, separator, value = word.partition("=")
            if separator and key in {"MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"} and value:
                credentials[key] = value
            else:
                raise ValueError("invalid_env_assignment")
    if set(credentials) != {"MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"}:
        raise ValueError("missing_modal_credentials")
    # Isolate both the SDK and the stop subprocess from ambient profiles/OAuth.
    for key in list(os.environ):
        if key.startswith("MODAL_"):
            del os.environ[key]
    os.environ.update(credentials, MODAL_ENVIRONMENT=environment,
                      MODAL_CONFIG_PATH="/dev/null", MODAL_LOGLEVEL="CRITICAL")


def marker_time(path):
    try:
        modified = path.stat().st_mtime
    except FileNotFoundError:
        return None
    try:
        value = float(read_json(path)["at_ms"]) / 1000
        return min(modified, value) if math.isfinite(value) and value > 0 else modified
    except (OSError, ValueError, KeyError, TypeError):
        return modified


class ModalPlane:
    """RPC adapter; tests inject a client and protobuf-shaped request factory."""

    def __init__(self, args, client=None, api=None):
        self.args, self.client, self.api = args, client, api
        self.apps, self.tasks = {}, {}
        self.listed_tasks = set()

    async def connect(self):
        if self.client is not None:
            return
        from modal._workspace import _Workspace  # noqa: PLC0415
        from modal.client import _Client  # noqa: PLC0415
        from modal_proto import api_pb2  # noqa: PLC0415

        client = await _Client.from_env()
        workspace = _Workspace.from_context(client=client)
        await workspace.hydrate()
        if workspace.name != self.args.workspace:
            raise ValueError("workspace_mismatch")
        self.client, self.api = client, api_pb2

    async def observe(self, verifying=False):
        await self.connect()
        stub, api = self.client._stub, self.api
        listing = await stub.AppList(api.AppListRequest(environment_name=self.args.environment))
        listed_tasks = set()
        for app in listing.apps:
            if app.description == self.args.app_name:
                self.apps[app.app_id] = {
                    "app_id": app.app_id, "state": app.state,
                    "tasks": app.n_running_tasks, "created_at": app.created_at,
                    "stopped_at": app.stopped_at,
                }
        for aid, row in list(self.apps.items()):
            if verifying:
                lifecycle = await stub.AppGetLifecycle(api.AppGetLifecycleRequest(app_id=aid))
                row["state"] = lifecycle.lifecycle.app_state
            listing = await stub.TaskList(api.TaskListRequest(
                environment_name=self.args.environment, app_id=aid))
            for task in listing.tasks:
                listed_tasks.add(task.task_id)
                self.tasks.setdefault(task.task_id, {"container_id": task.task_id, "app_id": aid})
        for tid, row in list(self.tasks.items()):
            info = (await stub.TaskGetInfo(api.TaskGetInfoRequest(task_id=tid))).info
            row.update(enqueued_at=info.enqueued_at, started_at=info.started_at,
                       finished_at=info.finished_at, gpu_type=info.gpu_type,
                       gpu_count=info.gpu_config.count)
        self.listed_tasks = listed_tasks

    def verified(self):
        return (all(row["state"] == self.api.APP_STATE_STOPPED for row in self.apps.values())
                and not any((row.get("gpu_count") or row.get("gpu_type"))
                            and (tid in self.listed_tasks or not row.get("finished_at"))
                            for tid, row in self.tasks.items()))


async def stop_app(app_id, environment):
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "modal", "app", "stop", "--yes", app_id, "--env", environment,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        return await process.wait()
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()


class Guard:
    def __init__(self, args, plane, *, wall=time.time, monotonic=time.monotonic,
                 sleep=asyncio.sleep, stopper=stop_app):
        self.args, self.plane = args, plane
        self.wall, self.monotonic, self.sleep, self.stopper = wall, monotonic, sleep, stopper
        self.start = wall()
        self.failures, self.error_class, self.reason, self.attempts = 0, None, None, 0
        self.control_path = args.state_dir / "deadman-control.json"
        self.scope = {"run_root": str(args.run_root), "app_name": args.app_name,
                      "environment": args.environment, "workspace": args.workspace}
        args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.control_path.exists():
            prior = read_json(self.control_path)
            if prior["scope"] != self.scope:
                raise ValueError("state_scope_mismatch")
            self.start = prior["round_start_unix"]
            self.plane.apps = {row["app_id"]: row for row in prior["apps"]}
            self.plane.tasks = {row["container_id"]: row for row in prior["containers"]}
            self.reason = prior["stop_reason"]
            self.attempts = prior.get("stop_attempts", 0)

    def facts(self):
        now = self.wall()
        try:
            heartbeat_age = max(0, now - self.args.heartbeat_file.stat().st_mtime)
        except FileNotFoundError:
            heartbeat_age = None
        started = marker_time(self.args.run_root / "harness-started.json")
        finished = marker_time(self.args.run_root / "harness-finished.json")
        return now, heartbeat_age, started, finished

    def costs(self, now):
        minutes, usd = 0.0, 0.0
        for row in self.plane.tasks.values():
            count = row.get("gpu_count", 0) or bool(row.get("gpu_type"))
            if not count:
                continue
            begin = max(row.get("enqueued_at") or row.get("started_at") or self.start, self.start)
            elapsed = max(0, (row.get("finished_at") or now) - begin) * count / 60
            minutes += elapsed
            # An unrecognised GPU must never silently contribute zero dollars.
            usd += elapsed / 60 * PRICES.get(row.get("gpu_type"), max(PRICES.values()))
        bound = usd + minutes / 60 * CPU_MEMORY_PER_HOUR + 0.25
        return minutes, usd, bound

    def stop_reason(self, now, heartbeat_age, started, finished):
        minutes, _, bound = self.costs(now)
        stale = heartbeat_age is None or heartbeat_age > self.args.heartbeat_max_age
        if minutes >= self.args.gpu_minutes_cap:
            return "gpu_minutes_cap"
        if bound >= self.args.usd_cap - 2:
            return "usd_cap_headroom"
        if finished is not None and now - finished >= 60:
            return "harness_finished"
        if started is not None and finished is None and now - started > self.args.tool_timeout + 300:
            return "tool_timeout"
        if self.failures >= 3 and stale:
            return "control_plane_unobservable"
        if started is None and finished is None and stale:
            return "heartbeat_stale_before_start"
        return None

    def save_control(self):
        now, age, started, finished = self.facts()
        minutes, usd, bound = self.costs(now)
        save_json(self.control_path, {
            "at_utc": utc(now), "scope": self.scope, "round_start_unix": self.start,
            "apps": list(self.plane.apps.values()), "containers": list(self.plane.tasks.values()),
            "gpu_minutes_upper_bound": round(minutes, 6), "gpu_estimate_usd": round(usd, 6),
            "conservative_total_bound_usd": round(bound, 6), "hard_cap_usd": self.args.usd_cap,
            "gpu_minutes_limit": self.args.gpu_minutes_cap, "guard_pid": os.getpid(),
            "heartbeat_age_seconds": age, "tool_started_at": started, "tool_finished_at": finished,
            "consecutive_failures": self.failures, "error_class": self.error_class,
            "stop_reason": self.reason, "stop_attempts": self.attempts,
        })

    async def observe(self, verifying=False, timeout=RPC_TIMEOUT):
        try:
            await asyncio.wait_for(self.plane.observe(verifying=verifying), timeout)
            self.failures, self.error_class = 0, None
            return True
        except Exception as error:  # noqa: BLE001 - an unavailable control plane is a guard input
            self.failures += 1
            self.error_class = type(error).__name__
            return False

    async def run(self):
        while self.reason is None:
            await self.observe()
            self.reason = self.stop_reason(*self.facts())
            self.save_control()
            if self.reason is None:
                await self.sleep(self.args.poll)
        return await self.stop_until_verified()

    async def try_stop(self, aid, timeout):
        try:
            await asyncio.wait_for(self.stopper(aid, self.args.environment), timeout)
        except Exception:  # noqa: BLE001 - stop errors are retried and never count as verification
            pass

    async def stop_until_verified(self):
        deadline = self.monotonic() + STOP_SECONDS
        next_retry, verified, commanded = 0.0, False, set()
        while self.monotonic() < deadline:
            # Known IDs are stopped even when rediscovery currently fails.
            due = self.monotonic() >= next_retry
            aids = set(self.plane.apps) if due else set(self.plane.apps) - commanded
            if aids:
                self.attempts += len(aids)
                next_retry = self.monotonic() + STOP_RETRY
                timeout = min(RPC_TIMEOUT, deadline - self.monotonic())
                await asyncio.gather(*(self.try_stop(aid, timeout) for aid in sorted(aids)))
                commanded.update(aids)
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            observable = await self.observe(verifying=True, timeout=min(RPC_TIMEOUT, remaining))
            # New matching apps discovered during shutdown must receive stop too.
            verified = observable and set(self.plane.apps) <= commanded and self.plane.verified()
            self.save_control()
            if verified:
                break
            remaining = deadline - self.monotonic()
            if remaining > 0:
                until_retry = max(0, next_retry - self.monotonic()) if self.plane.apps else self.args.poll
                await self.sleep(min(self.args.poll, until_retry, remaining))
        now = self.wall()
        minutes, usd, _ = self.costs(now)
        save_json(self.args.state_dir / "deadman-stopped.json", {
            "reason": self.reason, "at_utc": utc(now), "attempts": self.attempts,
            "verified": verified, "gpu_minutes": round(minutes, 6), "usd_estimate": round(usd, 6),
        })
        print(json.dumps({"event": "deadman_stop", "reason": self.reason, "verified": verified}), flush=True)
        return 0 if verified else 3


def positive(value):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise argparse.ArgumentTypeError("expected_positive_finite_number")
    return number


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-root", type=Path, required=True)
    parser.add_argument("--app-name", default="university-assistant-generation-prod")
    parser.add_argument("--environment", default="main")
    parser.add_argument("--workspace", default="bdccoworking")
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--heartbeat-file", type=Path, required=True)
    parser.add_argument("--heartbeat-max-age", type=positive, default=300)
    parser.add_argument("--gpu-minutes-cap", type=positive, default=120)
    parser.add_argument("--usd-cap", type=positive, default=29)
    parser.add_argument("--tool-timeout", type=positive, default=900)
    parser.add_argument("--poll", type=positive, default=15)
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args(argv)
    for name in ("run_root", "env_file", "heartbeat_file", "state_dir"):
        if not getattr(args, name).is_absolute():
            parser.error(f"{name}_requires_absolute_path")
    if not args.run_root.is_dir():
        parser.error("run_root_missing")
    return args


def main(argv=None):
    os.umask(0o077)
    try:
        args = parse_args(argv)
        load_credentials(args.env_file, args.environment)
        return asyncio.run(Guard(args, ModalPlane(args)).run())
    except Exception as error:  # noqa: BLE001 - no credentials or exception messages in logs
        print(json.dumps({"event": "deadman_failed", "error_class": type(error).__name__, "exit": 4}), flush=True)
        return 4


if __name__ == "__main__":
    sys.exit(main())
