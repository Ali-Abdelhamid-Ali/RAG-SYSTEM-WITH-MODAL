"""Bridge adapter tests for the canonical RFC 9421 service-auth contract."""

from __future__ import annotations

import base64
import importlib
import json
import os
from pathlib import Path
import sys
import types

import pytest


_BRIDGE_SOURCE = Path(__file__).resolve().parents[4] / "infrastructure/frappe_raven_chat_bridge"


class _Request:
    method = "POST"
    is_secure = False
    path = "/api/method/raven_chat_bridge.native_reader.resolve_native_source"
    query_string = b""

    def __init__(self) -> None:
        self.headers = {"Host": "raven.localhost", "Content-Type": "application/json"}

    def get_data(self, *, cache: bool) -> bytes:
        assert cache
        return b'{"owner_user_id":"\xd8\xb9\xd9\x84\xd9\x8a"}'


def _adapter(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    frappe.conf = {
        "raven_service_auth_mode": "signed",
        "raven_service_auth_environment": "isolated",
        "raven_service_auth_api_authority": "rag-chat-api:8080",
        "raven_service_auth_bridge_authority": "raven.localhost",
        "raven_service_auth_replay_redis_url": "redis://replay:6379/0",
        "raven_service_auth_allow_insecure_same_host_http": True,
        "raven_service_auth_outbound_keyring_file": str(tmp_path / "outbound.json"),
        "raven_service_auth_library_keyring_file": str(tmp_path / "library.json"),
        "raven_service_auth_result_keyring_file": str(tmp_path / "result.json"),
        "raven_service_auth_read_keyring_file": str(tmp_path / "read.json"),
        "raven_service_auth_stream_keyring_file": str(tmp_path / "stream.json"),
    }
    frappe.local = types.SimpleNamespace(site="raven.localhost")
    frappe.request = _Request()
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(_BRIDGE_SOURCE))
    return importlib.import_module("raven_chat_bridge.service_auth")


