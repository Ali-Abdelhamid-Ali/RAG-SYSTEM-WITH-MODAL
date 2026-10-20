"""Real RFC 9421 response verification, entirely in memory without sockets."""
import json
import secrets
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.message import Message

import pytest

from scr.shared.service_auth import ServiceAuthSettings, ServiceKey, ServicePurpose, sign_http_request
from test.tools.acceptance_v2.test_transport import Response, client
from tools.acceptance_v2 import transport
from tools.acceptance_v2.run import FIXTURE, main
from tools.acceptance_v2.transport import Refused


@pytest.fixture
def signed_client(monkeypatch):
    site, owner, channel = "motc.albasarcamp.org", "owner-a", "channel-a"
    request_key = ServiceKey("request-test", ServicePurpose.EVIDENCE, site, secrets.token_bytes(32))
    response_key = ServiceKey("response-test", ServicePurpose.RESULT_WRITE, site, secrets.token_bytes(32))
    def settings(**kwargs):
        key = response_key if kwargs["keyring_file"] == "response-keyring" else request_key
        return ServiceAuthSettings(mode="signed", environment="production", authority=kwargs["authority"],
            keys=(key,), replay_redis_url="redis://unused.invalid/0")
    monkeypatch.setattr(transport.ServiceAuthSettings, "from_keyring_file", settings)
    facts = transport.ServiceAuthRequest("GET", "https", "audit.example.invalid", "/v2/bridge/evidence",
        "source_id=source-a&source_revision=1", {}, b'{"observed":true}')
    config = {"origin": "https://audit.example.invalid", "keyring_file": "request-keyring",
        "response_keyring_file": "response-keyring", "purpose": "evidence", "owner_pseudonym": owner, "channel_id": channel}
    spec = {"target": "api", "method": "GET", "path": facts.path,
        "params": {"source_id": "source-a", "source_revision": 1}}
    def build(*, signed_facts=facts, key=response_key, signed_owner=owner, signed_channel=channel, created=None):
        headers = sign_http_request(signed_facts, key=key, owner_user_id=signed_owner,
            channel_id=signed_channel, nonce=secrets.token_urlsafe(24), created=created)
        return client(Response(facts.body, headers), dict(config))
    return build, spec, {"site": site}, facts, request_key


def test_response_is_verified_before_accepting_evidence_and_replay_is_refused(signed_client):
    build, spec, context, _, _ = signed_client
    instance = build()
    assert instance.send(spec, context).body == {"observed": True}
    with pytest.raises(Refused, match="response_signature_refused"):
        instance.send(spec, context)


@pytest.mark.parametrize("attack", ["body", "unsigned", "request-key", "owner", "channel", "site", "path", "query", "expired"])
def test_forged_response_never_reaches_the_harness(signed_client, attack):
    build, spec, context, facts, request_key = signed_client
    options = {}
    if attack == "request-key":
        options["key"] = request_key
    elif attack in {"owner", "channel"}:
        options["signed_" + attack] = "foreign"
    elif attack in {"path", "query"}:
        options["signed_facts"] = replace(facts, **{attack: "/foreign" if attack == "path" else "source_id=foreign"})
    elif attack == "expired":
        options["created"] = datetime.now(UTC) - timedelta(hours=1)
    instance = build(**options)
    if attack == "body":
        instance.opener.response.raw = b'{"observed":false}'
    elif attack == "unsigned":
        instance.opener.response.headers = {}
    elif attack == "site":
        instance.opener.response.headers["x-raven-site"] = "foreign.invalid"
    with pytest.raises(Refused, match="response_(signature_refused|binding_mismatch)") as error:
        instance.send(spec, context)
    assert "foreign" not in str(error.value)


def test_missing_response_keyring_fails_before_sending_credentials(signed_client):
    build, spec, context, _, _ = signed_client
    instance = build()
    del instance.targets["api"]["response_keyring_file"]
    with pytest.raises(Refused, match="response_keyring_required"):
        instance.send(spec, context)
    assert instance.opener.calls == []


def test_duplicate_response_signature_header_is_refused(signed_client):
    build, spec, context, _, _ = signed_client
    instance = build()
    headers = Message()
    for name, value in instance.opener.response.headers.items():
        headers[name] = value
    headers["Signature"] = headers["Signature"]
    instance.opener.response.headers = headers
    with pytest.raises(Refused, match="duplicate_response_header"):
        instance.send(spec, context)


@pytest.mark.parametrize("role", ["evidence", "modal_audit"])
def test_live_missing_response_keyring_fails_before_any_canary_or_probe(tmp_path, monkeypatch, role):
    plan = json.loads(FIXTURE.read_bytes())["plan"]
    plan["synthetic"] = False
    del plan["targets"][role]["response_keyring_file"]
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan))
    monkeypatch.setattr(transport.Live, "send", lambda *_a: pytest.fail("live request before keyring check"))
    assert main(["--plan", str(plan_file), "--manifest", str(FIXTURE.with_name("manifest.toml")),
        "--output", str(tmp_path / "report")]) == 1
    report = json.loads((tmp_path / "report" / "acceptance-report.json").read_bytes())
    assert report["assertions"][0]["code"] == "configuration_refused"
    assert report["production_accepted"] is False
