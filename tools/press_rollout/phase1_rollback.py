"""Review phase-1 rollback, or execute with --yes. Never install or build.

Normal rollback restores the existing bridge row's old source. --remove-app
is a separate alternative that removes that pre-existing membership entirely.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

try:
    from .phase1_live import APP, BENCH, BRANCH, COMMIT, GROUP, REPO, Live, Refused, require, resource, select, write_journal
except ImportError:
    from phase1_live import APP, BENCH, BRANCH, COMMIT, GROUP, REPO, Live, Refused, require, resource, select, write_journal

SOURCE = "SRC-raven_chat_bridge-005"
RELEASE = "mjan3usk6p"
KEYS = ("name", "app", "source", "title", "enable_auto_deploy", "pin_to_deployed_release")


def requests(before, remove):
    rows = [select(r, KEYS) for r in before["group"]["apps"] if not remove or r["app"] != APP]
    return [
        {"method": "PUT", "path": resource("Release Group", GROUP), "body": {"apps": rows}},
        {"method": "DELETE", "path": resource("App Release", RELEASE)},
        {"method": "DELETE", "path": resource("App Source", SOURCE)},
    ]


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--yes", action="store_true")
    p.add_argument("--remove-app", action="store_true")
    args = p.parse_args()
    base = Path(__file__).parent / "phase1"
    before = json.loads((base / "preflight-before.json").read_text())
    calls = requests(before, args.remove_app)
    if not args.yes:
        print(json.dumps({"mode": "dry_run", "requests": calls}, indent=2))
        return 0
    api = Live()
    try:
        # Refuse rollback once a candidate may depend on these objects.
        receipt = json.loads((base / "registration-journal.json").read_text())
        candidates = api.listing("Deploy Candidate", ["name", "group"], {"group": GROUP})
        require(sorted(r["name"] for r in candidates) == sorted(r["name"] for r in receipt["candidates_before"]), "new_candidate_rollback_refused")
        require(api.get("Bench", BENCH)["candidate"] == "deploy-0004-000030", "bench_changed")
        rg = api.get("Release Group", GROUP)
        expected = receipt["group_change"]["request"]["body"]["apps"]
        require([select(r, KEYS) for r in rg["apps"]] == expected, "group_drift")
        require(select(api.get("App Source", SOURCE), ("app", "branch", "repository_url")) == {"app": APP, "branch": BRANCH, "repository_url": REPO}, "source_identity")
        require(api.get("App Release", RELEASE)["hash"] == COMMIT, "release_identity")
        require(api.listing("App Release", ["name"], {"source": SOURCE}) == [{"name": RELEASE}], "unexpected_release")
        for g in api.listing("Release Group", ["name"]):
            if g["name"] != GROUP:
                require(not any(r["source"] == SOURCE for r in api.get("Release Group", g["name"])["apps"]), "source_used_elsewhere")
        journal = base / "rollback-journal.json"
        require(not journal.exists(), "rollback_journal_exists_reconcile_before_retry")
        state = {"steps": []}
        for call in calls:
            state["steps"].append({"request": call, "status": "sending"})
            write_journal(journal, state)
            api.call(call)
            state["steps"][-1]["status"] = "submitted"
            write_journal(journal, state)
            if call["method"] == "PUT":
                require([select(r, KEYS) for r in api.get("Release Group", GROUP)["apps"]] == call["body"]["apps"], "restore_verification_failed")
            else:
                dt, name = ("App Release", RELEASE) if call["path"].endswith(RELEASE) else ("App Source", SOURCE)
                require(api.listing(dt, ["name"], {"name": name}) == [], "delete_verification_failed")
            state["steps"][-1]["status"] = "verified"
            write_journal(journal, state)
        print(json.dumps({"status": "rollback_verified"}))
        return 0
    except (Refused, KeyError, OSError, ValueError) as exc:
        print(json.dumps({"status": "STOP", "reason": str(exc) if isinstance(exc, Refused) else "rollback_failed_reconcile_no_retry"}))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
