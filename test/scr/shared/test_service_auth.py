from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import base64
import json
import os

import pytest

from scr.shared.service_auth import (
    CHANNEL_HEADER,
    CONTENT_DIGEST_HEADER,
    OWNER_HEADER,
    PURPOSE_HEADER,
    SITE_HEADER,
    SERVICE_AUTH_VERSION,
    VERSION_HEADER,
    ReplayStore,
    ServiceAuthError,
    ServiceAuthRequest,
    ServiceAuthSettings,
    ServiceAuthUnavailable,
    ServiceAuthConfigurationError,
    ServiceKey,
    ServicePurpose,
    MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES,
    MAX_SIGNED_BODY_BYTES,
    sign_http_request,
    sign_service_request,
    verify_http_request,
)


class RecordingReplayStore(ReplayStore):
    def __init__(self, *, result: bool = True, error: Exception | None = None) -> None:
        self.result = result
        self.error = error
        self.calls: list[tuple[str, int]] = []

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        self.calls.append((key, ttl_seconds))
        if self.error is not None:
            raise self.error
        return self.result


def _key(*, purpose: ServicePurpose = ServicePurpose.JOBS, status: str = "active", not_after: int | None = None) -> ServiceKey:
    return ServiceKey(
        key_id="bridge-a",
        purpose=purpose,
        site="raven.localhost",
        secret=b"a" * 32,
        status=status,
        not_after=not_after,
    )


def _settings(key: ServiceKey) -> ServiceAuthSettings:
    return ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="rag-chat-api:8080",
        keys=(key,),
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )


def _request(*, method: str = "POST", scheme: str = "http", path: str = "/v1/raven/jobs", query: str = "", body: bytes = b'{"question":"hello"}') -> ServiceAuthRequest:
    return ServiceAuthRequest(
        method=method,
        scheme=scheme,
        authority="rag-chat-api:8080",
        path=path,
        query=query,
        headers={},
        body=body,
    )


def _signed_request(*, key: ServiceKey | None = None, request: ServiceAuthRequest | None = None, nonce: str = "n" * 24, created: datetime | None = None) -> ServiceAuthRequest:
    active_key = key or _key()
    unsigned = request or _request()
    headers = sign_http_request(
        unsigned,
        key=active_key,
        owner_user_id="student-a",
        channel_id="channel-a",
        nonce=nonce,
        created=created or datetime.now(UTC),
    )
    return ServiceAuthRequest(
        method=unsigned.method,
        scheme=unsigned.scheme,
        authority=unsigned.authority,
        path=unsigned.path,
        query=unsigned.query,
        headers=headers,
        body=unsigned.body,
    )


def test_library_envelope_allows_a_bounded_upload_and_owner_without_a_channel() -> None:
    """Library requests need a signed owner, but may precede a Raven thread."""

    key = _key(purpose=ServicePurpose.LIBRARY)
    unsigned = _request(path="/v1/data/documents", body=b"x" * (MAX_SIGNED_BODY_BYTES + 1))
    headers = sign_http_request(
        unsigned,
        key=key,
        owner_user_id="student-a",
        channel_id=None,
        nonce="l" * 24,
    )
    signed = ServiceAuthRequest(
        method=unsigned.method,
        scheme=unsigned.scheme,
        authority=unsigned.authority,
        path=unsigned.path,
        query=unsigned.query,
        headers=headers,
        body=unsigned.body,
    )

    principal = asyncio.run(
        verify_http_request(
            signed,
            settings=_settings(key),
            purpose=ServicePurpose.LIBRARY,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=False,
            require_owner=True,
            allow_owner_without_channel=True,
        )
    )

    assert principal.owner_user_id == "student-a"
    assert principal.channel_id is None


