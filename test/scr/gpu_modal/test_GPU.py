"""Legacy Modal fallback decorator shaping without the Modal SDK."""

from __future__ import annotations

import importlib
import sys
import types


def _gpu_module(monkeypatch):
    modal = types.ModuleType("modal")
    modal.App = object
    monkeypatch.setitem(sys.modules, "modal", modal)
    monkeypatch.delitem(sys.modules, "scr.gpu_modal.GPU", raising=False)
    return importlib.import_module("scr.gpu_modal.GPU")


class _App:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    def function(self, **kwargs):
        self.calls.append(("function", kwargs))
        return lambda target: ("function", target)

    def cls(self, **kwargs):
        self.calls.append(("cls", kwargs))
        return lambda target: ("cls", target)


def test_gpu_function_uses_selected_preset_and_overrides_without_mutating_global_config(monkeypatch) -> None:
    module = _gpu_module(monkeypatch)
    app = _App()

    decorator = module.gpu_function(app, preset="dev", timeout=17, custom_flag=True)
    result = decorator("callable")

    assert result == ("function", "callable")
    assert app.calls == [
        (
            "function",
            {**module.PRESETS["dev"], "timeout": 17, "custom_flag": True},
        )
    ]
    assert module.PRESETS["dev"]["timeout"] == 600


def test_gpu_function_uses_class_decorator_for_explicit_class_mode(monkeypatch) -> None:
    module = _gpu_module(monkeypatch)
    app = _App()

    assert module.gpu_function(app, preset="deploy", cls=True)("server") == ("cls", "server")
    assert app.calls == [("cls", module.PRESETS["deploy"])]
