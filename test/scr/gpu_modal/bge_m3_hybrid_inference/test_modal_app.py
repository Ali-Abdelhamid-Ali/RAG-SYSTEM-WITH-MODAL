"""``scr/gpu_modal/bge_m3_hybrid_inference/modal_app.py``: the hybrid server lifecycle.

Mirror of the deployment module (``test/inventory/non_rag_inventory.py``'s 1:1
rule), modelled on the reranker's ``test_modal_app.py``.  ``modal`` is replaced
by a recording stub before import, so nothing here reaches Modal, deploys an
app, starts a container or spends anything.
"""

from __future__ import annotations

import importlib
import sys
import types

import pytest

_MODULE = "scr.gpu_modal.bge_m3_hybrid_inference.modal_app"


def _modal_stub(recorded: dict[str, object]) -> types.ModuleType:
    modal = types.ModuleType("modal")

    class _Image:
        def add_local_file(self, local, *, remote_path, copy):
            recorded.setdefault("local_files", []).append((local.name, remote_path, copy))
            return self

    class App:
        def __init__(self, name: str) -> None:
            recorded["app"] = name

        @staticmethod
        def server(**kwargs):
            recorded["server"] = kwargs
            return lambda cls: cls

    class Image:
        @staticmethod
        def from_dockerfile(path):
            recorded["dockerfile"] = path.name
            return _Image()

    class Volume:
        @staticmethod
        def from_name(name: str, **kwargs):
            recorded["volume"] = (name, kwargs)
            return object()

    modal.App = App
    modal.Image = Image
    modal.Volume = Volume
    modal.enter = lambda: (lambda function: function)
    modal.exit = lambda: (lambda function: function)
    return modal


def _module(monkeypatch: pytest.MonkeyPatch, recorded: dict[str, object] | None = None):
    for name in ("MIN_CONTAINERS", "BUFFER_CONTAINERS", "MAX_CONTAINERS"):
        monkeypatch.delenv(f"HYBRID_BGE_SERVER_{name}", raising=False)
    monkeypatch.setitem(sys.modules, "modal", _modal_stub({} if recorded is None else recorded))
    monkeypatch.delitem(sys.modules, _MODULE, raising=False)
    return importlib.import_module(_MODULE)


def test_the_app_declares_zero_warm_replicas_its_own_volume_path_and_both_adapter_files(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, object] = {}
    module = _module(monkeypatch, recorded)

    assert recorded["app"] == "bge-m3-hybrid-inference"
    assert recorded["dockerfile"] == "Dockerfile"
    assert recorded["volume"] == ("rag-models", {})  # serving never creates the volume
    assert recorded["local_files"] == [
        ("http_server.py", "/app/http_server.py", True),
        ("model_provenance.py", "/app/model_provenance.py", True),
    ]
    server = recorded["server"]
    assert server["port"] == module.PORT
    assert server["volumes"].keys() == {"/models"}
    # A warm floor bills with zero traffic (CLAUDE.md §2.3); the default is none.
    assert server["min_containers"] == 0
    assert server["buffer_containers"] == 0
    assert server["unauthenticated"] is False
    assert server["env"]["MODEL_PATH"] == module.MODEL_PATH == "/models/source/bge-m3-hybrid-5617a9f61b028005"
    assert server["env"]["HYBRID_BGE_SERVER_MIN_CONTAINERS"] == "0"


def test_starts_the_hybrid_http_adapter_after_artifact_and_provenance_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    events: list[tuple[str, object]] = []
    process = object()
    monkeypatch.setattr(module, "validate_model_artifacts", lambda path: events.append(("validate", path)))
    monkeypatch.setattr(module, "validate_pinned_model_provenance", lambda path: events.append(("provenance", path)))
    monkeypatch.setattr(module.subprocess, "Popen", lambda command, *, start_new_session: events.append(("popen", (command, start_new_session))) or process)
    monkeypatch.setattr(module, "wait_for_server", lambda candidate, port, timeout, *, engine: events.append(("wait", (candidate, port, timeout, engine))))

    server = module.BGEHybridServer()
    server.start()

    assert server.process is process
    assert events == [
        ("validate", module.Path(module.MODEL_PATH)),
        ("provenance", module.Path(module.MODEL_PATH)),
        ("popen", (["python", "/app/http_server.py"], True)),
        ("wait", (process, module.PORT, module.config.startup_timeout, "BGE-M3 hybrid service")),
    ]


def test_a_provenance_mismatch_refuses_before_any_process_starts(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    monkeypatch.setattr(module, "validate_model_artifacts", lambda _path: None)

    def mismatch(_path) -> None:
        raise RuntimeError("BGE-M3 model provenance does not match the pinned revision")

    monkeypatch.setattr(module, "validate_pinned_model_provenance", mismatch)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: pytest.fail("a process started"))

    with pytest.raises(RuntimeError, match="pinned revision"):
        module.BGEHybridServer().start()


def test_start_stops_the_adapter_on_health_failure_and_stop_tolerates_no_process(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module(monkeypatch)
    process = object()
    stopped: list[object] = []
    monkeypatch.setattr(module, "validate_model_artifacts", lambda _path: None)
    monkeypatch.setattr(module, "validate_pinned_model_provenance", lambda _path: None)
    monkeypatch.setattr(module.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(module, "wait_for_server", lambda *_args, **_kwargs: (_ for _ in ()).throw(TimeoutError()))
    monkeypatch.setattr(module, "stop_server_process", lambda candidate: stopped.append(candidate))

    with pytest.raises(TimeoutError):
        module.BGEHybridServer().start()
    assert stopped == [process]

    module.BGEHybridServer().stop()
    assert stopped == [process, None]