def test_gateway_chat_image_envelope_is_route_scoped_for_signing_and_verification() -> None:
    """Only signed POST chat completions may exceed the generic body cap."""

    key = _key(purpose=ServicePurpose.GATEWAY)
    body = b"x" * MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES
    chat = _request(path="/v1/chat/completions", body=body)
    headers = sign_http_request(
        chat,
        key=key,
        owner_user_id="student-a",
        channel_id="channel-a",
        nonce="g" * 24,
    )
    signed = ServiceAuthRequest(
        method=chat.method,
        scheme=chat.scheme,
        authority=chat.authority,
        path=chat.path,
        query=chat.query,
        headers=headers,
        body=chat.body,
    )

    principal = asyncio.run(
        verify_http_request(
            signed,
            settings=_settings(key),
            purpose=ServicePurpose.GATEWAY,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=True,
        )
    )

    assert principal.purpose is ServicePurpose.GATEWAY
    with pytest.raises(ServiceAuthConfigurationError, match="signed-envelope"):
        sign_http_request(
            _request(path="/v1/embeddings", body=body),
            key=key,
            owner_user_id="student-a",
            channel_id="channel-a",
            nonce="h" * 24,
        )


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/chat/completions"),
        ("PUT", "/v1/chat/completions"),
        ("POST", "/v1/chat/completions/"),
        ("POST", "/v1/chat/completions/other"),
    ],
)
def test_gateway_image_envelope_rejects_nonexact_method_or_path(method: str, path: str) -> None:
    key = _key(purpose=ServicePurpose.GATEWAY)

    with pytest.raises(ServiceAuthConfigurationError, match="signed-envelope"):
        sign_http_request(
            _request(method=method, path=path, body=b"x" * (MAX_SIGNED_BODY_BYTES + 1)),
            key=key,
            owner_user_id="student-a",
            channel_id="channel-a",
            nonce="p" * 24,
        )


def test_gateway_image_envelope_rejects_body_larger_than_its_hard_limit() -> None:
    key = _key(purpose=ServicePurpose.GATEWAY)

    with pytest.raises(ServiceAuthConfigurationError, match="signed-envelope"):
        sign_http_request(
            _request(
                path="/v1/chat/completions",
                body=b"x" * (MAX_GATEWAY_CHAT_IMAGE_SIGNED_BODY_BYTES + 1),
            ),
            key=key,
            owner_user_id="student-a",
            channel_id="channel-a",
            nonce="m" * 24,
        )


def test_gateway_verifier_rejects_oversized_nonchat_body_before_digest_validation() -> None:
    """A valid small signature cannot extend a non-chat request's body limit."""

    key = _key(purpose=ServicePurpose.GATEWAY)
    small = _request(path="/v1/embeddings", body=b"{}")
    headers = sign_http_request(
        small,
        key=key,
        owner_user_id="student-a",
        channel_id="channel-a",
        nonce="v" * 24,
    )
    oversized = ServiceAuthRequest(
        method=small.method,
        scheme=small.scheme,
        authority=small.authority,
        path=small.path,
        query=small.query,
        headers=headers,
        body=b"x" * (MAX_SIGNED_BODY_BYTES + 1),
    )

    with pytest.raises(ServiceAuthError, match="signed-envelope"):
        asyncio.run(
            verify_http_request(
                oversized,
                settings=_settings(key),
                purpose=ServicePurpose.GATEWAY,
                expected_site="raven.localhost",
                replay_store=RecordingReplayStore(),
                require_owner_channel=True,
            )
        )


def _keyring_file(tmp_path, *, mode: int = 0o600):
    path = tmp_path / "service-keys.json"
    path.write_text(
        json.dumps([{
            "key_id": "bridge-a",
            "purpose": "jobs",
            "site": "raven.localhost",
            "secret": base64.b64encode(b"a" * 32).decode("ascii"),
            "status": "active",
            "not_after": None,
        }]),
        encoding="utf-8",
    )
    path.chmod(mode)
    return path


