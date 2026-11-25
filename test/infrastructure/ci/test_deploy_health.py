"""Health checks reject absent and stopped Compose services."""
import json
import subprocess
from pathlib import Path
import pytest

ROOT = Path(__file__).resolve().parents[3]
SERVICES = ("auth-replay", "redis", "qdrant", "mariadb-rag", "gateway", "api", "raven-inbox", "library-worker", "dispatcher")


@pytest.mark.parametrize("bad", ["missing", "exited", "unhealthy", "healthy"])
def test_health_requires_all_services_running_and_healthy(tmp_path: Path, bad: str) -> None:
    source = (ROOT / "infrastructure/ci/deploy.sh").read_text()
    start = source.index("services_healthy() {")
    end = source.index("\n}\n", start) + 2
    rows = [{"Service": name, "State": "running", "Health": "healthy"} for name in SERVICES]
    if bad == "missing": rows.pop()
    elif bad == "exited": rows[-1]["State"] = "exited"
    elif bad == "unhealthy": rows[-1]["Health"] = "unhealthy"
    fixture = tmp_path / "ps.json"
    fixture.write_text("\n".join(json.dumps(row) for row in rows))
    shell = 'dc() { [ "$*" = "ps --all --format json" ] || return 3; cat "$1_FIXTURE"; };\n'
    shell = shell.replace('"$1_FIXTURE"', '"$FIXTURE"') + source[start:end] + '\nservices_healthy\n'
    result = subprocess.run(["bash", "-c", shell], env={"PATH": "/usr/bin:/bin", "FIXTURE": str(fixture)}, capture_output=True)
    assert (result.returncode == 0) == (bad == "healthy")
