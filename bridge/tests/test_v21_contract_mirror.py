"""Standalone mirror must work when the monorepo contracts package is absent."""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[1]
CANONICAL = BRIDGE / "contracts/assistant_v21"
if not CANONICAL.is_dir():
    CANONICAL = BRIDGE.parent / "contracts/assistant_v21"
assert (CANONICAL / "models.py").is_file()


def test_v21_mirror_bytes_and_only_local_import_rewrite():
    canonical = CANONICAL
    package = BRIDGE / "raven_chat_bridge"
    assert (canonical / "models.py").read_bytes() == (package / "v21_models.py").read_bytes()
    assert (canonical / "rules.py").read_bytes().replace(
        b"from contracts.assistant_v21.models import (", b"from raven_chat_bridge.v21_models import ("
    ) == (package / "v21_rules.py").read_bytes()


def test_standalone_import_without_big_contracts(tmp_path):
    code = '''import sys
sys.path.insert(0, sys.argv[1])
import raven_chat_bridge.v21_models as models
import raven_chat_bridge.v21_rules as rules
assert "contracts" not in sys.modules
assert "frappe" not in sys.modules
assert "scr" not in sys.modules
assert models.SessionAuthority.__module__ == "raven_chat_bridge.v21_models"
assert rules.digest(["synthetic"]) != rules.digest(["different"])
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(BRIDGE)], cwd=tmp_path,
                            capture_output=True, timeout=10, check=False)
    assert result.returncode == 0, "standalone full-r1 import failed"


def test_pure_contract_import_allowlist():
    permitted = {"__future__", "hashlib", "re", "typing", "uuid", "pydantic", "base64", "hmac", "json",
                 "raven_chat_bridge.v21_models"}
    for filename in ("v21_models.py", "v21_rules.py"):
        tree = ast.parse((BRIDGE / "raven_chat_bridge" / filename).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                assert all(alias.name in permitted for alias in node.names)
            if isinstance(node, ast.ImportFrom):
                assert node.module in permitted