def _write_keyring(path, *, status: str, not_after: int | None) -> None:
    """Replace the test-only keyring while preserving its private mode."""

    path.write_text(
        json.dumps(
            [
                {
                    "key_id": "bridge-a",
                    "purpose": "jobs",
                    "site": "raven.localhost",
                    "secret": base64.b64encode(b"a" * 32).decode("ascii"),
                    "status": status,
                    "not_after": not_after,
                }
            ]
        ),
        encoding="utf-8",
    )
    path.chmod(0o600)
    # Filesystems with coarse mtimes may otherwise defer the reload in this
    # test. The settings refresh policy remains unchanged in production.
    os.utime(path, None)


def _set_auth_clock(monkeypatch: pytest.MonkeyPatch, instant: datetime) -> None:
    """Make key admission deterministic without changing auth production code."""

    import scr.shared.service_auth as service_auth

    class _ControlledDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(service_auth, "datetime", _ControlledDatetime)


def test_environment_configuration_fails_closed_except_for_explicit_development_mode(monkeypatch, tmp_path) -> None:
    for name in (
        "RAVEN_SERVICE_AUTH_MODE", "RAVEN_SERVICE_AUTH_ENVIRONMENT", "RAVEN_SERVICE_AUTH_AUTHORITY",
        "RAVEN_SERVICE_AUTH_KEYRING_FILE", "RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL",
        "RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP",
    ):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ServiceAuthConfigurationError):
        ServiceAuthSettings.from_environment()

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "development")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "isolated")
    with pytest.raises(ServiceAuthConfigurationError):
        ServiceAuthSettings.from_environment()

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "development")
    development = ServiceAuthSettings.from_environment()
    assert development.mode == "development" and development.keys == ()

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "signed")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", "production")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_AUTHORITY", "api.example.invalid")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_KEYRING_FILE", str(_keyring_file(tmp_path, mode=0o644)))
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL", "rediss://replay.example.invalid/0")
    with pytest.raises(ServiceAuthConfigurationError, match="permissions"):
        ServiceAuthSettings.from_environment()


@pytest.mark.parametrize(
    ("environment", "allow_http", "replay_url"),
    [
        ("production", True, "rediss://replay.example.invalid/0"),
        ("isolated", False, "https://replay.example.invalid/0"),
    ],
)
def test_all_signed_settings_entrypoints_apply_the_same_transport_and_replay_guards(
    monkeypatch, tmp_path, environment: str, allow_http: bool, replay_url: str
) -> None:
    keyring = _keyring_file(tmp_path)
    kwargs = {
        "environment": environment,
        "authority": "api.example.invalid",
        "keyring_file": keyring,
        "replay_redis_url": replay_url,
        "allow_insecure_same_host_http": allow_http,
    }

    with pytest.raises(ServiceAuthConfigurationError) as from_file:
        ServiceAuthSettings.from_keyring_file(**kwargs)
    assert replay_url not in str(from_file.value)

    direct = ServiceAuthSettings(
        mode="signed",
        environment=environment,
        authority="api.example.invalid",
        keys=(_key(),),
        replay_redis_url=replay_url,
        allow_insecure_same_host_http=allow_http,
    )
    with pytest.raises(ServiceAuthConfigurationError) as direct_error:
        direct.validate()
    assert replay_url not in str(direct_error.value)

    monkeypatch.setenv("RAVEN_SERVICE_AUTH_MODE", "signed")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ENVIRONMENT", environment)
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_AUTHORITY", "api.example.invalid")
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_KEYRING_FILE", str(keyring))
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL", replay_url)
    monkeypatch.setenv("RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP", str(allow_http).lower())
    with pytest.raises(ServiceAuthConfigurationError) as from_env:
        ServiceAuthSettings.from_environment()
    assert replay_url not in str(from_env.value)


