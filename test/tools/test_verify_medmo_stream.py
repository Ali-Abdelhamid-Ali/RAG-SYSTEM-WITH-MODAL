"""Probe safeguards with fake graph/client seams only; never sends a Gateway request."""

from __future__ import annotations

import asyncio
import importlib
import sys
import types

import pytest


def _module():
    sys.modules.pop("tools.verify_medmo_stream", None)
    return importlib.import_module("tools.verify_medmo_stream")


def test_settings_requires_explicit_gateway_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    monkeypatch.delenv("MODEL_GATEWAY_URL", raising=False)
    monkeypatch.delenv("MODEL_GATEWAY_API_KEY", raising=False)

    with pytest.raises(SystemExit, match="MODEL_GATEWAY_URL"):
        module._settings(timeout_seconds=20, max_tokens=8)


def test_settings_uses_only_probe_values_and_bounded_client_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    monkeypatch.setenv("MODEL_GATEWAY_URL", "https://gateway.example.invalid/")
    monkeypatch.setenv("MODEL_GATEWAY_API_KEY", "not-printed")
    monkeypatch.setenv("MEDMO_SERVED_MODEL_NAME", "  model-test  ")

    settings = module._settings(timeout_seconds=40, max_tokens=96)

    assert settings.site == "stream-probe.local"
    assert settings.model_gateway_url == "https://gateway.example.invalid"
    assert settings.medmo_model == "model-test"
    assert settings.request_timeout_seconds == 40
    assert settings.connect_timeout_seconds == 15
    assert settings.max_new_tokens == 96


def test_probe_collects_only_graph_deltas_and_closes_the_fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()
    settings = types.SimpleNamespace(medmo_model="fake-medmo")
    closed: list[bool] = []

    class _Client:
        def __init__(self, received_settings, *, model_run_recorder) -> None:
            assert received_settings is settings
            assert isinstance(model_run_recorder, module.NullModelRunRecorder)

        async def close(self) -> None:
            closed.append(True)

    class _Answer:
        returned_model = "fake-medmo"
        input_tokens = None
        output_tokens = 4
        total_tokens = None
        cached_tokens = None
        usage_source = "provider"

    class _Model:
        last_answer = _Answer()

        def __init__(self, **kwargs) -> None:
            assert kwargs["client"].__class__ is _Client

    class _Graph:
        async def astream(self, _state, *, stream_mode):
            assert stream_mode == "custom"
            yield {"event": "ignored"}
            yield {"event": "delta", "delta": "أ"}
            yield {"event": "delta", "delta": "ب"}

    monkeypatch.setattr(module, "_settings", lambda **_kwargs: settings)
    monkeypatch.setattr(module, "MedMoHttpChatClient", _Client)
    monkeypatch.setattr(module, "MedMoChatModel", _Model)
    monkeypatch.setattr(module, "build_chat_stream_graph", lambda *, model: _Graph())

    result = asyncio.run(module._probe(timeout_seconds=10, max_tokens=8))

    assert result["status"] == "completed"
    assert result["analytics"] == "disabled_no_persistence"
    assert result["delta_count"] == 2
    assert result["synthetic_response"] == "أب"
    assert result["reported_usage"] == {
        "input_tokens": None,
        "output_tokens": 4,
        "total_tokens": None,
        "cached_tokens": None,
        "source": "provider",
    }
    assert closed == [True]


def test_main_requires_live_acknowledgement_and_bounds_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _module()

    monkeypatch.setattr(sys, "argv", ["verify_medmo_stream.py"])
    with pytest.raises(SystemExit, match="--live"):
        module.main()

    monkeypatch.setattr(sys, "argv", ["verify_medmo_stream.py", "--live", "--max-tokens", "97"])
    with pytest.raises(SystemExit, match="max-tokens"):
        module.main()


def test_main_reports_only_error_classification_when_probe_fails(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    module = _module()

    async def _failed_probe(**_kwargs):
        raise RuntimeError("https://secret.example.invalid/provider body")

    monkeypatch.setattr(module, "_probe", _failed_probe)
    monkeypatch.setattr(sys, "argv", ["verify_medmo_stream.py", "--live"])

    with pytest.raises(SystemExit, match="1"):
        module.main()

    output = capsys.readouterr().out
    assert output.strip() == '{"status": "failed", "error_type": "RuntimeError"}'
    assert "secret" not in output
