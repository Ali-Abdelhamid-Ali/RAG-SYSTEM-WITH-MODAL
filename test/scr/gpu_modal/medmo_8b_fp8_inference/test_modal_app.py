"""Modal lifecycle tests using local decorator and process doubles only."""

from __future__ import annotations

import importlib
import sys
import types

import pytest


def _modal_stub() -> types.ModuleType:
    modal = types.ModuleType("modal")

    class App:
        def __init__(self, name: str) -> None:
            self.name = name

        @staticmethod
        def server(**_kwargs):
            return lambda cls: cls

        @staticmethod
        def enter():
            return lambda function: function

        @staticmethod
        def exit():
            return lambda function: function

    class Image:
        @staticmethod
        def from_dockerfile(_path):
            return object()

    class Volume:
        @staticmethod
        def from_name(_name: str):
            return object()

    modal.App = App
    modal.Image = Image
    modal.Volume = Volume
    modal.enter = App.enter
    modal.exit = App.exit
    return modal


def _module(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setitem(sys.modules, "modal", _modal_stub())
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.medmo_8b_fp8_inference.modal_app", raising=False)
    return importlib.import_module("scr.gpu_modal.medmo_8b_fp8_inference.modal_app")


def test_start_validates_model_then_launches_and_waits_with_runtime_config(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    runtime = types.SimpleNamespace(sglang_command=lambda: ["sglang", "serve", "--model-path", "/weights/test"], startup_timeout=42)
    events: list[tuple[str, object]] = []
    process = object()
    monkeypatch.setattr(module.MedMoServingConfig, "from_env", classmethod(lambda _cls: runtime))
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: events.append(("validate", path)))
    monkeypatch.setattr(
        module.subprocess,
        "Popen",
        lambda command, *, start_new_session: events.append(("popen", (command, start_new_session))) or process,
    )
    monkeypatch.setattr(
        module,
        "wait_for_server",
        lambda candidate, port, timeout, *, engine: events.append(("wait", (candidate, port, timeout, engine))),
    )

    server = module.MedMoServer()
    server.start()

    assert server.process is process
    assert events == [
        ("validate", module.Path(module.MODEL_PATH)),
        ("popen", (["sglang", "serve", "--model-path", "/weights/test"], True)),
        ("wait", (process, module.PORT, 42, "SGLang")),
    ]


def test_start_stops_the_process_when_health_fails_including_cancellation(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    runtime = types.SimpleNamespace(sglang_command=lambda: ["sglang", "serve"], startup_timeout=5)
    process = object()
    stopped: list[object] = []
    monkeypatch.setattr(module.MedMoServingConfig, "from_env", classmethod(lambda _cls: runtime))
    monkeypatch.setattr(module, "validate_model_artifacts", lambda _path: None)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(module, "wait_for_server", lambda *_args, **_kwargs: (_ for _ in ()).throw(KeyboardInterrupt()))
    monkeypatch.setattr(module, "stop_server_process", lambda candidate: stopped.append(candidate))

    with pytest.raises(KeyboardInterrupt):
        module.MedMoServer().start()

    assert stopped == [process]


def test_stop_is_idempotent_when_start_never_assigned_a_process(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    stopped: list[object | None] = []
    monkeypatch.setattr(module, "stop_server_process", lambda candidate: stopped.append(candidate))

    module.MedMoServer().stop()

    assert stopped == [None]
