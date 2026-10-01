"""Lazy Modal helper import behavior."""

from __future__ import annotations

import importlib
import sys
import types


def test_gpu_function_is_lazy_and_unknown_exports_raise_attribute_error(monkeypatch) -> None:
    for name in tuple(sys.modules):
        if name == "scr.gpu_modal" or name.startswith("scr.gpu_modal."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    gpu = types.ModuleType("scr.gpu_modal.GPU")
    sentinel = object()
    gpu.gpu_function = sentinel
    monkeypatch.setitem(sys.modules, "scr.gpu_modal.GPU", gpu)

    module = importlib.import_module("scr.gpu_modal")

    assert "scr.gpu_modal.GPU" in sys.modules
    assert "gpu_function" not in module.__dict__
    assert module.gpu_function is sentinel
    assert "PRESETS" in module.__all__ and "gpu_function" in module.__all__
    try:
        getattr(module, "missing_export")
    except AttributeError as error:
        assert "missing_export" in str(error)
    else:
        raise AssertionError("unknown lazy export must fail")
