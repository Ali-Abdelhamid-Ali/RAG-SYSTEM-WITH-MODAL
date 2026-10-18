from pathlib import Path
import subprocess

def test_actual_bootstrap_direct_submit_and_peer_inertness():
    subprocess.run(['node',str(Path(__file__).with_suffix('.cjs'))],check=True,capture_output=True,text=True,timeout=15)
