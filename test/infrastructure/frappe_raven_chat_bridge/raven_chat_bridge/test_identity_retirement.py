"""The bridge-side producer of an API-confirmed identity retirement.

No bench, no Redis, no network: Frappe is stubbed, ``requests.post`` is
captured, and the signing path uses a temporary mode-0600 keyring file.
"""

from __future__ import annotations

import base64
import importlib
import json
import logging
import os
from pathlib import Path
import sys
import types

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"
_API_AUTHORITY = "rag-chat-api:8080"
_SERVICE_URL = f"http://{_API_AUTHORITY}"


def _keyring(path: Path, *, purpose: str, site: str = "raven.localhost") -> None:
    payload = [{
        "key_id": f"{purpose}-key", "purpose": purpose, "site": site,
        "secret": base64.b64encode(b"x" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def _module(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, enabled: bool = True):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {
        "raven_service_auth_mode": "signed",
        "raven_service_auth_environment": "isolated",
        "raven_service_auth_api_authority": _API_AUTHORITY,
        "raven_service_auth_bridge_authority": "raven.localhost",
        "raven_service_auth_replay_redis_url": "redis://replay:6379/0",
        "raven_service_auth_allow_insecure_same_host_http": True,
        "raven_service_auth_outbound_keyring_file": str(tmp_path / "outbound.json"),
        "raven_service_auth_library_keyring_file": str(tmp_path / "library.json"),
        "raven_service_auth_result_keyring_file": str(tmp_path / "result.json"),
        "raven_service_auth_read_keyring_file": str(tmp_path / "read.json"),
        "raven_service_auth_stream_keyring_file": str(tmp_path / "stream.json"),
        "raven_service_auth_admin_keyring_file": str(tmp_path / "admin.json"),
        "raven_chat_bridge_identity_retirement_enabled": enabled,
    }
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.enqueue = lambda *_args, **_kwargs: None
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    # ``_queue_name`` and ``_service_url`` are reused from the handoff path so
    # the HTTPS/private-host transport rule has exactly one definition; the
    # rest of ``events`` is irrelevant here.
    events = types.ModuleType("raven_chat_bridge.events")
    events._queue_name = lambda: "ai_chat"
    events._service_url = lambda: _SERVICE_URL
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    return importlib.import_module("raven_chat_bridge.identity_retirement")


def test_confirmation_reference_satisfies_the_api_contract_and_is_not_derived_from_the_identity(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The one field that reaches a log line cannot carry or reveal a subject.

    The character class on our side exists to stop an email address, a name or
    free text being smuggled into that log line.  A reference *derived* from
    the identity -- even a hash of it -- would satisfy the class while turning
    every line into a stable per-identity correlator, so this proves the
    reference is independent of the subject as well as well-formed.  The real
    value object is the judge, not a copy of its regex.
    """

    from scr.stores.access.identity_retirement import (
        RETIRED_STATE,
        confirmation_from_api_payload,
    )

    module = _module(monkeypatch, tmp_path)
    identity = "qz7subject@qz7host.test"

    references = [module.confirmation_reference() for _ in range(64)]

    # Independent of the subject: the same identity never yields the same
    # reference, and no fragment of it appears.
    assert len(set(references)) == len(references)
    assert all("qz7" not in reference for reference in references)
    for reference in references:
        confirmation = confirmation_from_api_payload({
            "user_id": identity,
            "confirmation_reference": reference,
            "state": RETIRED_STATE,
        })
        assert confirmation.confirmation_reference == reference
        # The class the API enforces, restated as the properties that matter.
        assert reference.isascii() and "@" not in reference
        assert not any(character.isspace() for character in reference)
        assert 8 <= len(reference) <= 64


def test_user_deletion_queues_exactly_one_confirmation_and_only_after_the_commit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``after_delete`` runs inside the transaction; a rollback must purge nothing."""

    module = _module(monkeypatch, tmp_path)
    queued: list[dict] = []
    module.frappe.enqueue = lambda path, **kwargs: queued.append({"path": path, **kwargs})

    module.confirm_user_retirement(types.SimpleNamespace(name="qz7subject@qz7host.test"))

    assert len(queued) == 1
    job = queued[0]
    assert job["path"] == "raven_chat_bridge.identity_retirement.post_retirement_confirmation"
    # The commit barrier is the whole reason the HTTP call is deferred.
    assert job["enqueue_after_commit"] is True
    assert job["user_id"] == "qz7subject@qz7host.test"
    # The job name is operator-visible, so it carries the reference, never the
    # identity.
    assert "qz7" not in job["job_name"]
    assert job["confirmation_reference"] in job["job_name"]


def test_user_deletion_is_off_without_explicit_configuration_and_can_never_raise(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fourteen foreign keys were removed so our rows cannot refuse their delete.

    A hook that raised would reintroduce that exact failure mode through the
    application layer, so every failure path here is a silent no-op.
    """

    module = _module(monkeypatch, tmp_path, enabled=False)
    queued: list[dict] = []
    module.frappe.enqueue = lambda path, **kwargs: queued.append(kwargs)

    module.confirm_user_retirement(types.SimpleNamespace(name="qz7subject@qz7host.test"))
    assert queued == []
    # Absence of configuration is not an opt-in, and neither is a truthy
    # stand-in for one.
    module.frappe.conf["raven_chat_bridge_identity_retirement_enabled"] = "yes"
    module.confirm_user_retirement(types.SimpleNamespace(name="qz7subject@qz7host.test"))
    assert queued == []

    module.frappe.conf["raven_chat_bridge_identity_retirement_enabled"] = True

    def exploding(*_args, **_kwargs):
        raise RuntimeError("queue is down")

    module.frappe.enqueue = exploding
    # An unusable queue, an unusable document and an unusable name are all
    # no-ops rather than a failed deletion.
    module.confirm_user_retirement(types.SimpleNamespace(name="qz7subject@qz7host.test"))
    module.frappe.enqueue = lambda path, **kwargs: queued.append(kwargs)
    for doc in (None, types.SimpleNamespace(name=None), types.SimpleNamespace(name=" lead@x.test")):
        module.confirm_user_retirement(doc)
    assert queued == []


def test_retirement_confirmation_posts_an_admin_signed_retired_state_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from scr.stores.access.identity_retirement import IDENTITY_RETIREMENT_PATH

    module = _module(monkeypatch, tmp_path)
    _keyring(tmp_path / "admin.json", purpose="admin")
    sent: dict = {}

    class _Response:
        status_code = 200

    def post(url, *, headers, data, timeout, verify, allow_redirects):
        assert verify is True
        assert allow_redirects is False
        sent.update({"url": url, "headers": headers, "data": data, "timeout": timeout})
        return _Response()

    monkeypatch.setattr(module.requests, "post", post)
    reference = module.confirmation_reference()
    caplog.set_level(logging.INFO)
    module._logger().propagate = True

    module.post_retirement_confirmation(
        user_id="qz7subject@qz7host.test", confirmation_reference=reference
    )

    assert sent["url"] == f"{_SERVICE_URL}{IDENTITY_RETIREMENT_PATH}"
    assert json.loads(sent["data"].decode("utf-8")) == {
        "user_id": "qz7subject@qz7host.test",
        "confirmation_reference": reference,
        "state": "retired",
    }
    # ADMIN-signed, and the retired identity is not a routing claim: a claim is
    # a header, and a header is what a proxy writes to an access log.
    assert sent["headers"]["x-raven-purpose"] == "admin"
    assert sent["headers"]["content-digest"]
    assert "Signature" in sent["headers"]
    assert not any("qz7" in value for value in sent["headers"].values())
    # The audit line names the reference and the outcome, and nothing else.
    lines = [record.getMessage() for record in caplog.records]
    assert any(reference in line and "http_200" in line for line in lines)
    assert all("qz7" not in line for line in lines)


def test_retirement_confirmation_fails_closed_without_an_admin_keyring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """No signature, no request -- and still no identity in the log line."""

    module = _module(monkeypatch, tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(
        module.requests, "post",
        lambda *args, **kwargs: calls.append("posted"),
    )
    reference = module.confirmation_reference()
    caplog.set_level(logging.INFO)
    module._logger().propagate = True

    module.post_retirement_confirmation(
        user_id="qz7subject@qz7host.test", confirmation_reference=reference
    )

    assert calls == []
    lines = [record.getMessage() for record in caplog.records]
    assert any(reference in line and "unsigned" in line for line in lines)
    assert all("qz7" not in line for line in lines)

    # An unconfigured ADMIN keyring is refused at the signer rather than
    # silently falling back to the outbound jobs keyring.
    module.frappe.conf.pop("raven_service_auth_admin_keyring_file")
    from raven_chat_bridge import service_auth as adapter

    assert adapter._configuration().admin_keyring_file is None
    with pytest.raises(adapter.BridgeServiceAuthError, match="admin service authentication"):
        adapter.signed_headers(
            method="POST", url=f"{_SERVICE_URL}/v1/admin/identity-retirements",
            purpose=adapter.service_purpose("admin"), site="raven.localhost",
            owner_user_id=None, channel_id=None, body=b"{}",
        )
