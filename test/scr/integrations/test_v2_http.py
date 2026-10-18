import asyncio
from dataclasses import replace

import pytest

from contracts.assistant_v2.models import ErrorCode
from contracts.assistant_v2.rules import canonical_json, sha256
from scr.shared.service_auth import ServiceAuthRequest, ServicePurpose, verify_http_request
from test.scr.v2_support import Replay, envelope, event_for, request


def test_exact_v2_response_profile_is_signed_and_binds_poll_bytes(world):
    payload = request([event_for(envelope())])
    response = world.send(payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["poll_nonce"] == payload.poll_nonce
    assert body["request_digest"] == sha256(canonical_json(payload.model_dump(mode="json")))
    facts = ServiceAuthRequest("POST", "https", "rag.test", "/v2/bridge/control", "", dict(response.headers), response.content)
    principal = asyncio.run(verify_http_request(facts, settings=world.response_auth, purpose=ServicePurpose.RESULT_WRITE,
        expected_site="university.test", replay_store=Replay(), require_owner_channel=True))
    assert principal.owner_user_id == "owner-a" and principal.channel_id == "channel-a"


@pytest.mark.parametrize("raw", [b'{"contract":"assistant-v2","contract":"assistant-v2"}', b'{"n":NaN}', b'{"n":1.0}', b'\xff', b'[]'])
def test_malformed_signed_bodies_are_refused_without_echo(world, raw):
    payload = request()
    response = world.send(payload, raw=raw)
    assert response.status_code == 400 and response.json()["code"] == "invalid_contract"
    assert "signature" in response.headers


def test_replay_is_auth_refusal_but_new_nonce_same_event_is_business_duplicate(world):
    payload = request([event_for(envelope())])
    assert world.send(payload).json()["acks"][0]["outcome"] == "accepted"
    assert world.send(payload).status_code == 401
    assert world.send(request(payload.events)).json()["acks"][0]["outcome"] == "duplicate"


@pytest.mark.parametrize("change", [dict(owner="owner-b"), dict(channel="channel-b"), dict(key_purpose="chat-metadata")])
def test_signed_header_and_body_swaps_are_refused_before_acceptance(world, change):
    response = world.send(request([event_for(envelope())]), **change)
    assert response.status_code in {400, 403}


def test_decisions_and_receipts_cannot_be_sent_under_jobs_key(world):
    payload = request()
    raw = canonical_json({**payload.model_dump(mode="json"), "purpose": "chat-metadata"})
    assert world.send(payload, raw=raw).status_code == 403


def test_unsigned_or_compressed_requests_never_reach_json_decoder(world):
    assert world.client.post("/v2/bridge/control", content=b"invalid").status_code in {401, 503}
    response = world.send(request(), headers={"Content-Encoding": "gzip"})
    assert response.status_code == 401


def test_response_only_key_never_authorizes_inbound_control(world):
    assert world.send(request(), key_purpose="result-write").status_code == 401


def test_control_and_file_transport_caps_are_one_mib(world):
    response = world.send(request(), headers={"Content-Length": "1048577"})
    assert response.status_code == 413


def test_cursor_is_owner_channel_and_purpose_scoped(world):
    first = world.exchange_direct(request())
    for owner, channel, purpose in [("owner-b", "channel-a", "jobs"), ("owner-a", "channel-b", "jobs"), ("owner-a", "channel-a", "chat-metadata")]:
        from contracts.assistant_v2.rules import ContractRefusal
        with pytest.raises(ContractRefusal) as caught:
            world.exchange_direct(request(cursor=first.cursor, purpose=purpose), owner=owner, channel=channel)
        assert caught.value.code == ErrorCode.CURSOR_INVALID


def test_site_rate_limit_survives_separate_exchange_instances(world):
    for _ in range(4):
        assert world.send(request()).status_code == 200
    assert world.send(request()).status_code == 429
