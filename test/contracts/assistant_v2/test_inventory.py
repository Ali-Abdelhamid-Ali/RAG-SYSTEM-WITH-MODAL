from __future__ import annotations

import json

from test.contracts.assistant_v2.inventory import ROOT, exposures


def test_all_baseline_routes_and_bridge_whitelists_have_explicit_dispositions():
    records = json.loads((ROOT / "contracts/assistant_v2/retired_routes.json").read_text())["exposures"]
    declared = {(r["source"],r["method"],r["route"]):r for r in records}
    assert len(declared) == len(records)
    # New session discovery is classified in the bridge inventory; the frozen
    # assistant-v2 baseline stays unchanged.
    bootstrap = "raven_chat_bridge.api_bootstrap.get_assistant_bootstrap"
    endpoints = json.loads((ROOT / "bridge/endpoint_contracts.json").read_text())["endpoints"]
    session = next(row for row in endpoints if row["endpoint"] == bootstrap)
    assert session["source"] == "raven_chat_bridge/api_bootstrap.py"
    assert session["http_methods"] == ["POST"] and session["allow_guest"] is False
    assert session["input_signature"] == ""
    declared[("bridge/" + session["source"], "RPC", bootstrap)] = session
    for exposure in exposures():
        key = (exposure["source"],exposure["method"],exposure["route"])
        assert key in declared, f"Unclassified surface: {key}"
    for record in records:
        assert record["status"] in {"kept","replaced-by","removed"}
        assert record["replacement"]
        assert record["owner"] in {"WP2","WP3","WP4","WP5"}
        assert "404/410" in record["replacement_test"]


def test_no_s2s_bridge_whitelist_is_kept_by_the_target_contract():
    records = json.loads((ROOT / "contracts/assistant_v2/retired_routes.json").read_text())["exposures"]
    rpc = [r for r in records if r["method"] == "RPC"]
    assert len([r for r in rpc if not r.get("added_in")]) == 55  # frozen baseline; removed source may shrink independently
    assert {r["route"] for r in rpc if r["status"] == "kept"} == {
        "raven_chat_bridge.lms_entry.open_assistant", "raven_chat_bridge.library_actions.library_tree",
        "raven_chat_bridge.library_actions.save_library_selection", "raven_chat_bridge.vault.view_answer",
        "raven_chat_bridge.commissioning.linkage_status",
        "raven_chat_bridge.commissioning.acceptance_chain", "raven_chat_bridge.commissioning.acceptance_revocation_state",
    }
