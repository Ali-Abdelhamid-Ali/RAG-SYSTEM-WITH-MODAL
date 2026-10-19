import asyncio
import base64
from datetime import timedelta

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from contracts.assistant_v2.models import CheckpointRequest, Decision, EncryptedResult, ErrorCode, GenerationProvenance, PromptDependency, Receipt
from contracts.assistant_v2.rules import result_aad, sha256, validate_result_digests
from scr.DB.crud.jobs import bound_job, db_now
from scr.DB.models.assistant_v2 import DerivativeText, Permit, Result
from scr.permits.service import PermitService
from scr.runner.dispatcher import Dispatcher
from test.scr.v2_support import academic, binding, deployment, envelope, event_for, now_ms, pins, request


async def run_world(world, *, deny_stage=None, bad_candidate=False, omit_consume=False, expired_admission=False, provenance=False):
    calls = []
    chunk = b"TEST chunk canary with protected course content"
    candidate = PromptDependency(dependency_id="chunk-a", kind="chunk", digest=sha256(chunk), version=1,
                                 resource=academic(semester_id="semester-other") if bad_candidate else academic())
    with world.sessions.begin() as session:
        session.add(DerivativeText(site="university.test", dependency_id="chunk-a", version=1, resource_json=academic().model_dump(mode="json"),
            digest=sha256(chunk), generation=1, key_id="TEST-text", nonce=b"t" * 12, ciphertext=b"encrypted", state="active",
            created_at=db_now(session), expires_at=db_now(session)+timedelta(days=5)))
    service = PermitService(world.sessions)
    class Retrieval:
        def search(self, *, question, scope):
            calls.append("search")
            assert scope.any_of == [academic()]
            with world.sessions() as session:
                used = session.scalar(select(Permit).where(Permit.stage == "scope"))
                assert used.consumed_at is not None
            return [candidate]
        def rerank(self, *, question, texts):
            calls.append("rerank")
            assert texts == {candidate.dependency_id: chunk}
            return [candidate.dependency_id]
    class Text:
        def read(self, *, permit, manifest, scope):
            calls.append("text")
            if not omit_consume:
                service.consume(permit, binding=manifest.binding, stage="text-rerank", dependency_hash=permit.dependency_hash, now_ms=now_ms())
            return {candidate.dependency_id: chunk}
    class Gateway:
        expired = False
        def generate(self, req):
            if expired_admission and not self.expired:
                self.expired = True
                calls.append("admission-expired")
                from contracts.assistant_v2.rules import ContractRefusal
                raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
            calls.append("gateway")
            service.consume(req.permit, binding=req.manifest.binding, stage="generation", dependency_hash=req.dependency_hash, now_ms=now_ms())
            metadata = GenerationProvenance(gateway_request_id='gateway-http-a', permit_id=req.permit.permit_id,
                model_id=req.manifest.pins.model_id, model_digest=req.manifest.pins.model_digest,
                deployment=req.manifest.deployment, upstream_status=200, execution_id='fc-TEST') if provenance else None
            return world.sealer.seal(result_id=req.request_id, manifest=req.manifest,
                                     plaintext=b"TEST answer canary", now_ms=now_ms(), provenance=metadata)
    dispatcher = Dispatcher(world.sessions, retrieval=Retrieval(), text_store=Text(), gateway=Gateway(), pins=pins(), deployment=deployment())
    world.exchange_direct(request([event_for(envelope())]))
    task = asyncio.create_task(dispatcher.run_once())
    seen = set()
    for _ in range(300):
        if task.done():
            break
        await asyncio.sleep(.01)
        response = world.exchange_direct(request([], purpose="chat-metadata"))
        for event in response.events:
            if isinstance(event, CheckpointRequest) and event.checkpoint_id not in seen:
                seen.add(event.checkpoint_id)
                if event.stage == deny_stage:
                    decision = Decision(checkpoint_id=event.checkpoint_id, binding=event.binding, stage=event.stage,
                        dependency_hash=event.dependency_hash, outcome="deny", code=ErrorCode.NOT_AUTHORIZED)
                    ack = world.exchange_direct(request([event_for(decision, "chat-metadata")], purpose="chat-metadata")).acks[0]
                    assert ack.outcome == "accepted"
                else:
                    world.allow(event)
    await asyncio.wait_for(task, 2)
    return calls