def test_replay_durability_rejects_a_non_always_or_evicting_configuration() -> None:
    from scr.shared.service_auth import RedisReplayStore

    class _Client:
        async def ping(self):
            return True

        async def config_get(self, name: str):
            return {
                "appendonly": {"appendonly": "yes"},
                "appendfsync": {"appendfsync": "everysec"},
                "maxmemory-policy": {"maxmemory-policy": "allkeys-lru"},
            }[name]

        async def info(self, _section: str):
            return {"aof_enabled": 1, "aof_last_write_status": "ok"}

    with pytest.raises(ServiceAuthConfigurationError, match="durable AOF"):
        asyncio.run(RedisReplayStore(_Client()).verify_durable_configuration())


def test_signed_round_trip_binds_exact_raw_path_query_body_and_claims() -> None:
    now = datetime.now(UTC)
    unsigned = _request(path="/v1/raven/jobs/%2Fencoded", query="revision=1%2B2", body='{"question":"مرحبا"}'.encode())
    request = _signed_request(request=unsigned, created=now)
    replay = RecordingReplayStore()

    principal = asyncio.run(
        verify_http_request(
            request,
            settings=_settings(_key()),
            purpose=ServicePurpose.JOBS,
            expected_site="raven.localhost",
            replay_store=replay,
            require_owner_channel=True,
            now=now,
        )
    )

    assert principal.key_id == "bridge-a"
    assert principal.owner_user_id == "student-a"
    assert principal.channel_id == "channel-a"
    assert replay.calls and replay.calls[0][1] == 420
    assert request.headers[VERSION_HEADER] == SERVICE_AUTH_VERSION
    assert request.headers[PURPOSE_HEADER] == ServicePurpose.JOBS
    assert request.headers[SITE_HEADER] == "raven.localhost"
    assert request.headers[OWNER_HEADER] == "student-a"
    assert request.headers[CHANNEL_HEADER] == "channel-a"
    assert CONTENT_DIGEST_HEADER in request.headers


@pytest.mark.parametrize(
    "mutator",
    [
        lambda request: replace(request, authority="other.internal"),
        lambda request: replace(request, query="revision=2"),
        lambda request: replace(request, headers={**request.headers, OWNER_HEADER: "student-b"}),
        lambda request: replace(request, body=b'{"question":"tampered"}'),
    ],
)
def test_signed_request_rejects_authority_query_claim_or_body_tampering(mutator) -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now)
    changed = mutator(request)
    with pytest.raises(ServiceAuthError):
        asyncio.run(
            verify_http_request(
                changed,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=RecordingReplayStore(),
                require_owner_channel=True,
                now=now,
            )
        )


def test_nonce_replay_and_replay_outage_are_distinct_fail_closed_outcomes() -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now)
    with pytest.raises(ServiceAuthError):
        asyncio.run(
            verify_http_request(
                request,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=RecordingReplayStore(result=False),
                require_owner_channel=True,
                now=now,
            )
        )
    with pytest.raises(ServiceAuthUnavailable):
        asyncio.run(
            verify_http_request(
                request,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=RecordingReplayStore(error=OSError("offline")),
                require_owner_channel=True,
                now=now,
            )
        )


def test_future_and_expired_signatures_do_not_consume_nonce() -> None:
    now = datetime.now(UTC)
    settings = _settings(_key())
    for created in (now + timedelta(seconds=61), now - timedelta(seconds=361)):
        replay = RecordingReplayStore()
        with pytest.raises(ServiceAuthError):
            asyncio.run(
                verify_http_request(
                    _signed_request(created=created),
                    settings=settings,
                    purpose=ServicePurpose.JOBS,
                    expected_site="raven.localhost",
                    replay_store=replay,
                    require_owner_channel=True,
                    now=now,
                )
            )
        assert replay.calls == []


