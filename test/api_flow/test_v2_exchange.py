"""HTTP admission/poll → gated runner → encrypted result → durable receipt."""
import asyncio

from contracts.assistant_v2.models import EncryptedResult, Receipt
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import event_for, now_ms, request


def test_encrypted_result_pull_and_receipt_over_signed_http(world):
    assert asyncio.run(run_world(world))[-1] == "gateway"
    world.clear_rate()
    response = world.send(request([], purpose="chat-metadata"))
    assert response.status_code == 200
    result = EncryptedResult.model_validate(next(e for e in response.json()["events"] if e["type"] == "result"))
    assert "TEST answer canary" not in response.text
    receipt = Receipt(event_id=result.event_id, result_id=result.result_id, binding=result.binding,
        dependency_hash=result.dependency_hash, vault_id="vault-a", card_id="card-a", committed_at_ms=now_ms(), outcome="stored")
    event = event_for(receipt, "chat-metadata")
    accepted = world.send(request([event], purpose="chat-metadata"))
    assert accepted.json()["acks"][0]["outcome"] == "accepted"
    replay = world.send(request([event], purpose="chat-metadata"))
    assert replay.json()["acks"][0]["outcome"] == "duplicate"
    assert replay.json()["events"] == []
