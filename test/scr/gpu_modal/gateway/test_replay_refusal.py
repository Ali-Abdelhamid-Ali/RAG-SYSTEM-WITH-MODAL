"""Plan 2026-11-23, Part 4: a replay-store outage is a retryable ``503 not-dispatched``, bounded by the caller's deadline."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from scr.gpu_modal.gateway import service_auth as gateway_auth
from scr.gpu_modal.gateway.app import DISPATCH_STATE_HEADER, create_app
from test.scr.gpu_modal.gateway.test_app import _gateway_settings


def _signed_app(monkeypatch, tmp_path, store_class):
    from raven_service_auth import service_auth

    keyring = tmp_path / "gateway-keyring.json"
    keyring.write_text(json.dumps([{
        "key_id": "api-gateway", "purpose": "gateway", "site": "raven.localhost",
        "secret": base64.b64encode(b"k" * 32).decode("ascii"), "status": "active", "not_after": None,
    }]), encoding="utf-8")
    os.chmod(keyring, 0o600)
    for name, value in {
        "RAVEN_SERVICE_AUTH_MODE": "signed",
        "RAVEN_SERVICE_AUTH_ENVIRONMENT": "isolated",
        "RAVEN_SERVICE_AUTH_AUTHORITY": "testserver",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE": str(keyring),
        "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL": "redis://replay.invalid:6379/0",
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP": "true",
        "RAVEN_SERVICE_AUTH_REPLAY_RETRY_AFTER_SECONDS": "7",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(gateway_auth.service_auth, "RedisReplayStore", store_class)
    auth = service_auth.ServiceAuthSettings.from_environment()
    headers = service_auth.sign_http_request(
        service_auth.ServiceAuthRequest(
            method="GET", scheme="http", authority="testserver", path="/health", query="", headers={}, body=b"",
        ),
        key=auth.signing_key(purpose=service_auth.ServicePurpose.GATEWAY, site="raven.localhost"),
        owner_user_id=None, channel_id=None, nonce="b" * 24,
    )
    settings = replace(_gateway_settings(), service_auth_mode="signed", environment="isolated",
                       service_auth_site="raven.localhost", replay_store_shared=True)
    return create_app(settings), headers


def test_a_replay_store_outage_is_503_not_dispatched_with_retry_after(monkeypatch, tmp_path) -> None:
    from raven_service_auth import service_auth

    class Down:
        @classmethod
        def from_url(cls, _url, **_settings):
            return cls()

        async def consume(self, *, key, ttl_seconds, deadline=None):
            raise service_auth.ReplayStoreUnavailable(attempts=3, reason="TimeoutError")

        async def verify_durable_configuration(self):
            return None

        async def close(self):
            return None

    app, headers = _signed_app(monkeypatch, tmp_path, Down)
    with TestClient(app) as client:
        refused = client.get("/health", headers=headers)
    assert refused.status_code == 503
    assert refused.headers[DISPATCH_STATE_HEADER] == "not-dispatched"
    assert refused.headers["Retry-After"] == "7"


def test_the_callers_deadline_header_reaches_the_replay_store(monkeypatch, tmp_path) -> None:
    import time

    deadlines: list[float | None] = []

    class Recording:
        @classmethod
        def from_url(cls, _url, **_settings):
            return cls()

        async def consume(self, *, key, ttl_seconds, deadline=None):
            deadlines.append(deadline)
            return True

        async def verify_durable_configuration(self):
            return None

        async def close(self):
            return None

    app, headers = _signed_app(monkeypatch, tmp_path, Recording)
    before = time.monotonic()
    with TestClient(app) as client:
        accepted = client.get("/health", headers={**headers, gateway_auth.CLIENT_DEADLINE_HEADER: "9000"})
    assert accepted.status_code == 200
    assert deadlines and deadlines[0] is not None and before + 8.5 < deadlines[0] < time.monotonic() + 9.0


@pytest.mark.parametrize("raw", ["", "abc", "-5", "0", "3600001", "١٢٣"])
def test_a_missing_or_malformed_deadline_header_is_ignored(raw) -> None:
    assert gateway_auth.client_deadline({gateway_auth.CLIENT_DEADLINE_HEADER: raw}) is None


def test_a_valid_deadline_header_is_a_monotonic_deadline() -> None:
    assert gateway_auth.client_deadline({gateway_auth.CLIENT_DEADLINE_HEADER: "1500"}, now=10.0) == 11.5
