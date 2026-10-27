import asyncio
import json
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from tools.modal_ops import deadman_guard as dm


class Clock:
    def __init__(self):
        self.now = 1_000_000.0
        self.ticks = 0.0
        self.sleeps = []

    def wall(self):
        return self.now

    def monotonic(self):
        return self.ticks

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        self.ticks += seconds


class Requests:
    APP_STATE_STOPPED = 5

    def __getattr__(self, name):
        assert name in {"AppListRequest", "AppGetLifecycleRequest", "TaskListRequest", "TaskGetInfoRequest"}
        return lambda **kwargs: NS(**kwargs)


class Stub:
    def __init__(self, clock):
        self.clock = clock
        self.apps = {"ap-one": NS(app_id="ap-one", description="university-assistant-generation-prod",
                                  state=2, n_running_tasks=1, created_at=clock.now, stopped_at=0)}
        self.infos = {"ta-one": NS(enqueued_at=clock.now, started_at=clock.now, finished_at=0,
                                   gpu_type="L4", gpu_config=NS(count=1))}
        self.app_tasks = {"ap-one": ["ta-one"]}
        self.errors = False
        self.hidden = False
        self.requests = []

    async def AppList(self, request):
        self.requests.append(("apps", request))
        if self.errors:
            raise ConnectionError("sensitive server error must not be logged")
        return NS(apps=[] if self.hidden else list(self.apps.values()))

    async def AppGetLifecycle(self, request):
        self.requests.append(("lifecycle", request))
        return NS(lifecycle=NS(app_state=self.apps[request.app_id].state))

    async def TaskList(self, request):
        self.requests.append(("tasks", request))
        return NS(tasks=[NS(task_id=tid) for tid in self.app_tasks.get(request.app_id, [])
                         if not self.infos[tid].finished_at])

    async def TaskGetInfo(self, request):
        self.requests.append(("info", request))
        return NS(info=self.infos[request.task_id])


@pytest.fixture
def rig(tmp_path):
    clock = Clock()
    root = tmp_path / "run"
    root.mkdir()
    heartbeat = root / "laptop-heartbeat"
    heartbeat.touch()
    os.utime(heartbeat, (clock.now, clock.now))
    args = dm.parse_args([
        "--run-root", str(root), "--env-file", str(root / "deadman.env"),
        "--heartbeat-file", str(heartbeat), "--state-dir", str(root / "deadman"),
    ])
    stub = Stub(clock)
    plane = dm.ModalPlane(args, client=NS(_stub=stub), api=Requests())
    stops = []

    async def stopper(aid, environment):
        stops.append((aid, environment, clock.ticks))
        stub.apps[aid].state = 5
        for tid in stub.app_tasks.get(aid, []):
            stub.infos[tid].finished_at = clock.now
        return 0

    guard = dm.Guard(args, plane, wall=clock.wall, monotonic=clock.monotonic,
                     sleep=clock.sleep, stopper=stopper)
    return NS(clock=clock, args=args, stub=stub, plane=plane, guard=guard, stops=stops)


def marker(rig, name, age):
    path = rig.args.run_root / f"harness-{name}.json"
    path.write_text(json.dumps({"run_id": "synthetic", "at_ms": (rig.clock.now - age) * 1000}))
    os.utime(path, (rig.clock.now, rig.clock.now))


def stale(rig):
    old = rig.clock.now - 301
    os.utime(rig.args.heartbeat_file, (old, old))


@pytest.mark.parametrize("condition,reason", [
    ("stale", "heartbeat_stale_before_start"),
    ("missing", "heartbeat_stale_before_start"),
    ("finished", "harness_finished"),
    ("timeout", "tool_timeout"),
    ("minutes", "gpu_minutes_cap"),
    ("dollars", "usd_cap_headroom"),
])
def test_each_stop_condition_reaches_verified_exit(rig, condition, reason):
    if condition == "stale":
        stale(rig)
    elif condition == "missing":
        rig.args.heartbeat_file.unlink()
    elif condition == "finished":
        marker(rig, "started", 200)
        marker(rig, "finished", 60)
    elif condition == "timeout":
        marker(rig, "started", 1201)
    else:
        rig.guard.start -= (60 if condition == "dollars" else 120) * 60
        rig.stub.infos["ta-one"].enqueued_at = rig.guard.start
        if condition == "dollars":
            rig.args.usd_cap = 4
    assert asyncio.run(rig.guard.run()) == 0
    stopped = dm.read_json(rig.args.state_dir / "deadman-stopped.json")
    assert stopped["reason"] == reason
    assert stopped["verified"] is True
    assert rig.stops == [("ap-one", "main", 0)]


