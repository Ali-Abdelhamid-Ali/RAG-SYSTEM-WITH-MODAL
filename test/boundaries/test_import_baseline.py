"""The one enforced rule of P1: the violation count may never increase.

These tests prove the ratchet behaves like Packwerk's deprecated references:

* a violation that is already in the baseline does not fail;
* a NEW violation fails, even when the grand total would still fit under the
  baseline because some other pair was fixed;
* REMOVING a violation passes, and is reported as an improvement.

Nothing here fixes a violation. The baseline is the number the rest of the
migration is measured against.
"""
from __future__ import annotations

import copy
import json
from typing import Any

from test.boundaries.baseline import (
    BASELINE_PATH,
    current_ledger,
    improvements,
    load_baseline,
    ratchet_failures,
    render,
)
from test.inventory.non_rag_inventory import (
    BOUNDARY_RULES,
    BUSINESS_MODULES,
    BUSINESS_SLICE_PAIR_COUNT,
    RULE_BUSINESS_SLICE_CYCLE,
    RULE_MONOLITH_PACKAGE_CYCLE,
)


def _ledger(**counts: list[tuple[str, int]]) -> dict[str, Any]:
    """Build a minimal ledger: ``rule=[(module_pair, count), ...]``."""
    return {
        "format": 1,
        "contracts": {
            rule: {
                "count": sum(n for _, n in pairs),
                "module_pairs": {
                    pair: [f"{pair} violation {index}" for index in range(n)]
                    for pair, n in pairs
                },
            }
            for rule, pairs in counts.items()
        },
        "total": sum(n for pairs in counts.values() for _, n in pairs),
    }


# --- the ratchet itself ----------------------------------------------------


def test_an_unchanged_violation_set_passes_the_ratchet() -> None:
    baseline = _ledger(module_independence=[("library -> raven", 3)])
    assert ratchet_failures(baseline, copy.deepcopy(baseline)) == []


def test_adding_a_violation_fails_the_ratchet() -> None:
    baseline = _ledger(module_independence=[("library -> raven", 3)])
    worse = _ledger(module_independence=[("library -> raven", 4)])
    failures = ratchet_failures(baseline, worse)
    assert failures, "a new violation must fail"
    assert any("module_independence" in line and "baseline allows 3" in line for line in failures)


def test_adding_a_brand_new_module_pair_fails_the_ratchet() -> None:
    baseline = _ledger(module_independence=[("library -> raven", 3)])
    worse = _ledger(module_independence=[("library -> raven", 3), ("analytics -> answering", 1)])
    failures = ratchet_failures(baseline, worse)
    assert any("analytics -> answering" in line for line in failures)


def test_a_fix_in_one_pair_cannot_pay_for_a_new_violation_in_another() -> None:
    """Per-pair enforcement. A flat total would let this regression through."""
    baseline = _ledger(module_independence=[("library -> raven", 3)])
    traded = _ledger(module_independence=[("library -> raven", 2), ("analytics -> answering", 1)])
    assert traded["total"] == baseline["total"]
    failures = ratchet_failures(baseline, traded)
    assert any("analytics -> answering" in line for line in failures)


def test_removing_a_violation_passes_the_ratchet_and_is_reported_as_progress() -> None:
    baseline = _ledger(module_independence=[("library -> raven", 3)])
    better = _ledger(module_independence=[("library -> raven", 1)])
    assert ratchet_failures(baseline, better) == []
    assert improvements(baseline, better) == ["module_independence: 3 -> 1"]


def test_a_rule_missing_from_an_old_baseline_still_cannot_gain_violations() -> None:
    baseline = _ledger(module_independence=[("library -> raven", 1)])
    worse = _ledger(
        module_independence=[("library -> raven", 1)],
        private_name_import=[("conversation -> library", 2)],
    )
    assert any("private_name_import" in line for line in ratchet_failures(baseline, worse))


# --- the checked-in baseline ----------------------------------------------


def test_the_checked_in_baseline_file_exists_and_declares_every_contract() -> None:
    baseline = load_baseline()
    assert baseline["enforced_rule"] == "per_contract_count_may_never_increase"
    assert set(baseline["contracts"]) == set(BOUNDARY_RULES)
    for rule, contract in baseline["contracts"].items():
        assert contract["count"] == sum(
            len(items) for items in contract["module_pairs"].values()
        ), rule
    assert baseline["total"] == sum(c["count"] for c in baseline["contracts"].values())


