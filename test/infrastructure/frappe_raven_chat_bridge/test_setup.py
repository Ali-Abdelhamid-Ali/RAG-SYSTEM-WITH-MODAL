from __future__ import annotations

import importlib.util
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SETUP_PATH = ROOT / "infrastructure" / "frappe_raven_chat_bridge" / "setup.py"


def test_bridge_package_metadata_declares_only_runtime_dependencies(monkeypatch) -> None:
    """Inspect packaging input without installing a bridge package or dependency."""

    import setuptools

    captured: dict[str, object] = {}
    monkeypatch.setattr(setuptools, "find_packages", lambda: ["raven_chat_bridge"])
    monkeypatch.setattr(setuptools, "setup", lambda **kwargs: captured.update(kwargs))
    spec = importlib.util.spec_from_file_location("bridge_setup_contract", SETUP_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert captured["name"] == "raven_chat_bridge"
    assert captured["version"] == "0.1.0"
    assert captured["packages"] == ["raven_chat_bridge"]
    assert captured["include_package_data"] is True
    assert captured["zip_safe"] is False
    assert captured["install_requires"] == [
        "websockets>=10,<17",
        "http-message-signatures>=2.0.1,<3.0",
        "requests>=2.31,<3.0",
        "redis>=5,<7",
    ]
