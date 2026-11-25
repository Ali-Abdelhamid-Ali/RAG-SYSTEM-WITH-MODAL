"""``prepare2``: generic, one-flow, offline plan, gated run, no warm floor, no extra model.

``modal`` is replaced by a recording stub, and every operation that would
contact Modal is an injected fake.  The names oracle does not share prepare2's
parser: it *executes* every module under ``scr/gpu_modal`` that imports Modal
against the stub and records the names actually passed to ``modal.App``,
``modal.Volume.from_name`` and ``modal.Secret.from_name``.
"""

from __future__ import annotations

import importlib
import inspect
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import types

import pytest
import yaml

REPOSITORY = Path(__file__).resolve().parents[3]
GPU_MODAL = REPOSITORY / "scr" / "gpu_modal"
SERVING_ENV_PREFIXES = ("RAG_QUERY_", "BGE_SERVER_", "HYBRID_BGE_SERVER_", "RERANKER_SERVER_", "MODAL_")
PREPARE2_FILES = ("prepare2.py", "prepare2_modal.py")
WORKSPACE_SENTINEL = "sentinel-workspace-7f3a"
TOKEN_ID = "wk-TestTokenId123"
TOKEN_SECRET = "ws-NeverPrintThisSecret456"


class _Recorder:
    """Accepts any Modal call, records it, and passes decorated objects through."""

    def __init__(self, log: list, label: str) -> None:
        self._log = log
        self._label = label

    def __getattr__(self, name: str) -> "_Recorder":
        if name.startswith("__"):
            raise AttributeError(name)
        return _Recorder(self._log, f"{self._label}.{name}")

    def __call__(self, *args, **kwargs):
        if len(args) == 1 and not kwargs and (inspect.isfunction(args[0]) or inspect.isclass(args[0])):
            if self._label.endswith(".function()") and inspect.isfunction(args[0]):
                return _RemoteFunction(self._log, args[0])
            return args[0]
        self._log.append((self._label, args, kwargs))
        return _Recorder(self._log, f"{self._label}()")

    def __enter__(self) -> "_Recorder":
        self._log.append((f"{self._label}.__enter__", (), {}))
        return self

    def __exit__(self, *_exc) -> bool:
        return False


class _RemoteFunction:
    def __init__(self, log: list, function) -> None:
        self._log = log
        self.local = function
        self.__name__ = function.__name__

    def remote(self, *args, **kwargs):
        self._log.append((f"remote:{self.__name__}", args, kwargs))
        return {"key": args[0]["key"], "status": "stubbed"}


def _modal_stub(log: list, *, local: bool = False) -> types.ModuleType:
    stub = types.ModuleType("modal")
    root = _Recorder(log, "modal")
    for name in ("App", "Image", "Volume", "Secret", "Server", "Workspace", "enter", "exit", "concurrent", "enable_output", "fastapi_endpoint", "Period", "Dict", "method"):
        setattr(stub, name, getattr(root, name))
    stub.is_local = lambda: local
    return stub


@pytest.fixture
def isolated_modules(monkeypatch):
    """Drop every ``scr.gpu_modal`` module imported under the stub afterwards."""

    for name in tuple(os.environ):
        if name.startswith(SERVING_ENV_PREFIXES):
            monkeypatch.delenv(name)
    before = set(sys.modules)
    saved = {name: module for name, module in sys.modules.items() if name.startswith("scr.gpu_modal")}
    missing = object()
    links = []
    for name in saved:
        parent_name, _, child = name.rpartition(".")
        parent = sys.modules.get(parent_name)
        if parent is not None:
            links.append((parent, child, getattr(parent, child, missing)))
    for name in saved:
        del sys.modules[name]
    yield
    for name in set(sys.modules) - before:
        if name.startswith("scr.gpu_modal"):
            sys.modules.pop(name, None)
    sys.modules.update(saved)
    for parent, child, value in links:
        if value is missing:
            if hasattr(parent, child):
                delattr(parent, child)
        else:
            setattr(parent, child, value)


def _load(monkeypatch, log: list | None = None, *, local: bool = False):
    log = [] if log is None else log
    monkeypatch.setitem(sys.modules, "modal", _modal_stub(log, local=local))
    for name in ("scr.gpu_modal.prepare2", "scr.gpu_modal.prepare2_modal"):
        sys.modules.pop(name, None)
    return importlib.import_module("scr.gpu_modal.prepare2"), log