def test_runner_requires_every_gate_and_stores_only_ciphertext(world, caplog):
    assert asyncio.run(run_world(world)) == ["search", "text", "rerank", "gateway"]
    response = world.exchange_direct(request([], purpose="chat-metadata"))
    result = next(e for e in response.events if isinstance(e, EncryptedResult))
    validate_result_digests(result)
    assert AESGCM(world.vault_key).decrypt(base64.b64decode(result.nonce_b64), base64.b64decode(result.ciphertext_b64), result_aad(result)) == b"TEST answer canary"
    with world.sessions() as session:
        row = session.get(Result, (result.binding.site, result.result_id))
        assert b"answer canary" not in row.ciphertext
        assert row.expires_at <= db_now(session) + timedelta(days=5)
        job = bound_job(session, result.binding)
        assert job.answer_content is None
    assert "canary" not in caplog.text


@pytest.mark.parametrize("stage,calls", [("scope", []), ("text-rerank", ["search"]), ("generation", ["search", "text", "rerank"])])
def test_revoke_at_each_checkpoint_stops_next_sensitive_operation(world, stage, calls):
    assert asyncio.run(run_world(world, deny_stage=stage)) == calls
    with world.sessions() as session:
        assert session.scalar(select(Result)) is None


def test_cross_semester_candidate_is_rejected_before_text(world):
    assert asyncio.run(run_world(world, bad_candidate=True)) == ["search"]


def test_unconsumed_text_permit_stops_rerank_and_generation(world):
    assert asyncio.run(run_world(world, omit_consume=True)) == ["search", "text"]


def test_lost_receipt_repeats_same_ciphertext_after_cursor_advance(world):
    asyncio.run(run_world(world))
    first = world.exchange_direct(request([], purpose="chat-metadata"))
    second = world.exchange_direct(request([], purpose="chat-metadata", cursor=first.cursor))
    assert first.events == second.events
    result = next(e for e in second.events if isinstance(e, EncryptedResult))
    receipt = Receipt(event_id=result.event_id, result_id=result.result_id, binding=result.binding,
        dependency_hash=result.dependency_hash, vault_id="vault-a", card_id="card-a", committed_at_ms=now_ms(), outcome="stored")
    event = event_for(receipt, "chat-metadata")
    assert world.exchange_direct(request([event], purpose="chat-metadata")).acks[0].outcome == "accepted"
    assert world.exchange_direct(request([event], purpose="chat-metadata")).acks[0].outcome == "duplicate"
    assert world.exchange_direct(request([], purpose="chat-metadata")).events == []


def test_forged_receipt_cannot_close_someone_elses_job(world):
    asyncio.run(run_world(world))
    result = next(e for e in world.exchange_direct(request([], purpose="chat-metadata")).events if isinstance(e, EncryptedResult))
    forged = Receipt(event_id=result.event_id, result_id=result.result_id, binding=binding(owner_pseudonym="owner-b", channel_id="channel-b"),
        dependency_hash=result.dependency_hash, vault_id="vault-b", card_id="card-b", committed_at_ms=now_ms(), outcome="stored")
    ack = world.exchange_direct(request([event_for(forged, "chat-metadata")], purpose="chat-metadata"), owner="owner-b", channel="channel-b").acks[0]
    assert ack.outcome == "refused" and ack.code == ErrorCode.NOT_AUTHORIZED


def test_changed_template_digest_is_refused_before_job_claim(world):
    from contracts.assistant_v2.rules import ContractRefusal
    with pytest.raises(ContractRefusal) as error:
        Dispatcher(world.sessions, retrieval=None, text_store=None, gateway=None,
                   pins=pins().model_copy(update={"template_digest": "f" * 64}), deployment=deployment())
    assert error.value.code == ErrorCode.DEPLOYMENT_MISMATCH


def test_expired_admission_requests_a_fresh_native_gate_without_reusing_permit(world):
    assert asyncio.run(run_world(world, expired_admission=True)) == ['search', 'text', 'rerank', 'admission-expired', 'gateway']
    with world.sessions() as session:
        permits = session.scalars(select(Permit).where(Permit.stage == 'generation')).all()
        assert len(permits) == 2
        assert sum(p.consumed_at is not None for p in permits) == 1
        assert session.scalar(select(Result)) is not None


def test_generation_start_marker_prevents_any_reissued_stage_permit(world):
    from contracts.assistant_v2.rules import ContractRefusal
    from scr.DB.crud.jobs import ClaimedRagChatJob
    asyncio.run(run_world(world))
    with world.sessions.begin() as session:
        job = bound_job(session, binding())
        job.state = 'processing'
        fence = job.lease_fence
    claim = ClaimedRagChatJob(envelope(), fence)
    service = PermitService(world.sessions)
    with pytest.raises(ContractRefusal) as error:
        service.request(claim, stage='scope', digest='a'*64,
            dependencies=[PromptDependency(dependency_id='question', kind='question', digest='a'*64, version=1)], policy_version='policy-a')
    assert error.value.code == ErrorCode.PERMIT_USED
