import asyncio
import base64
import json
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from contracts.assistant_v2.models import AcademicTuple, Binding, CheckpointRequest, Decision, EncryptedResult, ErrorCode, GenerationProvenance, PromptDependency, Receipt, ScopeSnapshot, StagePermit
from contracts.assistant_v2.rules import canonical_json, result_aad, sha256, validate_result_digests
from scr.DB.crud.jobs import RagChatJobRepository, bound_job, db_now, millis
from scr.DB.models.assistant_v2 import Dependency, DerivativeText, Permit, Result
from scr.permits.service import PermitService
from scr.runner.dispatcher import Dispatcher
from scr.shared.assistant_v2 import stage_hash
from test.scr.v2_support import academic, binding, deployment, envelope, event_for, now_ms, pins, request


async def run_world(world, *, deny_stage=None, bad_candidate=False, omit_consume=False, expired_admission=False, provenance=False, runner_pins=None,
                    job_envelope=None, plaintext=b"TEST answer canary", missing_evidence=None, generation_requests=None, rerank_empty=False,
                    extra_candidate=False, selected_ids=None):
    calls = []
    chunk = b"TEST chunk canary with protected course content"
    candidate = PromptDependency(dependency_id="chunk-a", kind="chunk", digest=sha256(chunk), version=1,
                                 resource=academic(semester_id="semester-other") if bad_candidate else academic())
    with world.sessions.begin() as session:
        session.add(DerivativeText(site="university.test", dependency_id="chunk-a", version=1, resource_json=academic().model_dump(mode="json"),
            digest=sha256(chunk), generation=1, key_id="TEST-text", nonce=b"t" * 12, ciphertext=b"encrypted", state="active",
            created_at=db_now(session), expires_at=db_now(session)+timedelta(days=5)))
        if extra_candidate:
            session.add(DerivativeText(site="university.test", dependency_id="chunk-b", version=1, resource_json=academic().model_dump(mode="json"),
                digest=sha256(chunk), generation=1, key_id="TEST-text", nonce=b"u" * 12, ciphertext=b"encrypted", state="active",
                created_at=db_now(session), expires_at=db_now(session)+timedelta(days=5)))
    candidates = [candidate, candidate.model_copy(update={'dependency_id': 'chunk-b'})] if extra_candidate else [candidate]
    service = PermitService(world.sessions)
    class Retrieval:
        def search(self, *, question, scope):
            calls.append("search")
            assert scope.any_of == [academic()]
            with world.sessions() as session:
                used = session.scalar(select(Permit).where(Permit.stage == "scope"))
                assert used.consumed_at is not None
            return candidates
        def rerank(self, *, question, texts):
            calls.append("rerank")
            assert texts == {c.dependency_id: chunk for c in candidates}
            return [] if rerank_empty else selected_ids if selected_ids is not None else [candidate.dependency_id]
    class Text:
        def read(self, *, permit, manifest, scope):
            calls.append("text")
            if not omit_consume:
                service.consume(permit, binding=manifest.binding, stage="text-rerank", dependency_hash=permit.dependency_hash, now_ms=now_ms())
            return {c.dependency_id: chunk for c in candidates}
    class Gateway:
        expired = False
        def generate(self, req):
            with world.sessions() as session:
                current = bound_job(session, req.manifest.binding)
                assert req.deadline_ms <= millis(min(current.lease_expires_at, current.deadline_at, current.expires_at))
            if generation_requests is not None:
                generation_requests.append(req)
            if expired_admission and not self.expired:
                self.expired = True
                calls.append("admission-expired")
                from contracts.assistant_v2.rules import ContractRefusal
                raise ContractRefusal(ErrorCode.PERMIT_EXPIRED)
            calls.append("gateway")
            service.consume(req.permit, binding=req.manifest.binding, stage="generation", dependency_hash=req.dependency_hash, now_ms=now_ms())
            if missing_evidence:
                with world.sessions.begin() as session:
                    job = bound_job(session, req.manifest.binding)
                    if missing_evidence == 'manifest':
                        job.rag_library_selection_json = None
                    elif missing_evidence == 'dependencies':
                        for dependency in session.scalars(select(Dependency)).all():
                            session.delete(dependency)
                    elif missing_evidence == 'prompt_evidence':
                        job.ack_json = {**job.ack_json, 'prompt_evidence': None}
                    else:
                        raise AssertionError('unknown test evidence failure')
            metadata = GenerationProvenance(gateway_request_id='gateway-http-a', permit_id=req.permit.permit_id,
                model_id=req.manifest.pins.model_id, model_digest=req.manifest.pins.model_digest,
                deployment=req.manifest.deployment, upstream_status=200, execution_id='fc-TEST') if provenance else None
            return world.sealer.seal(result_id=req.request_id, manifest=req.manifest,
                                     plaintext=plaintext, now_ms=now_ms(), provenance=metadata)
    dispatcher = Dispatcher(world.sessions, retrieval=Retrieval(), text_store=Text(), gateway=Gateway(), pins=runner_pins or pins(), deployment=deployment())
    world.exchange_direct(request([event_for(job_envelope or envelope())]))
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
                    # Reproduce the native hash check rather than echoing the
                    # runner's digest as an unconditional grant.
                    if event.stage in {'scope', 'text-rerank'}:
                        assert event.dependency_hash == stage_hash(event.binding, event.stage, envelope().scope.policy_version, event.dependencies)
                    world.allow(event)
    await asyncio.wait_for(task, 2)
    return calls


