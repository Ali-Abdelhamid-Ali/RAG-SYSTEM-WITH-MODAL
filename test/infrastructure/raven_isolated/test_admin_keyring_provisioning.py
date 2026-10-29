"""The ADMIN-purpose keyring: provisioning, fail-closed refusal, and the join.

This is the last wiring step of the identity-retirement audit path.  Everything
else existed: a ``doc_events`` hook that signs with ``ServicePurpose.ADMIN``, a
bridge adapter that routes that purpose to the optional site_config key
``raven_service_auth_admin_keyring_file``, and a mounted, ADMIN-signed
``POST /v1/admin/identity-retirements``.  What did not exist was a key, so the
hook logged ``unsigned`` and posted nothing.

Four things are proved here, and the third and fourth are the reason the file
exists rather than a line being added to an existing one:

1. the key is *generated* with the narrow shape and the 0600/0700 protection
   the rest of this repository insists on, a re-run is idempotent, and a key
   something is already using is never replaced;
2. the bridge **refuses** when the key is absent or malformed instead of
   reaching for another purpose's keyring -- a fallback would let the ordinary
   chat-handoff ``jobs`` key sign an action that deletes rows;
3. no key material reaches stdout, stderr, an exception message or a tracked
   file;
4. the key the provisioner actually writes signs a confirmation the real
   composed API accepts -- and the same request is refused when the ``admin``
   purpose is not in the API's keyring.

No bench, no Redis, no network, no compose stack: the provisioner runs against
``tmp_path``, Frappe is stubbed, the replay store is an in-memory stand-in and
the request is driven through the app at ASGI level.  ``pytest.ini`` also runs
with ``--disable-socket``.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import importlib
import importlib.util
import json
import os
import re
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "infrastructure/raven_isolated/prepare_service_auth_keyrings.py"
BRIDGE_SOURCE = ROOT / "infrastructure/frappe_raven_chat_bridge"

ADMIN_KEYRINGS = ("bridge-admin.json", "api-admin.json")
API_AUTHORITY = "rag-chat-api:8080"
SERVICE_URL = f"http://{API_AUTHORITY}"
SITE = "raven.localhost"
RETIREMENT_PATH = "/v1/admin/identity-retirements"

# Only ever used to prove a value is *absent*; it is a marker, not a key.
_SUBJECT = "qz7subject@qz7host.test"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _provisioner(tmp_path: Path):
    """Load the real script with its two output paths redirected into tmp."""

    spec = importlib.util.spec_from_file_location("isolated_admin_keyrings_test", SOURCE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    tmp_path.mkdir(parents=True, exist_ok=True)
    module.TARGET = tmp_path / ".service-auth"
    module.AUTH_ENV = tmp_path / ".auth.runtime.env"
    return module


def _records(path: Path) -> list[dict]:
    return json.loads(path.read_text(encoding="utf-8"))


def _fingerprints(directory: Path) -> dict[str, str]:
    """Content markers for every generated file.

    A digest, deliberately: comparing two runs must not put key material in a
    variable, an assertion message or a pytest diff.
    """

    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.glob("*.json"))
    }


def _bridge_module(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    admin_keyring: str | None,
    outbound_keyring: str | None = None,
):
    """Import the read-only bridge adapter against a stubbed Frappe.

    ``outbound_keyring`` is handed a *valid* jobs keyring on purpose: the
    refusal below is only meaningful if a usable lower-purpose key was sitting
    right there to be picked up.
    """

    for name in tuple(sys.modules):
        if name == "raven_chat_bridge" or name.startswith("raven_chat_bridge."):
            monkeypatch.delitem(sys.modules, name, raising=False)
    frappe = types.ModuleType("frappe")
    conf = {
        "raven_service_auth_mode": "signed",
        "raven_service_auth_environment": "isolated",
        "raven_service_auth_api_authority": API_AUTHORITY,
        "raven_service_auth_bridge_authority": SITE,
        "raven_service_auth_replay_redis_url": "redis://replay:6379/0",
        "raven_service_auth_allow_insecure_same_host_http": True,
        "raven_service_auth_outbound_keyring_file": outbound_keyring or str(tmp_path / "missing-outbound.json"),
        "raven_service_auth_library_keyring_file": str(tmp_path / "missing-library.json"),
        "raven_service_auth_result_keyring_file": str(tmp_path / "missing-result.json"),
        "raven_service_auth_read_keyring_file": str(tmp_path / "missing-read.json"),
        "raven_service_auth_stream_keyring_file": str(tmp_path / "missing-stream.json"),
    }
    if admin_keyring is not None:
        conf["raven_service_auth_admin_keyring_file"] = admin_keyring
    frappe.conf = conf
    frappe.local = types.SimpleNamespace(site=SITE)
    frappe.ValidationError = ValueError
    frappe.PermissionError = PermissionError
    frappe.enqueue = lambda *_args, **_kwargs: None
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.syspath_prepend(str(BRIDGE_SOURCE))
    events = types.ModuleType("raven_chat_bridge.events")
    events._queue_name = lambda: "ai_chat"
    events._service_url = lambda: SERVICE_URL
    monkeypatch.setitem(sys.modules, "raven_chat_bridge.events", events)
    return importlib.import_module("raven_chat_bridge.service_auth")


class _AcceptingReplayStore:
    """A nonce store that accepts every first use; no Redis, no socket."""

    async def consume(self, *, key: str, ttl_seconds: int) -> bool:
        return True


def _asgi_post(app, path: str, body: bytes, headers: dict[str, str]) -> tuple[int, bytes]:
    """Drive one POST through the composed middleware stack at ASGI level.

    Deliberately not a ``TestClient``: no lifespan is entered, so nothing is
    started and no dependency is contacted.
    """

    sent: list[dict] = []
    delivered = False

    async def receive():
        nonlocal delivered
        if delivered:
            return {"type": "http.request", "body": b"", "more_body": False}
        delivered = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", API_AUTHORITY.encode("ascii"))]
        + [(name.encode("ascii"), value.encode("ascii")) for name, value in headers.items()],
        "server": ("rag-chat-api", 8080),
        "client": ("10.0.0.2", 51234),
    }
    asyncio.run(app(scope, receive, send))
    status = next(message["status"] for message in sent if message["type"] == "http.response.start")
    payload = b"".join(
        message.get("body", b"") for message in sent if message["type"] == "http.response.body"
    )
    return status, payload


def _api_app(keyring: Path, *, session_factory):
    """Put the real composed app into the signed posture a startup leaves.

    The keyring is the file the provisioner wrote -- loaded through the same
    ``from_keyring_file`` the API's own startup uses, not a hand-built key.
    """

    from scr.main import create_app
    from scr.shared.service_auth import ServiceAuthSettings

    app = create_app()
    app.state.raven_chat_settings = types.SimpleNamespace(site=SITE, service_token="s" * 48)
    app.state.raven_chat_session_factory = session_factory
    app.state.raven_analytics_admin_settings = None
    app.state.raven_service_auth_settings = ServiceAuthSettings.from_keyring_file(
        environment="isolated",
        authority=API_AUTHORITY,
        keyring_file=keyring,
        replay_redis_url="redis://replay:6379/0",
        allow_insecure_same_host_http=True,
    )
    app.state.raven_service_auth_replay_store = _AcceptingReplayStore()
    return app


# ---------------------------------------------------------------------------
# 1. the key is generated, protected, narrow, idempotent, and never rotated
# ---------------------------------------------------------------------------


def test_the_admin_keyring_is_generated_narrow_and_owner_only(tmp_path: Path) -> None:
    """One purpose, one 32-byte generated secret, mode 0600 under mode 0700."""

    module = _provisioner(tmp_path)
    assert module.main() == 0
    target = module.TARGET

    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert not target.is_symlink()

    for name in ADMIN_KEYRINGS:
        path = target / name
        metadata = path.lstat()
        # A regular file, not a link, and not readable by group or other.
        assert stat.S_ISREG(metadata.st_mode), name
        assert stat.S_IMODE(metadata.st_mode) == 0o600, name
        records = _records(path)
        assert len(records) == 1, name
        record = records[0]
        assert record["purpose"] == "admin"
        assert record["key_id"] == "isolated-admin-v1"
        assert record["site"] == SITE
        assert record["status"] == "active"
        assert record["not_after"] is None
        # Generated, not hardcoded: 32 bytes of real entropy.
        assert len(base64.b64decode(record["secret"], validate=True)) == 32

    # Least privilege in both directions.  The ADMIN purpose did not widen any
    # existing keyring, and the ADMIN keyring did not acquire another purpose.
    for name in ("bridge-outbound.json", "bridge-library.json", "bridge-result.json",
                 "bridge-read.json", "bridge-stream.json", "gateway-inbound.json"):
        assert "admin" not in {record["purpose"] for record in _records(target / name)}, name
    assert {record["purpose"] for record in _records(target / "bridge-admin.json")} == {"admin"}

    # The API's derived verifier aggregate carries it, or the endpoint could
    # not verify what the bridge signs.
    aggregate = _records(target / "api-runtime.json")
    assert "admin" in {record["purpose"] for record in aggregate}
    assert sum(1 for record in aggregate if record["purpose"] == "admin") == 1

    # The two sides share one symmetric admin key and nothing else does.
    secrets_by_purpose: dict[str, set[str]] = {}
    for path in target.glob("*.json"):
        for record in _records(path):
            secrets_by_purpose.setdefault(record["purpose"], set()).add(record["secret"])
    assert len(secrets_by_purpose["admin"]) == 1
    assert all(len(values) == 1 for values in secrets_by_purpose.values())
    others = {
        next(iter(values)) for purpose, values in secrets_by_purpose.items() if purpose != "admin"
    }
    assert next(iter(secrets_by_purpose["admin"])) not in others


def test_a_rerun_is_idempotent_and_reuses_an_admin_key_already_in_use(tmp_path: Path) -> None:
    """Rotating a key out from under a running bench is an outage, not a fix."""

    module = _provisioner(tmp_path)
    module.main()
    before = _fingerprints(module.TARGET)
    assert set(ADMIN_KEYRINGS) <= set(before)

    module.main()
    assert _fingerprints(module.TARGET) == before

    # The append-only path: a deployment whose keyring directory predates the
    # ADMIN purpose.  Only the two new files and the derived aggregate are
    # missing; the key the bench is already signing jobs with must survive,
    # and the API's half of the admin key must come out equal to the bridge's.
    for name in ("api-admin.json", "api-runtime.json"):
        (module.TARGET / name).unlink()
    module.main()
    after = _fingerprints(module.TARGET)
    assert after["bridge-outbound.json"] == before["bridge-outbound.json"]
    assert after["bridge-library.json"] == before["bridge-library.json"]
    # bridge-admin.json was never removed, so it was never rewritten, and
    # api-admin.json was regenerated from it rather than from fresh entropy.
    assert after["bridge-admin.json"] == before["bridge-admin.json"]
    assert after["api-admin.json"] == before["api-admin.json"]

    bridge_secret = _records(module.TARGET / "bridge-admin.json")[0]["secret"]
    assert _records(module.TARGET / "api-admin.json")[0]["secret"] == bridge_secret


def test_a_conflicting_or_unprotected_admin_keyring_is_refused_not_rotated(tmp_path: Path) -> None:
    """A second, different admin key would silently break every signature."""

    module = _provisioner(tmp_path)
    module.main()
    path = module.TARGET / "api-admin.json"
    records = _records(path)
    records[0]["secret"] = base64.b64encode(b"\x00" * 32).decode("ascii")
    path.write_text(json.dumps(records), encoding="utf-8")
    os.chmod(path, 0o600)
    with pytest.raises(SystemExit) as refusal:
        module.main()
    assert "conflict" in str(refusal.value) or "invalid" in str(refusal.value)

    # A group-readable admin keyring is refused rather than read.
    module = _provisioner(tmp_path / "second")
    module.main()
    os.chmod(module.TARGET / "bridge-admin.json", 0o640)
    with pytest.raises(SystemExit) as refusal:
        module.main()
    assert "invalid" in str(refusal.value)

    # So is a symlink, which would otherwise pass every check ``stat`` can
    # make while the bytes read came from somewhere never inspected.
    module = _provisioner(tmp_path / "third")
    module.main()
    elsewhere = tmp_path / "elsewhere-admin.json"
    elsewhere.write_text((module.TARGET / "bridge-admin.json").read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(elsewhere, 0o600)
    (module.TARGET / "bridge-admin.json").unlink()
    (module.TARGET / "bridge-admin.json").symlink_to(elsewhere)
    with pytest.raises(SystemExit) as refusal:
        module.main()
    assert "invalid" in str(refusal.value)


# ---------------------------------------------------------------------------
# 2. fail-closed: refusal, never a fallback to another purpose's keyring
# ---------------------------------------------------------------------------


def test_the_bridge_refuses_an_admin_signature_rather_than_using_the_jobs_keyring(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The whole reason separate purposes exist.

    A *usable* jobs keyring is configured in every case below, so the refusal
    is a refusal and not a missing-file accident.  Each case is a different
    way of getting the ADMIN keyring wrong.
    """

    module = _provisioner(tmp_path)
    module.main()
    outbound = str(module.TARGET / "bridge-outbound.json")
    body = b'{"state":"retired"}'

    def _attempt(admin_keyring: str | None, *, jobs_still_signs: bool = True):
        adapter = _bridge_module(
            monkeypatch, tmp_path, admin_keyring=admin_keyring, outbound_keyring=outbound
        )
        if jobs_still_signs:
            # The jobs keyring really is loadable, so a fallback would succeed.
            assert adapter.signed_headers(
                method="POST", url=f"{SERVICE_URL}/v1/raven/jobs", purpose=adapter.service_purpose("jobs"),
                site=SITE, owner_user_id="owner", channel_id="channel", body=body,
            )["x-raven-purpose"] == "jobs"
        else:
            # A *malformed* optional value is stricter still: it invalidates the
            # whole configuration, so even jobs stops signing.  That is why
            # bootstrap.sh revokes the opt-in by writing an empty string rather
            # than a placeholder path.
            with pytest.raises(adapter.BridgeServiceAuthError):
                adapter.signed_headers(
                    method="POST", url=f"{SERVICE_URL}/v1/raven/jobs",
                    purpose=adapter.service_purpose("jobs"), site=SITE,
                    owner_user_id="owner", channel_id="channel", body=body,
                )
        with pytest.raises(adapter.BridgeServiceAuthError) as refusal:
            adapter.signed_headers(
                method="POST", url=f"{SERVICE_URL}{RETIREMENT_PATH}",
                purpose=adapter.service_purpose("admin"), site=SITE,
                owner_user_id=None, channel_id=None, body=body,
            )
        return adapter, str(refusal.value)

    # (a) absent: the site_config key is optional, and optional means refused.
    adapter, message = _attempt(None)
    assert adapter._configuration().admin_keyring_file is None
    assert "admin service authentication is not configured" in message

    # (b) present but malformed -- a relative path.  Optional does not mean
    # tolerant: a typo must not silently disable the purpose it was enabling.
    _, message = _attempt("relative/admin.json", jobs_still_signs=False)
    assert "keyring path is invalid" in message

    # (c) present, absolute, and pointing at nothing.
    _, message = _attempt(str(tmp_path / "no-such-admin.json"))
    assert "unavailable" in message

    # (d) present and well-formed, but holding the wrong purpose.  This is the
    # closest thing to a fallback the design permits, and it is still refused.
    wrong = tmp_path / "wrong-purpose-admin.json"
    wrong.write_text((module.TARGET / "bridge-outbound.json").read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(wrong, 0o600)
    _, message = _attempt(str(wrong))
    assert "unavailable" in message

    # (e) an empty string reads as absent, which is what bootstrap.sh writes to
    # revoke a previous opt-in without failing verify_runtime_configuration.
    adapter, message = _attempt("")
    assert adapter._configuration().admin_keyring_file is None
    assert "admin service authentication is not configured" in message


def test_an_unconfigured_admin_keyring_does_not_fail_bench_bootstrap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Optional on purpose: an already-running bench must keep booting.

    ``verify_runtime_configuration`` loads the five required keyrings and only
    then loads the ADMIN one *if it is configured*.  The replay-store probe is
    the last step and needs Redis, so the proof is that the keyring loop got
    past the ADMIN key -- with it absent, and then with it present.
    """

    module = _provisioner(tmp_path)
    module.main()
    target = module.TARGET
    reached: list[str] = []

    for admin_keyring in (None, str(target / "bridge-admin.json")):
        adapter = _bridge_module(
            monkeypatch, tmp_path, admin_keyring=admin_keyring,
            outbound_keyring=str(target / "bridge-outbound.json"),
        )
        for key, name in (
            ("raven_service_auth_library_keyring_file", "bridge-library.json"),
            ("raven_service_auth_result_keyring_file", "bridge-result.json"),
            ("raven_service_auth_read_keyring_file", "bridge-read.json"),
            ("raven_service_auth_stream_keyring_file", "bridge-stream.json"),
        ):
            adapter.frappe.conf[key] = str(target / name)

        async def _probe(_core, _url, _reached=reached, _label=str(admin_keyring)):
            _reached.append(_label)

        monkeypatch.setattr(adapter, "_verify_replay_store", _probe)
        adapter.verify_runtime_configuration()

    assert len(reached) == 2

    # And a present-but-malformed value still fails closed here.
    adapter = _bridge_module(
        monkeypatch, tmp_path, admin_keyring="relative/admin.json",
        outbound_keyring=str(target / "bridge-outbound.json"),
    )
    with pytest.raises(adapter.BridgeServiceAuthError):
        adapter.verify_runtime_configuration()


# ---------------------------------------------------------------------------
# 3. no key material reaches a log line, an error message, or a tracked file
# ---------------------------------------------------------------------------


def test_no_key_material_reaches_output_an_error_message_or_a_tracked_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = _provisioner(tmp_path)
    assert module.main() == 0
    captured = capsys.readouterr()

    secrets_seen = {
        record["secret"]
        for path in module.TARGET.glob("*.json")
        for record in _records(path)
    }
    assert secrets_seen
    cursor_line = (module.AUTH_ENV).read_text(encoding="utf-8")
    cursor_secret = cursor_line.split("=", 1)[1].strip()

    # (a) nothing is printed at all -- not a filename, not a path, not a value.
    assert captured.out == ""
    assert captured.err == ""

    # (b) every refusal message is a fixed string with no interpolation.
    bad = module.TARGET / "bridge-admin.json"
    records = _records(bad)
    records.append(dict(records[0]))
    bad.write_text(json.dumps(records), encoding="utf-8")
    os.chmod(bad, 0o600)
    with pytest.raises(SystemExit) as refusal:
        module.main()
    message = str(refusal.value)
    assert all(secret not in message for secret in secrets_seen)
    assert not re.search(r"[A-Za-z0-9+/]{40,}", message)

    # (c) the bridge's own refusals name the problem, never the material.
    adapter = _bridge_module(monkeypatch, tmp_path, admin_keyring=None)
    with pytest.raises(adapter.BridgeServiceAuthError) as bridge_refusal:
        adapter.signed_headers(
            method="POST", url=f"{SERVICE_URL}{RETIREMENT_PATH}",
            purpose=adapter.service_purpose("admin"), site=SITE,
            owner_user_id=None, channel_id=None, body=b"{}",
        )
    # The whole chain, not just the top frame: a ``raise ... from exc`` carries
    # the underlying message into any traceback an operator will actually read.
    chain: list[str] = []
    error: BaseException | None = bridge_refusal.value
    while error is not None:
        chain.append(str(error))
        error = error.__cause__
    joined = "\n".join(chain)
    assert all(secret not in joined for secret in secrets_seen)
    assert cursor_secret not in joined

    # (d) the provisioner hardcodes nothing: the only source of a secret is
    # ``secrets.token_bytes``/``token_urlsafe``, and no base64-looking literal
    # appears anywhere in it.  A committed key that looks usable is worse than
    # no key, because somebody will use it.
    source = SOURCE.read_text(encoding="utf-8")
    assert "secrets.token_bytes(32)" in source
    assert "secrets.token_urlsafe(" in source
    assert all(secret not in source for secret in secrets_seen)
    assert cursor_secret not in source
    for literal in re.findall(r"""["']([A-Za-z0-9+/=_-]{32,})["']""", source):
        # This exact public environment variable name is metadata, not a key value.
        if literal == "RAVEN_ISOLATED_NATIVE_FEEDBACK_KEY_ID":
            continue
        raise AssertionError(f"the provisioner carries a key-shaped literal of {len(literal)} chars")

    # (e) and what it writes can never be committed.  Both the real output
    # directory and the cursor file are ignored, so this is checked against the
    # repository's own rules rather than restated here.
    for candidate in (
        f"infrastructure/raven_isolated/.service-auth/{name}" for name in ADMIN_KEYRINGS
    ):
        result = subprocess.run(
            ["git", "check-ignore", "-q", candidate], cwd=ROOT, capture_output=True, check=False
        )
        assert result.returncode == 0, candidate
    tracked = subprocess.run(
        ["git", "ls-files", "--", "infrastructure/raven_isolated/.service-auth"],
        cwd=ROOT, capture_output=True, text=True, check=False,
    )
    assert tracked.stdout.strip() == ""


# ---------------------------------------------------------------------------
# 4. the join: the provisioned key signs what the composed API accepts
# ---------------------------------------------------------------------------


def _signed_confirmation(adapter, *, body: bytes) -> dict[str, str]:
    return adapter.signed_headers(
        method="POST",
        url=f"{SERVICE_URL}{RETIREMENT_PATH}",
        purpose=adapter.service_purpose("admin"),
        site=SITE,
        owner_user_id=None,
        channel_id=None,
        body=body,
    )


def test_the_provisioned_admin_key_signs_a_retirement_the_composed_api_accepts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The whole chain, joined by the key the provisioner actually wrote.

    The bridge adapter signs with ``bridge-admin.json``; the real composed app
    verifies with the derived ``api-runtime.json``.  Neither side is handed a
    hand-built key.  The purge itself belongs to ``scr.DB.migration`` and needs
    a database, so it is stubbed -- what is under test is that the signature
    produced by the provisioned key is accepted through the real middleware and
    the real ADMIN route policy.
    """

    from contextlib import nullcontext

    module = _provisioner(tmp_path)
    module.main()
    target = module.TARGET
    adapter = _bridge_module(monkeypatch, tmp_path, admin_keyring=str(target / "bridge-admin.json"))

    body = json.dumps(
        {"user_id": _SUBJECT, "confirmation_reference": "ravenret.20261005T101500Z.0f1e2d3c", "state": "retired"},
        separators=(",", ":"),
    ).encode("utf-8")
    headers = _signed_confirmation(adapter, body=body)
    assert headers["x-raven-purpose"] == "admin"
    # The retired identity is not a routing claim, so it is not a header.
    assert all(_SUBJECT not in value for value in headers.values())

    monkeypatch.setattr(
        "scr.stores.access.identity_retirement.purge_retired_identity",
        lambda _session, _user_id: {"rag_chat_jobs.owner_user_id": 1, "retained.library_documents.owner_user_id": 2},
    )
    app = _api_app(
        target / "api-runtime.json",
        session_factory=lambda: nullcontext(type("_S", (), {"commit": lambda self: None})()),
    )

    status, payload = _asgi_post(
        app, RETIREMENT_PATH, body, {"content-type": "application/json", **headers}
    )

    assert status == 200, payload
    answer = json.loads(payload)
    assert answer["status"] == "applied"
    assert answer["report"]["retained.library_documents.owner_user_id"] == 2
    # The audit record is keyed by the opaque reference; the subject is not
    # echoed into the response.
    assert _SUBJECT.encode("ascii") not in payload


def test_the_same_retirement_is_refused_without_the_provisioned_admin_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Refused on the signature in both directions, and never at the database.

    A 404 would mean the route was never mounted and a 503 would mean auth was
    never configured, so the status is asserted as well as its absence.
    """

    module = _provisioner(tmp_path)
    module.main()
    target = module.TARGET
    adapter = _bridge_module(monkeypatch, tmp_path, admin_keyring=str(target / "bridge-admin.json"))
    body = json.dumps(
        {"user_id": _SUBJECT, "confirmation_reference": "ravenret.20261005T101500Z.0f1e2d3c", "state": "retired"},
        separators=(",", ":"),
    ).encode("utf-8")
    headers = _signed_confirmation(adapter, body=body)

    def _forbidden():  # pragma: no cover - must never run
        raise AssertionError("an unverified caller reached the database")

    # (a) the API's keyring has no ``admin`` purpose -- the pre-ADMIN posture.
    # ``api-inbound.json`` is the jobs/chat-metadata source file, so this is
    # also the proof that the lower-purpose keyring cannot stand in.
    app = _api_app(target / "api-inbound.json", session_factory=_forbidden)
    status, payload = _asgi_post(
        app, RETIREMENT_PATH, body, {"content-type": "application/json", **headers}
    )
    assert status == 401
    assert status not in {404, 503}
    assert _SUBJECT.encode("ascii") not in payload

    # (b) the bridge never produced a signature at all, because its ADMIN
    # keyring is unconfigured.  The bare body is refused by the real app whose
    # keyring *does* carry the admin purpose.
    unsigned = _bridge_module(monkeypatch, tmp_path, admin_keyring=None)
    with pytest.raises(unsigned.BridgeServiceAuthError):
        _signed_confirmation(unsigned, body=body)
    app = _api_app(target / "api-runtime.json", session_factory=_forbidden)
    status, payload = _asgi_post(app, RETIREMENT_PATH, body, {"content-type": "application/json"})
    assert status == 401
    assert _SUBJECT.encode("ascii") not in payload
