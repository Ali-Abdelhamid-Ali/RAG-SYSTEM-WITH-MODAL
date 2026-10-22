"""SQL-backed general branches, fail-closed errors and actual dispatch status."""
import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from contracts.assistant_v2.models import GENERAL_TEMPLATE_DIGEST, GENERAL_TEMPLATE_VERSION, CheckpointRequest, CourseQuestionScope, EncryptedResult, ErrorCode, JobStatus
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256, validate_result_digests
from scr.DB.crud.jobs import bound_job, db_now
from scr.DB.models.assistant_v2 import Dependency, Permit, Result, TupleCatalogRow
from scr.DB.models.rag_library import RagLibraryJob
from scr.permits.service import PermitService
from scr.runner.dispatcher import Dispatcher
from test.scr.v2_support import academic, deployment, envelope, event_for, now_ms, pins, request


def indexed(world, state='complete'):
    resource = academic().model_dump(mode='json')
    with world.sessions.begin() as session:
        session.add(TupleCatalogRow(site=academic().site, tuple_tag=sha256(canonical_json(resource)), resource_json=resource,
            generation=1, catalog_version=1, state='active'))
        session.add(RagLibraryJob(id=uuid4(), job_key='TEST-catalog', kind='v2-catalog', state=state,
            v2_site=academic().site, v2_resource_id=academic().resource_id, v2_catalog_version=1, v2_generation=1,
            v2_catalog_json={'resource': resource}, v2_expires_at=db_now(session)+timedelta(days=1)))


async def general_world(world, *, empty_course=False, search_error=None, result_value=(), enabled=True,
                        deny_stage=None, gateway_error=None, retrieval=None):
    calls, checkpoints, statuses = [], [], []
    policy = 'general-v1' if enabled else None
    job = envelope(general_answer_policy=policy, status_protocol='question-card-v1')
    if empty_course:
        job = envelope(general_answer_policy=policy, status_protocol='question-card-v1',
            scope=CourseQuestionScope(contract='course-question-v1', course_id='course-a', policy_version='policy-a',
                                      checked_at_ms=now_ms(), catalog_complete=True))
    class Retrieval:
        def search(self, **kwargs):
            calls.append('search')
            if search_error: raise search_error
            return list(result_value) if result_value is not None else None
        def rerank(self, **kwargs):
            pytest.fail('general reranked text')
    class Text:
        def read(self, **kwargs): pytest.fail('general read text')
    service = PermitService(world.sessions)
    class Gateway:
        def generate(self, invocation):
            calls.append('gateway')
            assert invocation.manifest.answer_mode == 'general'
            assert (invocation.manifest.pins.template_version, invocation.manifest.pins.template_digest) == (GENERAL_TEMPLATE_VERSION, GENERAL_TEMPLATE_DIGEST)
            assert len(invocation.manifest.dependencies) == 1
            assert '"sources"' not in invocation.prompt and '"history"' not in invocation.prompt
            if gateway_error: raise gateway_error
            service.consume(invocation.permit, binding=job.binding, stage='generation', dependency_hash=invocation.dependency_hash)
            response = world.exchange_direct(request([], purpose='chat-metadata'))
            statuses.extend(e for e in response.events if isinstance(e, JobStatus))
            assert any(e.status == 'generating' for e in statuses)
            return world.sealer.seal(result_id=invocation.request_id, manifest=invocation.manifest,
                                     plaintext=b'TEST general answer', now_ms=now_ms())
    configured = pins()
    dispatcher = Dispatcher(world.sessions, retrieval=retrieval or Retrieval(), text_store=Text(), gateway=Gateway(), pins=configured, deployment=deployment())
    world.exchange_direct(request([event_for(job)]))
    task = asyncio.create_task(dispatcher.run_once())
    seen = set()
    for _ in range(300):
        if task.done(): break
        await asyncio.sleep(.005)
        response = world.exchange_direct(request([], purpose='chat-metadata'))
        statuses.extend(e for e in response.events if isinstance(e, JobStatus))
        for cp in response.events:
            if not isinstance(cp, CheckpointRequest) or cp.checkpoint_id in seen: continue
            seen.add(cp.checkpoint_id); checkpoints.append(cp)
            if cp.stage == deny_stage:
                from contracts.assistant_v2.models import Decision
                with world.sessions.begin() as session:
                    PermitService.decide(session, Decision(checkpoint_id=cp.checkpoint_id, binding=cp.binding,
                        stage=cp.stage, dependency_hash=cp.dependency_hash, outcome='deny', code='not_authorized'))
            else:
                if cp.stage == 'generation':
                    assert cp.manifest is not None
                    assert not any(e.status == 'generating' for e in statuses)
                world.allow(cp)
    await asyncio.wait_for(task, 2)
    return calls, checkpoints, statuses


@pytest.mark.parametrize('empty_course', [False, True])
def test_general_has_only_question_dependency_skips_text_and_rerank_and_seals_result(world, empty_course):
    if not empty_course: indexed(world)
    calls, checkpoints, statuses = asyncio.run(general_world(world, empty_course=empty_course))
    assert calls == (['gateway'] if empty_course else ['search', 'gateway'])
    assert [cp.stage for cp in checkpoints] == ['scope', 'generation']
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    assert result.manifest.no_evidence_reason == ('course_no_resources' if empty_course else 'search_no_evidence')
    validate_result_digests(result)
    assert all(e.status != 'ready' for e in statuses)
    with world.sessions() as session:
        deps = session.scalars(select(Dependency)).all()
        assert len(deps) == 1 and deps[0].kind == 'question' and deps[0].resource_id is None
        assert [p.stage for p in session.scalars(select(Permit)).all()] == ['scope', 'generation']


