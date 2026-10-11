"""Reranker Modal lifecycle stays bound to its compatible HTTP adapter."""

from __future__ import annotations

import importlib
import sys
import types

import pytest


def _modal_stub() -> types.ModuleType:
    modal = types.ModuleType("modal")

    class App:
        def __init__(self, _name: str) -> None:
            pass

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
            return types.SimpleNamespace(add_local_file=lambda *_args, **_kwargs: object())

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
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.bge_reranker_v2_m3_inference.modal_app", raising=False)
    return importlib.import_module("scr.gpu_modal.bge_reranker_v2_m3_inference.modal_app")


def test_starts_the_flag_embedding_http_adapter_after_model_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    events: list[tuple[str, object]] = []
    process = object()
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: events.append(("validate", path)))
    monkeypatch.setattr(module, "validate_pinned_model_provenance", lambda path: events.append(("provenance", path)))
    monkeypatch.setattr(module.subprocess, "Popen", lambda command, *, start_new_session: events.append(("popen", (command, start_new_session))) or process)
    monkeypatch.setattr(module, "wait_for_server", lambda candidate, port, timeout, *, engine: events.append(("wait", (candidate, port, timeout, engine))))

    server = module.BGERerankerServer()
    server.start()

    assert server.process is process
    assert events == [
        ("validate", module.Path(module.MODEL_PATH)),
        ("provenance", module.Path(module.MODEL_PATH)),
        ("popen", (["python", "/app/http_server.py"], True)),
        ("wait", (process, module.PORT, module.config.startup_timeout, "BGE reranker service")),
    ]


def test_start_stops_adapter_on_health_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    process = object()
    stopped: list[object] = []
    monkeypatch.setattr(module, "validate_model_artifacts", lambda _path: None)
    monkeypatch.setattr(module, "validate_pinned_model_provenance", lambda _path: None)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(module, "wait_for_server", lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(module, "stop_server_process", lambda candidate: stopped.append(candidate))

    with pytest.raises(TimeoutError):
        module.BGERerankerServer().start()

    assert stopped == [process]