@pytest.mark.parametrize("started,age,failures,reason", [
    (False, 300, 3, None),
    (False, 301, 2, "heartbeat_stale_before_start"),
    (True, 301, 2, None),
    (True, 301, 3, "control_plane_unobservable"),
    (True, 0, 100, None),
    (False, 0, 100, None),
])
def test_control_errors_require_stale_heartbeat(rig, started, age, failures, reason):
    if started:
        marker(rig, "started", 10)
    stamp = rig.clock.now - age
    os.utime(rig.args.heartbeat_file, (stamp, stamp))
    rig.guard.failures = failures
    assert rig.guard.stop_reason(*rig.guard.facts()) == reason


def test_errors_are_counted_and_reset_after_recovery(rig):
    marker(rig, "started", 10)
    stale(rig)
    rig.stub.errors = True
    for count in range(1, 4):
        assert not asyncio.run(rig.guard.observe())
        assert rig.guard.failures == count
    assert rig.guard.stop_reason(*rig.guard.facts()) == "control_plane_unobservable"
    rig.stub.errors = False
    assert asyncio.run(rig.guard.observe())
    assert rig.guard.failures == 0
    assert rig.guard.error_class is None
    assert rig.guard.stop_reason(*rig.guard.facts()) is None


def test_three_failed_polls_and_stale_heartbeat_trigger_stop(rig, monkeypatch):
    marker(rig, "started", 10)
    stale(rig)
    asyncio.run(rig.guard.observe())
    rig.stub.errors = True
    original = rig.guard.stopper
    controls = []
    save = dm.save_json

    def record(path, value):
        if path.name == "deadman-control.json":
            controls.append(value)
        save(path, value)

    async def recover_and_stop(aid, environment):
        rig.stub.errors = False
        return await original(aid, environment)

    monkeypatch.setattr(dm, "save_json", record)
    rig.guard.stopper = recover_and_stop
    assert asyncio.run(rig.guard.run()) == 0
    assert [row["consecutive_failures"] for row in controls] == [1, 2, 3, 0]
    assert rig.stops == [("ap-one", "main", 30)]
    assert controls[2]["stop_reason"] == "control_plane_unobservable"
    assert controls[2]["error_class"] == "ConnectionError"
    assert "sensitive" not in rig.guard.control_path.read_text()


def test_fresh_heartbeat_keeps_loop_alive_during_control_errors(rig):
    asyncio.run(rig.guard.observe())
    rig.stub.errors = True
    original = rig.guard.stopper

    async def advance(seconds):
        await rig.clock.sleep(seconds)
        if len(rig.clock.sleeps) == 4:
            marker(rig, "finished", 60)

    async def recover_and_stop(aid, environment):
        rig.stub.errors = False
        return await original(aid, environment)

    rig.guard.sleep = advance
    rig.guard.stopper = recover_and_stop
    assert asyncio.run(rig.guard.run()) == 0
    assert rig.clock.ticks == 60
    assert dm.read_json(rig.args.state_dir / "deadman-stopped.json")["reason"] == "harness_finished"


@pytest.mark.parametrize("heartbeat", ["stale", "missing"])
def test_running_tool_does_not_need_laptop_heartbeat(rig, heartbeat):
    marker(rig, "started", 600)
    if heartbeat == "missing":
        rig.args.heartbeat_file.unlink()
    else:
        stale(rig)
    assert asyncio.run(rig.guard.observe())
    assert rig.guard.stop_reason(*rig.guard.facts()) is None


def test_finished_grace_and_timeout_boundary(rig):
    marker(rig, "started", 1200)
    assert rig.guard.stop_reason(*rig.guard.facts()) is None
    marker(rig, "started", 2000)
    marker(rig, "finished", 59)
    stale(rig)
    assert rig.guard.stop_reason(*rig.guard.facts()) is None
    rig.clock.now += 1
    assert rig.guard.stop_reason(*rig.guard.facts()) == "harness_finished"


