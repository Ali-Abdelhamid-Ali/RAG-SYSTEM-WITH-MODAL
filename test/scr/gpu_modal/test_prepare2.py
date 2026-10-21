"""``prepare2``: generic, one-flow, offline plan, gated run, no warm floor, no extra model.

``modal`` is replaced by a recording stub, and every operation that would
contact Modal is an injected fake.  The names oracle does not share prepare2's
parser: it *executes* every module under ``scr/gpu_modal`` that imports Modal
against the stub and records the names actually passed to ``modal.App``,
``modal.Volume.from_name`` and ``modal.Secret.from_name``.
"""

from __future__ import annotations

import hashlib
import importlib
import inspect
import json
import os
import stat
import sys
import types
from pathlib import Path

import pytest

REPOSITORY = Path(__file__).resolve().parents[3]
GPU_MODAL = REPOSITORY / "scr" / "gpu_modal"
SERVING_ENV_PREFIXES = ("RAG_QUERY_", "BGE_SERVER_", "HYBRID_BGE_SERVER_", "RERANKER_SERVER_", "MODAL_")
PREPARE2_FILES = ("prepare2.py", "prepare2_modal.py")
WORKSPACE_SENTINEL = "university"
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
    for name in ("App", "Image", "Volume", "Secret", "Server", "Workspace", "enter", "exit", "concurrent", "enable_output"):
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
    for name in saved:
        del sys.modules[name]
    yield
    for name in set(sys.modules) - before:
        if name.startswith("scr.gpu_modal"):
            sys.modules.pop(name, None)
    sys.modules.update(saved)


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
            ("university-assistant-generation-prod", "Server"): "https://university--generation.modal.run",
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


# --- manifest-only serving / retired paths ---

