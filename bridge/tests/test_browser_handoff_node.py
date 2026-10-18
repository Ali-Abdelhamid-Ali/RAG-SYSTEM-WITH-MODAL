from pathlib import Path
import subprocess

def test_actual_browser_handoff_consumer():
    subprocess.run(['node',str(Path(__file__).with_suffix('.cjs').with_name('test_browser_handoff.cjs'))],check=True,capture_output=True,text=True,timeout=15)
