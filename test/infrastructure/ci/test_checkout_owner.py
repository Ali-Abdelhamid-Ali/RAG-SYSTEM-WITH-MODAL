"""The test container must be able to write inside its checkout."""

from pathlib import Path


def test_test_container_uses_checkout_owner() -> None:
    root = Path(__file__).resolve().parents[3]
    script = (root / "infrastructure/ci/run_checks.sh").read_text()
    command = script.split('docker run --rm --network host --cpus "$CPUS"', 1)[1]
    command = command.split('"$IMAGE" bash', 1)[0]
    assert '--user "$(stat -c %u "$CHECKOUT"):$(stat -c %g "$CHECKOUT")"' in command
    assert '--env HOME=/tmp' in command
    assert '--volume "$CHECKOUT:/work"' in command
