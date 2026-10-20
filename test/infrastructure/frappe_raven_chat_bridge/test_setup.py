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
        "raven-service-auth @ file:///home/frappe/frappe-bench/apps/raven_chat_bridge/vendor/raven_service_auth-0.1.2-py3-none-any.whl#sha256=0f39184cfbeee3c60f23083c7327221f2a44841690a15ec1a695352ad65e72d9",
        "websockets>=10,<17",
        "http-message-signatures>=2.0.1,<3.0",
        "requests>=2.31,<3.0",
        "redis>=5,<8",
        "typing_extensions>=4.16,<5",
        "openai==3.34.0",
        "starlette==1.8.0",
    ]


BRIDGE = ROOT / "infrastructure" / "frappe_raven_chat_bridge"


def _toml(path: Path) -> dict:
    import tomllib

    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_the_distribution_name_is_the_frappe_app_name_so_bench_get_app_registers_it() -> None:
    """``bench get-app`` names ``apps/<dir>`` after ``[project] name``; only
    ``apps/raven_chat_bridge`` reaches ``apps.txt`` for ``install-app``."""

    import runpy

    pyproject = _toml(BRIDGE / "pyproject.toml")
    hooks = runpy.run_path(str(BRIDGE / "raven_chat_bridge" / "hooks.py"))
    source = SETUP_PATH.read_text(encoding="utf-8")

    assert pyproject["project"]["name"] == "raven_chat_bridge"
    assert pyproject["tool"]["bench"]["app_name"] == "raven_chat_bridge"
    assert hooks["app_name"] == "raven_chat_bridge"
    assert 'name="raven_chat_bridge"' in source


def test_every_module_in_modules_txt_is_an_importable_package() -> None:
    """Frappe imports ``raven_chat_bridge.<scrubbed module>`` while installing."""

    from setuptools import find_packages

    modules = [
        line.strip()
        for line in (BRIDGE / "raven_chat_bridge" / "modules.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert modules == ["Raven Chat Bridge"]
    packages = set(find_packages(where=str(BRIDGE)))
    for module in modules:
        scrubbed = module.replace(" ", "_").replace("-", "_").lower()
        assert (BRIDGE / "raven_chat_bridge" / scrubbed / "__init__.py").is_file(), module
        assert f"raven_chat_bridge.{scrubbed}" in packages


def test_the_redis_pin_admits_the_frappe_16_bench_redis_in_every_bench_installed_manifest() -> None:
    """Frappe 16.34 pins ``redis~=7.1.0``; a lower ceiling downgrades it (T3 4.5)."""

    from packaging.requirements import Requirement

    bridge = [Requirement(item) for item in _toml(BRIDGE / "pyproject.toml")["project"]["dependencies"]]
    shared = [Requirement(item) for item in _toml(ROOT / "scr" / "shared" / "pyproject.toml")["project"]["dependencies"]]
    pins = {str(req.specifier) for req in bridge + shared if req.name == "redis"}
    assert len(pins) == 1
    (pin,) = [req.specifier for req in bridge if req.name == "redis"]
    assert "redis>=5,<8" in SETUP_PATH.read_text(encoding="utf-8")
    assert pin.contains("7.1.0") and pin.contains("7.1.9") and pin.contains("6.4.0")
    assert not pin.contains("8.0.0")