@pytest.mark.parametrize('state', [None, 'staging', 'pending', 'extracting', 'indexing', 'failed', 'cancelled'])
def test_missing_or_unready_index_is_never_no_evidence(world, state):
    if state: indexed(world, state)
    calls, _, _ = asyncio.run(general_world(world))
    assert calls == ['search']
    with world.sessions() as session:
        assert session.scalar(select(Result)) is None
        assert bound_job(session, envelope().binding).failure_kind == 'catalog_stale'


@pytest.mark.parametrize('error', [TimeoutError(), RuntimeError('TEST private service error'), ContractRefusal(ErrorCode.NOT_AUTHORIZED),
                                    ContractRefusal(ErrorCode.TOMBSTONED), ContractRefusal(ErrorCode.UNAVAILABLE)])
def test_retrieval_errors_and_denial_are_not_general(world, error):
    indexed(world)
    calls, _, _ = asyncio.run(general_world(world, search_error=error))
    assert calls == ['search']
    with world.sessions() as session: assert session.scalar(select(Result)) is None


def test_none_search_is_ambiguous_and_legacy_empty_search_stays_refused(world):
    calls, _, _ = asyncio.run(general_world(world, result_value=None))
    assert calls == ['search']
    with world.sessions() as session: assert session.scalar(select(Result)) is None


def test_general_disabled_negotiation_keeps_legacy_refusal(world):
    indexed(world)
    assert asyncio.run(general_world(world, enabled=False))[0] == ['search']
    with world.sessions() as session: assert session.scalar(select(Result)) is None


@pytest.mark.parametrize('stage', ['scope', 'generation'])
def test_general_revoke_at_fresh_checkpoint_prevents_next_operation(world, stage):
    indexed(world)
    calls, _, _ = asyncio.run(general_world(world, deny_stage=stage))
    assert calls == ([] if stage == 'scope' else ['search'])
    with world.sessions() as session: assert session.scalar(select(Result)) is None


def test_gateway_failure_does_not_retry_or_fallback(world):
    indexed(world)
    calls, _, _ = asyncio.run(general_world(world, gateway_error=RuntimeError('TEST upstream unavailable')))
    assert calls == ['search', 'gateway']
    with world.sessions() as session: assert session.scalar(select(Result)) is None


def test_general_capability_still_selects_grounded_when_authorized_evidence_exists(world):
    from test.scr.integrations.test_v2_runner import run_world
    configured = pins().model_copy(update={'template_version': GENERAL_TEMPLATE_VERSION, 'template_digest': GENERAL_TEMPLATE_DIGEST})
    job = envelope(general_answer_policy='general-v1', status_protocol='question-card-v1')
    calls = asyncio.run(run_world(world, runner_pins=configured, job_envelope=job))
    assert calls == ['search', 'text', 'rerank', 'gateway']
    result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
    assert result.manifest.answer_mode == 'grounded' and result.manifest.no_evidence_reason is None
    assert result.manifest.decision_policy_version == 'general-v1' and result.manifest.course_id == job.course_id
    validate_result_digests(result)


def test_unrelated_question_on_nonempty_qdrant_index_is_general_before_text_access(world):
    from types import SimpleNamespace

    from contracts.assistant_v2.models import TupleFilter
    from scr.stores.library.qdrant_boundary import IndexPoint
    from scr.stores.library.retrieval_v2 import RunnerRetrieval
    from scr.stores.library.tuple_schema import chunk_id, chunk_payload
    from test.scr.stores.library.v2_support import SCHEMA, VECTOR, index

    indexed(world)
    boundary, client = index()
    scope = TupleFilter(site=academic().site, owner_pseudonym=envelope().binding.owner_pseudonym, any_of=[academic()])
    point = IndexPoint(id=chunk_id(academic(), 0), dense=VECTOR, payload=chunk_payload(academic(), chunk_index=0, chunk_digest='a' * 64))
    boundary.upsert_readback(collection=SCHEMA.collection('academic'), scope=scope, points=[point])
    embeddings = SimpleNamespace(embed_texts=lambda *_args, **_kwargs: [tuple(-v for v in VECTOR)])
    retrieval = RunnerRetrieval(boundary=boundary, embeddings=embeddings, reranker=None)
    try:
        # There IS an exact-scope nearest neighbor, but cosine=-1. It must not
        # authorize a text read or force a grounded template/dependency.
        assert len(boundary.search(collection=SCHEMA.collection('academic'), scope=scope, dense=VECTOR)) == 1
        calls, checkpoints, _ = asyncio.run(general_world(world, retrieval=retrieval))
        assert calls == ['gateway']
        assert [cp.stage for cp in checkpoints] == ['scope', 'generation']
        result = next(e for e in world.exchange_direct(request([], purpose='chat-metadata')).events if isinstance(e, EncryptedResult))
        assert result.manifest.answer_mode == 'general' and result.manifest.no_evidence_reason == 'search_no_evidence'
        assert [dep.kind for dep in result.manifest.dependencies] == ['question']
        validate_result_digests(result)
    finally:
        client.close()


@pytest.mark.parametrize('enabled', [True, False])
def test_no_relevant_reranked_evidence_selects_general_only_when_negotiated(world, enabled):
    from test.scr.integrations.test_v2_runner import run_world

    indexed(world)
    job = envelope(general_answer_policy='general-v1' if enabled else None)
    calls = asyncio.run(run_world(world, job_envelope=job, rerank_empty=True))
    assert calls == ['search', 'text', 'rerank'] + (['gateway'] if enabled else [])
    with world.sessions() as session:
        result = session.scalar(select(Result))
        if enabled:
            assert result.manifest_json['answer_mode'] == 'general'
            assert [dep['kind'] for dep in result.manifest_json['dependencies']] == ['question']
        else:
            assert result is None
