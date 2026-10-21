"""``prepare2_modal``: two ephemeral apps -- CPU downloads, and a separate one-L4 fallback -- from a snapshot."""

from __future__ import annotations

import importlib
import inspect
import sys
import types
from pathlib import Path

import pytest


class _Recorder:
    def __init__(self, log: list, label: str) -> None:
        self._log, self._label = log, label

    def __getattr__(self, name: str) -> "_Recorder":
        if name.startswith("__"):
            raise AttributeError(name)
        return _Recorder(self._log, f"{self._label}.{name}")

    def __call__(self, *args, **kwargs):
        if len(args) == 1 and not kwargs and inspect.isfunction(args[0]):
            self._log.append((f"{self._label}<-{args[0].__name__}", (), {}))
            return args[0]
        self._log.append((self._label, args, kwargs))
        return _Recorder(self._log, f"{self._label}()")


def _import(monkeypatch, *, local: bool = False, snapshot: Path | None = None):
    log: list = []
    stub = types.ModuleType("modal")
    root = _Recorder(log, "modal")
    apps: list = []

    def make_app(*args, **kwargs):  # each App gets its own label: app0, app1, ...
        log.append(("modal.App", args, kwargs))
        apps.append(_Recorder(log, f"app{len(apps)}"))
        return apps[-1]

    stub.App = make_app
    stub.Image, stub.Volume = root.Image, root.Volume
    stub.is_local = lambda: local
    monkeypatch.setitem(sys.modules, "modal", stub)
    for name in [name for name in sys.modules if name.startswith("scr.gpu_modal")]:
        monkeypatch.delitem(sys.modules, name)
    core = importlib.import_module("scr.gpu_modal.prepare2")
    monkeypatch.setattr(core, "SOURCE_SNAPSHOT", snapshot)
    return importlib.import_module("scr.gpu_modal.prepare2_modal"), log


@pytest.fixture(autouse=True)
def _restore_modules():
    saved = {name: module for name, module in sys.modules.items() if name.startswith("scr.gpu_modal")}
    yield
    for name in [name for name in sys.modules if name.startswith("scr.gpu_modal")]:
        sys.modules.pop(name, None)
    sys.modules.update(saved)


def _functions(log: list) -> dict[str, dict]:
    """``app label -> (decorator options, decorated function name)``."""

    options = {label.split(".")[0]: kwargs for label, _a, kwargs in log if label.endswith(".function")}
    names = {label.split(".")[0]: label.split("<-")[1] for label, _a, _k in log if "<-" in label}
    return {app: {"options": options[app], "name": names[app]} for app in options}


def test_downloads_and_the_gpu_fallback_are_separate_apps(monkeypatch) -> None:
    module, log = _import(monkeypatch)
    functions = _functions(log)

    assert functions["app0"]["name"] == "prepare_artifact" and functions["app1"]["name"] == "requantize_artifact"
    download, quantize = functions["app0"]["options"], functions["app1"]["options"]
    assert "gpu" not in download and download["image"] is module.download_image
    assert quantize["gpu"] == module.core.QUANTIZE_GPU == "L4" and quantize["image"] is module.quantize_image
    for options in (download, quantize):
        assert options["max_containers"] == 1 and options["retries"] == 0 and options["timeout"] > 0
        assert "min_containers" not in options and "buffer_containers" not in options  # no warm floor
    installs = [args for label, args, _k in log if label.endswith(".pip_install")]
    assert installs[0] == tuple(module.core.DOWNLOAD_PACKAGES)
    # CPU adoption imports the snapshot lifecycle through deployment; it must
    # work without the serving/GPU image supplying this runtime dependency.
    assert {"httpx>=0.28,<1", "fastapi>=0.115,<1", "uvicorn>=0.30,<1", "pillow>=12.3.0,<13"} <= set(installs[0])
    assert set(module.core.QUANTIZE_PACKAGES) <= set(installs[1])
    assert [(args, kwargs) for label, args, kwargs in log if label == "modal.App"] == [
        ((module.ACCOUNT.PREPARE2_APP,), {"include_source": False})] * 2
    assert not [label for label, _a, _k in log if label.endswith(".deploy")]


def test_built_locally_both_images_carry_the_snapshot_and_refuse_without_one(monkeypatch, tmp_path) -> None:
    _module, log = _import(monkeypatch, local=True, snapshot=tmp_path)
    adds = [(args, kwargs) for label, args, kwargs in log if label.endswith(".add_local_dir")]
    assert adds == [((tmp_path / "scr",), {"remote_path": "/root/scr", "copy": True})] * 2
    with pytest.raises(RuntimeError, match="source snapshot"):
        _import(monkeypatch, local=True, snapshot=None)


@pytest.mark.parametrize("name, quantizes", [("prepare_artifact", False), ("requantize_artifact", True)])
def test_each_function_prepares_on_its_volume_and_commits_it(monkeypatch, name, quantizes) -> None:
    module, log = _import(monkeypatch)
    seen: dict = {}

    def fake_prepare(spec, root, *, force, download, quantize=None):
        seen.update(root=root, force=force, download=download, quantize=quantize)
        return {"key": spec["key"], "status": "prepared"}

    monkeypatch.setattr(module.core, "prepare_artifact_at", fake_prepare)
    log.clear()
    spec = {"key": "MedMO-8B-FP8", "volume": "medmo-model", "allow_patterns": None, "ignore_patterns": ("onnx/*",)}

    assert getattr(module, name)(spec, True) == {"key": "MedMO-8B-FP8", "status": "prepared"}
    assert seen["root"] == Path("/volumes/medmo-model") and seen["force"] is True and callable(seen["download"])
    assert (seen["quantize"] is module.core._requantize_medmo) is quantizes
    assert [label for label, _a, _k in log] == ["modal.Volume.from_name().commit"]


def test_legacy_modal_retrieval_preparation_is_refused(monkeypatch):
    module, _ = _import(monkeypatch)
    for name in ('prepare_artifact', 'requantize_artifact'):
        with pytest.raises(ValueError, match='retired'):
            getattr(module, name)({'key': 'bge-m3', 'volume': 'rag-models'})