def test_commissioning2_exact_scope_hashes_reproduce_native_policy_identity(world, monkeypatch):
    evidence = json.loads((Path(__file__).parent / 'fixtures/scope_hash_commissioning2.json').read_text())
    resource = AcademicTuple.model_validate(evidence['resource'])
    b = Binding.model_validate(evidence['binding'])
    deps = [PromptDependency(dependency_id=resource.resource_id, kind='chunk',
        digest=sha256(canonical_json(resource.model_dump(mode='json'))), version=resource.resource_version, resource=resource)]
    assert stage_hash(b, 'scope', evidence['backend_policy_version'], deps) == evidence['backend_hash']
    assert stage_hash(b, 'scope', evidence['native_policy_version'], deps) == evidence['native_hash']
    assert evidence['native_hash'] == '2f635054e735bc43edc8d2b7328c391ffc4528e6bf1a73fad1c430e1239237c2'
    assert evidence['backend_hash'] == '3883be17d086bff573b76966078bfe23f7ea70b2f72ea7e9e1e09c27ea4cf3db'
    job = envelope(binding=b, course_id=resource.course_id, scope=ScopeSnapshot(contract='lms-access-v1',
        policy_version=evidence['native_policy_version'], checked_at_ms=now_ms(), allowed=[resource]))
    with world.sessions.begin() as session:
        RagChatJobRepository(session).accept(job)
    searches = []
    class Retrieval:
        def search(self, *, question, scope):
            searches.append(scope)
            return []  # Stop after proving the scope grant enabled retrieval.
    dispatcher = Dispatcher(world.sessions, retrieval=Retrieval(), text_store=None, gateway=None,
        pins=pins().model_copy(update={'policy_version': evidence['backend_policy_version']}), deployment=deployment())
    original = dispatcher.permits.request
    def native_checkpoint(claim, **kwargs):
        cp = original(claim, **kwargs)
        assert kwargs['policy_version'] == evidence['native_policy_version']
        assert cp.dependency_hash == stage_hash(b, 'scope', evidence['native_policy_version'], cp.dependencies) == evidence['native_hash']
        issued = now_ms()
        permit = StagePermit(contract='assistant-v2', permit_id='commissioning-scope', checkpoint_id=cp.checkpoint_id,
            binding=b, stage='scope', dependency_hash=cp.dependency_hash, policy_version='1', consumer='runner',
            issued_at_ms=issued, start_before_ms=issued + 1000)
        with world.sessions.begin() as session:
            PermitService.decide(session, Decision(checkpoint_id=cp.checkpoint_id, binding=b, stage='scope',
                dependency_hash=cp.dependency_hash, outcome='allow', permit=permit))
        return cp
    monkeypatch.setattr(dispatcher.permits, 'request', native_checkpoint)
    assert asyncio.run(dispatcher.run_once())
    assert len(searches) == 1 and searches[0].any_of == [resource]


