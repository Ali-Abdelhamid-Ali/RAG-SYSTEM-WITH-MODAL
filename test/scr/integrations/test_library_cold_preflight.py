"""Selected-source authority/emptiness precedes a cold gateway, without paid work."""
import asyncio
from types import SimpleNamespace
import pytest
from test.scr.integrations.test_raven_job_service import _cold_upstream_world,_Readiness,_claims
from scr.DB.schemas.native_library import NativeLibrarySelection
from scr.stores.library.contracts import LibraryAccessDenied,LibraryActor
from scr.stores.library.retrieval_context import NativeLibraryContextAssembler
from scr.DB.schemas.native_library import GENERAL_KNOWLEDGE_FOOTERS


def test_revoked_selection_fails_existing_fence_without_readiness(monkeypatch):
    readiness=_Readiness('starting')
    world=_cold_upstream_world(monkeypatch,failures=0,readiness=readiness)
    handler=world.dispatcher._native_generation_handler
    def denied(**kwargs):raise LibraryAccessDenied('revoked')
    world.context.preflight=denied
    async def cleanup(**kwargs):pass
    handler._purge_native_checkpoint=cleanup
    _claims(world,1)
    assert readiness.require_verified==[]
    assert any(m=='fail_pre_dispatch' and k['failure_kind']=='library_context_unavailable' and k['lease_fence']==1 for m,k in world.calls)
    assert not world.generated and world.context.embeddings==0


def test_eligible_private_or_public_scope_preserves_normal_cold_wait(monkeypatch):
    readiness=_Readiness('starting')
    world=_cold_upstream_world(monkeypatch,failures=0,readiness=readiness)
    _claims(world,1)
    assert readiness.require_verified==[False]
    assert world.context.embeddings==0 and not world.generated
    assert any(m=='reschedule_pre_dispatch' and k['failure_kind']=='model_cold_start' for m,k in world.calls)


def _empty_selection_world(monkeypatch,state):
    readiness=_Readiness(state)
    world=_cold_upstream_world(monkeypatch,failures=0,readiness=readiness)
    handler=world.dispatcher._native_generation_handler
    selection=NativeLibrarySelection.from_canonical_json(world.job.rag_library_selection_json)
    calls=[]
    actor=LibraryActor(world.job.owner_user_id,frozenset(),frozenset(e.course_ref for e in selection.course_entries))
    def authority(**kwargs):calls.append('fresh_actor');return actor
    def empty(**kwargs):calls.append('metadata_empty');return False
    def forbidden(**kwargs):raise AssertionError('no retrieval/query rewrite/embedding')
    handler._library_context_assembler=NativeLibraryContextAssembler(actor_resolver=SimpleNamespace(resolve_native_actor=authority),
        retrieval=SimpleNamespace(has_search_candidates=empty,retrieve=forbidden))
    native=[]
    async def native_call(method,**kwargs):
        if method=='reconcile_native_persisted_answer':return False
        native.append((method,kwargs))
    handler._native_call=native_call
    return readiness,world,calls,native


def test_unpublished_empty_selection_waits_for_a_cold_model_before_its_general_answer(monkeypatch):
    readiness,world,calls,native=_empty_selection_world(monkeypatch,'starting')
    _claims(world,1)
    assert readiness.require_verified==[False] and not world.generated and native==[]
    assert any(m=='reschedule_pre_dispatch' and k['failure_kind']=='model_cold_start' for m,k in world.calls)
    assert calls==['fresh_actor','metadata_empty']  # no retrieval, rewrite or embedding before the wait.


def test_unpublished_empty_selection_is_answered_from_general_knowledge_once_ready(monkeypatch):
    readiness,world,calls,native=_empty_selection_world(monkeypatch,'ready')
    _claims(world,1)
    assert len(world.generated)==1
    assert [m for m,_ in native]==['persist_native_answer_if_fenced']
    persisted=native[0][1]
    assert persisted['lease_fence']==1
    assert persisted['answer_decision'].outcome=='outside_sources'
    assert persisted['answer_decision'].valid_citation_count==0
    # Student-modes plan 2026-11-09: no fixed footer.
    assert not persisted['content'].endswith(GENERAL_KNOWLEDGE_FOOTERS['no_match']['en'])
    assert calls.count('fresh_actor')==2  # observation is rechecked at prepare, never a grant cache.


def test_assembler_rejects_revocation_between_preflight_and_prepare(monkeypatch):
    readiness=_Readiness('ready')
    world=_cold_upstream_world(monkeypatch,failures=0,readiness=readiness)
    handler=world.dispatcher._native_generation_handler
    selection=NativeLibrarySelection.from_canonical_json(world.job.rag_library_selection_json)
    calls=[]
    actor=LibraryActor(world.job.owner_user_id,frozenset(),frozenset(e.course_ref for e in selection.course_entries))
    def authority(**kwargs):
        calls.append(1)
        if len(calls)>1:raise LibraryAccessDenied('revoked after observation')
        return actor
    handler._library_context_assembler=NativeLibraryContextAssembler(actor_resolver=SimpleNamespace(resolve_native_actor=authority),
        retrieval=SimpleNamespace(has_search_candidates=lambda **k:True,retrieve=lambda **k:pytest.fail('no retrieval')))
    async def cleanup(**kwargs):pass
    handler._purge_native_checkpoint=cleanup
    _claims(world,1)
    assert readiness.require_verified==[False] and not world.generated
    assert any(m=='fail_pre_dispatch' for m,k in world.calls)