def _executed_modal_names(monkeypatch) -> dict[str, set[str]]:
    """Run every Modal-importing serving module against the stub; collect real names."""

    names = {"App": set(), "Volume": set(), "Secret": set()}
    for path in sorted(GPU_MODAL.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "\nimport modal\n" not in text or path.name in PREPARE2_FILES:
            continue
        log: list = []
        monkeypatch.setitem(sys.modules, "modal", _modal_stub(log))
        dotted = ".".join(path.relative_to(GPU_MODAL.parents[1]).with_suffix("").parts)
        sys.modules.pop(dotted, None)
        importlib.import_module(dotted)
        for label, args, _kwargs in log:
            for kind, call in (("App", "modal.App"), ("Volume", "modal.Volume.from_name"), ("Secret", "modal.Secret.from_name")):
                if label == call and args and isinstance(args[0], str):
                    names[kind].add(args[0])
    return names


def _table():
    return importlib.import_module("scr.gpu_modal.account_names")


# --- fake operations ----------------------------------------------------------

class FakeOps:
    """Records every call; contacts nothing."""

    def __init__(self, *, urls: dict | None = None, listed: dict | None = None, deploy_code: int = 0,
                 runtime_code: int = 0, verify_code: int = 0) -> None:
        self.calls: list[tuple] = []
        self.deployed_env: dict[str, dict] = {}
        self.urls = urls if urls is not None else {
            ("rag-query-path-inference", "QueryPathServer"): "https://ws--rag-query-path-inference.modal.run/",
        }
        self.listed = dict(listed or {})
        self.deploy_code = deploy_code
        self.runtime_code = runtime_code
        self.verify_code = verify_code

    def operations(self, module):
        return module.Operations(
            identity=self.identity, prepare=self.prepare, deploy=self.deploy, server_url=self.server_url,
            proxy_tokens=self.proxy_tokens, create_proxy_token=self.create_proxy_token,
            verify_load=self.verify_load, runtime_check=self.runtime_check,
        )

    def identity(self):
        self.calls.append(("identity",))
        return {"workspace": WORKSPACE_SENTINEL, "profile": WORKSPACE_SENTINEL, "credentials": "profile", "environment": "default"}

    def prepare(self, specs, force):
        self.calls.append(("prepare", tuple(spec.key for spec in specs)))
        self.prepared = list(specs)
        return [{"key": spec.key, "status": "stubbed"} for spec in specs]

    def deploy(self, serving, environment):
        self.calls.append(("deploy", serving.app_name))
        self.deployed_env[serving.app_name] = dict(environment)
        return self.deploy_code

    def server_url(self, app_name, server_class):
        self.calls.append(("server_url", app_name, server_class))
        return self.urls[(app_name, server_class)]

    def proxy_tokens(self):
        self.calls.append(("proxy_tokens",))
        return dict(self.listed)

    def create_proxy_token(self, label):
        self.calls.append(("create_proxy_token", label))
        self.listed[TOKEN_ID] = False
        return TOKEN_ID, TOKEN_SECRET

    def verify_load(self, command, environment, timeout):
        self.calls.append(("verify_load", tuple(command), timeout))
        self.verify_environment = dict(environment)
        return self.verify_code

    def runtime_check(self):
        self.calls.append(("runtime_check",))
        return self.runtime_code


class ForbiddenOps:
    def __getattr__(self, name):
        raise AssertionError(f"operation {name} must not run")


def _forbidden(module):
    def fail(*_args, **_kwargs):
        raise AssertionError("no Modal operation may run")
    return module.Operations(*(fail,) * 8)


class _Out:
    def __init__(self) -> None:
        self.text = ""

    def write(self, value: str) -> None:
        self.text += value

    def flush(self) -> None:
        pass


def _run(module, monkeypatch, tmp_path, argv, ops, *, environ=None, ask=None, interactive=False, ready=True):
    monkeypatch.setattr(module, "PREPARE2_READY", ready)
    out = _Out()
    code = module.main(argv, ops=ops, out=out, environ=environ or {}, ask=ask, interactive=interactive,
                       endpoints_file=tmp_path / ".modal-endpoints.runtime.env",
                       proxy_token_file=tmp_path / ".modal-proxy-token.runtime.env")
    return code, out.text


# --- names ------------------------------------------------------------------

def test_prepare2_prepares_and_deploys_exactly_what_the_name_table_says(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    table = _table()
    plan = module.build_plan(environ={})

    assert [item["name"] for item in plan["volumes"]] == list(table.VOLUMES)
    assert plan["modal_secrets_expected"] == list(table.SECRETS)
    assert [item["app"] for item in plan["deploy"]] == list(table.SERVING_APPS)
    assert plan["deploy"][0]["app"] == table.LIVE_APP and plan["deploy"][0]["live"]
    assert {(item["volume"], item["path"]) for item in plan["artifacts"]} == {
        (volume, folder) for volume, folders in table.VOLUME_FOLDERS.items() for folder in folders
    }
    medmo = next(item for item in plan["artifacts"] if item["kind"] == module.KIND_MEDMO_REQUANTIZE)
    assert tuple(medmo["required_files"]) == table.VOLUME_FILES[(medmo["volume"], medmo["path"])]


def test_the_volumes_the_ephemeral_app_mounts_follow_the_table(monkeypatch, isolated_modules) -> None:
    table = _table()
    monkeypatch.setattr(table, "VOLUMES", ("medmo-model", "rag-models-from-inventory"))
    module, log = _load(monkeypatch)
    assert not [label for label, _a, _k in log if label.startswith("modal.")]  # importing prepare2 touches nothing

    remote = importlib.import_module("scr.gpu_modal.prepare2_modal")

    created = [args[0] for label, args, kwargs in log if label == "modal.Volume.from_name" and kwargs.get("create_if_missing")]
    assert created == ["medmo-model", "rag-models-from-inventory"]
    assert {mount.rsplit("/", 1)[1] for mount in remote.volumes} == set(table.VOLUMES)
    assert [args[0] for label, args, _k in log if label == "modal.App"] == [table.PREPARE2_APP] * 2  # downloads, GPU fallback
    problems = module.account_mismatches()
    assert any("table has 'rag-models-from-inventory'" in problem for problem in problems)
    assert any("code declares 'rag-models'" in problem for problem in problems)


def test_the_name_table_and_its_exclusions_equal_what_the_serving_code_actually_declares(monkeypatch, isolated_modules) -> None:
    """Executed, not parsed: deployed ∪ intentionally excluded == every serving app in the code."""

    module, _log = _load(monkeypatch)
    table = _table()
    executed = _executed_modal_names(monkeypatch)

    assert not set(table.SERVING_APPS) & set(table.INTENTIONALLY_NOT_RECREATED)
    assert executed["Volume"] == set(table.VOLUMES)
    assert executed["Secret"] == set(table.SECRETS)
    assert executed["App"] == (set(table.SERVING_APPS) | set(table.INTENTIONALLY_NOT_RECREATED)
                               | set(table.AUXILIARY_APPS) | set(table.PREPARATION_APPS))
    assert table.PREPARE2_APP not in executed["App"] and not set(table.RETIRED_APPS) & executed["App"]
    assert module.account_mismatches() == []
    # anti-vacuity: the live app and its diagnostic since the standalone apps were deleted (2026-10-11)
    assert len(executed["Volume"]) >= 2 and executed["App"] >= {table.LIVE_APP, *table.AUXILIARY_APPS}


def test_no_account_workspace_or_environment_name_is_stored_or_required(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    table = _table()
    assert not [name for name in vars(table) if any(word in name.upper() for word in ("WORKSPACE", "ACCOUNT", "PROFILE", "ENVIRONMENT"))
                and name.isupper()]
    sources = "\n".join((GPU_MODAL / name).read_text(encoding="utf-8") for name in (*PREPARE2_FILES, "account_names.py"))
    for forbidden in ("--confirm-new-account", "environment_name=", '"-e"', "MODAL_ENVIRONMENT:"):
        assert forbidden not in sources
    run_options = {action.dest for action in module._parser()._subparsers._group_actions[0].choices["run"]._actions}
    assert not {"workspace", "account", "confirm_new_account", "environment"} & run_options


@pytest.mark.parametrize("attribute, value, expected", [
    ("VOLUMES", ("Medmo-model", "rag-models"), ["volume: spelling differs -- table 'Medmo-model'", "vs code 'medmo-model' (scr/gpu_modal/"]),
    ("VOLUME_FOLDERS", {"medmo-model": ("MedMO_8B_Next_FP8",), "rag-models": ("source/bge-m3", "source/bge-reranker-v2-m3")},
     ["folder in medmo-model: spelling differs -- table 'MedMO_8B_Next_FP8'", "vs code 'MedMO-8B-Next-FP8' (scr/gpu_modal/query_path_inference/runtime.py:"]),
    ("SERVING_APPS", ("rag-query-path-inference", "rag-extra-app"),
     ["serving app: table has 'rag-extra-app' (scr/gpu_modal/account_names.py)"]),
    ("INTENTIONALLY_NOT_RECREATED", {"rag-query-path-inference": "planted exclusion of the live app"},
     ["serving app: 'rag-query-path-inference' is both deployed and excluded"]),
    ("INTENTIONALLY_NOT_RECREATED", {"bge-m3-hybrid-inference": "planted exclusion of a deleted app"},
     ["not-recreated app: table lists 'bge-m3-hybrid-inference'", "the code declares no such serving app"]),
    ("VOLUME_FOLDERS", {"medmo-model": ("MedMO-8B-FP8",),
                        "rag-models": ("source/bge-m3", "source/bge-m3-hybrid-5617a9f61b028005", "source/bge-reranker-v2-m3")},
     ["folder in rag-models: table has 'source/bge-m3-hybrid-5617a9f61b028005'"]),
    ("SECRETS", ("hf-token",), ["secret: table has 'hf-token' (scr/gpu_modal/account_names.py)"]),
    ("PREPARATION_APPS", ("medmo-8b-fp8-preparation",),
     ["preparation app: table has 'medmo-8b-fp8-preparation' (scr/gpu_modal/account_names.py)"]),
    ("ENDPOINT_VARIABLES", {"MEDMO_SERVER_URL": "rag-query-path-inference", "BGE_SERVER_URL": "rag-query-path-inference",
                            "RERANKER_SERVER_URL": "rag-query-path-inference", "HYBRID_BGE_SERVER_URL": "bge-m3-hybrid-inference"},
     ["endpoint: HYBRID_BGE_SERVER_URL points at 'bge-m3-hybrid-inference', which run does not deploy"]),
    ("ENDPOINT_VARIABLES", {"MEDMO_SERVER_URL": "rag-query-path-inference", "BGE_SERVER_URL": "rag-query-path-inference",
                            "RERANKER_SERVER_URL": "rag-query-path-inference"},
     ["gateway upstream variable: code declares 'HYBRID_BGE_SERVER_URL'"]),
])
def test_a_table_that_disagrees_with_the_code_is_reported_and_blocks_a_run(
    monkeypatch, isolated_modules, tmp_path, attribute, value, expected,
) -> None:
    module, log = _load(monkeypatch)
    monkeypatch.setattr(module.ACCOUNT, attribute, value)

    problems = module.account_mismatches()
    assert [problem for problem in problems if all(fragment in problem for fragment in expected)], problems
    out = _Out()
    assert module.main(["plan"], ops=_forbidden(module), out=out, environ={}) == module.EXIT_FAILED
    assert "MISMATCHES" in out.text
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module))
    assert code == module.EXIT_REFUSED and "REFUSED" in text
    assert log == []


def test_the_names_follow_a_rename_in_the_serving_code(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    scratch = tmp_path / "scr" / "gpu_modal"
    for path in module.serving_sources() + sorted(GPU_MODAL.glob("*/prepare.py")):
        target = scratch / path.relative_to(GPU_MODAL)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    deployment = scratch / "query_path_inference" / "deployment.py"
    source = deployment.read_text(encoding="utf-8")
    assert source.count('"medmo-model"') == 1 and source.count('APP_NAME = "rag-query-path-inference"') == 1
    deployment.write_text(
        source.replace('"medmo-model"', '"medmo-model-renamed"')
        .replace('APP_NAME = "rag-query-path-inference"', 'APP_NAME = "rag-query-renamed"'),
        encoding="utf-8",
    )

    renamed = module.discover_account_names(scratch)

    assert "medmo-model-renamed" in renamed.volumes and "medmo-model" not in renamed.volumes
    assert renamed.live_app.app_name == "rag-query-renamed"
    assert renamed.live_app.server_class == "QueryPathServer"
    assert renamed.auxiliary_app_names == {"rag-query-renamed-diagnostic"}
    assert ("medmo-model-renamed", "/weights/medmo") in renamed.live_app.volumes
    problems = module.account_mismatches(renamed, module.build_artifacts(renamed))
    assert any("table has 'medmo-model'" in problem for problem in problems)
    assert any("code declares 'medmo-model-renamed' (scr/gpu_modal/query_path_inference/deployment.py:29)" in problem for problem in problems)
    assert any("'rag-query-renamed'" in problem for problem in problems)


def test_artifacts_are_exactly_the_folders_the_deployed_apps_read(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    from scr.gpu_modal.query_path_inference.runtime import default_query_model_paths

    table = _table()
    paths = default_query_model_paths()
    specs = {(spec.volume, spec.path): spec for spec in module.build_artifacts()}
    live = dict(module.NAMES.live_app.volumes)
    reads = {(volume, str(Path(path).relative_to(live[volume])))
             for path in (paths.medmo_model, paths.embedding_model, paths.reranker_model)
             for volume in live if str(path).startswith(live[volume] + "/")}
    for app in module.NAMES.deployed_apps:
        if not app.live:
            ((volume, mount),) = app.volumes
            reads.add((volume, str(Path(app.model_path).relative_to(mount))))
    assert set(specs) == reads
    contract = json.loads(paths.contract_manifest.read_text())
    revisions = {spec.path: spec.revision for spec in specs.values()}
    assert revisions["source/bge-m3"] == contract["embedding"]["revision"]
    assert revisions["source/bge-reranker-v2-m3"] == contract["reranker"]["revision"]
    consumers = [consumer.split(":", 1)[0] for spec in specs.values() for consumer in spec.consumers]
    assert set(consumers) == set(table.SERVING_APPS)  # an excluded app never contributes an artifact


def test_an_excluded_app_is_never_deployed_and_never_shapes_preparation(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    table = _table()
    ops = FakeOps()
    code, _text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_OK
    deployed = [call[1] for call in ops.calls if call[0] == "deploy"]
    assert deployed == list(table.SERVING_APPS)
    assert not set(deployed) & set(table.INTENTIONALLY_NOT_RECREATED)
    for spec in ops.prepared:
        assert not [consumer for consumer in spec.consumers if consumer.split(":", 1)[0] in table.INTENTIONALLY_NOT_RECREATED]
        if spec.provenance_package:  # written only for a deployed standalone app
            assert spec.provenance_package in {app.package for app in module.NAMES.deployed_apps}
    reranker = next(spec for spec in ops.prepared if spec.key == "bge-reranker-v2-m3")
    assert reranker.provenance_package is None


def test_unread_repository_paths_are_never_downloaded(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    calls: list = []
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda **kwargs: calls.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    specs = {spec.key: spec.to_dict() for spec in module.build_artifacts()}

    module.downloader_for(specs["bge-m3"])("BAAI/bge-m3", "r", tmp_path)

    assert calls[0]["ignore_patterns"] == ["onnx/*", "imgs/*"] and calls[0]["allow_patterns"] is None
    assert specs["MedMO-8B-Next-FP8"]["kind"] == module.KIND_MEDMO_REQUANTIZE


def test_every_endpoint_variable_maps_to_a_deployed_app_that_serves_the_route(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    table = _table()
    gateway = set(module.gateway_account_variables())
    assert set(table.ENDPOINT_VARIABLES) == gateway - {table.PROXY_TOKEN_VARIABLE}
    assert table.PROXY_TOKEN_VARIABLE in gateway
    assert set(table.ENDPOINT_VARIABLES.values()) == set(table.SERVING_APPS)
    for variable, app_name in table.ENDPOINT_VARIABLES.items():
        app = module.NAMES.app(app_name)
        assert module._serves_route(app, table.ENDPOINT_ROUTES[variable]), variable
    assert module.endpoint_mismatches() == []


def test_one_app_serves_every_gateway_route_and_the_duplicate_folder_is_listed_not_prepared(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    table = _table()
    plan = module.build_plan(environ={})

    assert [item["app"] for item in plan["deploy"]] == ["rag-query-path-inference"]
    assert set(table.ENDPOINT_VARIABLES.values()) == {"rag-query-path-inference"}
    assert plan["deploy"][0]["gateway_variables"] == sorted(table.ENDPOINT_VARIABLES)
    assert plan["intentionally_not_recreated"] == []  # the standalone apps were deleted from the code (2026-10-11)
    duplicate = "source/bge-m3-hybrid-5617a9f61b028005"
    assert ("rag-models", duplicate) not in {(item["volume"], item["path"]) for item in plan["artifacts"]}
    (unserved,) = [item for item in plan["unserved_paths_not_recreated"] if item["path"] == duplicate]
    assert unserved["volume"] == "rag-models" and "duplicate of source/bge-m3" in unserved["reason"]
    assert f"not prepared: rag-models:{duplicate}" in module.render_plan(plan)
    proof = plan["deploy"][0]["settings_with_forced_env"]
    assert (proof["min_containers"], proof["scaledown_window_seconds"]) == (0, 300)
    assert "idle scale-down 300 s" in module.render_plan(plan)


def test_a_deploy_env_without_the_approved_scale_down_window_is_refused(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    forced = module.scale_to_zero_overrides
    monkeypatch.setattr(module, "scale_to_zero_overrides",
                        lambda app: {key: value for key, value in forced(app).items() if not key.endswith("SCALEDOWN_WINDOW_SECONDS")})

    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module))

    assert code == module.EXIT_REFUSED and "approved idle scale-down" in text


def test_prepare2_carries_no_cost_estimate_or_cap() -> None:
    # Owner decision 2026-11-01: no cost cap, ledger or budget anywhere.
    # prepare2 keeps its scale-to-zero proof and the runtime check only.
    source = (GPU_MODAL / "prepare2.py").read_text(encoding="utf-8")
    for removed in ("USD_PER", "COST_SOURCE", "max-gpu-usd", "cost_estimate", "render_cost"):
        assert removed not in source, removed


# --- importing, plan and gating ----------------------------------------------

def _blocked_modal_env(tmp_path) -> dict:
    blocker = tmp_path / "blocker" / "modal"
    blocker.mkdir(parents=True)
    (blocker / "__init__.py").write_text('raise ImportError("modal is blocked in this test")\n', encoding="utf-8")
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": str(blocker.parent)}


@pytest.mark.parametrize("argv", [["--help"], ["plan"], ["plan", "--json"]])
def test_help_and_plan_run_as_a_module_with_modal_unimportable(tmp_path, argv) -> None:
    env = _blocked_modal_env(tmp_path)
    oracle = subprocess.run([sys.executable, "-c", "import modal"], env=env, cwd=REPOSITORY, capture_output=True, timeout=60)
    assert oracle.returncode != 0  # the blocker really blocks

    completed = subprocess.run([sys.executable, "-m", "scr.gpu_modal.prepare2", *argv], env=env, cwd=REPOSITORY,
                               capture_output=True, text=True, timeout=120)

    assert completed.returncode == 0, completed.stderr[-2000:]
    if argv[0] == "plan":
        assert "contacts_modal" in completed.stdout or "were not contacted" in completed.stdout


def test_an_unreleased_run_refuses_before_any_modal_call_as_a_module(tmp_path) -> None:
    completed = subprocess.run([sys.executable, "-m", "scr.gpu_modal.prepare2", "run", "--yes"], env=_blocked_modal_env(tmp_path),
                               cwd=REPOSITORY, capture_output=True, text=True, timeout=120)
    source = (GPU_MODAL / "prepare2.py").read_text(encoding="utf-8")
    if "\nPREPARE2_READY = False\n" in source:
        assert completed.returncode == 2 and "not released" in completed.stdout
    else:  # released: with Modal blocked it still refuses, before printing a workspace
        assert completed.returncode == 2 and "Active Modal workspace" not in completed.stdout


def _counting_modal_env(tmp_path) -> tuple[dict, Path]:
    """A ``modal`` package that records its own import and every attribute use."""

    record = tmp_path / "modal-calls.log"
    package = tmp_path / "counting" / "modal"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(
        "import pathlib\n"
        f"_LOG = pathlib.Path({str(record)!r})\n"
        "with _LOG.open('a') as _handle:\n"
        "    _handle.write('import\\n')\n"
        "def __getattr__(name):\n"
        "    with _LOG.open('a') as handle:\n"
        "        handle.write(f'attribute {name}\\n')\n"
        "    raise AttributeError(name)\n",
        encoding="utf-8",
    )
    return {"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path), "PYTHONPATH": str(package.parent)}, record


def test_an_unreleased_run_makes_zero_modal_calls_in_a_subprocess(tmp_path) -> None:
    env, record = _counting_modal_env(tmp_path)
    oracle = subprocess.run([sys.executable, "-c", "import modal"], env=env, cwd=REPOSITORY, timeout=60)
    assert oracle.returncode == 0 and record.read_text() == "import\n"  # the counter counts
    record.unlink()

    forced = ("import sys; from scr.gpu_modal import prepare2 as p; p.PREPARE2_READY = False; "
              "sys.exit(p.main(['run', '--yes']))")
    completed = subprocess.run([sys.executable, "-c", forced], env=env, cwd=REPOSITORY, capture_output=True, text=True, timeout=120)

    assert completed.returncode == 2 and "not released" in completed.stdout, completed.stderr[-2000:]
    assert not record.exists()  # modal was never even imported


def test_as_a_module_run_with_the_gate_closed_makes_zero_modal_calls(tmp_path) -> None:
    source = (GPU_MODAL / "prepare2.py").read_text(encoding="utf-8")
    if "\nPREPARE2_READY = False\n" not in source:
        pytest.skip("prepare2 is released; the forced-gate subprocess test above still holds")
    env, record = _counting_modal_env(tmp_path)
    completed = subprocess.run([sys.executable, "-m", "scr.gpu_modal.prepare2", "run", "--yes"], env=env, cwd=REPOSITORY,
                               capture_output=True, text=True, timeout=120)
    assert completed.returncode == 2 and "not released" in completed.stdout
    assert not record.exists()


def test_the_run_path_rechecks_the_gate_before_importing_modal(monkeypatch, isolated_modules) -> None:
    module, log = _load(monkeypatch)
    monkeypatch.setattr(module, "PREPARE2_READY", False)
    with pytest.raises(module.Refused):
        module._real_prepare(module.build_artifacts(), False)
    assert log == [] and "scr.gpu_modal.prepare2_modal" not in sys.modules


class _App:
    """A distinct, labelled stand-in for one ephemeral app."""

    def __init__(self, log: list, label: str) -> None:
        self._log, self._label = log, label

    def run(self):
        self._log.append((f"{self._label}.run", (), {}))
        return _Recorder(self._log, f"{self._label}.run()")


def _run_prepare(module, monkeypatch, log: list, specs) -> tuple[list, list]:
    """Run ``_real_prepare`` with the two apps replaced by labelled stand-ins; record the snapshot seen."""

    monkeypatch.setattr(module, "PREPARE2_READY", True)
    remote = importlib.import_module("scr.gpu_modal.prepare2_modal")  # stub modal, is_local() False
    monkeypatch.setattr(remote, "app", _App(log, "download_app"))
    monkeypatch.setattr(remote, "requantize_app", _App(log, "requantize_app"))
    snapshots: list = []
    for name in ("prepare_artifact", "requantize_artifact"):
        function = getattr(remote, name)
        original = function.remote

        def remote_call(spec, force, _original=original):
            snapshots.append(module.SOURCE_SNAPSHOT)
            return _original(spec, force)

        monkeypatch.setattr(function, "remote", remote_call)
    return module._real_prepare(specs, False), snapshots


def test_the_default_path_downloads_then_quantizes_from_one_snapshot(monkeypatch, isolated_modules) -> None:
    module, log = _load(monkeypatch)

    results, snapshots = _run_prepare(module, monkeypatch, log, module.build_artifacts())

    assert [result["status"] for result in results] == ["stubbed"] * 3
    assert [label for label, _a, _k in log if label.endswith(".run")] == ["download_app.run", "requantize_app.run"]
    assert [label for label, _a, _k in log if label.startswith("remote:")] == (
        ["remote:prepare_artifact"] * 2 + ["remote:requantize_artifact"])
    assert len(set(snapshots)) == 1 and "prepare2-source-" in str(snapshots[0])
    assert (snapshots[0] is not None) and not snapshots[0].exists()  # a private copy, removed after the run
    assert module.SOURCE_SNAPSHOT is None


def test_the_requantize_path_alone_runs_the_gpu_app(monkeypatch, isolated_modules) -> None:
    module, log = _load(monkeypatch)
    specs = [spec for spec in module.build_artifacts() if spec.kind == module.KIND_MEDMO_REQUANTIZE]

    _run_prepare(module, monkeypatch, log, specs)

    assert [label for label, _a, _k in log if label.endswith(".run")] == ["requantize_app.run"]
    assert [label for label, _a, _k in log if label.startswith("remote:")] == ["remote:requantize_artifact"]


def test_the_source_snapshot_is_a_private_copy_of_the_gpu_modal_tree(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    root, digest = module.take_source_snapshot(tmp_path / "a")
    _root, again = module.take_source_snapshot(tmp_path / "b")
    copied = root / "scr" / "gpu_modal"

    assert digest == again
    assert (copied / "prepare2.py").read_bytes() == (GPU_MODAL / "prepare2.py").read_bytes()
    assert (copied / "query_path_inference" / "medmo_model.json").is_file()
    assert not list(copied.rglob("__pycache__"))
    (copied / "prepare2.py").write_text("changed", encoding="utf-8")  # the snapshot, never the working tree
    assert (GPU_MODAL / "prepare2.py").read_text(encoding="utf-8") != "changed"
    with pytest.raises(RuntimeError, match="source snapshot"):
        module.with_source_snapshot(object())


@pytest.mark.parametrize("leftover", ["empty", "partial"])
def test_a_rerun_over_existing_empty_or_partial_volumes_prepares_without_error(monkeypatch, isolated_modules, tmp_path, leftover) -> None:
    module, _log = _load(monkeypatch)
    for spec in (spec.to_dict() for spec in module.build_artifacts() if spec.kind == module.KIND_SNAPSHOT):
        target = tmp_path / spec["path"]
        target.mkdir(parents=True)
        if leftover == "partial":
            (target / "config.json").write_text("{}", encoding="utf-8")
        assert module.prepare_artifact_at(spec, tmp_path, download=_fake_hub([]))["status"] == "prepared"
        assert module.prepare_artifact_at(spec, tmp_path, download=_fake_hub([]))["status"] == "skipped"


def test_the_readiness_switch_is_checked_before_anything_else(monkeypatch, isolated_modules, tmp_path) -> None:
    module, log = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module), ready=False)
    assert code == module.EXIT_REFUSED and "not released" in text and log == []


@pytest.mark.parametrize("argv", [["plan"], ["plan", "--json"], ["plan", "--verify-load"]])
def test_plan_contacts_nothing(monkeypatch, isolated_modules, argv) -> None:
    module, log = _load(monkeypatch)
    out = _Out()

    assert module.main(argv, ops=_forbidden(module), out=out, environ={}) == module.EXIT_OK

    assert log == [] and "scr.gpu_modal.prepare2_modal" not in sys.modules
    if "--json" in argv:
        assert json.loads(out.text)["contacts_modal"] is False
    else:
        assert "Modal and Hugging Face were not contacted" in out.text
        # No empty "Superseded (...): " line once no preparation app is left (account_names.PREPARATION_APPS).
        assert ("Superseded" in out.text) == bool(module.NAMES.preparation_apps)


def test_a_run_without_yes_and_without_a_terminal_refuses_before_contact(monkeypatch, isolated_modules, tmp_path) -> None:
    module, log = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path, ["run"], _forbidden(module), interactive=False)
    assert code == module.EXIT_REFUSED and "--yes" in text and log == []


def test_an_interactive_run_shows_the_account_and_needs_an_explicit_yes(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    for answer in ("", "n", "no", "yes please"):
        ops = FakeOps()
        code, text = _run(module, monkeypatch, tmp_path, ["run"], ops.operations(module), interactive=True, ask=lambda _p, a=answer: a)
        assert code == module.EXIT_REFUSED and WORKSPACE_SENTINEL in text
        assert [call[0] for call in ops.calls] == ["identity"]
    ops = FakeOps()
    code, _text = _run(module, monkeypatch, tmp_path, ["run"], ops.operations(module), interactive=True, ask=lambda _p: "y")
    assert code == module.EXIT_OK and ("prepare",) == ops.calls[1][:1]


# --- the full run -------------------------------------------------------------

def test_a_run_prepares_deploys_scale_to_zero_writes_urls_and_a_private_token(monkeypatch, isolated_modules, tmp_path) -> None:
    module, log = _load(monkeypatch)
    ops = FakeOps()
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))

    assert code == module.EXIT_OK, text
    assert [call[0] for call in ops.calls] == [
        "identity", "prepare", "deploy", "server_url", "proxy_tokens", "create_proxy_token",
        "proxy_tokens", "runtime_check",
    ]
    assert [call[1] for call in ops.calls if call[0] == "deploy"] == ["rag-query-path-inference"]
    assert ops.calls[1][1] == tuple(spec.key for spec in module.build_artifacts())
    endpoints = tmp_path / ".modal-endpoints.runtime.env"
    lines = [line for line in endpoints.read_text().splitlines() if line and not line.startswith("#")]
    assert lines == [
        "BGE_SERVER_URL=https://ws--rag-query-path-inference.modal.run",
        "HYBRID_BGE_SERVER_URL=https://ws--rag-query-path-inference.modal.run",
        "MEDMO_SERVER_URL=https://ws--rag-query-path-inference.modal.run",
        "RERANKER_SERVER_URL=https://ws--rag-query-path-inference.modal.run",
    ]
    token = tmp_path / ".modal-proxy-token.runtime.env"
    assert stat.S_IMODE(token.stat().st_mode) == 0o600 and stat.S_IMODE(endpoints.stat().st_mode) == 0o600
    assert f"MODAL_PROXY_TOKEN={TOKEN_ID}.{TOKEN_SECRET}" in token.read_text()
    assert TOKEN_SECRET not in text and TOKEN_ID not in text and TOKEN_SECRET not in endpoints.read_text()
    for written in (endpoints, token):  # the account name is shown, never stored
        assert WORKSPACE_SENTINEL not in written.read_text()
    assert WORKSPACE_SENTINEL in text
    assert module.START_COMMAND in text
    assert log == []  # nothing reached the (stubbed) Modal SDK outside the injected operations


def test_no_warm_floor_is_deployed_whatever_the_local_environment_says(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    warm = {"RAG_QUERY_MIN_CONTAINERS": "1", "RAG_QUERY_ALLOW_SCALE_TO_ZERO": "false", "RAG_QUERY_BUFFER_CONTAINERS": "1",
            "RAG_QUERY_SCALEDOWN_WINDOW_SECONDS": "1200", "UNRELATED": "kept",
            # Plan 2026-11-24: a capacity-experiment name left in the shell never reaches production.
            "RAG_QUERY_MODAL_APP_NAME": "rag-query-path-inference-exp"}
    ops = FakeOps()
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module), environ=warm)

    assert code == module.EXIT_OK, text
    assert set(ops.deployed_env) == {"rag-query-path-inference"}  # one app, one L4
    live = QueryPathSettings.from_env(ops.deployed_env["rag-query-path-inference"])
    assert (live.min_containers, live.buffer_containers, live.allow_scale_to_zero) == (0, 0, True)
    assert live.scaledown_window_seconds == module.LIVE_SCALEDOWN_WINDOW_SECONDS == 300
    assert ops.deployed_env["rag-query-path-inference"]["UNRELATED"] == "kept"
    assert live.modal_app_name == "rag-query-path-inference"


def _with_a_planted_standalone_app(module, env_prefix: str = "PLANTED_SERVER_",
                                   model_path: str | None = "/models/source/bge-m3"):
    """NAMES plus one non-live serving app, as a new ``*/modal_app.py`` would add."""

    import dataclasses

    extra = module.ServingApp(
        app_name="planted-standalone-app", module="scr.gpu_modal.planted.modal_app",
        source="scr/gpu_modal/planted/modal_app.py", package="planted", volumes=(("rag-models", "/models"),),
        live=False, env_prefix=env_prefix, model_path=model_path, model_path_line=1,
    )
    return dataclasses.replace(module.NAMES, serving_apps=(*module.NAMES.serving_apps, extra)), extra


# "_" is what the name reader builds for a module that declares no PREFIX (prepare2.py `env_prefix=`).
@pytest.mark.parametrize("env_prefix", ["PLANTED_SERVER_", "_"])
def test_a_non_live_serving_app_is_refused_with_a_clear_reason_never_a_traceback(
        monkeypatch, isolated_modules, tmp_path, env_prefix) -> None:
    """No settings class can prove a standalone app's floor any more, so prepare2 refuses it."""

    module, log = _load(monkeypatch)
    names, extra = _with_a_planted_standalone_app(module, env_prefix)
    reason = "only the live app's settings can prove min_containers=0"

    assert module.scale_to_zero_overrides(extra) == {}  # nothing to force: the proof refuses it
    with pytest.raises(module.Refused, match=reason):
        module.scale_to_zero_proof(extra, module.deploy_environment(extra, {}))

    plan = module.build_plan(names, environ={})  # `plan`: reported as a line, not raised
    assert plan["deploy_settings_error"].startswith("Refused: planted-standalone-app: " + reason)
    assert "REFUSED at run time: Refused: planted-standalone-app" in module.render_plan(plan)
    assert "cost" not in plan
    assert plan["deploy"][-1]["app"] == "planted-standalone-app" and plan["deploy"][-1]["forced_env"] == {}

    monkeypatch.setattr(module, "NAMES", names)  # `run`: refused before anything is contacted
    monkeypatch.setattr(module, "account_mismatches", lambda *args, **kwargs: [])
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module))
    assert code == module.EXIT_REFUSED and f"REFUSED: planted-standalone-app: {reason}" in text
    assert "Traceback" not in text and log == []


# A planted app whose MODEL_PATH is missing, or pinned by nothing, fails in `build_artifacts`, before any plan
# exists (prepare2.py `declares no MODEL_PATH` / `nothing pins to a revision`).
@pytest.mark.parametrize(("model_path", "reason"), [
    pytest.param(None, "scr/gpu_modal/planted/modal_app.py declares no MODEL_PATH", id="no-model-path"),
    pytest.param("/models/source/unpinned", "scr/gpu_modal/planted/modal_app.py reads /models/source/unpinned, "
                 "which nothing pins to a revision", id="unpinned-model-path"),
])
@pytest.mark.parametrize("argv", [["plan"], ["plan", "--json"]], ids=["text", "json"])
def test_plan_reports_an_unpinned_non_live_app_as_one_line_never_a_traceback(
        monkeypatch, isolated_modules, tmp_path, model_path, reason, argv) -> None:
    module, log = _load(monkeypatch)
    names, _extra = _with_a_planted_standalone_app(module, model_path=model_path)
    with pytest.raises(module.PlanError, match=reason):
        module.build_artifacts(names)

    monkeypatch.setattr(module, "NAMES", names)
    code, text = _run(module, monkeypatch, tmp_path, argv, _forbidden(module))
    assert code == module.EXIT_FAILED
    assert text == f"REFUSED: {reason}\n"
    assert "Traceback" not in text and log == []


def test_a_deploy_env_that_would_keep_a_warm_floor_is_refused_before_contact(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    monkeypatch.setattr(module, "scale_to_zero_overrides", lambda app: {})  # the forcing step removed

    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module))

    assert code == module.EXIT_REFUSED and "warm floor" in text