def test_stop_retries_until_stopped_and_zero_gpu_tasks(rig):
    stale(rig)
    calls = []

    async def delayed_stop(aid, environment):
        calls.append((aid, environment, rig.clock.ticks))
        rig.stub.apps[aid].state = 5
        if len(calls) == 1:
            # A successful CLI exit and STOPPED lifecycle are insufficient.
            return 0
        rig.stub.infos["ta-one"].finished_at = rig.clock.now
        return 0

    rig.guard.stopper = delayed_stop
    assert asyncio.run(rig.guard.run()) == 0
    assert calls == [("ap-one", "main", 0), ("ap-one", "main", 30)]
    result = dm.read_json(rig.args.state_dir / "deadman-stopped.json")
    assert result["attempts"] == 2
    assert rig.clock.sleeps == [15, 15]


def test_stop_command_failure_is_retried(rig):
    stale(rig)
    original = rig.guard.stopper
    calls = []

    async def flaky_stop(aid, environment):
        calls.append(rig.clock.ticks)
        if len(calls) == 1:
            raise ConnectionError("secret")
        return await original(aid, environment)

    rig.guard.stopper = flaky_stop
    assert asyncio.run(rig.guard.run()) == 0
    assert calls == [0, 30]


@pytest.mark.parametrize("unobservable", [False, True])
def test_unverified_stop_exits_three_at_fifteen_minutes(rig, unobservable, capsys):
    stale(rig)
    calls = []

    async def ineffective_stop(aid, environment):
        calls.append(rig.clock.ticks)
        if unobservable:
            rig.stub.errors = True
        return 0

    rig.guard.stopper = ineffective_stop
    assert asyncio.run(rig.guard.run()) == 3
    assert calls == list(range(0, 900, 30))
    assert rig.clock.ticks == 900
    stopped = dm.read_json(rig.args.state_dir / "deadman-stopped.json")
    assert stopped["verified"] is False
    assert stopped["attempts"] == 30
    assert "secret" not in capsys.readouterr().out


def test_missing_app_listing_uses_lifecycle_and_persists_known_tasks(rig):
    asyncio.run(rig.guard.observe())
    rig.stub.hidden = True
    rig.guard.reason = "harness_finished"
    assert asyncio.run(rig.guard.stop_until_verified()) == 0
    assert any(name == "lifecycle" for name, _ in rig.stub.requests)
    assert "ta-one" in rig.plane.tasks


def test_gpu_still_listed_prevents_verification_even_with_finished_timestamp(rig, monkeypatch):
    rig.stub.apps["ap-one"].state = 5
    rig.stub.infos["ta-one"].finished_at = rig.clock.now

    async def lagging_task_list(request):
        return NS(tasks=[NS(task_id="ta-one")])

    monkeypatch.setattr(rig.stub, "TaskList", lagging_task_list)
    assert asyncio.run(rig.guard.observe(verifying=True))
    assert not rig.plane.verified()


def test_filters_name_and_environment_and_stops_all_matching_apps(rig):
    stale(rig)
    rig.stub.apps["ap-two"] = NS(**vars(rig.stub.apps["ap-one"]))
    rig.stub.apps["ap-two"].app_id = "ap-two"
    rig.stub.apps["ap-unrelated"] = NS(**vars(rig.stub.apps["ap-one"]))
    rig.stub.apps["ap-unrelated"].app_id = "ap-unrelated"
    rig.stub.apps["ap-unrelated"].description = "other-app"
    assert asyncio.run(rig.guard.run()) == 0
    assert {aid for aid, _, _ in rig.stops} == {"ap-one", "ap-two"}
    assert all(request.environment_name == "main" for name, request in rig.stub.requests
               if name in {"apps", "tasks"})


def test_new_matching_app_during_stop_is_also_stopped(rig):
    stale(rig)
    original = rig.guard.stopper

    async def redeploy(aid, environment):
        if aid == "ap-one":
            rig.stub.apps["ap-two"] = NS(**vars(rig.stub.apps[aid]))
            rig.stub.apps["ap-two"].app_id = "ap-two"
        return await original(aid, environment)

    rig.guard.stopper = redeploy
    assert asyncio.run(rig.guard.run()) == 0
    assert {aid for aid, _, _ in rig.stops} == {"ap-one", "ap-two"}


def test_costs_count_gpus_enqueue_time_and_finished_tasks(rig):
    rig.guard.start -= 3600
    asyncio.run(rig.guard.observe())
    rig.stub.infos["ta-one"] = NS(enqueued_at=rig.guard.start - 600, started_at=rig.clock.now - 300,
                                  finished_at=rig.clock.now - 1800, gpu_type="L40S", gpu_config=NS(count=2))
    asyncio.run(rig.guard.observe())
    minutes, usd, bound = rig.guard.costs(rig.clock.now)
    assert minutes == 60
    assert usd == pytest.approx(3.4146)
    assert bound == pytest.approx(3.4146 + dm.CPU_MEMORY_PER_HOUR + 0.25)


