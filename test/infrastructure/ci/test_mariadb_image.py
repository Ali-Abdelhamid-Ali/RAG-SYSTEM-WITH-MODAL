"""Keep the disposable CI database on the production image pin."""

from pathlib import Path
import re
import subprocess


ROOT = Path(__file__).resolve().parents[3]
COMPOSE = "infrastructure/production/compose.yml"
SCRIPT = ROOT / "infrastructure/ci/run_checks.sh"


def selection_script() -> str:
    script = SCRIPT.read_text()
    start = script.index("MARIADB_IMAGE=$(sed ")
    end = script.index("\n\n", start)
    return script[start:end]


def test_ci_selects_production_mariadb_pin() -> None:
    production = (ROOT / COMPOSE).read_text()
    pins = re.findall(
        r"(?m)^\s*image:\s*\$\{RAG_MARIADB_IMAGE:-(mariadb:[\w.-]+@sha256:[0-9a-f]{64})\}\s*$",
        production,
    )
    assert len(pins) == 1
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", selection_script() + '\nprintf "%s" "$MARIADB_IMAGE"'],
        cwd=ROOT, capture_output=True, text=True, check=True,
    )
    assert result.stdout == pins[0]


def test_ci_rejects_missing_production_pin() -> None:
    script = selection_script().replace(COMPOSE, "/dev/null")
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "no unique digest-pinned production mariadb image" in result.stderr