def test_settings_that_do_not_parse_refuse_before_contact(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], _forbidden(module), environ={"RAG_QUERY_MAX_CONTAINERS": "2"})
    assert code == module.EXIT_REFUSED and "REFUSED" in text


def test_run_has_no_gpu_cost_flag(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    with pytest.raises(SystemExit):
        module._parser().parse_args(["run", "--yes", "--max-gpu-usd", "1"])
    assert "cost" not in module.build_plan(verify_load=True, environ={})


def test_verify_load_runs_the_existing_one_off_diagnostic_with_a_bound(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    from scr.gpu_modal.query_path_inference.config import QueryPathSettings

    ops = FakeOps()
    code, _text = _run(module, monkeypatch, tmp_path, ["run", "--yes", "--verify-load"], ops.operations(module))

    assert code == module.EXIT_OK
    settings = QueryPathSettings()
    bound = settings.startup_timeout_seconds + settings.request_timeout_seconds
    (call,) = [call for call in ops.calls if call[0] == "verify_load"]
    assert call[1][-3:] == ("run", "-m", "scr.gpu_modal.query_path_inference.deployment::run_coload_diagnostic")
    assert call[2] == bound + module.VERIFY_LOAD_LAUNCH_MARGIN_SECONDS
    assert QueryPathSettings.from_env(ops.verify_environment).min_containers == 0


def test_a_failed_verify_load_deploys_nothing(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    ops = FakeOps(verify_code=1)
    code, _text = _run(module, monkeypatch, tmp_path, ["run", "--yes", "--verify-load"], ops.operations(module))
    assert code == module.EXIT_FAILED and not [call for call in ops.calls if call[0] == "deploy"]
    assert ops.calls[-1] == ("runtime_check",)


@pytest.mark.parametrize("url", ["http://ws--x.modal.run", "https://user:pw@ws--x.modal.run", "https://ws--x.modal.run/?a=1",
                                 "https://ws--x.modal.run/path", None, ""])
def test_an_unexpected_endpoint_url_is_refused_and_nothing_is_written(monkeypatch, isolated_modules, tmp_path, url) -> None:
    module, _log = _load(monkeypatch)
    ops = FakeOps(urls={("rag-query-path-inference", "QueryPathServer"): url})
    code, _text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert not (tmp_path / ".modal-endpoints.runtime.env").exists()
    assert not [call for call in ops.calls if call[0] == "create_proxy_token"]


def test_a_stored_token_on_the_active_account_is_reused_and_one_from_another_account_is_replaced(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    token_file = tmp_path / ".modal-proxy-token.runtime.env"
    module.write_proxy_token_file("wk-OnThisAccount", "ws-OldSecret", token_file)

    ops = FakeOps(listed={"wk-OnThisAccount": False})
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_OK and "reused" in text
    assert not [call for call in ops.calls if call[0] == "create_proxy_token"]
    assert "ws-OldSecret" in token_file.read_text() and "ws-OldSecret" not in text

    ops = FakeOps(listed={"wk-SomethingElse": False})  # switched account: the stored id is unknown here
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_OK and "created" in text
    assert TOKEN_SECRET in token_file.read_text() and "ws-OldSecret" not in token_file.read_text()
    assert stat.S_IMODE(token_file.stat().st_mode) == 0o600


def test_a_private_file_is_mode_0600_before_it_is_renamed_into_place(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    seen: list[int] = []
    real_replace = os.replace

    def replace(source, destination):
        seen.append(stat.S_IMODE(os.stat(source).st_mode))
        return real_replace(source, destination)

    monkeypatch.setattr(module.os, "replace", replace)
    old_umask = os.umask(0o022)
    try:
        module.write_proxy_token_file(TOKEN_ID, TOKEN_SECRET, tmp_path / "t.runtime.env")
    finally:
        os.umask(old_umask)
    assert seen == [0o600]
    assert [path.name for path in tmp_path.iterdir()] == ["t.runtime.env"]  # no staging file left behind


def test_the_stored_token_reader_never_returns_the_secret(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    path = tmp_path / "t.runtime.env"
    module.write_proxy_token_file(TOKEN_ID, TOKEN_SECRET, path)
    assert module.stored_proxy_token_id(path) == TOKEN_ID
    with pytest.raises(RuntimeError, match="unexpected format"):
        module.write_proxy_token_file("not-a-token", TOKEN_SECRET, tmp_path / "u.runtime.env")
    assert not (tmp_path / "u.runtime.env").exists()


def test_a_failed_token_creation_prints_one_instruction_and_no_secret(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    ops = FakeOps()

    def broken(_label):
        raise PermissionError(TOKEN_SECRET)

    ops.create_proxy_token = broken
    code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_FAILED and text.count("ONE MANUAL STEP") == 1
    assert TOKEN_SECRET not in text and "Proxy Auth Tokens" in text


@pytest.mark.parametrize("runtime_code, phrase", [(0, "nothing stray"), (1, "WARNING"), (2, "not an all-clear")])
def test_the_runtime_check_result_is_reported_honestly(monkeypatch, isolated_modules, tmp_path, runtime_code, phrase) -> None:
    module, _log = _load(monkeypatch)
    ops = FakeOps(runtime_code=runtime_code)
    _code, text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert phrase in text


def test_a_failed_deploy_stops_before_urls_and_still_runs_the_runtime_check(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    ops = FakeOps(deploy_code=1)
    code, _text = _run(module, monkeypatch, tmp_path, ["run", "--yes"], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert [call[0] for call in ops.calls] == ["identity", "prepare", "deploy", "runtime_check"]
    assert not (tmp_path / ".modal-endpoints.runtime.env").exists()


# --- the gateway loads the generated files ----------------------------------

def test_the_gateway_loads_the_generated_files_last_and_optionally(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    compose = yaml.safe_load((REPOSITORY / "infrastructure" / "raven_isolated" / "api.compose.yml").read_text(encoding="utf-8"))
    env_files = compose["services"]["raven-isolated-gateway"]["env_file"]
    assert env_files[0] == ".gateway.runtime.env"
    assert env_files[1:] == [{"path": module.ENDPOINTS_FILE.name, "required": False},
                             {"path": module.PROXY_TOKEN_FILE.name, "required": False}]
    environment = compose["services"]["raven-isolated-gateway"]["environment"]
    assert not set(environment) & {*_table().ENDPOINT_VARIABLES, _table().PROXY_TOKEN_VARIABLE}  # environment: would override env_file
    for service in ("raven-isolated-api", "rag-chat-native-dispatcher"):
        # No application process holds a Modal URL or the token.  Their only
        # env file, since M8.1, is the optional LangSmith tracing file, which
        # holds no Modal name.
        app_env_files = compose["services"][service].get("env_file", [])
        assert app_env_files == [
            {"path": ".langsmith.runtime.env", "required": False},
        ]
        assert not {module.ENDPOINTS_FILE.name, module.PROXY_TOKEN_FILE.name} & {entry["path"] for entry in app_env_files}
    assert module.ENDPOINTS_FILE.parent == REPOSITORY / "infrastructure" / "raven_isolated"
    for generated in (module.ENDPOINTS_FILE, module.PROXY_TOKEN_FILE):
        ignored = subprocess.run(["git", "check-ignore", "-q", "--no-index", str(generated)], cwd=REPOSITORY, timeout=30)
        assert ignored.returncode == 0, generated


# --- idempotency --------------------------------------------------------------

def _fake_hub(calls: list, *, metadata_revision: str | None = None):
    def download(repository: str, revision: str, local_dir: Path) -> None:
        calls.append((repository, revision))
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "config.json").write_text(json.dumps({"max_position_embeddings": 8194}))
        (local_dir / "model.safetensors").write_bytes(b"weights-" + revision.encode())
        cache = local_dir / ".cache" / "huggingface" / "download"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "config.json.metadata").write_text(f"{metadata_revision or revision}\netag\n1.0\n")
    return download


@pytest.mark.parametrize("key", ["bge-m3", "bge-reranker-v2-m3"])
def test_a_current_artifact_is_skipped_and_a_changed_one_is_prepared_again(monkeypatch, isolated_modules, tmp_path, key) -> None:
    module, _log = _load(monkeypatch)
    (artifact,) = [spec for spec in module.build_artifacts() if spec.key == key]
    spec = artifact.to_dict()  # tuples, as pickled into the container
    calls: list = []

    first = module.prepare_artifact_at(spec, tmp_path, download=_fake_hub(calls))
    assert first["status"] == "prepared" and len(calls) == 1
    recorded = json.loads(module.manifest_path(tmp_path, spec["path"]).read_text())
    assert recorded["identity"] == module.artifact_identity(spec)
    assert set(recorded["files"]) >= {"config.json", "model.safetensors"}
    assert not any(name.startswith(".cache/") for name in recorded["files"])

    def refuse(*_args) -> None:
        raise AssertionError("a current artifact must not be downloaded again")

    assert module.prepare_artifact_at(spec, tmp_path, download=refuse)["status"] == "skipped"

    (tmp_path / spec["path"] / "model.safetensors").write_bytes(b"truncated")
    assert module.prepare_artifact_at(spec, tmp_path, download=_fake_hub(calls))["status"] == "prepared"
    assert len(calls) == 2
    assert module.prepare_artifact_at(spec, tmp_path, download=_fake_hub(calls), force=True)["status"] == "prepared"
    assert len(calls) == 3


def test_a_provenance_file_is_the_one_the_serving_app_validates(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    # Only the live app is deployed and it validates revisions from download
    # metadata, so no deployed artifact needs a provenance file today.
    assert [spec.key for spec in module.build_artifacts() if spec.provenance_package] == []
    # The mechanism still writes exactly what a standalone app's validator accepts.
    (bge,) = [spec for spec in module.build_artifacts() if spec.key == "bge-m3"]
    provenance = module.PROVENANCE_MODULES["bge_m3_hybrid_inference"]
    spec = {**bge.to_dict(), "repository": provenance.REPOSITORY, "revision": provenance.MODEL_REVISION,
            "provenance_package": "bge_m3_hybrid_inference"}
    module.prepare_artifact_at(spec, tmp_path, download=_fake_hub([]))
    assert provenance.validate_pinned_model_provenance(tmp_path / spec["path"]) is None


def test_a_download_that_does_not_record_the_pinned_revision_is_refused(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    (spec,) = [spec.to_dict() for spec in module.build_artifacts() if spec.key == "bge-m3"]

    with pytest.raises(RuntimeError, match="does not record"):
        module.prepare_artifact_at(spec, tmp_path, download=_fake_hub([], metadata_revision="0" * 40))
    assert not module.manifest_path(tmp_path, spec["path"]).exists()


# --- the text-only quantization contract ------------------------------------

def _qwen3vl_config(*, depth: int = 3, deepstack: int = 2, layers: int = 2, ignore: list[str] | None = None,
                    quant_method: str = "compressed-tensors", weight_bits: int = 8, targets=("Linear",)) -> dict:
    vision = [f"model.visual.blocks.{i}.{leaf}" for i in range(depth)
              for leaf in ("attn.qkv", "attn.proj", "mlp.linear_fc1", "mlp.linear_fc2")]
    vision += ["model.visual.merger.linear_fc1", "model.visual.merger.linear_fc2"]
    vision += [f"model.visual.deepstack_merger_list.{j}.{leaf}" for j in range(deepstack) for leaf in ("linear_fc1", "linear_fc2")]
    return {
        "architectures": ["Qwen3VLForConditionalGeneration"],
        "vision_config": {"depth": depth, "deepstack_visual_indexes": list(range(deepstack))},
        "text_config": {"num_hidden_layers": layers},
        "quantization_config": {
            "quant_method": quant_method,
            "format": "float-quantized",
            "config_groups": {"group_0": {
                "targets": list(targets),
                "weights": {"num_bits": weight_bits, "type": "float", "strategy": "channel", "symmetric": True, "dynamic": False},
                "input_activations": {"num_bits": 8, "type": "float", "strategy": "token", "symmetric": True, "dynamic": True},
            }},
            "ignore": [*vision, "lm_head"] if ignore is None else ignore,
        },
    }


def test_the_current_layout_quantizes_text_linear_layers_only(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    summary = module.check_text_only_quantization(_qwen3vl_config())
    assert summary["quantized_text_linear_modules"] == 2 * 7
    assert summary["bf16_vision_linear_modules"] == 3 * 4 + 2 + 2 * 2


def _without(names: list[str], prefix: str) -> list[str]:
    dropped = [name for name in names if name.startswith(prefix)][0]
    return [name for name in names if name != dropped]


@pytest.mark.parametrize("mutation, message", [
    (lambda c: c["quantization_config"].update(quant_method="torchao"), "quant_method"),
    (lambda c: c["quantization_config"].update(ignore=_without(c["quantization_config"]["ignore"], "model.visual.blocks.")), "vision"),
    (lambda c: c["quantization_config"].update(ignore=_without(c["quantization_config"]["ignore"], "model.visual.merger.")), "vision"),
    (lambda c: c["quantization_config"].update(ignore=_without(c["quantization_config"]["ignore"], "model.visual.deepstack")), "vision"),
    (lambda c: c["quantization_config"].update(ignore=_without(c["quantization_config"]["ignore"], "lm_head")), "lm_head"),
    (lambda c: c["quantization_config"]["ignore"].append("model.language_model.layers.1.mlp.down_proj"), "text modules"),
    (lambda c: c["quantization_config"]["ignore"].append("re:.*"), "text modules"),
    (lambda c: c["quantization_config"]["ignore"].append("model.language_model.embed_tokens"), "unexpected"),
    (lambda c: c["quantization_config"]["config_groups"]["group_0"]["weights"].update(num_bits=16), "num_bits"),
    (lambda c: c["quantization_config"]["config_groups"]["group_0"]["input_activations"].update(dynamic=False), "dynamic"),
    (lambda c: c["quantization_config"]["config_groups"]["group_0"].update(targets=["Linear", "Embedding"]), "target"),
    (lambda c: c.pop("quantization_config"), "no quantization_config"),
])
def test_anything_but_text_only_8_bit_is_refused(monkeypatch, isolated_modules, mutation, message) -> None:
    module, _log = _load(monkeypatch)
    config = _qwen3vl_config()
    mutation(config)
    with pytest.raises(ValueError, match=message):
        module.check_text_only_quantization(config)


def test_regex_ignores_that_cover_vision_only_are_accepted(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    config = _qwen3vl_config(ignore=["lm_head", r"re:model\.visual\..*"])
    assert module.check_text_only_quantization(config)["quantized_text_linear_modules"] == 14


def test_the_requantize_recipe_keeps_vision_and_lm_head_in_bf16_and_nothing_else(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    base = _qwen3vl_config()
    arguments = module.requantize_modifier_arguments(base)
    assert arguments["targets"] == ["Linear"] and arguments["scheme"] == "FP8_DYNAMIC"
    assert set(arguments["ignore"]) == set(base["quantization_config"]["ignore"])
    assert not set(arguments["ignore"]) & set(module.text_linear_modules(base))
    assert module.check_text_only_quantization(_qwen3vl_config(ignore=arguments["ignore"]))


def test_the_live_runtime_demands_the_recipe_format(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    runtime = (GPU_MODAL / "query_path_inference" / "runtime.py").read_text(encoding="utf-8")
    assert f'!= "{module.TEXT_ONLY_FP8_RECIPE["quant_method"]}"' in runtime


def test_the_served_model_comes_from_medmo_model_json_on_every_account(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    run = module._parser()._subparsers._group_actions[0].choices["run"]
    assert run.get_default("medmo_source") is None
    served = json.loads((GPU_MODAL / "query_path_inference" / "medmo_model.json").read_text())
    (medmo,) = [spec for spec in module.build_artifacts() if spec.volume == "medmo-model"]
    assert (medmo.kind, medmo.path, medmo.base_repository, medmo.base_revision) == (
        module.KIND_MEDMO_REQUANTIZE, served["served_folder"], served["base_repository"], served["base_revision"])
    assert medmo.recipe == module.TEXT_ONLY_FP8_RECIPE


def test_the_old_mirror_path_is_gone(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    assert not hasattr(module, "KIND_MEDMO_MIRROR") and not hasattr(module, "MEDMO_SOURCES")
    assert not (GPU_MODAL / "query_path_inference" / "medmo_content_manifest.json").exists()
    with pytest.raises(SystemExit):
        module._parser().parse_args(["run", "--yes", "--medmo-source", "mirror"])


# --- the quantized MedMO folder -------------------------------------------------

def _medmo_spec(module) -> dict:
    return module.ArtifactSpec(
        key="MedMO-8B-Next-FP8", volume="medmo-model", path="MedMO-8B-Next-FP8", repository="publisher/MedMO",
        revision="a" * 40, kind=module.KIND_MEDMO_REQUANTIZE, consumers=("live:/weights/medmo/MedMO-8B-Next-FP8",),
        recipe=module.TEXT_ONLY_FP8_RECIPE, base_repository="publisher/MedMO", base_revision="a" * 40,
    ).to_dict()


def _medmo_files(config: dict | None = None) -> dict[str, bytes]:
    return {"config.json": json.dumps(config or _qwen3vl_config()).encode(), "model.safetensors": b"fp8-weights"}


def _quantizer(files: dict[str, bytes], calls: list):
    def quantize(spec, volume_root: Path) -> None:
        calls.append(spec["base_revision"])
        target = volume_root / spec["path"]
        target.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (target / name).write_bytes(data)
    return quantize


def _no_download(*_args) -> None:
    raise AssertionError("the quantized folder is never downloaded")


def test_the_quantized_medmo_is_checked_recorded_and_then_skipped(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    spec = _medmo_spec(module)
    calls: list = []

    result = module.prepare_artifact_at(spec, tmp_path, download=_no_download, quantize=_quantizer(_medmo_files(), calls))
    assert result["status"] == "prepared" and calls == ["a" * 40]
    record = json.loads(module.manifest_path(tmp_path, spec["path"]).read_text())
    assert record["serving_checks"]["quantization"]["quantized_text_linear_modules"] == 14
    assert (record["identity"]["base_repository"], record["identity"]["kind"]) == ("publisher/MedMO", "medmo-requantize")

    again = module.prepare_artifact_at(spec, tmp_path, download=_no_download, quantize=_quantizer(_medmo_files(), calls))
    assert again["status"] == "skipped" and len(calls) == 1


def test_a_required_file_name_must_match_exactly_including_case(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    spec = {**_medmo_spec(module), "expected_files": ("Config.json", "model.safetensors")}

    with pytest.raises(RuntimeError, match="exact names"):
        module.prepare_artifact_at(spec, tmp_path, download=_no_download, quantize=_quantizer(_medmo_files(), []))
    assert not module.manifest_path(tmp_path, spec["path"]).exists()


def test_a_quantized_folder_without_the_recipe_is_refused(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    config = _qwen3vl_config()
    del config["quantization_config"]

    with pytest.raises(ValueError, match="quantization_config"):
        module.prepare_artifact_at(_medmo_spec(module), tmp_path, download=_no_download,
                                   quantize=_quantizer(_medmo_files(config), []))
    assert not module.manifest_path(tmp_path, "MedMO-8B-Next-FP8").exists()


def test_a_deploy_value_that_conflicts_with_the_profile_is_refused_before_contacting_anything(
    monkeypatch, isolated_modules,
) -> None:
    """2026-11-08: L4 can no longer reach production by a forgotten or wrong variable."""
    module, log = _load(monkeypatch)
    out = _Out()
    code = module.main(["run", "--yes"], ops=_forbidden(module), out=out, environ={"RAG_QUERY_MODAL_GPU": "L4"})
    assert code == module.EXIT_REFUSED and "conflicts with deploy profile production" in out.text
    assert log == []


def test_the_endpoint_file_may_carry_the_scale_control_url_and_nothing_else() -> None:
    """Plan 2026-11-10: GPU_SCALE_URL rides beside the model routes, never instead of one."""

    from scr.gpu_modal import prepare2
    from scr.gpu_modal import account_names as account

    urls = {name: "https://example--rag-query-path-inference-queryserver.modal.run" for name in account.ENDPOINT_VARIABLES}
    with_scale = {**urls, "GPU_SCALE_URL": "https://example--rag-query-path-inference-gpu-scale.modal.run"}
    assert "GPU_SCALE_URL=" in prepare2.render_endpoints_file(with_scale)
    assert "GPU_SCALE_URL=" not in prepare2.render_endpoints_file(urls)
    with pytest.raises(RuntimeError):
        prepare2.render_endpoints_file({**urls, "SOMETHING_ELSE": "https://x.modal.run"})
    with pytest.raises(RuntimeError):
        prepare2.render_endpoints_file({"GPU_SCALE_URL": with_scale["GPU_SCALE_URL"]})
