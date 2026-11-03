"""The doctor reports a stale token without printing it."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from tools.dev.mobile_doctor import check_token_file

TOKEN = "doctor-token-SECRET"


def test_a_stale_token_file_is_reported_without_the_token(tmp_path: Path, capsys) -> None:
    path = tmp_path / "token.json"
    path.write_text(json.dumps({"access_token": TOKEN, "expires_in": 3600}), encoding="utf-8")
    path.chmod(0o600)
    old = time.time() - 2 * 3600
    os.utime(path, (old, old))
    assert check_token_file(path) == TOKEN
    out = capsys.readouterr().out
    assert "FAIL  token saved 120 min ago" in out and TOKEN not in out


def test_a_missing_file_says_how_to_get_one(tmp_path: Path, capsys) -> None:
    assert check_token_file(tmp_path / "none.json") is None
    assert "get_mobile_test_token.py" in capsys.readouterr().out
