"""Local-only coverage for the retired Modal RPC MedMo fallback.

The tests replace Modal, Torch, Transformers, and vision utilities before import;
they never load a model, contact Modal, or allocate a GPU.
"""

from __future__ import annotations

import importlib
from pathlib import Path
import sys
import types

import pytest


def _modal_stub() -> types.ModuleType:
    modal = types.ModuleType("modal")

    class _Image:
        @classmethod
        def from_registry(cls, *_args, **_kwargs):
            return cls()

        def apt_install(self, *_args, **_kwargs):
            return self

        def pip_install(self, *_args, **_kwargs):
            return self

        def env(self, *_args, **_kwargs):
            return self

    class _Volume:
        @staticmethod
        def from_name(_name: str):
            return object()

    class _App:
        def __init__(self, _name: str) -> None:
            pass

        @staticmethod
        def function(**_kwargs):
            return lambda target: target

        @staticmethod
        def cls(**_kwargs):
            return lambda target: target

        @staticmethod
        def local_entrypoint(**_kwargs):
            return lambda target: target

    modal.App = _App
    modal.Image = _Image
    modal.Volume = _Volume
    modal.enter = lambda **_kwargs: (lambda target: target)
    modal.method = lambda **_kwargs: (lambda target: target)
    return modal


def _module(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "modal", _modal_stub())
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.GPU", raising=False)
    monkeypatch.delitem(sys.modules, "scr.stores.llm.providors.medmo_8b_fp8", raising=False)
    return importlib.import_module("scr.stores.llm.providors.medmo_8b_fp8")


def test_detect_input_type_and_message_shaping_keep_text_and_image_contracts(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)

    assert module._detect_input_type("question", None) is module.InputType.TEXT
    assert module._detect_input_type(None, "/tmp/picture.png") is module.InputType.IMAGE
    with pytest.raises(ValueError, match="No input"):
        module._detect_input_type(None, None)

    instance = object.__new__(module.MedMo8BFP8)
    assert instance._build_messages(module.InputType.TEXT, "question", None) == [
        {"role": "system", "content": module.MEDMO_SYSTEM_PROMPT},
        {"role": "user", "content": [{"type": "text", "text": "question"}]},
    ]
    assert instance._build_messages(module.InputType.IMAGE, None, "/tmp/picture.png")[1] == {
        "role": "user",
        "content": [
            {"type": "image", "image": "/tmp/picture.png"},
            {"type": "text", "text": ""},
        ],
    }


def test_load_validates_artifacts_before_constructing_and_evaluating_model(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    events: list[tuple[str, object]] = []

    class _Model:
        def eval(self):
            events.append(("eval", self))

    model = _Model()
    transformers = types.ModuleType("transformers")
    transformers.Qwen3VLForConditionalGeneration = types.SimpleNamespace(
        from_pretrained=lambda path, **kwargs: events.append(("model", (path, kwargs))) or model,
    )
    transformers.AutoProcessor = types.SimpleNamespace(
        from_pretrained=lambda path: events.append(("processor", path)) or "processor",
    )
    monkeypatch.setitem(sys.modules, "transformers", transformers)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: events.append(("validate", path)))

    instance = object.__new__(module.MedMo8BFP8)
    instance.load()

    assert events == [
        ("validate", Path(module.MODEL_PATH)),
        ("model", (module.MODEL_PATH, {"dtype": "auto", "device_map": "auto"})),
        ("eval", model),
        ("processor", module.MODEL_PATH),
    ]
    assert instance.model is model
    assert instance.processor == "processor"


def test_predict_shapes_generation_trims_prompt_and_removes_temporary_image(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    vision = types.ModuleType("qwen_vl_utils")
    seen: dict[str, object] = {}
    vision.process_vision_info = lambda messages: (seen.setdefault("vision_messages", messages) and ["image"], None)
    monkeypatch.setitem(sys.modules, "qwen_vl_utils", vision)

    class _InferenceMode:
        def __enter__(self):
            seen["inference"] = True

        def __exit__(self, *_args):
            return False

    torch = types.ModuleType("torch")
    torch.inference_mode = _InferenceMode
    monkeypatch.setitem(sys.modules, "torch", torch)

    class _Inputs(dict):
        def __init__(self) -> None:
            super().__init__(input_ids=[[10, 11]])

        @property
        def input_ids(self):
            return self["input_ids"]

        def to(self, device):
            seen["device"] = device
            return self

    class _Processor:
        def apply_chat_template(self, messages, **kwargs):
            seen["template"] = (messages, kwargs)
            return "rendered"

        def __call__(self, **kwargs):
            seen["processor"] = kwargs
            return _Inputs()

        def batch_decode(self, values, **kwargs):
            seen["decoded"] = (values, kwargs)
            return ["decoded answer"]

    class _Model:
        device = "fake-device"

        def generate(self, **kwargs):
            seen["generate"] = kwargs
            return [[10, 11, 12, 13]]

    instance = object.__new__(module.MedMo8BFP8)
    instance.processor = _Processor()
    instance.model = _Model()
    original_vision = vision.process_vision_info

    def _vision(messages):
        path = messages[1]["content"][0]["image"]
        seen["temporary_path"] = path
        assert Path(path).read_bytes() == b"image-bytes"
        return ["image"], None

    vision.process_vision_info = _vision
    try:
        assert instance.predict(text="question", image_bytes=b"image-bytes", image_filename="scan.jpg", max_new_tokens=7) == "decoded answer"
    finally:
        vision.process_vision_info = original_vision

    assert seen["generate"] == {"input_ids": [[10, 11]], "max_new_tokens": 7, "use_cache": True}
    assert seen["decoded"] == ([[12, 13]], {"skip_special_tokens": True, "clean_up_tokenization_spaces": False})
    assert seen["inference"] is True
    assert not Path(str(seen["temporary_path"])).exists()


def test_predict_rejects_invalid_budget_before_any_input_or_model_work(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    instance = object.__new__(module.MedMo8BFP8)
    vision = types.ModuleType("qwen_vl_utils")
    vision.process_vision_info = lambda _messages: (None, None)
    monkeypatch.setitem(sys.modules, "qwen_vl_utils", vision)
    monkeypatch.setitem(sys.modules, "torch", types.ModuleType("torch"))

    with pytest.raises(ValueError, match="max_new_tokens"):
        instance.predict(text="question", max_new_tokens=0)
