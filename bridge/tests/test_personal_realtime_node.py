"""Node is required; absence is failure rather than a skipped socket test."""
from pathlib import Path
import shutil
import subprocess


def test_native_root_loader_and_packet_middleware():
    node=shutil.which('node')
    assert node,'Node is required for native socket middleware acceptance'
    result=subprocess.run([node,str(Path(__file__).with_name('test_personal_realtime.cjs'))],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
