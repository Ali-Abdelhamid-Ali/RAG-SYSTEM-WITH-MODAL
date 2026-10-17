from pathlib import Path
import subprocess

def test_bounded_native_parent_metadata_probe():
    subprocess.run(['node',str(Path(__file__).with_suffix('.cjs'))],check=True,capture_output=True,text=True,timeout=15)
