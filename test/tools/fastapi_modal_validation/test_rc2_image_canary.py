"""Offline contract tests; never call a provider, Redis, SQL or GPU."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from PIL import Image

from tools.fastapi_modal_validation import rc2_image_canary as canary


def prepared(tmp_path):
    path = tmp_path/'canaries'
    data = canary.prepare(path,'rc2-test')
    return path/'manifest.json', data


def test_prepare_six_actual_formats_sizes_and_unbiased_questions(tmp_path):
    path, data = prepared(tmp_path)
    assert canary.load_manifest(path) == data
    assert len(data['cases']) == 6
    assert data['cases'][0]['sha256'] == 'f0b667160234edb94e5d9012c72c04eb2dd1e852e8cd76467897487be2ac1bc1'
    assert sum(c['selected_irrelevant_pdf'] for c in data['cases']) == 3
    assert len({c['message_id'] for c in data['cases']}) == 6
    assert {c['mime'] for c in data['cases']} == {'image/png','image/jpeg','image/webp'}
    for c in data['cases']:
        raw = (path.parent/c['file']).read_bytes()
        image = Image.open(BytesIO(raw)).convert('RGB')
        assert image.size == (c['width'],c['height'])
        center = image.getpixel((c['width']//2,c['height']//2))
        assert center[0] > 240 and center[1] < 15 and center[2] < 15
        assert all(v > 240 for v in image.getpixel((0,0)))
        assert c['pixel_analysis']['center_rgb'][0] > 240
        assert 0.2 < c['pixel_analysis']['measured_red_fraction'] < 0.3
        assert 'red' not in c['question'] and 'circle' not in c['question'] and 'أحمر' not in c['question']
    with pytest.raises(ValueError):
        canary.prepare(path,'rc2-test')


@pytest.mark.parametrize('change',['bytes','id','mime','question','path','case_count'])
def test_manifest_rejects_changed_input_without_repair(tmp_path,change):
    path, data = prepared(tmp_path)
    c = data['cases'][0]
    if change == 'bytes':
        (path.parent/c['file']).write_bytes(b'changed')
    elif change == 'id': c['message_id'] = 'wrong'
    elif change == 'mime': c['mime'] = 'image/jpeg'
    elif change == 'question': c['question'] = 'A red circle?'
    elif change == 'path': c['file'] = '../outside.png'
    else: data['cases'].pop()
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError): canary.load_manifest(path)


def arguments(path,data,index=0,version=None):
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
    from scr.stores.access.backend_client import ChatMessage
    from scr.integrations.raven_job_service import _structured_answer_response_format
    item = data['cases'][index]
    ref = NativeImageAttachmentReference(**canary.reference(item))
    image = VerifiedNativeImageAttachment(reference=ref,content=(path.parent/item['file']).read_bytes())
    version = version or ('raven-native-image-interpretation-mixed-v3' if item['selected_irrelevant_pdf'] else 'raven-native-image-interpretation-v3')
    return dict(messages=[ChatMessage(role='system',content='Actual system'),ChatMessage(role='user',content=item['question'],image=image)],
        invocation=SimpleNamespace(run_id=uuid4(),logical_request_id=str(uuid4()),prompt_version=version),
        response_format=_structured_answer_response_format(image_only=version == 'raven-native-image-interpretation-v3'))


def test_boundary_records_real_verified_bytes_prompt_and_schema_hash_once(tmp_path):
    path,data = prepared(tmp_path)
    kwargs = arguments(path,data)
    target = path.parent/'evidence'
    item, raw_path = canary.record_actual_dispatch(kwargs,path,target)
    evidence = json.loads((target/(item['case']+'.dispatch.json')).read_bytes())
    assert evidence['actual_image_sha256'] == data['cases'][0]['sha256']
    assert evidence['prompt'][0] == {'role':'system','content':'Actual system'}
    assert evidence['schema_sha256'] == canary.digest(json.dumps(kwargs['response_format'],sort_keys=True).encode())
    assert evidence['wire_data_uri_sha256'] == canary.digest(kwargs['messages'][-1].image.data_uri.encode())
    assert not raw_path.exists()  # provider has not been called by the observer
    with pytest.raises(FileExistsError): canary.record_actual_dispatch(kwargs,path,target)


def test_excluded_irrelevant_pdf_records_no_context_not_mixed_proof(tmp_path):
    path,data = prepared(tmp_path)
    kwargs = arguments(path,data,3,version='raven-native-image-interpretation-v3')
    canary.record_actual_dispatch(kwargs,path,path.parent/'evidence')
    item = data['cases'][3]
    record = json.loads((path.parent/'evidence'/(item['case']+'.dispatch.json')).read_bytes())
    assert record['source_context'] == 'NO_CONTEXT'


@pytest.mark.parametrize('bad',['legacy_schema','wrong_prompt','wrong_scope'])
def test_actual_dispatch_refuses_legacy_schema_or_wrong_binding(tmp_path,bad):
    from scr.integrations.raven_job_service import _structured_answer_response_format
    from scr.integrations.raven_multimodal import NativeImageAttachmentReference, VerifiedNativeImageAttachment
    from scr.stores.access.backend_client import ChatMessage
    path,data = prepared(tmp_path)
    kwargs = arguments(path,data)
    if bad == 'legacy_schema':
        # The legacy v2 envelope, which only the GPU copy still builds.
        from scr.gpu_modal.query_path_inference.http_server import _structured_answer_schema
        kwargs['response_format'] = {'type': 'json_schema', 'json_schema': {
            'name': 'raven_library_answer_v2', 'strict': True,
            'schema': _structured_answer_schema(allow_visual_observation=True)}}
    elif bad == 'wrong_prompt': kwargs['invocation'].prompt_version = 'raven-native-image-observation-v1'
    else:
        image=kwargs['messages'][-1].image
        ref=dict(canary.reference(data['cases'][0]),source_message_id='wrong')
        kwargs['messages'][-1]=ChatMessage(role='user',content='x',image=VerifiedNativeImageAttachment(
            reference=NativeImageAttachmentReference(**ref),content=image.content))
    with pytest.raises(ValueError): canary.record_actual_dispatch(kwargs,path,path.parent/'evidence')
    assert not (path.parent/'evidence').exists()


def bridge(tmp_path,monkeypatch,*,reject=False,foreign=False):
    from fastapi import FastAPI
    import tools.fastapi_modal_validation.bridge_fixture as base
    import tools.fastapi_modal_validation.validate as validation
    import scr.shared.service_auth as auth
    from raven_service_auth.service_auth import RedisReplayStore
    path,data=prepared(tmp_path)
    fixture=dict(site='raven.localhost',owner_user_id='owner',channel='channel',question_message_id='baseline',question='baseline')
    monkeypatch.setenv('RC2_IMAGE_CANARY_MANIFEST',str(path))
    monkeypatch.setenv('VALIDATION_PROJECT','rag-fastapi-modal-20261016')
    monkeypatch.setenv('VALIDATION_EXCLUSIVE_GATEWAY','true')
    monkeypatch.setenv('RAVEN_CHAT_SITE','raven.localhost')
    monkeypatch.setenv('VALIDATION_FIXTURE_PATH',str(tmp_path/'fixture.json'))
    monkeypatch.setenv('VALIDATION_CALLBACK_DB',str(tmp_path/'callbacks.sqlite'))
    monkeypatch.setattr(canary,'fixture_read',lambda p:fixture)
    monkeypatch.setattr(canary,'baseline_app',lambda:FastAPI())
    monkeypatch.setattr(auth.ServiceAuthSettings,'from_environment',classmethod(lambda cls:SimpleNamespace(mode='signed',environment='isolated',replay_redis_url='redis://unreachable')))
    class Replay:
        async def close(self): pass
    monkeypatch.setattr(RedisReplayStore,'from_url',lambda url:Replay())
    calls=[]
    async def verify(request,**kwargs):
        calls.append(kwargs)
        if reject: raise ValueError('bad_signature')
        return SimpleNamespace(owner_user_id='foreign' if foreign else 'owner',channel_id='channel')
    monkeypatch.setattr(canary,'verify_http_request',verify)
    return canary.create_app(),path,data,fixture,calls


def test_signed_fixture_serves_actual_image_and_bound_source(tmp_path,monkeypatch):
    from fastapi.testclient import TestClient
    app,path,data,fixture,calls=bridge(tmp_path,monkeypatch)
    item=data['cases'][4]
    payload=dict(owner_user_id='owner',channel_id='channel',question_message_id=item['message_id'],question_source_revision=0,attachment_id=item['attachment_id'])
    with TestClient(app) as c:
        r=c.post('/api/method/raven_chat_bridge.native_reader.resolve_native_image_reference',json=payload)
        assert r.status_code==200 and r.json()['message']['attachment']==canary.reference(item)
        payload.update({k:v for k,v in canary.reference(item).items() if k in ('server_handle','media_type','byte_size','sha256')})
        r=c.post('/api/method/raven_chat_bridge.native_reader.read_native_image',json=payload)
        import base64
        assert base64.b64decode(r.json()['message']['content_base64'])==(path.parent/item['file']).read_bytes()
        r=c.post('/api/method/raven_chat_bridge.native_reader.resolve_native_source',json=dict(owner_user_id='owner',channel_id='channel',message_id=item['message_id']))
        assert r.json()['message']['content']==item['question']
    assert all(v['require_owner_channel'] and v['require_owner'] for v in calls)


@pytest.mark.parametrize('reject,foreign,status',[(True,False,401),(False,True,403)])
def test_fixture_does_not_bypass_signature_or_owner_scope(tmp_path,monkeypatch,reject,foreign,status):
    from fastapi.testclient import TestClient
    app,path,data,fixture,calls=bridge(tmp_path,monkeypatch,reject=reject,foreign=foreign)
    item=data['cases'][0]
    with TestClient(app) as c:
        r=c.post('/api/method/raven_chat_bridge.native_reader.resolve_native_image_reference',json=dict(
            owner_user_id='owner',channel_id='channel',question_message_id=item['message_id'],question_source_revision=0,attachment_id=item['attachment_id']))
    assert r.status_code==status


def test_cli_has_no_batch_paid_action_and_import_has_no_dispatch():
    assert canary.main(['submit','--case','png-64'])==2
    assert canary.main(['prepare','--directory','relative','--namespace','rc2-test'])==2


def test_pending_or_completed_id_cannot_be_resubmitted_with_a_new_receipt(tmp_path):
    path,data=prepared(tmp_path)
    canary.reserve_submission(path,data,'png-64',tmp_path/'first.json')
    with pytest.raises(ValueError):
        canary.reserve_submission(path,data,'png-512',tmp_path/'second.json')
    canary.save(path.parent/'png-64.delivered.json',dict(job_id=str(uuid4())))
    with pytest.raises(FileExistsError):
        canary.reserve_submission(path,data,'png-64',tmp_path/'renamed.json')
    canary.reserve_submission(path,data,'png-512',tmp_path/'second.json')
    assert (path.parent/'png-512.submit-lock.json').exists()


def test_old_revoked_fixture_is_refused_without_resetting_it(tmp_path,monkeypatch):
    from tools.fastapi_modal_validation.fixture_scenarios import ScenarioState, PHASES
    app,path,data,fixture,calls=bridge(tmp_path,monkeypatch)
    state=ScenarioState(str(tmp_path/'callbacks.sqlite'))
    for revision,phase in enumerate(PHASES[1:]):
        state.advance(revision,phase)
    with pytest.raises(ValueError): canary.create_app()
    assert state.read()['phase']=='revoked'


def test_manifest_detects_false_pixel_metadata(tmp_path):
    path,data=prepared(tmp_path)
    data['cases'][0]['pixel_analysis']['center_rgb']=[0,255,0]
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError): canary.load_manifest(path)


@pytest.mark.parametrize('fail_hybrid',[False,True])
def test_three_retrieval_routes_have_one_reservation_and_stop_on_failure(tmp_path,monkeypatch,fail_hybrid):
    import httpx
    import tools.fastapi_modal_validation.scenario_acceptance as scenario
    import tools.fastapi_modal_validation.gateway_metrics as metrics
    import scr.shared.service_auth as auth
    import scr.stores.embeddings.providers.ModalBGEEmbeddingProvider as dense_module
    import scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider as hybrid_module
    import scr.stores.rerankers.providers.modal_bge_reranker as rerank_module
    path,data=prepared(tmp_path)
    calls=[]
    rows=[[1.0]+[0.0]*1023]*2
    monkeypatch.setattr(canary,'runtime_gate',lambda approved:canary.require(approved))
    monkeypatch.setattr(metrics,'snapshot',lambda:{})
    monkeypatch.setattr(metrics,'delta',lambda before,after:{})
    monkeypatch.setattr(auth.ServiceAuthSettings,'from_environment',classmethod(lambda cls:object()))
    class Client:
        def __init__(self,**kwargs): pass
        def __enter__(self): return self
        def __exit__(self,*args): pass
    monkeypatch.setattr(httpx,'Client',Client)
    def dense(texts):
        calls.append('dense')
        return rows
    def hybrid(texts):
        calls.append('hybrid')
        if fail_hybrid: raise RuntimeError('stop')
        return SimpleNamespace(model_revision='5617a9f61b028005a4858fdac845db406aefb181',
            embeddings=[SimpleNamespace(dense=row,sparse_indices=[1],sparse_values=[1.0]) for row in rows])
    def rerank(question,texts):
        calls.append('rerank')
        return SimpleNamespace(model_revision='953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e',scores=[2.0,1.0])
    monkeypatch.setattr(canary,'ModalBGEEmbeddingProvider',lambda **kw:SimpleNamespace(embed_texts=dense))
    monkeypatch.setattr(canary,'ModalBGEHybridEmbeddingProvider',lambda **kw:SimpleNamespace(embed_texts_with_provenance=hybrid))
    monkeypatch.setattr(canary,'ModalBGEReranker',lambda **kw:SimpleNamespace(score_with_provenance=rerank))
    receipt=tmp_path/'routes.json'
    if fail_hybrid:
        with pytest.raises(RuntimeError): canary.retrieval_routes(receipt,True,path)
        assert calls==['dense','hybrid']
        assert not Path(str(receipt)+'.result.json').exists()
    else:
        canary.retrieval_routes(receipt,True,path)
        assert calls==['dense','hybrid','rerank']
        result=json.loads(Path(str(receipt)+'.result.json').read_bytes())
        assert result['retrieval_routes_observed']==3
        assert 'REQUIRES_NATIVE_IMAGE' in result['chat_proof']
    before=list(calls)
    with pytest.raises(FileExistsError): canary.retrieval_routes(tmp_path/'renamed.json',True,path)
    assert calls==before


@pytest.mark.parametrize('action',['inspect','submit'])
def test_missing_canonical_course_fails_before_any_receipt_or_submission_lock(tmp_path,monkeypatch,action):
    from scr.integrations.library_access import LibraryIdentityDenied
    path,data=prepared(tmp_path)
    monkeypatch.setenv('RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED','true')
    monkeypatch.setenv('RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED','true')
    monkeypatch.setenv('VALIDATION_FIXTURE_PATH','/fixture.json')
    monkeypatch.setattr(canary,'runtime_gate',lambda approved:None)
    fixture=dict(course='synthetic-course',owner_user_id='student',channel='thread')
    monkeypatch.setattr(canary,'fixture_read',lambda path:fixture)
    def denied(fixture):
        raise LibraryIdentityDenied('library course access is unavailable')
    monkeypatch.setattr(canary,'preflight_library_course',denied)
    receipt=tmp_path/'should-not-exist.json'
    with pytest.raises(LibraryIdentityDenied):
        canary.live_step(action,path,'png-64',receipt,True)
    assert not receipt.exists()
    assert not list(path.parent.glob('*submit-lock*'))


@pytest.mark.parametrize('permitted',[False,True])
def test_course_preflight_uses_fresh_production_resolver_and_disposes_engine(tmp_path,monkeypatch,permitted):
    import httpx
    from scr.stores.library.contracts import LibraryActor
    fixture=dict(course='synthetic-course',owner_user_id='student')
    seen=[]
    class Engine:
        def dispose(self): seen.append('disposed')
    engine=Engine()
    monkeypatch.setattr(canary,'engine_owned',lambda:engine)
    monkeypatch.setattr(canary,'sessionmaker',lambda **kwargs:('sessions',kwargs['bind']))
    monkeypatch.setattr(canary.RavenLibraryIdentitySettings,'from_environment',classmethod(lambda cls:object()))
    class Transport:
        def __init__(self,**kwargs): assert kwargs['trust_env'] is False and kwargs['follow_redirects'] is False
        def __enter__(self): return self
        def __exit__(self,*args): seen.append('transport_closed')
    monkeypatch.setattr(httpx,'Client',Transport)
    monkeypatch.setattr(canary,'RavenLibraryIdentityClient',lambda settings,client:('signed-client',client))
    class Resolver:
        def __init__(self,sessions,identity_client):
            assert sessions==('sessions',engine) and identity_client[0]=='signed-client'
        def resolve_fresh(self,*,owner_user_id):
            seen.append(('fresh',owner_user_id))
            return LibraryActor(owner_user_id,frozenset(),frozenset({canary.canonical_lms_course_ref(fixture['course'])}) if permitted else frozenset())
    monkeypatch.setattr(canary,'RavenLibraryIdentityResolver',Resolver)
    if permitted:
        result=canary.preflight_library_course(fixture)
        assert result['canonical_course_permitted'] and result['fresh_signed_identity']
        assert result['model_calls']==result['retrieval_calls']==0
    else:
        with pytest.raises(ValueError): canary.preflight_library_course(fixture)
    assert seen[0]==('fresh','student') and seen[-1]=='disposed' and 'transport_closed' in seen