def test_composed_actor_resolver_bypasses_identity_cache():
    from scr.integrations.raven_job_service import _NativeLibraryActorResolver
    calls=[]
    actor=LibraryActor('a',frozenset(),frozenset({'course/'+'a'*64}))
    def cached(**kwargs):raise AssertionError('cached identity must not authorize worker preflight')
    def fresh(**kwargs):calls.append(kwargs);return actor
    resolver=_NativeLibraryActorResolver(identity_resolver=SimpleNamespace(resolve=cached,resolve_fresh=fresh),expected_site='raven.localhost')
    assert resolver.resolve_native_actor(owner_user_id='a',site='raven.localhost',channel_id='thread',course_ref='course/'+'a'*64)is actor
    assert calls==[{'owner_user_id':'a'}]


@pytest.mark.parametrize('mixed',[False,True])
def test_verified_image_only_and_mixed_keep_cold_path_after_metadata_binding(monkeypatch,mixed):
    # The schema-capable fake upstream is declared explicitly; readiness must
    # still defer image bytes and every generation until cold startup completes.
    monkeypatch.setenv('RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED','true')
    monkeypatch.setenv('RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED','true')
    from hashlib import sha256
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference
    from scr.integrations.vision_context_policy import isolated_medmo_vision_context_policy
    readiness=_Readiness('starting')
    world=_cold_upstream_world(monkeypatch,failures=0,readiness=readiness)
    handler=world.dispatcher._native_generation_handler
    course=NativeLibrarySelection.from_canonical_json(world.job.rag_library_selection_json).course_ref
    image=NativeImageAttachmentReference(attachment_id='own-image',source_message_id=world.job.question_message_id,
        source_revision=world.job.source_revision,server_handle='private-image',media_type='image/png',byte_size=3,sha256=sha256(b'png').hexdigest())
    selection=NativeLibrarySelection.from_values(course_ref=course,chapter_refs=('chapter:a',) if mixed else (),images=(image,))
    world.job.rag_library_selection_json=selection.canonical_json;world.job.rag_library_selection_digest=selection.digest
    actor=LibraryActor(world.job.owner_user_id,frozenset(),frozenset({course}))
    handler._library_context_assembler=NativeLibraryContextAssembler(actor_resolver=SimpleNamespace(resolve_native_actor=lambda **k:actor),
        retrieval=SimpleNamespace(has_search_candidates=lambda **k:False),image_context_policy=isolated_medmo_vision_context_policy())
    metadata=[]
    def resolve(**kwargs):
        assert readiness.require_verified==[]
        metadata.append(kwargs);return image
    handler._image_resolver=SimpleNamespace(resolve_image_reference=resolve,read_verified_image=lambda **k:pytest.fail('no bytes before cold readiness'))
    _claims(world,1)
    assert len(metadata)==1 and metadata[0]['attachment_id']==image.attachment_id
    assert readiness.require_verified==[False] and not world.generated
    assert any(m=='reschedule_pre_dispatch' and k['failure_kind']=='model_cold_start' for m,k in world.calls)


def test_real_prepare_image_only_without_text_keeps_visual_observation_contract():
    from hashlib import sha256
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference
    from scr.integrations.vision_context_policy import isolated_medmo_vision_context_policy
    from scr.stores.library.retrieval_context import AuthorizedLibraryRetrievalService
    from test.scr.stores.library.test_retrieval_context import _Management,_Search
    course='course/'+'a'*64
    image=NativeImageAttachmentReference(attachment_id='image',source_message_id='source',source_revision=1,
        server_handle='private-file',media_type='image/png',byte_size=3,sha256=sha256(b'png').hexdigest())
    selection=NativeLibrarySelection.from_values(course_ref=course,images=(image,))
    actor=LibraryActor('a',frozenset(),frozenset({course}))
    management=_Management([],[]);management.has_search_candidates=lambda **k:False
    assembler=NativeLibraryContextAssembler(actor_resolver=SimpleNamespace(resolve_native_actor=lambda **k:actor),
        retrieval=AuthorizedLibraryRetrievalService(management=management,search=_Search([])),
        image_context_policy=isolated_medmo_vision_context_policy())
    args=dict(owner_user_id='a',site='raven.localhost',channel_id='thread',selection_json=selection.canonical_json,
        selection_digest=selection.digest,selection_version=1)
    assert assembler.preflight(**args)is True
    prepared=assembler.prepare(**args,question='What is visible?',prior_messages=())
    assert prepared.no_context_answer is not None and prepared.general_prompt is None
    assert prepared.prompt is None  # Existing handler supplies image-only visual prompt, never a general answer.
