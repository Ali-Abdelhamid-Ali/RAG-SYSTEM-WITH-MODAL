from pathlib import Path
import subprocess

def test_actual_owned_panel_controls_use_sdk_and_ignore_late_peer_response():
    subprocess.run(['node',str(Path(__file__).with_suffix('.cjs'))],check=True,capture_output=True,text=True,timeout=15)
