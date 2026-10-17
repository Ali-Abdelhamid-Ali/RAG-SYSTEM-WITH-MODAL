"""Actual JS consumer, without browser/network or claims about Frappe runtime."""
from pathlib import Path
import os,shutil,subprocess
import pytest

def test_native_login_consumer_actual_node():
    node=shutil.which('node')
    if node is None:pytest.skip('Node is required for the actual browser consumer test')
    root=Path(__file__).resolve().parents[1]
    result=subprocess.run([node,'--test',str(root/'tests/test_browser_auto_login.cjs')],env={'PATH':os.environ.get('PATH',''),'BRIDGE_BROWSER_ASSET':str(root/'raven_chat_bridge/public/js/browser_auth.js')},capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
