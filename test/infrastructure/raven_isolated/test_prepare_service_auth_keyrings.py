"""Safety contracts for append-only isolated service-auth provisioning."""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "infrastructure/raven_isolated/prepare_service_auth_keyrings.py"


def _module(tmp_path: Path):
    spec = importlib.util.spec_from_file_location("isolated_keyrings_test", SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.TARGET = tmp_path / ".service-auth"
    module.AUTH_ENV = tmp_path / ".auth.runtime.env"
    return module


def test_keyring_provisioning_adds_library_purposes_without_rotating_existing_key(tmp_path: Path) -> None:
    module = _module(tmp_path)
    module.main()
    outbound_before = json.loads((module.TARGET / "bridge-outbound.json").read_text(encoding="utf-8"))
    jobs_secret = next(item["secret"] for item in outbound_before if item["purpose"] == "jobs")

    # Simulate the prior deployment: remove only the two new source keyrings
    # and the derived aggregate, then rerun the current append-only provisioner.
    for name in ("bridge-library.json", "api-library.json", "api-runtime.json"):
        (module.TARGET / name).unlink()
    module.main()

    outbound_after = json.loads((module.TARGET / "bridge-outbound.json").read_text(encoding="utf-8"))
    assert next(item["secret"] for item in outbound_after if item["purpose"] == "jobs") == jobs_secret
    bridge_library = json.loads((module.TARGET / "bridge-library.json").read_text(encoding="utf-8"))
    api_runtime = json.loads((module.TARGET / "api-runtime.json").read_text(encoding="utf-8"))
    assert {item["purpose"] for item in bridge_library} == {"library", "library-admin"}
    assert {item["purpose"] for item in api_runtime} >= {"library", "library-admin", "jobs", "gateway"}
    assert all(os.stat(path).st_mode & 0o077 == 0 for path in module.TARGET.glob("*.json"))


def test_keyring_provisioning_refuses_existing_purpose_conflict(tmp_path: Path) -> None:
    module = _module(tmp_path)
    module.main()
    path = module.TARGET / "api-inbound.json"
    records = json.loads(path.read_text(encoding="utf-8"))
    records[0]["secret"] = "e" * 44
    path.write_text(json.dumps(records), encoding="utf-8")
    os.chmod(path, 0o600)

    try:
        module.main()
    except SystemExit as error:
        assert "conflict" in str(error) or "invalid" in str(error)
    else:  # pragma: no cover - this would rotate a purpose key silently
        raise AssertionError("conflicting purpose key was accepted")


def test_dedicated_native_feedback_binding_preserves_cursor_and_other_purposes(tmp_path):
    module = _module(tmp_path);module.main()
    before = module.AUTH_ENV.read_bytes()
    bridge = json.loads((module.TARGET/'bridge-native-feedback.json').read_text())
    api = json.loads((module.TARGET/'api-native-feedback.json').read_text())
    assert len(bridge)==1 and bridge==api and bridge[0]['purpose']=='native-feedback'
    assert b'RAVEN_ISOLATED_NATIVE_FEEDBACK_KEY_ID=isolated-native-feedback-v1\n' in before
    assert {x['purpose']for x in json.loads((module.TARGET/'bridge-outbound.json').read_text())}=={'jobs','chat-metadata'}
    module.main();assert module.AUTH_ENV.read_bytes()==before
    records=json.loads((module.TARGET/'api-runtime.json').read_text())
    assert len([x for x in records if x['purpose']=='native-feedback'])==1


def test_native_feedback_binding_rejects_mismatched_existing_key_id(tmp_path):
    import pytest
    module=_module(tmp_path);module.main();before=module.AUTH_ENV.read_bytes()
    path=module.TARGET/'api-native-feedback.json';records=json.loads(path.read_text());records[0]['key_id']='foreign-native-key';path.write_text(json.dumps(records));path.chmod(0o600)
    with pytest.raises(SystemExit):module._ensure_native_feedback_binding()
    assert module.AUTH_ENV.read_bytes()==before
