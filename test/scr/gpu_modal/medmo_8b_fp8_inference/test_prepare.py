"""Preparation behavior tests with temporary paths and local dependency doubles."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path


def _modal_stub() -> types.ModuleType:
    modal = types.ModuleType("modal")

    class App:
        def __init__(self, name: str) -> None:
            self.name = name

        @staticmethod
        def function(**_kwargs):
            return lambda function: function

    class Image:
        @staticmethod
        def debian_slim(**_kwargs):
            return Image()

        def pip_install(self, *_packages):
            return self

    class Volume:
        @staticmethod
        def from_name(_name: str, **_kwargs):
            return types.SimpleNamespace(commit=lambda: None)

    modal.App = App
    modal.Image = Image
    modal.Volume = Volume
    return modal


def _module(monkeypatch):
    monkeypatch.setitem(sys.modules, "modal", _modal_stub())
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.medmo_8b_fp8_inference.prepare", raising=False)
    return importlib.import_module("scr.gpu_modal.medmo_8b_fp8_inference.prepare")


def test_prepare_existing_destination_only_validates_and_commits(monkeypatch, tmp_path: Path) -> None:
    module = _module(monkeypatch)
    destination = tmp_path / "MedMO-8B-FP8"
    destination.mkdir()
    commits: list[str] = []
    monkeypatch.setattr(module, "DESTINATION", destination)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: commits.append(f"validated:{path.name}"))
    module.volume = types.SimpleNamespace(commit=lambda: commits.append("committed"))

    assert module.prepare(force=False) == str(destination)
    assert commits == ["validated:MedMO-8B-FP8", "committed"]


def test_prepare_downloads_quantizes_and_replaces_destination_only_after_local_snapshot(monkeypatch, tmp_path: Path) -> None:
    module = _module(monkeypatch)
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "obsolete").write_text("old")
    calls: list[object] = []

    huggingface = types.ModuleType("huggingface_hub")
    huggingface.snapshot_download = lambda **kwargs: calls.append(("download", kwargs))
    torch = types.ModuleType("torch")
    torch.bfloat16 = object()
    torchao = types.ModuleType("torchao.quantization")
    torchao.Float8DynamicActivationFloat8WeightConfig = lambda *, granularity: ("fp8", granularity)
    torchao.PerRow = lambda: "per-row"
    quantization_configs = []

    class TorchAoConfig:
        def __init__(self, **kwargs) -> None:
            calls.append(("quantization", kwargs))
            self.kwargs = kwargs
            quantization_configs.append(self)

    class Model:
        def save_pretrained(self, path, *, safe_serialization: bool) -> None:
            calls.append(("save_model", Path(path), safe_serialization))

    class Processor:
        def save_pretrained(self, path) -> None:
            calls.append(("save_processor", Path(path)))

    class Qwen:
        @staticmethod
        def from_pretrained(path, **kwargs):
            calls.append(("load_model", Path(path), kwargs))
            return Model()

    class AutoProcessor:
        @staticmethod
        def from_pretrained(path, **kwargs):
            calls.append(("load_processor", Path(path), kwargs))
            return Processor()

    transformers = types.ModuleType("transformers")
    transformers.AutoProcessor = AutoProcessor
    transformers.Qwen3VLForConditionalGeneration = Qwen
    transformers.TorchAoConfig = TorchAoConfig
    monkeypatch.setitem(sys.modules, "huggingface_hub", huggingface)
    monkeypatch.setitem(sys.modules, "torch", torch)
    monkeypatch.setitem(sys.modules, "torchao.quantization", torchao)
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    monkeypatch.setattr(module, "SOURCE_PATH", source)
    monkeypatch.setattr(module, "DESTINATION", destination)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: calls.append(("validated", Path(path))))
    module.volume = types.SimpleNamespace(commit=lambda: calls.append(("committed",)))

    assert module.prepare(force=True) == str(destination)
    assert not destination.exists()  # Test doubles do not materialize a checkpoint.
    assert calls[0] == (
        "download",
        {"repo_id": module.SOURCE_REPOSITORY, "local_dir": str(source), "force_download": True},
    )
    assert calls[1] == ("quantization", {"quant_type": ("fp8", "per-row"), "modules_to_not_convert": ["lm_head", "visual"]})
    assert calls[2] == (
        "load_model",
        source,
        {
            "dtype": torch.bfloat16,
            "device_map": "auto",
            "low_cpu_mem_usage": True,
            "quantization_config": quantization_configs[0],
            "local_files_only": True,
        },
    )
    assert calls[3] == ("save_model", destination, True)
    assert calls[4] == ("load_processor", source, {"local_files_only": True})
    assert calls[5] == ("save_processor", destination)
    assert calls[6:] == [("validated", destination), ("committed",)]
