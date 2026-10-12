"""Contracts for the explicit isolated-library Compose activation overlay."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parents[3]
ACTIVATION = (ROOT / "infrastructure/raven_isolated/library.activate.compose.yml").read_text(encoding="utf-8")
BASE = (ROOT / "infrastructure/raven_isolated/api.compose.yml").read_text(encoding="utf-8")


def test_library_activation_enables_api_worker_and_native_dispatcher_without_new_infrastructure() -> None:
    assert "raven-library-originals-init:" in ACTIVATION
    assert 'user: "0:0"' in ACTIVATION
    assert 'network_mode: "none"' in ACTIVATION
    assert "install -d -o 10001 -g 10001 -m 0700" in ACTIVATION
    assert "condition: service_completed_successfully" in ACTIVATION
    assert 'RAG_LIBRARY_ENABLED: "true"' in ACTIVATION
    assert "RAVEN_LIBRARY_ORIGINAL_ROOT: /var/lib/raven-library/originals" in ACTIVATION
    assert "RAVEN_LIBRARY_QDRANT_URL" in ACTIVATION
    # The profile is server-owned at staging time.  A worker must consume the
    # durable version profile, never infer one from its own environment.
    # Hybrid is the default since the user's decision (ق-غ, 2026-10-11).
    assert "RAVEN_LIBRARY_INGEST_INDEX_PROFILE: ${RAVEN_LIBRARY_INGEST_INDEX_PROFILE:-hybrid-v1}" in ACTIVATION
    assert ACTIVATION.count("RAVEN_LIBRARY_HYBRID_ENABLED: ${RAVEN_LIBRARY_HYBRID_ENABLED:-true}") == 4
    assert "RAVEN_LIBRARY_HYBRID_ENABLED: ${RAVEN_LIBRARY_HYBRID_ENABLED:-false}" not in ACTIVATION
    assert "raven-library-worker:" in ACTIVATION
    assert "rag-chat-native-dispatcher:" in ACTIVATION
    dispatcher = ACTIVATION.split("  rag-chat-native-dispatcher:", 1)[1].split("  raven-library-worker:", 1)[0]
    assert 'RAG_LIBRARY_ENABLED: "true"' in dispatcher
    assert "RAVEN_LIBRARY_QDRANT_URL" in dispatcher
    assert "raven-isolated-api-auth-keys:/run/service-auth:ro" in ACTIVATION
    assert "\n  raven-service-auth-replay:" not in ACTIVATION




def test_library_worker_is_profiled_and_uses_bounded_cold_start_settings() -> None:
    assert 'profiles: ["library"]' in BASE
    assert 'command: ["python", "-m", "scr.integrations.lms_sync_app"]' in BASE
    assert "RAVEN_LIBRARY_EMBEDDING_TIMEOUT_SECONDS" in BASE
    assert "RAVEN_LIBRARY_JOB_LEASE_SECONDS" in BASE
    assert "raven-isolated-library-originals:/var/lib/raven-library/originals" in BASE


# The resolver reads these three.  Only the URL is required; it is validated at
# startup -- exactly the whitelisted bridge method path, over HTTPS or the
# private `raven-bridge` service, with no credentials, query or fragment -- so
# an unset or wrong value is a startup error, not a request-time signature
# failure.  The bridge method itself does not exist yet: until it ships the
# resolver fails closed with 503 and the library path is simply unavailable.
IDENTITY_VARIABLES = (
    "RAVEN_LIBRARY_IDENTITY_URL",
    "RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS",
    "RAVEN_LIBRARY_IDENTITY_TIMEOUT_SECONDS",
)


def _service_block(document: str, name: str) -> str:
    """The one service's own text, bounded by the next top-level service key."""

    after = document.split(f"\n  {name}:\n", 1)[1]
    following = [
        index
        for index in (
            after.find(f"\n  {candidate}:\n")
            for candidate in (
                "raven-isolated-api",
                "raven-isolated-gateway",
                "raven-isolated-migrate",
                "raven-library-originals-init",
                "raven-library-qdrant-init",
                "raven-library-worker",
                "rag-chat-native-dispatcher",
            )
        )
        if index != -1
    ]
    stop = min([*following, after.find("\nnetworks:"), after.find("\nvolumes:")] or [-1])
    return after if stop <= 0 else after[:stop]


def test_every_service_that_resolves_library_identity_is_configured_for_it() -> None:
    """The API, the worker and the dispatcher each get all three variables."""

    for document, service in (
        (ACTIVATION, "raven-isolated-api"),
        (ACTIVATION, "raven-library-worker"),
        # The native dispatcher composes the same resolver through
        # ``compose_native_library_context``, which builds the identity client
        # from the environment eagerly.  Without the URL it would fail at
        # startup as soon as the library gate is on.
        (ACTIVATION, "rag-chat-native-dispatcher"),
        (BASE, "raven-library-worker"),
    ):
        block = _service_block(document, service)
        for name in IDENTITY_VARIABLES:
            assert f"{name}:" in block, (service, name)


def test_the_configured_identity_url_passes_the_startup_validator() -> None:
    """The default compose value is accepted by the real validation rule."""

    import re

    from scr.integrations.library_access import LIBRARY_IDENTITY_METHOD_PATH, _identity_url

    rendered = {
        re.sub(r"^\$\{[A-Z_]+:-(.*)\}$", r"\1", value.strip())
        for value in re.findall(r"RAVEN_LIBRARY_IDENTITY_URL:(.*)", ACTIVATION + BASE)
    }
    assert rendered
    for value in rendered:
        # No credentials, no query, no fragment, and the service-internal name.
        assert _identity_url(value) == value
        assert value.endswith(LIBRARY_IDENTITY_METHOD_PATH)
        assert "@" not in value and "?" not in value and "#" not in value
        assert value.startswith("http://raven-bridge:")


def test_qdrant_is_provisioned_by_a_one_shot_step_before_every_consumer_starts() -> None:
    """Boot order is deterministic: no consumer can race the payload indexes.

    The first-question run (2026-10-11) found the API refusing library work
    because only the worker created the indexes.  The init step runs the
    worker module's provisioning entry and exits; the API, dispatcher and
    worker each wait for it to complete successfully.
    """

    import yaml

    from scr.stores.library.worker import PROVISION_QDRANT_ARGUMENT

    services = yaml.safe_load(ACTIVATION)["services"]
    init = services["raven-library-qdrant-init"]
    assert init["command"] == ["python", "-m", "scr.stores.library.worker", PROVISION_QDRANT_ARGUMENT]
    assert init["profiles"] == ["library"]
    assert init["restart"] == "no"
    assert set(init["environment"]) == {"RAVEN_LIBRARY_QDRANT_URL", "RAVEN_LIBRARY_HYBRID_ENABLED"}
    # It is given no database, keyring, gateway or ledger material.
    assert "volumes" not in init and "env_file" not in init
    for consumer in ("raven-isolated-api", "rag-chat-native-dispatcher", "raven-library-worker"):
        assert services[consumer]["depends_on"]["raven-library-qdrant-init"] == {
            "condition": "service_completed_successfully"
        }, consumer