def test_atomic_private_json_shapes_and_restart_accounting(rig):
    rig.guard.start -= 120
    rig.stub.infos["ta-one"].enqueued_at = rig.guard.start
    asyncio.run(rig.guard.observe())
    rig.guard.save_control()
    control = dm.read_json(rig.guard.control_path)
    assert {"at_utc", "round_start_unix", "apps", "containers", "gpu_minutes_upper_bound",
            "gpu_estimate_usd", "conservative_total_bound_usd", "hard_cap_usd", "gpu_minutes_limit",
            "guard_pid", "stop_reason", "scope", "heartbeat_age_seconds", "consecutive_failures"} <= control.keys()
    assert control["containers"][0]["container_id"] == "ta-one"
    assert control["gpu_minutes_upper_bound"] == 2
    restored = dm.Guard(rig.args, dm.ModalPlane(rig.args, NS(_stub=rig.stub), Requests()), wall=rig.clock.wall)
    assert restored.start == rig.guard.start
    assert restored.costs(rig.clock.now) == rig.guard.costs(rig.clock.now)
    stale(rig)
    assert asyncio.run(rig.guard.run()) == 0
    stopped = dm.read_json(rig.args.state_dir / "deadman-stopped.json")
    assert set(stopped) == {"reason", "at_utc", "attempts", "verified", "gpu_minutes", "usd_estimate"}
    assert isinstance(stopped["attempts"], int)
    assert isinstance(stopped["gpu_minutes"], float)
    for path in rig.args.state_dir.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(rig.args.state_dir.glob("*.tmp"))


def test_rejects_reusing_state_for_another_scope(rig):
    rig.guard.save_control()
    rig.args.app_name = "different-app"
    with pytest.raises(ValueError, match="state_scope_mismatch"):
        dm.Guard(rig.args, rig.plane)


@pytest.mark.parametrize("mode,contents,accepted", [
    (0o600, "MODAL_TOKEN_ID=fake\nMODAL_TOKEN_SECRET='synthetic secret'\n", True),
    (0o600, "export MODAL_TOKEN_ID=fake\nexport MODAL_TOKEN_SECRET=secret\n", True),
    (0o644, "MODAL_TOKEN_ID=fake\nMODAL_TOKEN_SECRET=secret\n", False),
    (0o600, "MODAL_TOKEN_ID=fake\n", False),
    (0o600, "MODAL_TOKEN_ID=fake\nMODAL_TOKEN_SECRET=secret\nPATH=evil\n", False),
])
def test_private_credentials_without_shell_execution(tmp_path, monkeypatch, mode, contents, accepted):
    monkeypatch.setattr(os, "environ", {"MODAL_OAUTH_REFRESH_TOKEN": "old", "PATH": "retained"})
    path = tmp_path / "tokens.env"
    path.write_text(contents)
    path.chmod(mode)
    if not accepted:
        with pytest.raises(ValueError):
            dm.load_credentials(path, "main")
        return
    dm.load_credentials(path, "main")
    assert os.environ["MODAL_TOKEN_ID"] == "fake"
    assert os.environ["MODAL_ENVIRONMENT"] == "main"
    assert os.environ["MODAL_CONFIG_PATH"] == "/dev/null"
    assert "MODAL_OAUTH_REFRESH_TOKEN" not in os.environ
    assert os.environ["PATH"] == "retained"


def test_credentials_reject_symlink(tmp_path):
    target = tmp_path / "target"
    target.write_text("MODAL_TOKEN_ID=fake\nMODAL_TOKEN_SECRET=secret")
    target.chmod(0o600)
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(OSError):
        dm.load_credentials(link, "main")


def test_wrong_workspace_cannot_list_or_stop_apps(rig, monkeypatch):
    class Workspace:
        name = "different-workspace"

        @classmethod
        def from_context(cls, **kwargs):
            return cls()

        async def hydrate(self):
            pass

    class Client:
        @staticmethod
        async def from_env():
            return NS(_stub=rig.stub)

    monkeypatch.setitem(sys.modules, "modal._workspace", NS(_Workspace=Workspace))
    monkeypatch.setitem(sys.modules, "modal.client", NS(_Client=Client))
    monkeypatch.setitem(sys.modules, "modal_proto", NS(api_pb2=Requests()))
    plane = dm.ModalPlane(rig.args)
    with pytest.raises(ValueError, match="workspace_mismatch"):
        asyncio.run(plane.observe())
    assert not rig.stub.requests
    assert plane.client is None