@pytest.mark.parametrize('configured_version', ['generation-disabled', '1', 'policy-a'])
def test_generation_configuration_cannot_change_native_hash_or_manifest_policy(world, configured_version):
    configured = pins().model_copy(update={'policy_version': configured_version})
    assert asyncio.run(run_world(world, runner_pins=configured)) == ['search', 'text', 'rerank', 'gateway']
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    assert result.manifest.pins.policy_version == envelope().scope.policy_version
    assert configured.policy_version == configured_version  # no process-global pin mutation


def test_runner_requires_every_gate_and_stores_only_ciphertext(world, caplog):
    assert asyncio.run(run_world(world)) == ["search", "text", "rerank", "gateway"]
    response = world.exchange_direct(request([], purpose="chat-metadata"))
    result = next(e for e in response.events if isinstance(e, EncryptedResult))
    validate_result_digests(result)
    assert decrypted_answer(world, result)['answer'] == 'TEST answer canary'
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


def test_no_citation_answer_still_persists_every_prompt_dependency(world):
    answer = b'TEST answer with no source identifiers or citations'
    requests = []
    asyncio.run(run_world(world, plaintext=answer, generation_requests=requests))
    result = next(event for event in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(event, EncryptedResult))
    sealed = decrypted_answer(world, result)
    assert sealed['answer'] == answer.decode()
    assert sealed['citations'] == [{'label': 'S1', 'dependency_id': 'chunk-a', 'attribution': 'evidence-derived'}]
    assert len(requests) == 1  # Missing markers never re-issue generation.
    assert result.manifest == requests[0].manifest
    assert {dep.dependency_id for dep in result.manifest.dependencies} == {'source-a', 'chunk-a'}
    with world.sessions() as session:
        saved = session.scalars(select(Dependency).order_by(Dependency.ordinal)).all()
        assert [(dep.dependency_id, dep.digest, dep.dependency_version) for dep in saved] == [
            (dep.dependency_id, dep.digest, dep.version) for dep in result.manifest.dependencies]
        assert saved[1].lesson_id == academic().lesson_id
        job = bound_job(session, result.binding)
        assert json.loads(job.rag_library_selection_json) == result.manifest.model_dump(mode='json')


def test_admission_retry_preserves_exact_persisted_dependencies(world):
    requests = []
    asyncio.run(run_world(world, expired_admission=True, generation_requests=requests))
    assert len(requests) == 2
    first, retried = requests
    assert first.permit.permit_id != retried.permit.permit_id
    assert first.manifest == retried.manifest and first.dependency_hash == retried.dependency_hash
    with world.sessions() as session:
        job = bound_job(session, retried.manifest.binding)
        assert json.loads(job.rag_library_selection_json) == retried.manifest.model_dump(mode='json')
        assert session.scalars(select(Dependency)).all()


@pytest.mark.parametrize('evidence', ['manifest', 'dependencies', 'prompt_evidence'])
def test_legacy_absence_of_dependency_evidence_never_becomes_empty_provenance(world, evidence):
    assert asyncio.run(run_world(world, missing_evidence=evidence)) == ['search', 'text', 'rerank', 'gateway']
    with world.sessions() as session:
        assert session.scalar(select(Result)) is None
        job = bound_job(session, binding())
        assert job.failure_kind == ErrorCode.DEPENDENCY_MISMATCH.value
        assert job.state == 'uncertain'
    assert not any(isinstance(event, EncryptedResult) for event in world.exchange_direct(request([], purpose='chat-metadata')).events)


def decrypted_answer(world, result):
    clear = AESGCM(world.vault_key).decrypt(base64.b64decode(result.nonce_b64), base64.b64decode(result.ciphertext_b64), result_aad(result))
    prefix, body = clear.split(b'\n', 1)
    assert prefix == b'assistant-answer-v1'
    return json.loads(body)


@pytest.mark.parametrize('marker', ['[S1]', '(S1)', 'S1:', '«S1»'])
def test_model_marker_formats_map_only_to_prompt_authorized_source(world, marker):
    requests = []
    asyncio.run(run_world(world, plaintext=('TEST answer ' + marker + ' [S99]').encode(), generation_requests=requests))
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    assert decrypted_answer(world, result)['citations'] == [{'label': 'S1', 'dependency_id': 'chunk-a', 'attribution': 'model-asserted'}]
    assert len(requests) == 1


