from __future__ import annotations

import json

from test.contracts.assistant_v2.inventory import ROOT, exposures
from bridge.tests.full_profile_surface import assert_classified, assert_runtime_surface


def test_all_baseline_routes_and_bridge_whitelists_have_explicit_dispositions():
    records = json.loads((ROOT / "contracts/assistant_v2/retired_routes.json").read_text())["exposures"]
    declared = {(r["source"],r["method"],r["route"]):r for r in records}
    assert len(declared) == len(records)
    assert_runtime_surface()
    assert_classified(exposures(),baseline=records)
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
