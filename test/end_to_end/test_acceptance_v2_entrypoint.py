"""Standalone acceptance CLI, including from outside the checkout."""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("entry", ["file", "module"])
def test_standalone_fixture_acceptance_never_claims_live_or_reads_credentials(tmp_path, entry):
    command = [sys.executable]
    command += [str(ROOT / "tools/acceptance_v2/run.py")] if entry == "file" else ["-m", "tools.acceptance_v2.run"]
    command += ["--dry-run", "--output", str(tmp_path / "evidence")]
    environment = {**os.environ, "ACCEPTANCE_ADMIN_TOKEN": "never-print-this-value", "ACCEPTANCE_A_TOKEN": "not-a-token",
        "ACCEPTANCE_B_TOKEN": "not-a-token", "PYTHONPATH": str(ROOT)}
    result = subprocess.run(command, cwd=tmp_path, env=environment, text=True, capture_output=True, timeout=30, check=False)
    assert result.returncode == 0, result.stderr
    assert "never-print-this-value" not in result.stdout + result.stderr
    report = json.loads((tmp_path / "evidence/acceptance-report.json").read_text())
    assert report["passed"] == 26 and report["failed"] == 0
    assert report["mode"] == "fixture" and report["production_accepted"] is False
    assert report["identifiers"]["modal"]["execution_id"].startswith("fc-")
