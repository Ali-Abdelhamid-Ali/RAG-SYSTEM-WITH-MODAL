"""Execute the shipped browser asset against native session/reconnect events."""
import shutil
import subprocess
from pathlib import Path

import pytest


def test_question_cards_drop_stale_foreign_logout_events_and_restore_on_reconnect():
    node = shutil.which('node')
    if node is None:
        pytest.skip('Node is unavailable')
    result = subprocess.run([node, str(Path(__file__).with_suffix('.cjs'))], capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'ASSISTANT_STATUS_BROWSER_PASS' in result.stdout
