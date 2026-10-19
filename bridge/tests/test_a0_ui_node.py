"""Node is required: absence is a failed test, never a silent JS skip."""
import os
from pathlib import Path
import shutil
import subprocess


def test_a0_ui_native_fetch_without_frappe_globals():
    node = shutil.which('node')
    assert node, 'Node is required for A0 UI acceptance; this packet must not skip JS'
    tests = Path(__file__).resolve().parent
    result = subprocess.run([node, str(tests / 'test_a0_ui.cjs'),
        str(tests.parent / 'raven_chat_bridge/public/js/assistant.js')], capture_output=True, text=True,
        timeout=20, check=False, env={'PATH': os.defpath})
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'A0 UI portable fixture passed' in result.stdout
