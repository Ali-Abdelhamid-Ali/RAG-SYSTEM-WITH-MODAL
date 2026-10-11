from __future__ import annotations

import importlib
import json
import sys
import types


def _module(monkeypatch):
    modal = types.ModuleType("modal")

    class App:
        def __init__(self, _name):
            pass

        @staticmethod
        def function(**_kwargs):
            return lambda function: function

    class Image:
        @staticmethod
        def debian_slim(**_kwargs):
            return types.SimpleNamespace(pip_install=lambda *_packages: object())

    class Volume:
        @staticmethod
        def from_name(_name, **_kwargs):
            return types.SimpleNamespace(commit=lambda: None)

    modal.App, modal.Image, modal.Volume = App, Image, Volume
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.bge_reranker_v2_m3_inference.prepare", raising=False)
    return importlib.import_module("scr.gpu_modal.bge_reranker_v2_m3_inference.prepare")


def test_prepare_pins_and_records_the_immutable_model_revision(monkeypatch, tmp_path) -> None:
    module = _module(monkeypatch)
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(module, "DESTINATION", tmp_path)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: calls.append({"validated": path}))
    hub = types.ModuleType("huggingface_hub")
    hub.snapshot_download = lambda **kwargs: calls.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)

    assert module.prepare(force=True) == str(tmp_path)

    assert calls[0] == {
        "repo_id": module.REPOSITORY,
        "revision": module.MODEL_REVISION,
        "local_dir": str(tmp_path),
        "force_download": True,
    }
    assert calls[1] == {"validated": tmp_path}
    assert json.loads((tmp_path / module.PROVENANCE_FILE).read_text()) == {
        "repository": module.REPOSITORY,
        "revision": module.MODEL_REVISION,
    }