def test_the_baseline_file_is_diffable_and_grouped_by_module_pair() -> None:
    raw = BASELINE_PATH.read_text(encoding="utf-8")
    assert raw.endswith("\n")
    # Indented, key-sorted JSON with one violation per line: a later phase's
    # burn-down shows up as deleted lines under a named module pair.
    assert raw == render(json.loads(raw))
    populated = [
        contract for contract in json.loads(raw)["contracts"].values() if contract["count"]
    ]
    assert populated
    for contract in populated:
        assert contract["module_pairs"]
        # Import violations are keyed "source -> target"; a cycle contract is
        # keyed "left <-> right", because a cycle has no single direction.
        assert all(" -> " in pair or " <-> " in pair for pair in contract["module_pairs"])


def test_the_baseline_records_the_slice_cycle_figure_and_ratchets_it() -> None:
    """The consequential measurement lives in the artifact, not just a report.

    When P1 measured it, more of the 15 possible business-slice pairs were
    mutually circular than there were monolith-scope package cycles, so the
    package number understated the problem.  The slice number is therefore
    recorded as its own ratcheted contract and every later phase is judged
    against it.

    This test used to also require the slice count to stay strictly above the
    package count ("if it ever drops below the package count, re-read the
    module map before trusting it").  The raven pass of 2026-10-06 re-read and
    deliberately changed that map -- the chat wiring went to the composition
    root and the chat orchestration to ``answering`` -- and broke the four
    cycles through ``raven``, taking the slice count from 7 to 3, below the 4
    recorded package cycles.  That premise is now false by design, so the test
    pins what still must hold: the figure is recorded, named pair by pair,
    mirrored in ``cycles`` and stated by the headline.

    The figures themselves live in ``import_baseline.json``
    (``headline_measurement`` and ``cycles``), not here, so this docstring
    cannot drift from them; re-measure with ``make lint-report`` rather than
    trust the numbers above.
    """
    baseline = load_baseline()
    assert RULE_BUSINESS_SLICE_CYCLE in baseline["contracts"]
    assert RULE_MONOLITH_PACKAGE_CYCLE in baseline["contracts"]
    slices = baseline["contracts"][RULE_BUSINESS_SLICE_CYCLE]
    packages = baseline["contracts"][RULE_MONOLITH_PACKAGE_CYCLE]
    # The headline states the recorded slice figure itself, so a burn-down
    # that forgets to restate it fails here instead of leaving a stale claim.
    # The denominator follows the declared slices: 15 for P1's six, 10 since
    # ``analytics`` was retired in M8.2 (2026-10-12).
    assert BUSINESS_SLICE_PAIR_COUNT == len(BUSINESS_MODULES) * (len(BUSINESS_MODULES) - 1) // 2
    assert baseline["headline_measurement"].startswith(
        f"{slices['count']} of the {BUSINESS_SLICE_PAIR_COUNT} possible business-slice pairs are mutually circular"
    )
    # The pairs themselves are named, so a burn-down shows which one went.
    assert all(" <-> " in pair for pair in slices["module_pairs"])
    assert baseline["cycles"]["business_slice_pair_count"] == slices["count"]
    assert sorted(" <-> ".join(pair) for pair in baseline["cycles"]["business_slice_pairs"]) == sorted(
        slices["module_pairs"]
    )
    assert baseline["cycles"]["monolith_count"] == packages["count"]


def test_a_new_business_slice_cycle_fails_the_ratchet() -> None:
    """Re-coupling two slices must fail even while import counts fall."""
    baseline = _ledger(business_slice_cycle=[("library <-> raven", 1)])
    worse = _ledger(
        business_slice_cycle=[("library <-> raven", 1), ("library <-> analytics", 1)],
    )
    assert any("library <-> analytics" in line for line in ratchet_failures(baseline, worse))


def test_the_repository_has_not_gained_a_boundary_violation() -> None:
    """The single P1 build gate. Fixing is P4/P6; regressing is never allowed."""
    baseline = load_baseline()
    failures = ratchet_failures(baseline, current_ledger())
    assert failures == [], (
        "New import-boundary violations were introduced. Fix them, or -- only "
        "if the new edge is deliberate and reviewed -- regenerate the baseline "
        "with `.venv/bin/python -m test.boundaries.baseline --write`.\n"
        + "\n".join(failures)
    )
