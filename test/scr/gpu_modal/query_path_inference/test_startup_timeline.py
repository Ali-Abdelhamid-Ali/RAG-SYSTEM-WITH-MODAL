"""Cold-start phase markers: instrumentation only, never a change in behaviour.

Every test uses stubs: no GPU, model, SGLang process, Modal call or network.
TIMELINE-MARKER: startup-timeline-tests-v1-20261011.
"""

from __future__ import annotations

import ast
import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from test.scr.gpu_modal.query_path_inference.medmo_record import write_prepared_medmo_record
from scr.gpu_modal.query_path_inference import runtime as runtime_module
from scr.gpu_modal.query_path_inference import startup_timeline
from scr.gpu_modal.query_path_inference.config import QueryPathSettings
from scr.gpu_modal.query_path_inference.providers import QueryGpuExecutor
from scr.gpu_modal.query_path_inference.runtime import QueryModelPaths, QueryRuntime

PACKAGE = Path(__file__).resolve().parents[4] / "scr" / "gpu_modal" / "query_path_inference"
_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
_RERANKER_REVISION = "953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e"


def _emitted_markers() -> dict[str, list[str]]:
    emitted: dict[str, list[str]] = {}
    for path in sorted(PACKAGE.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "mark" and node.args:
                assert isinstance(node.args[0], ast.Constant), f"{path.name}: marker name must be a literal"
                emitted.setdefault(path.name, []).append(node.args[0].value)
    return emitted


def test_a_marker_is_one_json_line_with_the_phase_and_wall_clock_only() -> None:
    lines: list[str] = []
    startup_timeline.mark("sglang_healthy", clock=lambda: 1760188000.12345, emit=lines.append)
    assert [json.loads(line) for line in lines] == [{"coldstart_phase": "sglang_healthy", "unix": 1760188000.123}]


def test_the_default_emitter_prints_one_flushed_line(capsys: pytest.CaptureFixture[str]) -> None:
    startup_timeline.mark("runtime_start_begin", clock=lambda: 1.0)
    assert capsys.readouterr().out == '{"coldstart_phase": "runtime_start_begin", "unix": 1.0}\n'


def test_an_undeclared_phase_is_refused_and_a_broken_stdout_never_fails_startup() -> None:
    with pytest.raises(ValueError, match="undeclared"):
        startup_timeline.mark("sglang_healty", emit=lambda line: None)

    def broken(line: str) -> None:
        raise OSError("stdout closed")

    assert startup_timeline.mark("sglang_healthy", emit=broken) is None


def test_every_declared_phase_is_emitted_and_every_emitted_marker_is_declared() -> None:
    emitted = _emitted_markers()
    flat = [phase for phases in emitted.values() for phase in phases]
    assert flat, "the scan found no marker; it went vacuous"
    assert len(flat) == len(set(flat)), "a phase is emitted from two places"
    assert set(flat) == set(startup_timeline.PHASES)
    # Only the serving process reports phases; the Modal packaging is untouched.
    assert set(emitted) == {"http_server.py", "runtime.py"}


def test_the_modal_packaging_does_not_import_the_timeline() -> None:
    source = (PACKAGE / "deployment.py").read_text(encoding="utf-8")
    assert "startup_timeline" not in source and "mark(" not in source


def test_the_timeline_imports_only_the_standard_library() -> None:
    tree = ast.parse((PACKAGE / "startup_timeline.py").read_text(encoding="utf-8"))
    modules = {
        node.module if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert modules == {"__future__", "json", "time", "collections.abc"}


class _Process:
    pid = 91

    def poll(self) -> None:
        return None

    def wait(self, timeout: int) -> None:
        return None


async def _aclose() -> None:
    return None


def _runtime(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, events: list[str]) -> QueryRuntime:
    medmo, embedding, reranker = (tmp_path / name for name in ("medmo", "embedding", "reranker"))
    for path in (medmo, embedding, reranker):
        path.mkdir()
    (medmo / "config.json").write_text(json.dumps({"quantization_config": {"quant_method": "compressed-tensors"}}))
    write_prepared_medmo_record(medmo)
    (embedding / "config.json").write_text(json.dumps({"max_position_embeddings": 8192}))
    (tmp_path / "e.meta").write_text(_REVISION + "\n")
    (tmp_path / "r.meta").write_text(_RERANKER_REVISION + "\n")
    contract = tmp_path / "contract.json"
    contract.write_text(json.dumps({
        "embedding": {"repository": "BAAI/bge-m3", "revision": _REVISION, "dimensions": 1024, "max_length": 8192, "l2_normalized": True},
        "reranker": {"repository": "BAAI/bge-reranker-v2-m3", "revision": _RERANKER_REVISION},
    }))
    settings = QueryPathSettings(model_contract_sha256=hashlib.sha256(contract.read_bytes()).hexdigest())
    executor = QueryGpuExecutor(settings)

    def build(**kwargs):
        events.append("build")
        return (SimpleNamespace(aclose=_aclose), SimpleNamespace(), executor)

    monkeypatch.setattr(runtime_module, "prepare_vision_overlay", lambda *args: events.append("overlay"))
    monkeypatch.setattr(runtime_module, "_wait_for_health", lambda *args: events.append("health"))
    monkeypatch.setattr(runtime_module, "_read_server_info", lambda port: {})
    monkeypatch.setattr(runtime_module, "_gpu_free_bytes", lambda: None)
    monkeypatch.setattr(runtime_module, "build_local_query_providers", build)
    monkeypatch.setattr(runtime_module.os, "killpg", lambda pid, sig: events.append("killpg"))
    return QueryRuntime(
        settings=settings,
        paths=QueryModelPaths(medmo, embedding, reranker, tmp_path / "e.meta", tmp_path / "r.meta", contract),
        port=8000,
        popen=lambda *args, **kwargs: events.append("popen") or _Process(),
    )


def test_runtime_markers_follow_the_unchanged_startup_order(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    runtime = _runtime(tmp_path, monkeypatch, events)
    monkeypatch.setattr(runtime_module, "mark", lambda phase: events.append(f"mark:{phase}"))
    asyncio.run(runtime.start())
    # The work itself is the same sequence as before the markers existed.
    assert [event for event in events if not event.startswith("mark:")] == ["overlay", "popen", "health", "build"]
    assert events == [
        "mark:runtime_start_begin",
        "mark:mounted_models_validated",
        "overlay",
        "mark:vision_overlay_ready",
        "popen",
        "mark:sglang_spawned",
        "health",
        "mark:sglang_healthy",
        "build",
        "mark:query_providers_ready",
        "mark:runtime_measurements_done",
    ]
    runtime_phases = [phase for phase in startup_timeline.PHASES if f"mark:{phase}" in events]
    assert [event[5:] for event in events if event.startswith("mark:")] == runtime_phases


def test_a_failing_stdout_does_not_change_the_runtime_outcome(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    runtime = _runtime(tmp_path, monkeypatch, events)

    def broken(line: str) -> None:
        raise OSError("stdout closed")

    monkeypatch.setattr(startup_timeline, "_print", broken)
    readiness = asyncio.run(runtime.start())
    assert events == ["overlay", "popen", "health", "build"]
    assert readiness == runtime.readiness()


def test_parallel_preload_builds_the_models_while_sglang_starts(tmp_path, monkeypatch) -> None:
    """Plan 2026-11-11 wave 1A.6: the RAM load overlaps the SGLang wait; build gets its objects."""

    import threading

    events: list[str] = []
    runtime = _runtime(tmp_path, monkeypatch, events)
    runtime._settings = runtime._settings.model_copy(update={"query_models_preload": "parallel_cpu"})
    health_started = threading.Event()
    sentinel = (object(), object())
    seen: dict[str, object] = {}

    def health(*args):
        health_started.set()
        events.append("health")

    def load(**kwargs):
        # Returns only once SGLang's wait has begun: the two run at the same time.
        assert health_started.wait(5), "the loader ran before SGLang was waited on, not beside it"
        events.append("load")
        return sentinel

    def build(**kwargs):
        seen.update(kwargs)
        events.append("build")
        return (SimpleNamespace(aclose=_aclose), SimpleNamespace(), QueryGpuExecutor(runtime._settings))

    monkeypatch.setattr(runtime_module, "_wait_for_health", health)
    monkeypatch.setattr(runtime_module, "load_flag_embedding_models", load)
    monkeypatch.setattr(runtime_module, "build_local_query_providers", build)
    monkeypatch.setattr(runtime_module, "mark", lambda phase: events.append(f"mark:{phase}"))
    asyncio.run(runtime.start())
    assert seen["preloaded_models"] is sentinel
    assert events.index("popen") < events.index("load") and events.index("load") < events.index("build")
    assert "mark:query_models_loaded" in events


def test_a_failed_preload_fails_the_start(tmp_path, monkeypatch) -> None:
    events: list[str] = []
    runtime = _runtime(tmp_path, monkeypatch, events)
    runtime._settings = runtime._settings.model_copy(update={"query_models_preload": "parallel_cpu"})

    def load(**kwargs):
        raise OSError("weights unreadable")

    monkeypatch.setattr(runtime_module, "load_flag_embedding_models", load)
    with pytest.raises(OSError, match="weights unreadable"):
        asyncio.run(runtime.start())
    assert "build" not in events and "killpg" in events