@pytest.mark.parametrize('selection', [['chunk-b'], ['chunk-b', 'chunk-a']])
def test_evidence_fallback_uses_only_sent_subset_in_reranked_order(world, selection):
    from scr.runner.prompt import CITATION_INSTRUCTION, TEMPLATE
    requests = []
    asyncio.run(run_world(world, extra_candidate=True, selected_ids=selection, generation_requests=requests))
    req = requests[0]
    assert '[S1]' in CITATION_INSTRUCTION
    prompt = json.loads(req.prompt[len(TEMPLATE + CITATION_INSTRUCTION):])
    assert [(s['label'], s['id']) for s in prompt['sources']] == [(f'S{rank}', key) for rank, key in enumerate(selection, 1)]
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    sealed = decrypted_answer(world, result)
    assert sealed['evidence'] == selection
    assert [c['dependency_id'] for c in sealed['citations']] == selection
    assert all(c['attribution'] == 'evidence-derived' for c in sealed['citations'])
    # Retain every text/rerank dependency even if it was excluded from the prompt.
    assert {d.dependency_id for d in result.manifest.dependencies} == {'source-a', 'chunk-a', 'chunk-b'}


def test_commission43_shape_without_model_markers_meets_grounded_citation_requirement():
    from contracts.assistant_v2.models import PromptManifest
    from scr.exchange.results import grounded_payload
    fixture = json.loads((Path(__file__).parent / 'fixtures/grounded_commission43.json').read_text())
    manifest = PromptManifest.model_validate(fixture['manifest'])
    ids = [d.dependency_id for d in manifest.dependencies if d.kind == 'chunk']
    # Synthetic answer only: the commissioning evidence contains no question,
    # prompt, chunk or answer text. Match the checked-in harness student_a_view
    # content predicate as well as commissioning's >=1 authorized citation gate.
    context = {'nonce': 'TEST nonce', 'course_id': 'TEST course', 'chapter_id': 'TEST chapter', 'lesson_id': 'TEST lesson'}
    answer = ' '.join(context.values())
    clear = grounded_payload(manifest, answer, {'prompt_digest': manifest.assembled_prompt_digest, 'source_ids': ids})
    viewed = {'vault_id': 'TEST vault', 'status': 'ready', **json.loads(clear.split(b'\n', 1)[1])}
    text = viewed['answer']
    assert viewed['vault_id'] == 'TEST vault' and viewed['status'] == 'ready'
    assert isinstance(text, str) and context['nonce'] in text and all(context[k] in text for k in ('course_id', 'chapter_id', 'lesson_id'))
    assert len(viewed['citations']) >= fixture['observed']['required_citations_minimum']
    assert viewed['citations'][0] == {'label': 'S1', 'dependency_id': ids[0], 'attribution': 'evidence-derived'}
    assert fixture['observed']['actual_citations'] == 0 and fixture['observed']['second_question_sent'] is False


@pytest.mark.parametrize('evidence', [None, {}, {'source_ids': []}, {'source_ids': ['chunk-a', 'chunk-a']},
    {'source_ids': ['not-authorized']}, {'source_ids': ['source-a']}, {'source_ids': [1]},
    {'source_ids': ['chunk-a'], 'prompt_digest': 'f' * 64}])
def test_ambiguous_or_unbound_prompt_evidence_refuses_citation_sealing(evidence):
    from types import SimpleNamespace

    from contracts.assistant_v2.rules import ContractRefusal
    from scr.exchange.results import grounded_payload
    manifest = SimpleNamespace(assembled_prompt_digest='a' * 64, dependencies=[SimpleNamespace(
        dependency_id='chunk-a', kind='chunk', resource=academic())])
    with pytest.raises(ContractRefusal) as exc:
        grounded_payload(manifest, 'TEST answer [S1]', evidence)
    assert exc.value.code == ErrorCode.DEPENDENCY_MISMATCH


@pytest.mark.parametrize('marker', ['[S10]', '[S99]', 'AS1:', '[S01]', 'S1', '[S0]'])
def test_unknown_or_undelimited_markers_cannot_claim_model_attribution(world, marker):
    asyncio.run(run_world(world, plaintext=('TEST ' + marker).encode()))
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    assert decrypted_answer(world, result)['citations'] == [{'label': 'S1', 'dependency_id': 'chunk-a', 'attribution': 'evidence-derived'}]
