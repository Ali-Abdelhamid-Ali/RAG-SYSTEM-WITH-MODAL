"""``scr.gpu_modal`` is a bare package marker: it imports nothing.

The legacy ``gpu_function``/``PRESETS`` exports were removed with the GPU
presets.  This guards against a re-export quietly reappearing, and proves the
package still imports with no Modal SDK present, which every pure-config
module beneath it relies on.
"""

from __future__ import annotations

import importlib
import sys

import pytest


def test_package_imports_without_modal_and_exports_no_legacy_preset_api(monkeypatch) -> None:
    for name in tuple(sys.modules):
        if name == "scr.gpu_modal" or name.startswith("scr.gpu_modal."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setitem(sys.modules, "modal", None)  # any `import modal` would raise

    module = importlib.import_module("scr.gpu_modal")

    assert not hasattr(module, "__all__")
    assert not [name for name in sys.modules if name.startswith("scr.gpu_modal.")]
    for legacy in ("gpu_function", "PRESETS"):
        with pytest.raises(AttributeError):
            getattr(module, legacy)


@pytest.mark.parametrize("retired", ["scr.gpu_modal.GPU", "scr.gpu_modal.config"])
def test_the_retired_preset_modules_are_gone(monkeypatch, retired: str) -> None:
    monkeypatch.delitem(sys.modules, retired, raising=False)
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(retired)