def test_ws_target_uses_get_and_ws_scheme_without_http_normalization() -> None:
    now = datetime.now(UTC)
    stream_key = _key(purpose=ServicePurpose.STREAM_RELAY)
    request = _signed_request(key=stream_key, request=_request(method="GET", scheme="ws", path="/v1/raven/stream", body=b""), created=now)
    principal = asyncio.run(
        verify_http_request(
            request,
            settings=_settings(stream_key),
            purpose=ServicePurpose.STREAM_RELAY,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=False,
            now=now,
        )
    )
    assert principal.purpose is ServicePurpose.STREAM_RELAY


def test_revoked_or_retiring_key_cannot_start_new_signatures() -> None:
    now = int(datetime.now(UTC).timestamp())
    with pytest.raises(ServiceAuthConfigurationError):
        _signed_request(key=_key(status="revoked"))
    with pytest.raises(ServiceAuthConfigurationError):
        _signed_request(key=_key(status="retiring", not_after=now + 300))


def test_routing_claims_use_canonical_ascii_percent_encoding_and_round_trip_unicode() -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now)
    key = _key()
    headers = sign_http_request(
        _request(),
        key=key,
        owner_user_id="طالبة@example.edu",
        channel_id="قناة-١",
        nonce="u" * 24,
        created=now,
    )
    assert headers[OWNER_HEADER].isascii()
    assert headers[CHANNEL_HEADER].isascii()
    signed = replace(request, headers=headers)
    principal = asyncio.run(
        verify_http_request(
            signed,
            settings=_settings(key),
            purpose=ServicePurpose.JOBS,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=True,
            now=now,
        )
    )
    assert principal.owner_user_id == "طالبة@example.edu"
    assert principal.channel_id == "قناة-١"


def test_noncanonical_claim_encoding_is_rejected_without_replay_consumption() -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now)
    # A lowercase percent escape is a distinct wire representation and must not
    # become a second spelling of the same authenticated routing identity.
    changed = replace(request, headers={**request.headers, OWNER_HEADER: "student%2da"})
    replay = RecordingReplayStore()
    with pytest.raises(ServiceAuthError):
        asyncio.run(
            verify_http_request(
                changed,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=replay,
                require_owner_channel=True,
                now=now,
            )
        )
    assert replay.calls == []


def test_keyring_reload_revokes_existing_key_without_restart(tmp_path) -> None:
    import base64
    import json

    keyring = tmp_path / "service-keys.json"
    keyring.write_text(
        json.dumps(
            [{
                "key_id": "bridge-a",
                "purpose": "jobs",
                "site": "raven.localhost",
                "secret": base64.b64encode(b"a" * 32).decode("ascii"),
                "status": "active",
                "not_after": None,
            }]
        ),
        encoding="utf-8",
    )
    keyring.chmod(0o600)
    settings = ServiceAuthSettings.from_keyring_file(
        environment="isolated",
        authority="rag-chat-api:8080",
        keyring_file=keyring,
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )
    assert settings.signing_key(purpose=ServicePurpose.JOBS, site="raven.localhost").key_id == "bridge-a"
    keyring.write_text(
        json.dumps(
            [{
                "key_id": "bridge-a",
                "purpose": "jobs",
                "site": "raven.localhost",
                "secret": base64.b64encode(b"a" * 32).decode("ascii"),
                "status": "revoked",
                "not_after": None,
            }]
        ),
        encoding="utf-8",
    )
    keyring.chmod(0o600)
    with pytest.raises(ServiceAuthError):
        settings.key("bridge-a", purpose=ServicePurpose.JOBS, site="raven.localhost")
    with pytest.raises(ServiceAuthError):
        settings.signing_key(purpose=ServicePurpose.JOBS, site="raven.localhost")