def test_plan_is_offline_and_prints_exact_manifest(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    plan = json.loads(text)
    assert code == 0 and plan['deployment']['min_containers'] == 1
    assert plan['deployment']['max_containers'] == 4
    assert plan['deployment']['max_concurrency'] == plan['deployment']['target_concurrency'] == 1
    assert plan['deployment']['compute_region'] == plan['deployment']['routing_region'] == 'eu-west'
    assert [a['key'] for a in plan['artifacts']] == ['MedMO-8B-FP8']
    assert plan['command'][-1].endswith('deployment::app')


@pytest.mark.parametrize('snapshot', [False, True])
def test_plan_reports_snapshot_opt_in_offline(monkeypatch, isolated_modules, tmp_path, approved_manifest, snapshot):
    approved_manifest.write_text(approved_manifest.read_text().replace('memory_snapshot = false', f'memory_snapshot = {str(snapshot).lower()}'))
    module, _ = _load(monkeypatch)
    code, output = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    assert code == module.EXIT_OK
    assert json.loads(output)['deployment']['memory_snapshot'] is snapshot


def test_measure_coldstart_records_external_observations_without_modal(monkeypatch, isolated_modules, tmp_path):
    from scr.gpu_modal import prepare2_coldstart as coldstart

    module, _ = _load(monkeypatch)
    manifest = module.load_manifest()
    observation = {'schema': coldstart.SCHEMA, 'deployment_id': manifest.deployment_id,
        'runtime_image_digest': manifest.runtime_image_digest, 'memory_snapshot': False,
        'snapshot_observation': 'disabled', 'events_ms': dict(zip(coldstart.EVENTS,
            (1000, 101000, 105000, 125000, 127000, None, None), strict=True))}
    timeline, evidence = tmp_path / 'timeline.json', tmp_path / 'evidence.json'
    timeline.write_text(json.dumps(observation))
    code, output = _run(module, monkeypatch, tmp_path, ['measure-coldstart', '--timeline-file', str(timeline),
        '--output', str(evidence)], _forbidden(module))
    assert code == module.EXIT_OK and evidence.exists()
    assert json.loads(output)['seconds']['capacity_wait'] == 100
    assert json.loads(output)['complete'] is False
    before = evidence.read_bytes()
    code, _ = _run(module, monkeypatch, tmp_path, ['measure-coldstart', '--timeline-file', str(timeline),
        '--output', str(evidence)], _forbidden(module))
    assert code == module.EXIT_REFUSED and evidence.read_bytes() == before


def test_run_uses_approved_workspace_and_generation_only(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    code, text = _run(module, monkeypatch, tmp_path, ['run', '--yes'], ops.operations(module))
    assert code == 0
    assert ('prepare', ('MedMO-8B-FP8',)) in ops.calls
    assert ('deploy', 'university-assistant-generation-prod') in ops.calls
    assert TOKEN_SECRET not in text
    assert stat.S_IMODE((tmp_path / '.modal-proxy-token.runtime.env').stat().st_mode) == 0o600


def test_wrong_account_refuses_before_preparation(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    ops.identity = lambda: {'workspace': 'other-account'}
    code, text = _run(module, monkeypatch, tmp_path, ['run', '--yes'], ops.operations(module))
    assert code == module.EXIT_REFUSED and 'approved university workspace' in text
    assert ops.calls == []


@pytest.mark.parametrize('environment', [ {'RAG_QUERY_MIN_CONTAINERS': '0'},
    {'RAG_QUERY_ALLOW_SCALE_TO_ZERO': 'true', 'RAG_QUERY_MIN_CONTAINERS': '0'},
    {'RAG_QUERY_MAX_CONTAINERS': '1'}, {'RAG_QUERY_VERIFY_MEDMO_CONTENT': 'false'}])
def test_legacy_production_overrides_refuse_before_any_contact(monkeypatch, isolated_modules, tmp_path, environment):
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], _forbidden(module), environ=environment)
    assert code == module.EXIT_REFUSED


@pytest.mark.parametrize('flags', [ ['--verify-load'], ['--medmo-source', 'requantize'] ])
def test_legacy_coload_and_unpinned_requantization_refuse_before_contact(monkeypatch, isolated_modules, tmp_path, flags):
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes', *flags], _forbidden(module))
    assert code == module.EXIT_REFUSED


def test_unset_region_refuses_before_any_contact(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    approved_manifest.write_text(approved_manifest.read_text().replace('compute_region = "eu-west"', 'compute_region = ""'))
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], _forbidden(module))
    assert code == module.EXIT_REFUSED


def test_run_without_yes_refuses_before_contact(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, ['run'], _forbidden(module))
    assert code == module.EXIT_REFUSED


@pytest.mark.parametrize('url', ['http://university--generation.modal.run', 'https://other--generation.modal.run',
    'https://university--generation.modal.run/other', 'https://user:secret@university--generation.modal.run', None])