def test_stop_cli_is_noninteractive_scoped_and_discards_output(monkeypatch):
    calls = []

    class Process:
        returncode = None

        async def wait(self):
            self.returncode = 0
            return 0

    async def spawn(*args, **kwargs):
        calls.append((args, kwargs))
        return Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert asyncio.run(dm.stop_app("ap-synthetic", "main")) == 0
    assert calls == [((sys.executable, "-m", "modal", "app", "stop", "--yes", "ap-synthetic", "--env", "main"),
                      {"stdout": asyncio.subprocess.DEVNULL, "stderr": asyncio.subprocess.DEVNULL})]


def test_main_unexpected_guard_exception_exits_four_without_sensitive_output(rig, monkeypatch, capsys):
    rig.args.env_file.write_text("MODAL_TOKEN_ID=synthetic\nMODAL_TOKEN_SECRET=private-synthetic-secret\n")
    rig.args.env_file.chmod(0o600)
    monkeypatch.setattr(os, "environ", {})

    class CrashingGuard:
        def __init__(self, args, plane):
            assert os.environ["MODAL_TOKEN_ID"] == "synthetic"
            assert os.environ["MODAL_TOKEN_SECRET"] == "private-synthetic-secret"

        async def run(self):
            raise OSError("private-synthetic-secret")

    monkeypatch.setattr(dm, "Guard", CrashingGuard)
    previous_umask = os.umask(0o077)
    try:
        result = dm.main([
            "--run-root", str(rig.args.run_root), "--env-file", str(rig.args.env_file),
            "--heartbeat-file", str(rig.args.heartbeat_file), "--state-dir", str(rig.args.state_dir),
        ])
    finally:
        os.umask(previous_umask)
    assert result == 4
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [json.dumps({"event": "deadman_failed", "error_class": "OSError", "exit": 4})]
    assert captured.err == ""


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf"])
def test_cli_rejects_invalid_limits(rig, value):
    with pytest.raises(SystemExit):
        dm.parse_args(["--run-root", str(rig.args.run_root), "--env-file", str(rig.args.env_file),
                       "--heartbeat-file", str(rig.args.heartbeat_file), "--state-dir", str(rig.args.state_dir),
                       "--poll", value])


@pytest.mark.parametrize("custom_env", [None, "/srv/rag/private dir/token's-$(literal).env"])
def test_installer_commands_use_both_ssh_hops_and_valid_bash(tmp_path, custom_env):
    script = Path(dm.__file__).with_name("install_deadman.sh")
    subprocess.run(["bash", "-n", str(script)], check=True, capture_output=True, timeout=2)
    run8 = "1234abcd"
    arguments = ["bash", str(script), "commands", run8]
    if custom_env is not None:
        arguments.append(custom_env)
    result = subprocess.run(arguments, check=True, capture_output=True, text=True, timeout=2)
    lines = result.stdout.splitlines()
    assert len(lines) == 3
    assert not result.stderr
    subprocess.run(["bash", "-n"], input=result.stdout, text=True, check=True, capture_output=True, timeout=2)
    # Decode both quoting layers without ever invoking SSH or a remote command.
    for index, line in enumerate(lines):
        assert "root@72.60.95.72" in line and "root@100.84.70.7" in line and run8 in line
        if index == 1:
            assert line.startswith("while :; do ") and line.endswith("; sleep 30; done")
            line = line.removeprefix("while :; do ").removesuffix("; sleep 30; done")
        outer = shlex.split(line)
        assert outer[:4] == ["ssh", "-o", "BatchMode=yes", "root@72.60.95.72"]
        assert len(outer) == 5
        inner = shlex.split(outer[4])
        assert inner[:4] == ["ssh", "-o", "BatchMode=yes", "root@100.84.70.7"]
        assert len(inner) == 5
        payload = shlex.split(inner[4])
        root = f"/srv/rag/.tools/ac8p12-{run8}"
        if index == 1:
            assert payload == ["touch", "--", f"{root}/laptop-heartbeat"]
        else:
            assert payload == ["/srv/rag/tools/modal_ops/install_deadman.sh",
                               "install" if index == 0 else "uninstall", run8,
                               custom_env or f"{root}/deadman.env"]