def test_keyring_reload_revokes_when_mtime_is_unchanged(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    import scr.shared.service_auth as service_auth

    monkeypatch.setattr(service_auth, "time", SimpleNamespace(monotonic=lambda: 100.0))
    keyring = _keyring_file(tmp_path)
    settings = ServiceAuthSettings.from_keyring_file(
        environment="isolated", authority="rag-chat-api:8080", keyring_file=keyring,
        replay_redis_url="redis://replay-auth:6379/0", allow_insecure_same_host_http=True,
    )
    original = keyring.stat()
    assert settings.key("bridge-a", purpose=ServicePurpose.JOBS, site="raven.localhost").status == "active"
    _write_keyring(keyring, status="revoked", not_after=None)
    os.utime(keyring, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert keyring.stat().st_mtime_ns == original.st_mtime_ns
    assert keyring.stat().st_size != original.st_size
    with pytest.raises(ServiceAuthError):
        settings.key("bridge-a", purpose=ServicePurpose.JOBS, site="raven.localhost")


def test_keyring_reload_detects_atomic_replacement_with_same_size_and_times(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    import scr.shared.service_auth as service_auth

    monkeypatch.setattr(service_auth, "time", SimpleNamespace(monotonic=lambda: 100.0))
    keyring = _keyring_file(tmp_path)
    settings = ServiceAuthSettings.from_keyring_file(
        environment="isolated", authority="rag-chat-api:8080", keyring_file=keyring,
        replay_redis_url="redis://replay-auth:6379/0", allow_insecure_same_host_http=True,
    )
    original = keyring.stat()
    replacement = tmp_path / "replacement.json"
    replacement.write_text(keyring.read_text().replace('"active"', '"revoked"').replace(', ', ',', 1))
    replacement.chmod(0o600)
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert replacement.stat().st_size == original.st_size
    assert replacement.stat().st_ino != original.st_ino

    # Make ctime equal too: only the inode can expose this replacement.
    original_stat = type(keyring).stat

    class SameCtime:
        def __init__(self, metadata):
            self.metadata = metadata
            self.st_ctime_ns = original.st_ctime_ns

        def __getattr__(self, name):
            return getattr(self.metadata, name)

    def stat_with_same_ctime(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        return SameCtime(result) if path == keyring else result

    monkeypatch.setattr(type(keyring), "stat", stat_with_same_ctime)
    os.replace(replacement, keyring)
    current = keyring.stat()
    assert (current.st_mtime_ns, current.st_ctime_ns, current.st_size, current.st_dev) == (
        original.st_mtime_ns, original.st_ctime_ns, original.st_size, original.st_dev
    )
    with pytest.raises(ServiceAuthError):
        settings.key("bridge-a", purpose=ServicePurpose.JOBS, site="raven.localhost")


def test_incoming_active_signature_survives_retirement_until_deadline_but_never_consumes_denied_nonces(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    """Incoming verification permits a retiring key only through its fixed deadline."""

    # The RFC verifier separately validates a short-lived signature against
    # wall time. Keep that envelope current while controlling only the
    # service-owned key-admission clock.
    signed_at = datetime.now(UTC).replace(microsecond=0)
    deadline = int((signed_at + timedelta(seconds=60)).timestamp())
    active = _key()
    keyring = _keyring_file(tmp_path)
    settings = ServiceAuthSettings.from_keyring_file(
        environment="isolated",
        authority="rag-chat-api:8080",
        keyring_file=keyring,
        replay_redis_url="redis://replay-auth:6379/0",
        allow_insecure_same_host_http=True,
    )

    accepted_while_retiring = _signed_request(key=active, nonce="r" * 24, created=signed_at)
    deadline_key_request = _signed_request(key=active, nonce="d" * 24, created=signed_at)
    expired_key_request = _signed_request(key=active, nonce="e" * 24, created=signed_at)
    revoked_key_request = _signed_request(key=active, nonce="v" * 24, created=signed_at)

    _write_keyring(keyring, status="retiring", not_after=deadline)
    settings._keyring_loaded_at = 0.0
    _set_auth_clock(monkeypatch, signed_at + timedelta(seconds=30))
    accepted_replay = RecordingReplayStore()
    principal = asyncio.run(
        verify_http_request(
            accepted_while_retiring,
            settings=settings,
            purpose=ServicePurpose.JOBS,
            expected_site="raven.localhost",
            replay_store=accepted_replay,
            require_owner_channel=True,
            now=signed_at + timedelta(seconds=30),
        )
    )
    assert principal.key_id == active.key_id
    assert len(accepted_replay.calls) == 1

    for rejected_at, rejected_request in (
        (signed_at + timedelta(seconds=60), deadline_key_request),
        (signed_at + timedelta(seconds=61), expired_key_request),
    ):
        _set_auth_clock(monkeypatch, rejected_at)
        expired_replay = RecordingReplayStore()
        with pytest.raises(ServiceAuthError, match="invalid HTTP message signature|revoked or expired"):
            asyncio.run(
                verify_http_request(
                    rejected_request,
                    settings=settings,
                    purpose=ServicePurpose.JOBS,
                    expected_site="raven.localhost",
                    replay_store=expired_replay,
                    require_owner_channel=True,
                    now=rejected_at,
                )
            )
        assert expired_replay.calls == []

    _write_keyring(keyring, status="revoked", not_after=None)
    settings._keyring_loaded_at = 0.0
    revoked_replay = RecordingReplayStore()
    with pytest.raises(ServiceAuthError, match="invalid HTTP message signature|revoked or expired"):
        asyncio.run(
            verify_http_request(
                revoked_key_request,
                settings=settings,
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=revoked_replay,
                require_owner_channel=True,
                now=signed_at + timedelta(seconds=61),
            )
        )
    assert revoked_replay.calls == []


@pytest.mark.parametrize("claim", ["%00", "%ff", "student%2da", "x" * 1025])
def test_invalid_routing_claim_wire_forms_are_auth_failures(claim: str) -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now)
    # Re-sign the invalid wire header so this exercises claim decoding rather
    # than stopping at the HMAC mismatch.
    headers = dict(request.headers)
    headers[OWNER_HEADER] = claim
    from http_message_signatures import HTTPMessageSigner, algorithms
    from requests import Request as RequestsRequest
    from scr.shared.service_auth import _SingleKeyResolver, REQUIRED_COVERED_COMPONENTS, SIGNATURE_TAG

    prepared = RequestsRequest(
        method=request.method,
        url=request.target_uri,
        headers=headers,
        data=request.body,
    ).prepare()
    HTTPMessageSigner(signature_algorithm=algorithms.HMAC_SHA256, key_resolver=_SingleKeyResolver(_key())).sign(
        prepared,
        key_id="bridge-a",
        created=now,
        expires=now + timedelta(seconds=300),
        nonce="z" * 24,
        tag=SIGNATURE_TAG,
        covered_component_ids=REQUIRED_COVERED_COMPONENTS,
    )
    invalid = replace(request, headers={name: value for name, value in prepared.headers.items()})
    with pytest.raises(ServiceAuthError):
        asyncio.run(
            verify_http_request(
                invalid,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=RecordingReplayStore(),
                require_owner_channel=True,
                now=now,
            )
        )


def test_signature_at_current_clock_boundary_is_accepted() -> None:
    now = datetime.now(UTC)
    request = _signed_request(created=now - timedelta(seconds=300))
    principal = asyncio.run(
        verify_http_request(
            request,
            settings=_settings(_key()),
            purpose=ServicePurpose.JOBS,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=True,
            now=now,
        )
    )
    assert principal.key_id == "bridge-a"


def test_outbound_host_override_binds_effective_receiving_authority_in_isolated_mode() -> None:
    now = datetime.now(UTC)
    key = ServiceKey(
        key_id="api-result-a",
        purpose=ServicePurpose.RESULT_WRITE,
        site="raven.localhost",
        secret=b"r" * 32,
    )
    sender = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="api.internal:8080",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    body = '{"reply":"مرحبا"}'.encode()
    headers = sign_service_request(
        settings=sender,
        purpose=ServicePurpose.RESULT_WRITE,
        site="raven.localhost",
        method="POST",
        transport_url="http://raven-bridge:8000/api/method/raven_chat_bridge.events.deliver_job_result",
        effective_authority="raven.localhost",
        body=body,
        owner_user_id="student-a",
        channel_id="channel-a",
    )
    assert headers["host"] == "raven.localhost"
    receiver = ServiceAuthSettings(
        mode="signed",
        environment="isolated",
        authority="raven.localhost",
        keys=(key,),
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    principal = asyncio.run(
        verify_http_request(
            ServiceAuthRequest(
                method="POST",
                scheme="http",
                authority="raven.localhost",
                path="/api/method/raven_chat_bridge.events.deliver_job_result",
                query="",
                headers=headers,
                body=body,
            ),
            settings=receiver,
            purpose=ServicePurpose.RESULT_WRITE,
            expected_site="raven.localhost",
            replay_store=RecordingReplayStore(),
            require_owner_channel=True,
            now=now,
        )
    )
    assert principal.owner_user_id == "student-a"


def test_outbound_host_override_is_refused_outside_isolated_same_host_mode() -> None:
    key = ServiceKey("api-result-a", ServicePurpose.RESULT_WRITE, "raven.localhost", b"r" * 32)
    settings = ServiceAuthSettings(
        mode="signed",
        environment="production",
        authority="api.internal:443",
        keys=(key,),
        replay_redis_url="rediss://replay:6379/0",
    )
    with pytest.raises(ServiceAuthConfigurationError):
        sign_service_request(
            settings=settings,
            purpose=ServicePurpose.RESULT_WRITE,
            site="raven.localhost",
            method="POST",
            transport_url="https://raven-bridge:8443/api/method/x",
            effective_authority="raven.localhost",
            body=b"{}",
            owner_user_id="student-a",
            channel_id="channel-a",
        )


def _replace_header(headers: dict[str, str], name: str, value: str) -> dict[str, str]:
    replaced = dict(headers)
    actual = next(key for key in replaced if key.lower() == name)
    replaced[actual] = value
    return replaced


@pytest.mark.parametrize(
    "mutator",
    [
        lambda request: replace(request, method="GET"),
        lambda request: replace(request, path="/v1/raven/jobs/cancel-uncertain"),
        lambda request: replace(request, headers=_replace_header(dict(request.headers), PURPOSE_HEADER, "chat-metadata")),
        lambda request: replace(request, headers=_replace_header(dict(request.headers), SITE_HEADER, "other.localhost")),
        lambda request: replace(request, headers=_replace_header(dict(request.headers), CONTENT_DIGEST_HEADER, "sha-256=:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=:")),
        lambda request: replace(
            request,
            headers=_replace_header(
                dict(request.headers),
                "signature-input",
                next(value for key, value in request.headers.items() if key.lower() == "signature-input").replace("hmac-sha256", "rsa-v1_5-sha256"),
            ),
        ),
    ],
)
def test_signed_request_rejects_method_path_scope_digest_or_algorithm_tampering(mutator) -> None:
    """Every routing and integrity component is signed, not merely present."""

    now = datetime.now(UTC)
    changed = mutator(_signed_request(created=now))
    replay = RecordingReplayStore()
    with pytest.raises(ServiceAuthError):
        asyncio.run(
            verify_http_request(
                changed,
                settings=_settings(_key()),
                purpose=ServicePurpose.JOBS,
                expected_site="raven.localhost",
                replay_store=replay,
                require_owner_channel=True,
                now=now,
            )
        )
    assert replay.calls == []


def test_keyring_rejects_symlink_even_with_safe_target(tmp_path):
    from scr.shared.service_auth import _read_keyring_file

    target = _keyring_file(tmp_path)
    link = tmp_path / 'link.json'
    link.symlink_to(target)
    with pytest.raises(ServiceAuthConfigurationError):
        _read_keyring_file(link)