def _keyring(path: Path, *, purpose: str, site: str = "raven.localhost") -> None:
    payload = [{
        "key_id": f"{purpose}-key", "purpose": purpose, "site": site,
        "secret": base64.b64encode(b"x" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, 0o600)


def test_signed_outbound_uses_exact_unicode_bytes_and_hides_replay_url(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    _keyring(tmp_path / "outbound.json", purpose="jobs")
    body = adapter.json_bytes({"question": "القلب والرئتان"})

    headers = adapter.signed_headers(
        method="POST", url="http://rag-chat-api:8080/v1/raven/jobs",
        purpose=adapter.service_purpose("jobs"), site="raven.localhost",
        owner_user_id="علي@example.invalid", channel_id="native-thread", body=body,
    )

    assert headers["x-raven-purpose"] == "jobs"
    assert headers["content-digest"]
    assert "Signature" in headers
    assert "redis://replay" not in repr(adapter._configuration())
    # This is the exact request shape handed to requests; neither claims nor
    # Arabic payload bytes are rebuilt after the shared signer hashes them.
    import httpx

    wire = httpx.Request("POST", "http://rag-chat-api:8080/v1/raven/jobs", headers=headers, content=body)
    assert wire.content == body
    assert wire.headers["signature"] == headers["Signature"]



def test_library_signature_uses_its_separate_purpose_keyring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    _keyring(tmp_path / "library.json", purpose="library")

    headers = adapter.signed_headers(
        method="POST", url="http://rag-chat-api:8080/v1/data/documents",
        purpose=adapter.service_purpose("library"), site="raven.localhost",
        owner_user_id="student@example.invalid", channel_id="student-thread", body=b"fixture",
    )

    assert headers["x-raven-purpose"] == "library"
    assert "Signature" in headers


def test_missing_library_keyring_fails_closed_before_bridge_request(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)

    with pytest.raises(adapter.BridgeServiceAuthError):
        adapter.signed_headers(
            method="POST", url="http://rag-chat-api:8080/v1/data/documents",
            purpose=adapter.service_purpose("library"), site="raven.localhost",
            owner_user_id="student@example.invalid", channel_id="student-thread", body=b"fixture",
        )

def test_callback_unicode_claims_compare_as_utf8_and_replay_outage_is_distinct(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "read.json", purpose="native-read")

    async def verified(*_args, **_kwargs):
        return core.ServicePrincipal(
            key_id="read-key", purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost",
            owner_user_id="علي@example.invalid", channel_id="native-thread",
        )

    monkeypatch.setattr(adapter, "_verify", verified)
    assert adapter.verify_frappe_request(
        purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="علي@example.invalid", channel_id="native-thread",
    ).key_id == "read-key"

    async def unavailable(*_args, **_kwargs):
        raise core.ServiceAuthUnavailable("offline")

    monkeypatch.setattr(adapter, "_verify", unavailable)
    with pytest.raises(adapter.BridgeServiceAuthUnavailable):
        adapter.verify_frappe_request(
            purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="علي@example.invalid", channel_id="native-thread",
        )


def test_result_signature_is_rejected_when_presented_as_native_read(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "result.json", purpose="result-write")
    settings = adapter._settings(str(tmp_path / "result.json"), "raven.localhost")
    body = b'{"owner_user_id":"owner","channel_id":"thread"}'
    headers = core.sign_http_request(
        core.ServiceAuthRequest(
            method="POST", scheme="http", authority="raven.localhost",
            path="/api/method/raven_chat_bridge.native_reader.resolve_native_source", query="", headers={}, body=body,
        ),
        key=settings.signing_key(purpose=core.ServicePurpose.RESULT_WRITE, site="raven.localhost"),
        owner_user_id="owner", channel_id="thread", nonce="z" * 24,
    )

    class Replay:
        async def consume(self, **_kwargs) -> bool:
            return True

    request = core.ServiceAuthRequest(
        method="POST", scheme="http", authority="raven.localhost",
        path="/api/method/raven_chat_bridge.native_reader.resolve_native_source", query="", headers=headers, body=body,
    )
    import asyncio

    with pytest.raises(core.ServiceAuthError):
        asyncio.run(core.verify_http_request(
            request, settings=settings, purpose=core.ServicePurpose.NATIVE_READ,
            expected_site="raven.localhost", replay_store=Replay(), require_owner_channel=True,
        ))


def test_plain_websocket_is_rejected_before_stream_signing_outside_isolated_mode(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_environment"] = "production"
    adapter.frappe.conf["raven_service_auth_allow_insecure_same_host_http"] = False

    with pytest.raises(adapter.BridgeServiceAuthError, match="unencrypted"):
        adapter.signed_stream_headers(stream_url="ws://rag-chat-api:8080/v1/raven/stream", site="raven.localhost")


# --- owner-only verification: identity resolution has no channel -----------


_IDENTITY_PATH = "/api/method/raven_chat_bridge.native_reader.library_identity"


class _IdentityRequest(_Request):
    path = _IDENTITY_PATH

    def get_data(self, *, cache: bool) -> bytes:
        assert cache
        return b'{"owner_user_id":"student@example.invalid"}'


class _Replay:
    async def consume(self, **_kwargs) -> bool:
        return True


def _recorded_verifier(core, monkeypatch: pytest.MonkeyPatch, principal) -> dict:
    """Capture the exact flags the bridge hands the shared verifier."""

    seen: dict = {}

    async def verify(_request, **kwargs):
        seen.update(kwargs)
        return principal

    monkeypatch.setattr(core, "verify_http_request", verify)
    monkeypatch.setattr(core.RedisReplayStore, "from_url", staticmethod(lambda _url: _Store()))
    return seen


class _Store:
    async def close(self) -> None:
        return None


def test_owner_only_verification_requires_the_owner_claim_and_refuses_a_channel_claim(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """What owner-only relaxes, and what it must not.

    Only the channel requirement changes, and it changes to "absent" rather
    than "unchecked": ``require_owner`` keeps an absent owner claim a
    verification failure instead of an empty-string match, and a signature
    that does carry a channel claim is refused here, so a channel-scoped
    signature cannot be presented at the channel-less method.
    """

    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.request = _IdentityRequest()
    core = adapter._core()
    _keyring(tmp_path / "read.json", purpose="native-read")

    def principal(*, owner: str | None, channel: str | None):
        return core.ServicePrincipal(
            key_id="read-key", purpose=core.ServicePurpose.NATIVE_READ,
            site="raven.localhost", owner_user_id=owner, channel_id=channel,
        )

    seen = _recorded_verifier(core, monkeypatch, principal(owner="student@example.invalid", channel=None))
    accepted = adapter.verify_frappe_request(
        purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="student@example.invalid",
    )
    assert accepted.owner_user_id == "student@example.invalid"
    assert accepted.channel_id is None
    # The owner claim stays mandatory at the verifier, not merely compared
    # afterwards: `require_owner_channel=False` alone would also admit a
    # request carrying no owner claim at all.
    assert seen["require_owner_channel"] is False
    assert seen["require_owner"] is True
    assert seen["allow_owner_without_channel"] is True
    assert seen["purpose"] is core.ServicePurpose.NATIVE_READ
    assert seen["expected_site"] == "raven.localhost"

    # A signature that carries a channel claim is not an owner-only signature.
    _recorded_verifier(core, monkeypatch, principal(owner="student@example.invalid", channel="thread"))
    with pytest.raises(adapter.BridgeServiceAuthError):
        adapter.verify_frappe_request(
            purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="student@example.invalid",
        )

    # A mismatched owner claim is refused; so is an absent one.
    for owner in ("someone-else@example.invalid", None):
        _recorded_verifier(core, monkeypatch, principal(owner=owner, channel=None))
        with pytest.raises(adapter.BridgeServiceAuthError):
            adapter.verify_frappe_request(
                purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="student@example.invalid",
            )

    # And an empty owner argument can never match an absent claim.
    _recorded_verifier(core, monkeypatch, principal(owner=None, channel=None))
    with pytest.raises(adapter.BridgeServiceAuthError):
        adapter.verify_frappe_request(purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="")


def test_channel_requiring_verification_is_unchanged_for_the_six_reader_methods(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The default stays strict, so the existing six cannot be relaxed."""

    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "read.json", purpose="native-read")
    principal = core.ServicePrincipal(
        key_id="read-key", purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost",
        owner_user_id="student@example.invalid", channel_id="native-thread",
    )

    seen = _recorded_verifier(core, monkeypatch, principal)
    assert adapter.verify_frappe_request(
        purpose=core.ServicePurpose.NATIVE_READ, owner_user_id="student@example.invalid",
        channel_id="native-thread",
    ).channel_id == "native-thread"
    assert seen["require_owner_channel"] is True
    assert seen["require_owner"] is False
    assert seen["allow_owner_without_channel"] is False

    # An exact channel match is still required, so a channel-less signature
    # cannot be presented at one of the six either.
    for channel in ("another-thread", None):
        _recorded_verifier(
            core, monkeypatch,
            core.ServicePrincipal(
                key_id="read-key", purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost",
                owner_user_id="student@example.invalid", channel_id=channel,
            ),
        )
        with pytest.raises(adapter.BridgeServiceAuthError):
            adapter.verify_frappe_request(
                purpose=core.ServicePurpose.NATIVE_READ,
                owner_user_id="student@example.invalid", channel_id="native-thread",
            )


def test_owner_only_signature_still_covers_the_body_digest_and_the_request_target(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """End to end against the real signer: a variant that skipped a check would pass.

    This signs and verifies a genuine owner-only RFC 9421 envelope with no
    stubbed verifier, then breaks one covered component at a time.
    """

    import asyncio

    adapter = _adapter(monkeypatch, tmp_path)
    core = adapter._core()
    _keyring(tmp_path / "read.json", purpose="native-read")
    settings = adapter._settings(str(tmp_path / "read.json"), "raven.localhost")
    body = b'{"owner_user_id":"student@example.invalid"}'
    headers = core.sign_http_request(
        core.ServiceAuthRequest(
            method="POST", scheme="http", authority="raven.localhost",
            path=_IDENTITY_PATH, query="", headers={}, body=body,
        ),
        key=settings.signing_key(purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost"),
        owner_user_id="student@example.invalid", channel_id=None, nonce="n" * 24,
    )

    def verify(*, request_headers=None, request_body=None, path=_IDENTITY_PATH):
        request = core.ServiceAuthRequest(
            method="POST", scheme="http", authority="raven.localhost", path=path, query="",
            headers=dict(headers if request_headers is None else request_headers),
            body=body if request_body is None else request_body,
        )
        return asyncio.run(core.verify_http_request(
            request, settings=settings, purpose=core.ServicePurpose.NATIVE_READ,
            expected_site="raven.localhost", replay_store=_Replay(),
            require_owner_channel=False, require_owner=True, allow_owner_without_channel=True,
        ))

    principal = verify()
    assert principal.owner_user_id == "student@example.invalid"
    assert principal.channel_id is None

    # The body digest is covered: the one request parameter cannot change.
    with pytest.raises(core.ServiceAuthError):
        verify(request_body=b'{"owner_user_id":"someone-else@example.invalid"}')
    # The request target is covered: the envelope is bound to this method.
    with pytest.raises(core.ServiceAuthError):
        verify(path="/api/method/raven_chat_bridge.native_reader.resolve_native_source")
    # The owner claim is covered and required: stripping it fails, and so does
    # substituting a different owner under the same signature.
    stripped = {
        name: value for name, value in headers.items() if name.lower() != core.OWNER_HEADER
    }
    with pytest.raises(core.ServiceAuthError):
        verify(request_headers=stripped)
    substituted = dict(headers)
    substituted[core.OWNER_HEADER] = "someone-else@example.invalid"
    with pytest.raises(core.ServiceAuthError):
        verify(request_headers=substituted)


def test_keyring_paths_with_spaces_apostrophe_and_unicode_sign_and_verify(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    keyring_dir = tmp_path / "student's signed ملفات"
    keyring_dir.mkdir()
    adapter = _adapter(monkeypatch, keyring_dir)
    core = adapter._core()
    _keyring(keyring_dir / "outbound.json", purpose="jobs")
    outbound = adapter.signed_headers(
        method="POST", url="http://rag-chat-api:8080/v1/raven/jobs",
        purpose=core.ServicePurpose.JOBS, site="raven.localhost",
        owner_user_id="student@example.invalid", channel_id="thread", body=b"fixture",
    )
    assert "Signature" in outbound
    assert outbound["x-raven-purpose"] == "jobs"

    _keyring(keyring_dir / "read.json", purpose="native-read")
    settings = adapter._settings(str(keyring_dir / "read.json"), "raven.localhost")
    request = _IdentityRequest()
    body = request.get_data(cache=True)
    headers = core.sign_http_request(
        core.ServiceAuthRequest(
            method="POST", scheme="http", authority="raven.localhost",
            path=_IDENTITY_PATH, query="", headers={}, body=body,
        ),
        key=settings.signing_key(purpose=core.ServicePurpose.NATIVE_READ, site="raven.localhost"),
        owner_user_id="student@example.invalid", channel_id=None, nonce="p" * 24,
    )
    request.headers = {**headers, "Host": "raven.localhost", "Content-Type": "application/json"}
    adapter.frappe.request = request

    class Replay(_Replay):
        async def close(self) -> None:
            return None

    monkeypatch.setattr(core.RedisReplayStore, "from_url", staticmethod(lambda _url: Replay()))
    principal = adapter.verify_frappe_request(
        purpose=core.ServicePurpose.NATIVE_READ,
        owner_user_id="student@example.invalid", channel_id=None,
    )
    assert principal.owner_user_id == "student@example.invalid"
    assert principal.channel_id is None
    monkeypatch.setattr(request, "get_data", lambda **_kwargs: b"tampered")
    with pytest.raises(adapter.BridgeServiceAuthError, match="unauthorized"):
        adapter.verify_frappe_request(
            purpose=core.ServicePurpose.NATIVE_READ,
            owner_user_id="student@example.invalid", channel_id=None,
        )


@pytest.mark.parametrize("value", ["/" + "x" * 511, "/keys/student's ملف .json "])
def test_keyring_path_preserves_valid_absolute_value_at_the_path_boundary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_outbound_keyring_file"] = value
    assert adapter._path_conf("raven_service_auth_outbound_keyring_file") == value


@pytest.mark.parametrize("value", [None, 7, False, "", "relative/keyring.json", "/" + "x" * 512])
def test_keyring_path_refuses_missing_nonstring_relative_or_overlong_values(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_outbound_keyring_file"] = value
    with pytest.raises(adapter.BridgeServiceAuthError, match="keyring path is invalid"):
        adapter._configuration()


@pytest.mark.parametrize("codepoint", [*range(32), 127])
def test_keyring_path_refuses_ascii_controls_including_optional_admin(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, codepoint: int
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_admin_keyring_file"] = "/keys/admin" + chr(codepoint) + ".json"
    with pytest.raises(adapter.BridgeServiceAuthError, match="keyring path is invalid"):
        adapter._configuration()


def test_optional_admin_stays_absent_with_valid_spaced_keyring_paths(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path / "student's signed ملفات")
    assert adapter._configuration().admin_keyring_file is None
    with pytest.raises(adapter.BridgeServiceAuthError, match="admin service authentication"):
        adapter.signed_headers(
            method="POST", url="http://rag-chat-api:8080/v1/admin/identity-retirements",
            purpose=adapter.service_purpose("admin"), site="raven.localhost",
            owner_user_id=None, channel_id=None, body=b"{}",
        )


def test_text_configuration_still_refuses_spaces(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    adapter = _adapter(monkeypatch, tmp_path)
    adapter.frappe.conf["raven_service_auth_api_authority"] = "rag chat-api:8080"
    with pytest.raises(adapter.BridgeServiceAuthError, match="configuration is invalid"):
        adapter._configuration()