def test_unapproved_resolved_endpoint_is_never_written(monkeypatch, isolated_modules, tmp_path, url):
    module, _ = _load(monkeypatch)
    ops = FakeOps(urls={('university-assistant-generation-prod', 'Server'): url})
    code, text = _run(module, monkeypatch, tmp_path, ['run', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert not (tmp_path / '.modal-endpoints.runtime.env').exists()
    assert not any(c[0] == 'create_proxy_token' for c in ops.calls)
    assert 'secret' not in text


def test_legacy_modal_retrieval_source_is_refused(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    (tmp_path / 'bge').mkdir()
    (tmp_path / 'bge/deployment.py').write_text('app = None')
    with pytest.raises(module.PlanError, match='retrieval'):
        module.discover_account_names(tmp_path)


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
    assert [path.name for path in tmp_path.iterdir()] == ["manifest.toml", "t.runtime.env"]  # no staging file left behind


def test_the_stored_token_reader_never_returns_the_secret(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    path = tmp_path / "t.runtime.env"
    module.write_proxy_token_file(TOKEN_ID, TOKEN_SECRET, path)
    assert module.stored_proxy_token_id(path) == TOKEN_ID
    with pytest.raises(RuntimeError, match="unexpected format"):
        module.write_proxy_token_file("not-a-token", TOKEN_SECRET, tmp_path / "u.runtime.env")
    assert not (tmp_path / "u.runtime.env").exists()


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


def test_mirror_is_the_default_medmo_source(monkeypatch, isolated_modules) -> None:
    module, _log = _load(monkeypatch)
    run = module._parser()._subparsers._group_actions[0].choices["run"]
    assert run.get_default("medmo_source") == "mirror"
    (medmo,) = [spec for spec in module.build_artifacts() if spec.key == "MedMO-8B-FP8"]
    manifest = json.loads((GPU_MODAL / "query_path_inference" / "medmo_content_manifest.json").read_text())
    assert (medmo.kind, medmo.repository, medmo.revision) == (module.KIND_MEDMO_MIRROR, manifest["repository"], manifest["revision"])


# --- the MedMO mirror against a pinned content manifest -----------------------

def _medmo_spec(module, files: dict[str, bytes]) -> dict:
    manifest = {
        "repository": "publisher/MedMO-FP8", "revision": "a" * 40,
        "expected_files": {name: {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()} for name, data in files.items()},
    }
    text = json.dumps(manifest)
    return module.ArtifactSpec(
        key="MedMO-8B-FP8", volume="medmo-model", path="MedMO-8B-FP8", repository=manifest["repository"],
        revision=manifest["revision"], kind=module.KIND_MEDMO_MIRROR, consumers=("live:/weights/medmo/MedMO-8B-FP8",),
        content_manifest=text, content_manifest_sha256=hashlib.sha256(text.encode()).hexdigest(),
        recipe=module.TEXT_ONLY_FP8_RECIPE, allow_patterns=tuple(sorted(files)),
    ).to_dict()


def _medmo_files() -> dict[str, bytes]:
    return {"config.json": json.dumps(_qwen3vl_config()).encode(), "model.safetensors": b"fp8-weights"}


def _writer(files: dict[str, bytes], calls: list):
    def download(repository: str, revision: str, local_dir: Path) -> None:
        calls.append((repository, revision))
        local_dir.mkdir(parents=True, exist_ok=True)
        for name, data in files.items():
            (local_dir / name).write_bytes(data)
    return download


def test_the_medmo_mirror_is_verified_byte_for_byte_and_then_skipped(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    files = _medmo_files()
    spec = _medmo_spec(module, files)
    calls: list = []

    result = module.prepare_artifact_at(spec, tmp_path, download=_writer(files, calls))
    assert result["status"] == "prepared" and calls == [(spec["repository"], spec["revision"])]
    checks = json.loads(module.manifest_path(tmp_path, spec["path"]).read_text())["serving_checks"]
    assert checks["content_receipt"]["weight_content_verified"] is True
    assert checks["quantization"]["quantized_text_linear_modules"] == 14

    assert module.prepare_artifact_at(spec, tmp_path, download=_writer(files, calls))["status"] == "skipped"
    assert len(calls) == 1


def test_a_copied_identical_medmo_volume_is_adopted_without_a_download(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    files = _medmo_files()
    spec = _medmo_spec(module, files)
    _writer(files, [])("", "", tmp_path / spec["path"])

    def refuse(*_args) -> None:
        raise AssertionError("an identical copy needs no download")

    assert module.prepare_artifact_at(spec, tmp_path, download=refuse)["status"] == "adopted"


def test_a_required_file_name_must_match_exactly_including_case(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    files = _medmo_files()
    spec = {**_medmo_spec(module, files), "expected_files": ("Config.json", "model.safetensors")}

    with pytest.raises(RuntimeError, match="exact names"):
        module.prepare_artifact_at(spec, tmp_path, download=_writer(files, []))
    assert not module.manifest_path(tmp_path, spec["path"]).exists()


def test_a_medmo_download_with_different_bytes_is_refused(monkeypatch, isolated_modules, tmp_path) -> None:
    module, _log = _load(monkeypatch)
    spec = _medmo_spec(module, _medmo_files())
    tampered = {**_medmo_files(), "model.safetensors": b"other-weights"}

    with pytest.raises(RuntimeError, match="verification failed"):
        module.prepare_artifact_at(spec, tmp_path, download=_writer(tampered, []))
    assert not module.manifest_path(tmp_path, spec["path"]).exists()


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


@pytest.mark.parametrize('command', [['plan', '--json'], ['run', '--yes']])
@pytest.mark.parametrize('with_secret', [False, True])
def test_private_registry_pull_secret_gate(monkeypatch, isolated_modules, tmp_path, approved_manifest, command, with_secret):
    text = approved_manifest.read_text().replace('docker.io/university', 'ghcr.io/bdcbiz')
    if with_secret:
        text = text.replace('image_pull_secret = ""', 'image_pull_secret = "generation-registry"')
    approved_manifest.write_text(text)
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    operations = ops.operations(module) if with_secret else _forbidden(module)
    code, output = _run(module, monkeypatch, tmp_path, command, operations)
    assert code == (module.EXIT_OK if with_secret else module.EXIT_REFUSED)
    if with_secret:
        assert 'generation-registry' in output
    else:
        assert 'image_pull_secret is required' in output
    assert 'REGISTRY_PASSWORD' not in output and TOKEN_SECRET not in output


@pytest.mark.parametrize('url', ['https://university--actual-server-42.modal.run',
    'https://university--university-assistant-generation-prod-server.eu-west.modal.direct'])
def test_bootstrap_pins_only_sdk_metadata_then_redeploys_strictly(monkeypatch, isolated_modules, tmp_path, approved_manifest, url):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    before = approved_manifest.read_text()
    module, _ = _load(monkeypatch)
    ops = FakeOps(urls={('university-assistant-generation-prod', 'Server'): url})
    deployments = []
    def deploy(serving, environment):
        deployments.append(dict(environment))
        if len(deployments) == 1:
            assert module.load_manifest().modal_url == ''
            with pytest.raises(ValueError, match='Modal URL'):
                module.load_manifest().require_ready()
        else:
            module.load_manifest().require_ready()
        return 0
    ops.deploy = deploy
    code, output = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_OK
    assert deployments == [{'ASSISTANT_MODAL_BOOTSTRAP': '1'}, {}]
    assert approved_manifest.read_text() == before.replace('modal_url = ""', f'modal_url = "{url}"')
    assert stat.S_IMODE(approved_manifest.stat().st_mode) == 0o644
    assert '-modal_url = ""' in output and f'+modal_url = "{url}"' in output
    assert 'review and commit' in output
    assert (tmp_path / '.modal-endpoints.runtime.env').read_text().endswith(f'MEDMO_SERVER_URL={url}\n')
    assert stat.S_IMODE((tmp_path / '.modal-endpoints.runtime.env').stat().st_mode) == 0o600
    assert sum(c[0] == 'server_url' for c in ops.calls) == 2
    assert TOKEN_SECRET not in output
    code, _ = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    assert code == module.EXIT_OK


@pytest.mark.parametrize('command', [['plan', '--json'], ['run', '--yes'], ['run', '--bootstrap']])
def test_unpinned_url_requires_explicit_bootstrap_yes(monkeypatch, isolated_modules, tmp_path, approved_manifest, command):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, command, _forbidden(module))
    assert code == module.EXIT_REFUSED


def test_bootstrap_refuses_already_pinned_manifest(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], _forbidden(module))
    assert code == module.EXIT_REFUSED and 'empty modal_url' in text


@pytest.mark.parametrize('field', ['compute_region', 'workspace', 'image_ref', 'policy_digest', 'approval_version'])
def test_bootstrap_does_not_relax_other_approvals(monkeypatch, isolated_modules, tmp_path, approved_manifest, field):
    import re
    text = re.sub(r'^modal_url = .*$', 'modal_url = ""', approved_manifest.read_text(), flags=re.M)
    approved_manifest.write_text(re.sub(rf'^{field} = .*$', f'{field} = ""', text, flags=re.M))
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], _forbidden(module))
    assert code == module.EXIT_REFUSED


@pytest.mark.parametrize('url', [None, 'https://other--generation.modal.run', 'https://university--a.modal.run:443',
    'https://university--a.modal.run/', 'https://university--a.modal.run.evil', 'https://university--a.b.modal.run',
    'https://university--a.modal.run?x=1', 'https://university--a.modal.run#fragment',
    'https://user:secret@university--a.modal.run', 'https://university--a_.modal.run',
    'https://university--a.modal.run\n', 'https://university--.modal.run',
    'https://other--university-assistant-generation-prod-server.eu-west.modal.direct',
    'https://university--university-assistant-generation-prod-server.us-east.modal.direct',
    'https://university--wrong-server.eu-west.modal.direct',
    'https://university--university-assistant-generation-prod-server.eu-west.modal.direct:443',
    'https://university--university-assistant-generation-prod-server.eu-west.modal.direct/'])
def test_bootstrap_bad_metadata_cannot_modify_approval_or_runtime_files(monkeypatch, isolated_modules, tmp_path, approved_manifest, url):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    before = approved_manifest.read_bytes()
    endpoint = tmp_path / '.modal-endpoints.runtime.env'
    endpoint.write_text('previous wiring\n')
    module, _ = _load(monkeypatch)
    ops = FakeOps(urls={('university-assistant-generation-prod', 'Server'): url})
    code, output = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert approved_manifest.read_bytes() == before
    assert endpoint.read_text() == 'previous wiring\n'
    assert not any(c[0] == 'create_proxy_token' for c in ops.calls)
    assert 'secret' not in output


def test_bootstrap_deploy_failure_does_not_pin_url(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    before = approved_manifest.read_bytes()
    module, _ = _load(monkeypatch)
    ops = FakeOps(deploy_code=1)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert approved_manifest.read_bytes() == before
    assert not any(c[0] == 'server_url' for c in ops.calls)


def test_bootstrap_pinned_redeploy_failure_requires_normal_retry(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    ops.deploy = lambda serving, env: 0 if env.get('ASSISTANT_MODAL_BOOTSTRAP') == '1' else 1
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED
    assert module.load_manifest().modal_url == 'https://university--generation.modal.run'
    assert not (tmp_path / '.modal-endpoints.runtime.env').exists()
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], FakeOps().operations(module))
    assert code == module.EXIT_OK


def test_bootstrap_manifest_edit_during_deploy_is_preserved(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    def deploy(serving, env):
        approved_manifest.write_text(approved_manifest.read_text() + '\n# operator edit\n')
        return 0
    ops.deploy = deploy
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED and module.load_manifest().modal_url == ''
    assert approved_manifest.read_text().endswith('# operator edit\n')


def test_runtime_files_inside_repo_are_refused_before_contact(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    code, text = _run(module, monkeypatch, tmp_path,
                      ['run', '--yes', '--endpoints-file', str(REPOSITORY / 'bad.runtime.env')], _forbidden(module))
    assert code == module.EXIT_REFUSED and 'outside the repository' in text


def test_inherited_bootstrap_override_cannot_relax_normal_run(monkeypatch, isolated_modules, tmp_path):
    module, _ = _load(monkeypatch)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], _forbidden(module),
                   environ={'ASSISTANT_MODAL_BOOTSTRAP': '1'})
    assert code == module.EXIT_REFUSED


@pytest.mark.parametrize('workspace', [None, '', 'other-workspace'])
def test_bootstrap_refuses_unknown_or_wrong_workspace_before_preparation(monkeypatch, isolated_modules, tmp_path, approved_manifest, workspace):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    ops.identity = lambda: {'workspace': workspace}
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_REFUSED and ops.calls == []


def test_bootstrap_still_requires_private_registry_pull_secret(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""').replace(
        'docker.io/university', 'ghcr.io/bdcbiz'))
    module, _ = _load(monkeypatch)
    code, output = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], _forbidden(module))
    assert code == module.EXIT_REFUSED and 'image_pull_secret is required' in output


