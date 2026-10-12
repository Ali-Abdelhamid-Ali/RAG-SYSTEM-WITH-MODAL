"""Fixtures for the API flow harness (``test/api_flow`` only).

api-flow-marker: p15-conftest-v1

Deliberately *not* here: an autouse paid-call ledger.  A test that needs a
throwaway allocation asks ``start_api(..., ledger=True)``, which writes one
with ``approved_test_envelope`` under that test's ``tmp_path``.  Since M4.12
(2026-10-12) the ledger is opt-in: ``ledger=False`` configures none, so paid
calls reach the fake gateway unmetered.  Tests that prove the fail-closed
behaviour of a configured ledger start the API with ``ledger="expired"``.

The one autouse fixture is the network guard: every test in this directory
runs with real-socket ``httpx`` transports answered by in-process fakes or
refused, and with Redis and Qdrant replaced behind their client factories.
"""
from __future__ import annotations

import contextlib
import ipaddress
import socket

import pytest

from . import _harness

_ALLOWED_RESOLUTION = frozenset({"127.0.0.1", "localhost", "::1", "rag-nonrag-mariadb"})

# The synthetic world's own names.  The library's submit-time SSRF check
# (``safe_web.validate_public_url``) *resolves* a web URL's host and refuses
# anything that is not ``is_global``, so ``*.api-flow.test`` must resolve to a
# globally routable address -- documentation ranges such as 192.0.2.0/24 are
# not global and would be refused exactly like a private address.  This is
# RESOLUTION ONLY: the connect guard below refuses every socket to it, and
# pytest-socket refuses it again behind that.
SYNTHETIC_DOMAIN = ".api-flow.test"
PUBLIC_TEST_ADDRESS = "93.184.215.14"
# Names that deliberately resolve to non-public addresses, so the harness can
# pin that the SSRF check refuses a *name* that points inward, not only a
# literal.
PRIVATE_TEST_NAMES = {
    "intranet.api-flow.test": "10.20.30.40",
    "metadata.api-flow.test": "169.254.169.254",
    "loopback.api-flow.test": "127.0.0.1",
}
assert ipaddress.ip_address(PUBLIC_TEST_ADDRESS).is_global


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def api_flow_world(monkeypatch, request):
    """Install the network guard and the in-process external services."""

    _harness.CURRENT_TEST[0] = request.node.nodeid
    _harness.DownstreamProbe.entered.clear()
    world = _harness.build_world(monkeypatch)
    try:
        yield world
    finally:
        _harness.CURRENT_TEST[0] = None


@pytest.fixture
def db(migrated_native_schema):
    """The migrated disposable MariaDB engine (marks the test non_rag_mariadb)."""

    return migrated_native_schema


