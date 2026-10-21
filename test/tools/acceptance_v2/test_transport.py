"""HTTP behavior is tested with byte responses; sockets remain disabled."""
import json
from http.client import IncompleteRead
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from tools.acceptance_v2 import transport
from tools.acceptance_v2.transport import Live, Refused


class Response:
    def __init__(self, raw=b'{"status":"ready"}', headers=None):
        self.raw, self.headers, self.status = raw, headers or {}, 200
        self.read_limit = None

    def read(self, limit):
        self.read_limit = limit
        return self.raw[:limit]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


class Opener:
    def __init__(self, response):
        self.response, self.calls = response, []

    def open(self, request, *, timeout):
        self.calls.append((request, timeout))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def client(response, config=None):
    instance = Live({"api": config or {"origin": "https://api.example.invalid"}})
    instance.opener = Opener(response)
    return instance


def test_ready_probe_has_no_auth_no_body_and_bounded_read():
    response = Response()
    instance = client(response)
    assert instance.send({"target": "api", "method": "GET", "path": "/v1/health/ready"}, {}).body == {"status": "ready"}
    request, timeout = instance.opener.calls[0]
    assert timeout == 20 and request.data is None
    assert not request.has_header("Authorization")
    assert response.read_limit == transport.MAX_BYTES + 1


@pytest.mark.parametrize("origin", ["http://api.example.invalid", "https://user:password@api.example.invalid", "https://api.example.invalid/path", "https://api.example.invalid?x=y"])
def test_bad_origins_are_rejected_before_http(origin):
    instance = client(Response(), {"origin": origin})
    with pytest.raises(Refused, match="invalid_https_origin"):
        instance.send({"target": "api", "method": "GET", "path": "/readyz"}, {})
    assert not instance.opener.calls


@pytest.mark.parametrize("path", ["//foreign.invalid", "/../x", "/readyz?secret=anything", "/readyz#fragment"])
def test_bad_paths_are_rejected(path):
    instance = client(Response())
    with pytest.raises(Refused):
        instance.send({"target": "api", "method": "GET", "path": path}, {})
    assert not instance.opener.calls


def test_audit_cannot_bypass_hmac_by_using_health_target_name():
    instance = client(Response())
    with pytest.raises(Refused, match="evidence_hmac_required"):
        instance.send({"target": "api", "method": "GET", "path": "/v2/acceptance/chain"}, {})


def test_services_are_always_read_only():
    instance = client(Response())
    with pytest.raises(Refused, match="service_mutation_refused"):
        instance.send({"target": "api", "method": "POST", "path": "/v2/acceptance/failure"}, {})


@pytest.mark.parametrize(("response", "message"), [
    (Response(b"private remote error body"), "invalid_response_json"),
    (Response(b"[]"), "invalid_response_shape"),
    (Response(b'{"status":"failed","status":"ready"}'), "invalid_response_json"),
    (Response(headers={"Content-Encoding": "gzip"}), "compressed_response_refused"),
    (Response(b"x" * (transport.MAX_BYTES + 1)), "response_too_large"),
    (URLError("private remote error"), "transport_unavailable"),
    (IncompleteRead(b"private remote partial response", 100), "transport_unavailable"),
])
def test_remote_details_are_not_exposed(response, message):
    instance = client(response)
    with pytest.raises(Refused, match=message) as raised:
        instance.send({"target": "api", "method": "GET", "path": "/readyz"}, {})
    assert "private" not in str(raised.value)


def test_http_error_body_is_never_retained():
    instance = client(HTTPError("https://secret.invalid", 503, "private remote message", {}, None))
    reply = instance.send({"target": "api", "method": "GET", "path": "/readyz"}, {})
    assert reply.status == 503 and reply.body == {}


def test_hmac_uses_exact_get_target_and_new_nonce(monkeypatch):
    captured = []
    monkeypatch.setattr(transport.ServiceAuthSettings, "from_keyring_file", lambda **_kwargs: SimpleNamespace(signing_key=lambda **_kw: object()))
    def sign(facts, **kwargs):
        captured.append((facts, kwargs))
        return {"Signature": "ephemeral-test-signature"}
    monkeypatch.setattr(transport, "sign_http_request", sign)
    async def verify(*_args, **_kwargs):
        return SimpleNamespace(owner_user_id="audit-owner", channel_id="audit-channel")
    monkeypatch.setattr(transport, "verify_http_request", verify)
    instance = client(Response(json.dumps({"schema": "evidence"}).encode()), {"origin": "https://audit.example.invalid",
        "keyring_file": "/run/secrets/audit.json", "response_keyring_file": "/run/secrets/responses.json",
        "purpose": "evidence", "owner_pseudonym": "audit-owner", "channel_id": "audit-channel"})
    spec = {"target": "api", "method": "GET", "path": "/v2/acceptance/chain", "params": {"source_id": "a&b"}}
    for _ in range(2):
        instance.send(spec, {"site": "motc.albasarcamp.org"})
    facts, kwargs = captured[0]
    assert facts.method == "GET" and facts.body == b"" and facts.query == "source_id=a%26b"
    assert instance.opener.calls[0][0].full_url == "https://audit.example.invalid/v2/acceptance/chain?source_id=a%26b"
    assert kwargs["nonce"] != captured[1][1]["nonce"]
    assert kwargs["owner_user_id"] == "audit-owner" and kwargs["channel_id"] == "audit-channel"


def test_evidence_signs_reviewed_source_owner_and_channel_with_dedicated_purpose(monkeypatch):
    captured = []
    monkeypatch.setattr(transport.ServiceAuthSettings, 'from_keyring_file', lambda **_kwargs: SimpleNamespace(signing_key=lambda **_kw: object()))
    monkeypatch.setattr(transport, 'sign_http_request', lambda facts, **kwargs: captured.append(kwargs) or {})
    async def verify(*_args, **_kwargs):
        return SimpleNamespace(owner_user_id="owner-a", channel_id="channel-a")
    monkeypatch.setattr(transport, "verify_http_request", verify)
    instance = client(Response(b'{}'), {'origin': 'https://audit.example.invalid',
        'keyring_file': '/run/secrets/audit.json', 'response_keyring_file': '/run/secrets/responses.json',
        'purpose': 'evidence', 'owner_pseudonym': 'generic', 'channel_id': 'generic'})
    instance.send({'target': 'api', 'method': 'GET', 'path': '/v2/bridge/evidence',
        'claims': {'owner_pseudonym': '${native_owner}', 'channel_id': '${native_channel}'}},
        {'site': 'motc.albasarcamp.org', 'native_owner': 'owner-a', 'native_channel': 'channel-a'})
    assert captured[0]['owner_user_id'] == 'owner-a' and captured[0]['channel_id'] == 'channel-a'


@pytest.mark.parametrize('purpose', ['jobs', 'chat-metadata', 'library-admin'])
def test_acceptance_observers_refuse_legacy_other_purpose_credentials_before_sending(monkeypatch, purpose):
    monkeypatch.setattr(transport.ServiceAuthSettings, 'from_keyring_file', lambda **_kw: SimpleNamespace())
    instance = client(Response(b'{}'), {'origin': 'https://audit.example.invalid', 'keyring_file': '/request',
        'response_keyring_file': '/response', 'purpose': purpose, 'owner_pseudonym': 'owner-a', 'channel_id': 'channel-a'})
    with pytest.raises(Refused, match='dedicated_evidence_purpose_required'):
        instance.send({'target': 'api', 'method': 'GET', 'path': '/v2/acceptance/native_delete'}, {'site': 'university.invalid'})
    assert not instance.opener.calls
