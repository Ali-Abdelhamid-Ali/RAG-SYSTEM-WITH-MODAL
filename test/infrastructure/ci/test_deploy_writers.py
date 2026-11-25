"""Deployment and rollback quiesce every writer defined by backup."""
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("name", ["deploy.sh", "rollback.sh"])
def test_stop_command_uses_shared_writer_inventory(name: str) -> None:
    script = (ROOT / "infrastructure/ci" / name).read_text()
    line = next(line.strip() for line in script.splitlines() if line.strip().startswith("dc stop ") and "||" not in line)
    library = ROOT / "tools/production/backup-lib.sh"
    shell = 'source "$1"; writers=$WRITER_SERVICES; dc() { printf "%s\\n" "$@"; }; ' + line
    result = subprocess.run(["bash", "-c", shell, "test", str(library)], capture_output=True, text=True, check=True)
    assert result.stdout.splitlines() == ["stop", "api", "dispatcher", "raven-inbox", "library-worker"]