@pytest.fixture
def start_api(monkeypatch, tmp_path, api_flow_world, request):
    """Start ``scr.main.create_app()`` under a named runtime profile.

    ``start(label, ledger=True, workers=False, stream=True)`` returns an
    ``ApiSession``.  The DNS guard is installed at call time, after any
    database fixture re-enabled loopback sockets, and removed first at
    teardown so pytest-socket's own block is what remains afterwards.
    """

    stack = contextlib.ExitStack()
    saved_getaddrinfo = socket.getaddrinfo
    saved_connect = socket.socket.connect
    saved_create_connection = socket.create_connection
    guards_installed = False
    refused: list[str] = []
    refused_connections: list[str] = []

    def synthetic_answer(address: str, port, type_=0, proto=0):
        family = socket.AF_INET6 if ":" in address else socket.AF_INET
        sockaddr = (address, int(port or 0), 0, 0) if family == socket.AF_INET6 else (address, int(port or 0))
        return [(family, type_ or socket.SOCK_STREAM, proto or socket.IPPROTO_TCP, "", sockaddr)]

    def guarded_getaddrinfo(host, port=None, family=0, type=0, proto=0, flags=0):
        name = host.decode() if isinstance(host, bytes) else host
        if name is None or str(name).lower() in _ALLOWED_RESOLUTION:
            return saved_getaddrinfo(host, port, family, type, proto, flags)
        lowered = str(name).lower().rstrip(".")
        try:
            # An IP literal resolves to itself without any lookup.
            return synthetic_answer(str(ipaddress.ip_address(lowered.strip("[]"))), port, type, proto)
        except ValueError:
            pass
        if lowered in PRIVATE_TEST_NAMES:
            return synthetic_answer(PRIVATE_TEST_NAMES[lowered], port, type, proto)
        if lowered.endswith(SYNTHETIC_DOMAIN):
            return synthetic_answer(PUBLIC_TEST_ADDRESS, port, type, proto)
        refused.append(str(name))
        raise socket.gaierror(socket.EAI_NONAME, "api_flow DNS guard refused a lookup")

    def _target_is_synthetic(address) -> bool:
        host = address[0] if isinstance(address, tuple) and address else None
        return host == PUBLIC_TEST_ADDRESS or (host in PRIVATE_TEST_NAMES.values() and host != "127.0.0.1")

    def guarded_connect(self, address, *args, **kwargs):
        if _target_is_synthetic(address):
            refused_connections.append(str(address[0]))
            raise ConnectionRefusedError("api_flow connect guard: synthetic addresses are resolution-only")
        return saved_connect(self, address, *args, **kwargs)

    def guarded_create_connection(address, *args, **kwargs):
        if _target_is_synthetic(address):
            refused_connections.append(str(address[0]))
            raise ConnectionRefusedError("api_flow connect guard: synthetic addresses are resolution-only")
        return saved_create_connection(address, *args, **kwargs)

    def start(
        label: str,
        *,
        ledger: bool | str = True,
        workers: bool = False,
        stream: bool = True,
        seed: bool = True,
        env: dict[str, str] | None = None,
    ):
        nonlocal saved_getaddrinfo, saved_connect, saved_create_connection, guards_installed
        if not guards_installed:
            # Install once per test, however many runtimes it starts: a second
            # capture would record the guard itself as the "original" and
            # make it delegate to itself.  Each restore binds the exact object
            # and class it replaced, so teardown cannot leak a guard into the
            # next test.
            guards_installed = True
            socket_class = socket.socket
            saved_getaddrinfo = socket.getaddrinfo
            saved_connect = socket_class.connect  # resolved, possibly inherited: what a call reached
            own_connect = socket_class.__dict__.get("connect")  # what the class itself defined
            saved_create_connection = socket.create_connection
            socket.getaddrinfo = guarded_getaddrinfo
            socket_class.connect = guarded_connect
            socket.create_connection = guarded_create_connection

            def restore(socket_class=socket_class, getaddrinfo=saved_getaddrinfo, connect=own_connect,
                        create_connection=saved_create_connection) -> None:
                socket.getaddrinfo = getaddrinfo
                socket.create_connection = create_connection
                if connect is None:
                    del socket_class.connect  # it was inherited; inherit it again
                else:
                    socket_class.connect = connect

            stack.callback(restore)
        runtime = _harness.RUNTIMES[label]
        ledger_path = None
        if ledger not in (True, False, "expired"):
            raise ValueError("ledger must be True, False or 'expired'")
        if ledger:
            from datetime import datetime, timedelta, timezone

            from test.scr.test_model_cost_ledger import approved_test_envelope

            window = {}
            if ledger == "expired":
                now = datetime.now(timezone.utc)
                window = {"starts_at": (now - timedelta(hours=2)).isoformat(),
                          "expires_at": (now - timedelta(minutes=1)).isoformat()}
            ledger_path = approved_test_envelope(
                tmp_path / "paid-call-ledger",
                limits={"answer": 40, "auxiliary": 40, "embedding": 200, "rerank": 80},
                rates={"answer": 1, "auxiliary": 1, "embedding": 1, "rerank": 1},
                **window,
            )
        api = stack.enter_context(
            _harness.running_api(
                monkeypatch, runtime=runtime, world=api_flow_world, tmp_path=tmp_path,
                stream=stream, ledger_path=ledger_path, env_overrides=env,
            )
        )
        api.dns_refused = refused
        api.refused_connections = refused_connections
        api.has_database = "migrated_native_schema" in request.fixturenames
        _harness.populate_raven(api_flow_world.bridge)
        if seed and runtime.library and api.has_database:
            _harness.seed_catalog(api.app.state.raven_chat_session_factory)
        if workers:
            api.start_workers()
        return api

    try:
        yield start
    finally:
        stack.close()
