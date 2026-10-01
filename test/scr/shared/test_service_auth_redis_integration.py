"""Opt-in replay durability test against the isolated replay-only Redis service."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
import os
import secrets
import shlex
import socket
import subprocess
import time
from urllib.parse import urlsplit

import pytest

from scr.shared import service_auth


pytestmark = pytest.mark.skipif(
    not os.getenv("RAVEN_TEST_REPLAY_REDIS_URL") or not (os.getenv("RAVEN_TEST_REPLAY_RESTART_COMMAND") or os.getenv("RAVEN_TEST_REPLAY_CONTAINER")),
    reason="set isolated replay Redis URL plus explicit restart command or dedicated container to run durability integration",
)


def _isolated_replay_url() -> str:
    value = os.environ["RAVEN_TEST_REPLAY_REDIS_URL"]
    parsed = urlsplit(value)
    if parsed.scheme != "redis" or parsed.hostname != "raven-service-auth-replay" or parsed.port not in {None, 6379}:
        raise AssertionError("the replay durability test accepts only the isolated replay service URL")
    return value


def _restart_isolated_replay() -> None:
    """Restart only the named isolated replay container, never a general Redis."""
    container = os.getenv("RAVEN_TEST_REPLAY_CONTAINER")
    if container:
        if container != "raven_isolated-raven-service-auth-replay-1":
            raise AssertionError("the replay durability test accepts only its dedicated isolated container")
        request = (
            f"POST /v1.41/containers/{container}/restart?t=10 HTTP/1.1\r\n"
            "Host: docker\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        ).encode("ascii")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(10)
            client.connect("/var/run/docker.sock")
            client.sendall(request)
            response = b"".join(iter(lambda: client.recv(4096), b""))
        if not response.startswith(b"HTTP/1.1 204"):
            raise AssertionError("dedicated replay container restart failed")
        return
    command = shlex.split(os.environ["RAVEN_TEST_REPLAY_RESTART_COMMAND"])
    expected = ["docker", "compose", "-f", "infrastructure/raven_isolated/auth.compose.yml", "restart", "raven-service-auth-replay"]
    if command != expected:
        raise AssertionError("the replay durability test accepts only its dedicated isolated restart command")
    subprocess.run(command, check=True, capture_output=True, timeout=20)


def test_signed_nonce_stays_rejected_after_isolated_replay_redis_restart() -> None:
    """Exercise the protocol verifier, rather than raw Redis SET NX alone."""
    async def scenario() -> None:
        key = service_auth.ServiceKey(
            key_id="isolated-replay-test", purpose=service_auth.ServicePurpose.GATEWAY,
            site="raven.localhost", secret=b"r" * 32,
        )
        settings = service_auth.ServiceAuthSettings(
            mode="signed", environment="isolated", authority="gateway.test.invalid", keys=(key,),
            replay_redis_url=_isolated_replay_url(), allow_insecure_same_host_http=True,
        )
        request = service_auth.ServiceAuthRequest(
            method="POST", scheme="http", authority="gateway.test.invalid", path="/v1/chat/completions",
            query="", headers={}, body=b'{"model":"medmo-8b-fp8"}',
        )
        headers = service_auth.sign_http_request(
            request, key=key, owner_user_id=None, channel_id=None, nonce=secrets.token_urlsafe(24),
            created=datetime.now(UTC),
        )
        signed = service_auth.ServiceAuthRequest(
            method=request.method, scheme=request.scheme, authority=request.authority, path=request.path,
            query=request.query, headers=headers, body=request.body,
        )
        first = service_auth.RedisReplayStore.from_url(settings.replay_redis_url)
        try:
            await first.verify_durable_configuration()
            accepted = await service_auth.verify_http_request(
                signed, settings=settings, purpose=service_auth.ServicePurpose.GATEWAY,
                expected_site="raven.localhost", replay_store=first, require_owner_channel=False,
            )
            assert accepted.key_id == key.key_id
        finally:
            await first.close()
        _restart_isolated_replay()
        deadline = time.monotonic() + 5
        while True:
            second = service_auth.RedisReplayStore.from_url(settings.replay_redis_url)
            try:
                await second.verify_durable_configuration()
                break
            except Exception:
                await second.close()
                if time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.1)
        try:
            with pytest.raises(service_auth.ServiceAuthError, match="replayed"):
                await service_auth.verify_http_request(
                    signed, settings=settings, purpose=service_auth.ServicePurpose.GATEWAY,
                    expected_site="raven.localhost", replay_store=second, require_owner_channel=False,
                )
        finally:
            await second.close()

    asyncio.run(scenario())
