"""Print the P1 baseline numbers: the figures later phases are measured against.

Static analysis only. No application module is imported, no setting is read,
no database is opened and no provider is called.

    .venv/bin/python -m test.boundaries.report
"""
from __future__ import annotations

from test.boundaries.baseline import current_ledger, load_baseline
from test.inventory.non_rag_inventory import import_measurements


def main() -> int:
    measurements = import_measurements()
    cycles = measurements["cycles"]
    ledger = current_ledger()
    baseline = load_baseline()

    print("P1 module-boundary measurement")
    print("=" * 62)
    print(f"first-party import edges            {measurements['first_party_import_edges']}")
    print(f"in-function first-party imports     {measurements['in_function_first_party_imports']}"
          f"  (scr/ only: {measurements['in_function_first_party_imports_scr_only']})")
    print(f"TYPE_CHECKING-only imports          {measurements['type_checking_only_imports']}")
    print()
    print(f"package cycles, all physical        {cycles['physical_all_count']}")
    for pair in cycles["physical_all"]:
        print(f"    {pair[0]} <-> {pair[1]}")
    print(f"package cycles, monolith scope      {cycles['monolith_count']}")
    for pair in cycles["monolith"]:
        print(f"    {pair[0]} <-> {pair[1]}")
    print(f"business-slice cycles               {cycles['business_slice_pair_count']}")
    for pair in cycles["business_slice_pairs"]:
        print(f"    {pair[0]} <-> {pair[1]}")
    print()
    print("violations per contract             current / baseline")
    for rule in sorted(ledger["contracts"]):
        now = ledger["contracts"][rule]["count"]
        was = baseline["contracts"].get(rule, {}).get("count", 0)
        flag = "" if now <= was else "   <-- REGRESSION"
        print(f"    {rule:<34} {now:>5} / {was:<5}{flag}")
    print(f"    {'TOTAL':<34} {ledger['total']:>5} / {baseline['total']:<5}")
    return 0


if __name__ == "__main__":  # pragma: no cover - operator entry point
    raise SystemExit(main())
