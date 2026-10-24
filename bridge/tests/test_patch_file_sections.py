"""Frappe 14+ (production: 16) patch-file compatibility ships with the app."""
from pathlib import Path

PATCH_SECTIONS = ("pre_model_sync", "post_model_sync")


def _parse_like_frappe_14_plus(text: str) -> dict[str, list[str]]:
    """Apply the loader's section state machine without importing Frappe."""
    parsed: dict[str, list[str]] = {}
    current = None
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1]
            assert section in PATCH_SECTIONS, f"unknown Frappe patch section at line {number}"
            assert section not in parsed, f"duplicate Frappe patch section at line {number}"
            parsed[section] = []
            current = section
            continue
        assert current is not None, f"stray patch outside a section at line {number}"
        parsed[current].append(line)
    return parsed


def test_patches_txt_has_both_frappe_14_plus_sections_without_stray_patch_lines():
    path = Path(__file__).resolve().parents[1] / "raven_chat_bridge" / "patches.txt"
    parsed = _parse_like_frappe_14_plus(path.read_text(encoding="utf-8"))

    assert tuple(parsed) == PATCH_SECTIONS
    assert parsed["pre_model_sync"] == []
    assert parsed["post_model_sync"] == [
        'execute:frappe.get_attr("raven_chat_bridge.provisioning.migrate_inbox_identifiers")() # reserve result_id for receipts',
        'execute:frappe.get_attr("raven_chat_bridge.provisioning.provision_lifecycle_schema")() # card creation metadata schema',
        "raven_chat_bridge.ui_actions",
    ]
