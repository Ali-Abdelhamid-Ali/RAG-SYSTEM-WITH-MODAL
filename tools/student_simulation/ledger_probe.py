"""Runs inside the API and dispatcher containers; sent as ``python -c <source>``.

It reads the serving ledger *the container itself is configured to spend*
(``RAVEN_MODEL_COST_LEDGER_PATH``) and prints one closed-shape JSON object:

* ``verify``   -> the envelope digest ``approved_envelope`` computes plus the
  text-free ``ledger_state`` snapshot, or ``{"ok": false, "code": ...}``.
  The harness compares the digest with the one it computed on the host, which
  proves the stack spends exactly the envelope the receipt reads.
* ``snapshot`` -> ``ledger_state`` alone (no window check), for the per-question
  deltas and the final receipt, which may be read after the window closed.

It never reserves, reconciles or writes ledger state: the only ledger calls are
``configured_ledger_path``, ``approved_envelope`` and ``ledger_state``.  The
lock file ``ledger_state`` opens is created by the container user, inside the
container's own mount, as every paid call already does.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict

from scr.model_cost_ledger import PaidCallRefused, approved_envelope, configured_ledger_path, ledger_state

COMMANDS = ("verify", "snapshot")


def _state(path) -> dict:
    return asdict(ledger_state(path))


def main(argv=None, *, stdout=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    stdout = sys.stdout if stdout is None else stdout
    if len(args) != 1 or args[0] not in COMMANDS:
        print(json.dumps({"ok": False, "code": "usage"}), file=stdout)
        return 2
    try:
        path = configured_ledger_path()
        if args[0] == "verify":
            _envelope, digest = approved_envelope(path)
            payload = {"ok": True, "digest": digest, **_state(path)}
        else:
            payload = {"ok": True, **_state(path)}
    except PaidCallRefused as refusal:
        payload = {"ok": False, "code": refusal.code}
    print(json.dumps(payload, sort_keys=True, separators=(",", ":")), file=stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