def test_changed_sdk_url_after_pinned_redeploy_never_writes_runtime_wiring(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    approved_manifest.write_text(approved_manifest.read_text().replace(
        'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    module, _ = _load(monkeypatch)
    ops = FakeOps()
    urls = iter(['https://university--first.modal.run', 'https://university--second.modal.run'])
    ops.server_url = lambda *args: next(urls)
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--bootstrap', '--yes'], ops.operations(module))
    assert code == module.EXIT_FAILED and module.load_manifest().modal_url.endswith('--first.modal.run')
    assert not (tmp_path / '.modal-endpoints.runtime.env').exists()
    assert not any(c[0] == 'create_proxy_token' for c in ops.calls)


def _native_policy(module, path):
    text = path.read_text().replace('image_source = "registry"', 'image_source = "modal_build"')
    for field in ('image_ref', 'image_digest', 'image_pull_secret'):
        import re
        text = re.sub(r'^' + field + r' = .*$', field + ' = ""', text, flags=re.M)
    for field, value in module.image_pins().items():
        text = text.replace(field + ' = ""', field + ' = "' + value + '"')
    path.write_text(text)


def test_pin_image_prints_diff_and_preserves_approvals_offline(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    _native_policy(module, approved_manifest)
    for field in module.PIN_FIELDS:
        approved_manifest.write_text(approved_manifest.read_text().replace(
            field + ' = "' + module.image_pins()[field] + '"', field + ' = ""'))
    before = module.load_manifest().plan()
    code, output = _run(module, monkeypatch, tmp_path, ['pin-image'], _forbidden(module))
    assert code == module.EXIT_OK
    manifest = module.load_manifest()
    for field, value in module.image_pins().items():
        assert getattr(manifest, field) == value
        assert '+' + field + ' = "' + value + '"' in output
    assert {k: v for k, v in before.items() if k not in module.PIN_FIELDS} == {
        k: v for k, v in manifest.plan().items() if k not in module.PIN_FIELDS}
    assert 'review and commit' in output
    assert stat.S_IMODE(approved_manifest.stat().st_mode) == 0o644
    code, output = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    assert code == module.EXIT_OK
    assert json.loads(output)['runtime_image_digest'] == manifest.runtime_image_digest


def test_pin_image_refuses_registry_without_changing_it(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    before = approved_manifest.read_bytes()
    code, output = _run(module, monkeypatch, tmp_path, ['pin-image'], _forbidden(module))
    assert code == module.EXIT_REFUSED and 'requires image_source' in output
    assert approved_manifest.read_bytes() == before


@pytest.mark.parametrize('command', [['plan', '--json'], ['run', '--yes'], ['run', '--bootstrap', '--yes']])
def test_native_stale_context_pin_refuses_before_any_operations(monkeypatch, isolated_modules, tmp_path, approved_manifest, command):
    module, _ = _load(monkeypatch)
    _native_policy(module, approved_manifest)
    import re
    text = re.sub(r'^build_context_sha256 = .*$', 'build_context_sha256 = "' + 'e' * 64 + '"', approved_manifest.read_text(), flags=re.M)
    if '--bootstrap' in command:
        text = text.replace('modal_url = "https://university--generation.modal.run"', 'modal_url = ""')
    approved_manifest.write_text(text)
    code, output = _run(module, monkeypatch, tmp_path, command, _forbidden(module))
    assert code == module.EXIT_REFUSED and 'pins mismatch' in output


@pytest.mark.parametrize('bootstrap', [False, True])
def test_native_run_stages_context_cleans_up_and_records_sdk_image(monkeypatch, isolated_modules, tmp_path, approved_manifest, bootstrap):
    module, _ = _load(monkeypatch)
    from scr.gpu_modal.query_path_inference.image_build import COPY_FILES, verify_context
    _native_policy(module, approved_manifest)
    if bootstrap:
        approved_manifest.write_text(approved_manifest.read_text().replace(
            'modal_url = "https://university--generation.modal.run"', 'modal_url = ""'))
    ops = FakeOps()
    contexts = []
    def deploy(serving, environment):
        context, recipe = Path(environment[module.CONTEXT_ENV]), Path(environment[module.DOCKERFILE_ENV])
        contexts.append(context)
        assert context != REPOSITORY
        assert {p.relative_to(context).as_posix() for p in context.rglob('*') if p.is_file()} == COPY_FILES
        verify_context(module.load_manifest(), context, recipe)
        if bootstrap and len(contexts) == 1:
            assert environment['ASSISTANT_MODAL_BOOTSTRAP'] == '1'
        else:
            assert 'ASSISTANT_MODAL_BOOTSTRAP' not in environment
        return 0
    operations = ops.operations(module)
    operations.deploy = deploy
    operations.image_info = lambda *a: {'modal_image_id': 'im-Synthetic123', 'modal_server_id': 'fu-Synthetic456'}
    argv = ['run', '--yes'] + (['--bootstrap'] if bootstrap else [])
    code, output = _run(module, monkeypatch, tmp_path, argv, operations)
    assert code == module.EXIT_OK
    assert len(contexts) == (2 if bootstrap else 1)
    assert len(set(contexts)) == 1 and all(not context.exists() for context in contexts)
    for field in module.PIN_FIELDS:
        assert f'{field}: {getattr(module.load_manifest(), field)}' in output
    assert 'im-Synthetic123' in output
    evidence_path = (tmp_path / '.modal-endpoints.runtime.env').with_suffix('.image.json')
    evidence = json.loads(evidence_path.read_text())
    assert evidence['modal_image_id'] == 'im-Synthetic123'
    assert evidence['runtime_image_digest'] == module.load_manifest().runtime_image_digest
    assert stat.S_IMODE(evidence_path.stat().st_mode) == 0o600
    assert 'modal_image_id' not in approved_manifest.read_text()
    code, output = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    assert code == module.EXIT_OK and json.loads(output)['image_evidence'] == evidence


@pytest.mark.parametrize('metadata', [{}, {'modal_image_id': None, 'modal_server_id': 'fu-Test'},
    {'modal_image_id': 'im-Test', 'modal_server_id': 'fu-Test', 'extra': 'never print synthetic canary'}])
def test_native_metadata_failure_preserves_runtime_wiring(monkeypatch, isolated_modules, tmp_path, approved_manifest, metadata):
    module, _ = _load(monkeypatch)
    _native_policy(module, approved_manifest)
    ops = FakeOps().operations(module)
    ops.image_info = lambda *a: metadata
    endpoint = tmp_path / '.modal-endpoints.runtime.env'
    endpoint.write_text('previous wiring')
    code, output = _run(module, monkeypatch, tmp_path, ['run', '--yes'], ops)
    assert code == module.EXIT_FAILED
    assert endpoint.read_text() == 'previous wiring'
    assert 'never print synthetic canary' not in output
    assert not endpoint.with_suffix('.image.json').exists()


def test_real_image_metadata_uses_public_sdk_info(monkeypatch, isolated_modules):
    module, _ = _load(monkeypatch)
    calls = []
    class Server:
        object_id = 'fu-Reported'
        def info(self, *, refresh):
            assert refresh is True
            return types.SimpleNamespace(image_info=types.SimpleNamespace(image_id='im-Reported'))
    sys.modules['modal'].Server = types.SimpleNamespace(from_name=lambda *args: calls.append(args) or Server())
    assert module._real_image_info('app', 'Server') == {'modal_image_id': 'im-Reported', 'modal_server_id': 'fu-Reported'}
    assert calls == [('app', 'Server')]


def test_pin_image_preserves_concurrent_operator_changes(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    _native_policy(module, approved_manifest)
    original = module.image_pins
    def changed_tree():
        approved_manifest.write_text(approved_manifest.read_text() + '\n# concurrent operator change\n')
        return original()
    monkeypatch.setattr(module, 'image_pins', changed_tree)
    code, output = _run(module, monkeypatch, tmp_path, ['pin-image'], _forbidden(module))
    assert code == module.EXIT_REFUSED and 'changed while pinning' in output
    assert approved_manifest.read_text().endswith('# concurrent operator change\n')


def test_native_staging_is_immutable_when_checkout_changes_after_preparation(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    from scr.gpu_modal.query_path_inference import image_build
    _native_policy(module, approved_manifest)
    operations = FakeOps().operations(module)
    staged = []
    def prepare(*args):
        # Model preparation occurs after staging; changing the source loader
        # now must neither add a new upload nor change staged bytes.
        monkeypatch.setattr(image_build, '_read', lambda *a: pytest.fail('must use the already-staged snapshot'))
        return []
    def deploy(serving, environment):
        context = Path(environment[module.CONTEXT_ENV])
        staged.append(context)
        assert (context / image_build.REQUIREMENTS).read_bytes() == (image_build.ROOT / image_build.REQUIREMENTS).read_bytes()
        return 0
    operations.prepare, operations.deploy = prepare, deploy
    operations.image_info = lambda *a: {'modal_image_id': 'im-Synthetic', 'modal_server_id': 'fu-Synthetic'}
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], operations)
    assert code == module.EXIT_OK and len(staged) == 1
    assert not staged[0].exists()


def test_plan_refuses_stale_or_extra_image_evidence_without_echo(monkeypatch, isolated_modules, tmp_path, approved_manifest):
    module, _ = _load(monkeypatch)
    _native_policy(module, approved_manifest)
    operations = FakeOps().operations(module)
    operations.image_info = lambda *a: {'modal_image_id': 'im-Synthetic', 'modal_server_id': 'fu-Synthetic'}
    code, _ = _run(module, monkeypatch, tmp_path, ['run', '--yes'], operations)
    assert code == module.EXIT_OK
    evidence_path = (tmp_path / '.modal-endpoints.runtime.env').with_suffix('.image.json')
    value = json.loads(evidence_path.read_text())
    for field, replacement in [('extra', 'synthetic private canary'), ('build_context_sha256', 'e' * 64)]:
        evidence_path.write_text(json.dumps({**value, field: replacement}))
        code, output = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
        assert code == module.EXIT_OK and json.loads(output)['image_evidence'] is None
        assert 'synthetic private canary' not in output


@pytest.mark.parametrize('extra,ready', [('', True),
    ('gpu_fallback = ["L4", "L40S"]\n', False),
    ('enable_memory_snapshot = true\nenable_gpu_snapshot = true\nsnapshot_policy_version = "clean-1"\n', False)])
def test_cold_start_plan_preserves_contract_and_reports_runtime_gates(
        monkeypatch, isolated_modules, tmp_path, approved_manifest, extra, ready):
    text = approved_manifest.read_text().replace('min_containers = 1', 'min_containers = 0').replace('max_containers = 4', 'max_containers = 1')
    approved_manifest.write_text(text + '\ncold_start_policy = "min0-snapshot-wake"\ncold_start_approval_version = "cost-1"\n' + extra)
    module, _ = _load(monkeypatch)
    code, output = _run(module, monkeypatch, tmp_path, ['plan', '--json'], _forbidden(module))
    plan = json.loads(output)
    assert (code == 0) is ready
    assert (plan['deployment']['min_containers'], plan['deployment']['max_containers']) == (0, 1)
    assert (plan['readiness'] == 'ready') is ready
