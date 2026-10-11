"""The P1 module-boundary violation baseline, as a ratchet.

This is the Packwerk ``deprecated_references`` pattern, not an ignore list.
Every violation that exists today is recorded in ``import_baseline.json`` and
exactly one rule is enforced:

    **a contract's violation count may never increase.**

An existing violation does not fail. A new one does. Nothing here fixes a
violation -- fixing is P4 and P6 -- and nothing here grants a permanent
exemption, because the recorded count is a ceiling that later phases are
expected to walk down.

The file is grouped by rule and then by module pair, with one sorted line per
violation, so a diff shows exactly which pair moved and in which direction.

Regenerate (only after a deliberate, reviewed change) with::

    .venv/bin/python -m test.boundaries.baseline --write
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from test.inventory.non_rag_inventory import BOUNDARY_RULES, violation_ledger

BASELINE_PATH = Path(__file__).with_name("import_baseline.json")


def current_ledger() -> dict[str, Any]:
    """Measure the repository as it is right now."""
    return violation_ledger()


def load_baseline(path: Path = BASELINE_PATH) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def render(ledger: dict[str, Any]) -> str:
    """Render the ledger as a stable, line-diffable JSON document."""
    return json.dumps(ledger, indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def write_baseline(path: Path = BASELINE_PATH, ledger: dict[str, Any] | None = None) -> dict[str, Any]:
    resolved = current_ledger() if ledger is None else ledger
    path.write_text(render(resolved), encoding="utf-8")
    return resolved


def _counts(ledger: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Return ``{rule: {module_pair: count}}`` for either ledger shape."""
    return {
        rule: {pair: len(items) for pair, items in contract.get("module_pairs", {}).items()}
        for rule, contract in ledger.get("contracts", {}).items()
    }


def ratchet_failures(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Return one message per regression. Empty means the ratchet holds.

    Enforcement is per ``(rule, module pair)`` rather than only on the grand
    total: a phase that fixes ten ``library -> raven`` imports must not be able
    to spend that credit introducing ten ``conversation -> analytics`` ones.
    """
    before = _counts(baseline)
    after = _counts(current)
    failures: list[str] = []

    for rule in sorted(set(before) | set(after) | set(BOUNDARY_RULES)):
        pairs_before = before.get(rule, {})
        pairs_after = after.get(rule, {})
        total_before = sum(pairs_before.values())
        total_after = sum(pairs_after.values())
        if total_after > total_before:
            failures.append(
                f"{rule}: {total_after} violations, baseline allows {total_before}"
            )
        for pair in sorted(set(pairs_before) | set(pairs_after)):
            was = pairs_before.get(pair, 0)
            now = pairs_after.get(pair, 0)
            if now > was:
                failures.append(
                    f"{rule} [{pair}]: {now} violations, baseline allows {was}"
                )
    return failures


def improvements(baseline: dict[str, Any], current: dict[str, Any]) -> list[str]:
    """Return one message per burnt-down contract, for the progress report."""
    before = _counts(baseline)
    after = _counts(current)
    gains: list[str] = []
    for rule in sorted(set(before) | set(after)):
        total_before = sum(before.get(rule, {}).values())
        total_after = sum(after.get(rule, {}).values())
        if total_after < total_before:
            gains.append(f"{rule}: {total_before} -> {total_after}")
    return gains


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write",
        action="store_true",
        help="overwrite the checked-in baseline with the current measurement",
    )
    args = parser.parse_args(argv)
    ledger = current_ledger()
    if args.write:
        write_baseline(ledger=ledger)
        print(f"wrote {BASELINE_PATH}")
    else:
        baseline = load_baseline()
        failures = ratchet_failures(baseline, ledger)
        for line in improvements(baseline, ledger):
            print(f"improved  {line}")
        for line in failures:
            print(f"REGRESSED {line}")
        print(f"total violations: {ledger['total']} (baseline {baseline['total']})")
        if failures:
            return 1
    for rule in sorted(ledger["contracts"]):
        print(f"  {rule}: {ledger['contracts'][rule]['count']}")
    return 0


if __name__ == "__main__":  # pragma: no cover - operator entry point
    raise SystemExit(main())
