"""HTTP admission/poll → gated runner → encrypted result → durable receipt."""
import asyncio
import json

from contracts.assistant_v2.models import EncryptedResult, Receipt
from scr.DB.crud.jobs import bound_job
from test.scr.integrations.test_v2_runner import run_world
from test.scr.v2_support import academic, event_for, now_ms, request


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


def test_result_retry_keeps_persisted_manifest_after_source_selection_changes(world):
    asyncio.run(run_world(world, plaintext=b'TEST answer with no citations'))
    world.clear_rate()
    first = world.send(request([], purpose='chat-metadata')).json()
    original = next(event for event in first['events'] if event['type'] == 'result')
    with world.sessions.begin() as session:
        result = EncryptedResult.model_validate(original)
        job = bound_job(session, result.binding)
        # The old envelope is provenance, never a recipe for rebuilding the
        # evidence on delivery retry. Only the sealed manifest may be replayed.
        envelope = dict(job.envelope_json)
        envelope['scope'] = {**envelope['scope'], 'allowed': [academic(lesson_id='different-lesson').model_dump(mode='json')]}
        job.envelope_json = envelope
    retried = world.send(request([], purpose='chat-metadata', cursor=first['cursor'])).json()
    assert next(event for event in retried['events'] if event['type'] == 'result') == original
    assert {dep['resource']['lesson_id'] for dep in original['manifest']['dependencies'] if dep['resource']} == {academic().lesson_id}
    assert 'TEST answer with no citations' not in json.dumps(retried)
