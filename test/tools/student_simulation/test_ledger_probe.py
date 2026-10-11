"""The in-container ledger probe reads the configured envelope and never reserves."""

from __future__ import annotations

import io
import json
import os
import subprocess
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scr.model_cost_ledger import LEDGER_PATH_ENV, LedgerState, approved_envelope
from tools.student_simulation import ledger_probe


@pytest.fixture(autouse=True)
def _no_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    def _forbidden(*_args, **_kwargs):
        pytest.fail("the ledger probe must not start a process")

    monkeypatch.setattr(subprocess, "run", _forbidden)


def _envelope(tmp_path: Path, *, expires: timedelta = timedelta(hours=2)) -> Path:
    now = datetime.now(UTC)
    path = tmp_path / "ledger" / "envelope.json"
    path.parent.mkdir(mode=0o700)
    path.write_text(json.dumps({
        "version": 1, "scope": "raven-serving-paid-models-v1", "approval": "explicitly-approved",
        "allocation_id": "probe-test", "starts_at": (now - timedelta(minutes=5)).isoformat(),
        "expires_at": (now + expires).isoformat(),
        "limits": {"answer": 5, "auxiliary": 6, "embedding": 5, "rerank": 5},
        "estimated_micro_usd_per_call": {"answer": 650_000, "auxiliary": 650_000, "embedding": 100_000, "rerank": 200_000},
        "max_estimated_micro_usd": 8_650_000,
    }), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _run(command: str) -> tuple[int, dict]:
    out = io.StringIO()
    code = ledger_probe.main([command], stdout=out)
    return code, json.loads(out.getvalue())


def test_verify_returns_the_digest_approved_envelope_returns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _envelope(tmp_path)
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    code, payload = _run("verify")
    assert code == 0 and payload["ok"] is True
    assert payload["digest"] == approved_envelope(path)[1]
    assert set(payload) == {"ok", "digest"} | {item.name for item in fields(LedgerState)}
    assert payload["committed_micro_usd"] == 0 and payload["allocation_id"] == "probe-test"


def test_a_refusal_is_reported_by_code_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(LEDGER_PATH_ENV, raising=False)
    assert _run("verify") == (0, {"ok": False, "code": "ledger_not_configured"})
    expired = _envelope(tmp_path, expires=timedelta(minutes=-1))
    monkeypatch.setenv(LEDGER_PATH_ENV, str(expired))
    code, payload = _run("verify")
    assert payload == {"ok": False, "code": "ledger_expired"}
    # A snapshot does not need an open window: the final receipt may be read after it closed.
    code, payload = _run("snapshot")
    assert code == 0 and payload["ok"] is True


def test_snapshot_keys_are_exactly_the_ledger_state_fields(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _envelope(tmp_path)
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    code, payload = _run("snapshot")
    assert code == 0
    assert set(payload) == {"ok"} | {item.name for item in fields(LedgerState)}
    assert payload["units_by_category"] == {"answer": 0, "auxiliary": 0, "embedding": 0, "rerank": 0}


def test_the_probe_never_reserves_or_writes_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = _envelope(tmp_path)
    monkeypatch.setenv(LEDGER_PATH_ENV, str(path))
    before = path.read_bytes()
    for command in ("verify", "snapshot", "verify"):
        _run(command)
    assert not Path(str(path) + ".state.json").exists()
    assert path.read_bytes() == before
    created = {item.name for item in path.parent.iterdir()}
    assert created <= {"envelope.json", "envelope.json.state.json.lock"}
    source = Path(ledger_probe.__file__).read_text(encoding="utf-8")
    for forbidden in ("reserve_paid_call", "reconcile_paid_call", "paid_call_guard", "_write_private_json"):
        assert forbidden not in source


def test_unknown_commands_are_usage_errors() -> None:
    out = io.StringIO()
    assert ledger_probe.main(["reserve"], stdout=out) == 2
    assert json.loads(out.getvalue()) == {"ok": False, "code": "usage"}
