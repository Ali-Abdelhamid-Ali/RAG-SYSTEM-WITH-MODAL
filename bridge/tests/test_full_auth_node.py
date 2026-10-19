"""Node required, no silent skip; source-only browser behavior fixtures."""
import os
from pathlib import Path
import shutil
import subprocess


def test_full_auth_direct_browser_handoff_without_persisted_tokens():
    node=shutil.which('node')
    assert node,'Node required for Full auth fixtures'
    tests=Path(__file__).resolve().parent
    result=subprocess.run([node,str(tests/'test_full_auth.cjs'),str(tests.parent/'raven_chat_bridge/public/js/assistant_full_auth.js')],
        capture_output=True,text=True,timeout=20,check=False,env={'PATH':os.defpath})
    assert result.returncode==0,result.stdout+result.stderr
    assert result.stdout.strip()=='Full auth portable fixtures passed'
