"""Actual signed multipart wire bytes and public schemas with HTTP doubles only."""
import asyncio
from email.parser import BytesParser
from email.policy import default
import hashlib
import json
from uuid import uuid4
import httpx
import pytest
from tools.fastapi_modal_validation import private_upload_probe as p,validate as v
from tools.fastapi_modal_validation.scenario_profiles import SECOND_OWNER
from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose,ServiceAuthRequest,verify_http_request


def test_actual_multipart_signature_content_and_valid_second_student(tmp_path,monkeypatch):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-private');f=v.fixture_read(bundle/'fixture.json')
    auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8000',keys=tuple(ServiceKey('synthetic-'+purpose.value,purpose,'raven.localhost',b'j'*32) for purpose in (ServicePurpose.LIBRARY,ServicePurpose.NATIVE_READ)),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
    monkeypatch.setattr(ServiceAuthSettings,'from_environment',lambda:auth)
    class Replay:
        async def consume(self,**kw):return True
    proofs=[]
    def handler(request):
        purpose=ServicePurpose.NATIVE_READ if request.url.host=='bridge-fixture' else ServicePurpose.LIBRARY
        # Verify actual bytes under the real auth module before interpreting multipart.
        settings=ServiceAuthSettings(mode='signed',environment='isolated',authority='raven.localhost' if purpose is ServicePurpose.NATIVE_READ else 'api:8000',keys=auth.keys,replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
        principal=asyncio.run(verify_http_request(ServiceAuthRequest(request.method,request.url.scheme,'raven.localhost' if purpose is ServicePurpose.NATIVE_READ else 'api:8000',request.url.path,request.url.query.decode(),dict(request.headers),request.content),settings=settings,purpose=purpose,expected_site=f['site'],replay_store=Replay(),require_owner_channel=False,require_owner=True,allow_owner_without_channel=True))
        if request.url.path.endswith('library_identity'):
            assert principal.owner_user_id==SECOND_OWNER
            return httpx.Response(200,json={'message':{'owner_user_id':SECOND_OWNER,'enabled':True,'has_student_record':True,'roles':['Student'],'lms_course_ids':[f['course']]}})
        if request.method=='GET':
            assert principal.owner_user_id==SECOND_OWNER
            return httpx.Response(200,json={'items':[],'next_cursor':None,'total':None})
        assert principal.owner_user_id==f['owner_user_id'] and request.url.path=='/v1/data/documents'
        message=BytesParser(policy=default).parsebytes(('Content-Type: '+request.headers['content-type']+'\r\nMIME-Version: 1.0\r\n\r\n').encode()+request.content)
        assert message.is_multipart()
        parts={part.get_param('name',header='content-disposition'):part for part in message.iter_parts()}
        assert set(parts)=={'course_ref','title','idempotency_key','file'}
        assert parts['file'].get_content_type()=='application/pdf'
        content=parts['file'].get_payload(decode=True);assert content==p.synthetic_pdf(0,private=True)
        assert parts['course_ref'].get_content()==p.canonical_lms_course_ref(f['course'])
        proofs.append(hashlib.sha256(content).hexdigest())
        return httpx.Response(202,json={'job_id':str(uuid4()),'resource_id':str(uuid4()),'version_id':str(uuid4()),'status':'pending'})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:result=p.upload(client,f)
    assert result['durable_acceptance_only'] and result['pdf_sha256']==proofs[0]
    assert result['student_b']=={'enabled_student':True,'same_canonical_course':True,'not_guest':True}


def test_closed_upload_gate_stops_without_alternative_endpoint(tmp_path,monkeypatch):
    bundle=tmp_path/'bundle';v.offline(bundle,'synthetic-closed');f=v.fixture_read(bundle/'fixture.json')
    monkeypatch.setattr(p,'assert_second_identity',lambda *a:{'enabled_student':True})
    monkeypatch.setattr(p,'list_private',lambda *a:type('Page',(),{'items':[]})())
    calls=[]
    def refused(client,path,*args,**kwargs):
        calls.append(path);return httpx.Response(503,json={'detail':'manual_upload_disabled'})
    monkeypatch.setattr(p,'signed',refused)
    with pytest.raises(v.Refused):p.upload(None,f)
    assert calls==['/v1/data/documents']


def test_private_variant_has_no_public_topic_symbols():
    import io
    from pypdf import PdfReader
    text='\n'.join(page.extract_text() for page in PdfReader(io.BytesIO(p.synthetic_pdf(private=True))).pages)
    assert 'PRIVATE AMBER' in text and 'Z100' in text and 'ORBITAL GARDEN' not in text and 'K100' not in text


def test_valid_b_listing_200_must_not_include_a_resource(monkeypatch):
    resource='00000000-0000-4000-8000-000000000001'
    version='00000000-0000-4000-8000-000000000002'
    f={'course':'synthetic-course-20261016','owner_user_id':'synthetic-a@example.invalid'}
    state={'resources':[{'id':resource,'owner_user_id':f['owner_user_id']}], 'versions':[]}
    monkeypatch.setattr(p,'snapshot',lambda *a:state)
    monkeypatch.setattr(p,'assert_published',lambda *a,**kw:(state['resources'][0],{'id':version,'original_digest':'a'*64}))
    from scr.routes.schemes.data import PrivateFileListResponse
    def page(ids):return PrivateFileListResponse(items=[dict(file_id=x,filename='synthetic.pdf',storage_mode='library',created_at='2026-10-16T00:00:00Z',status='published') for x in ids])
    monkeypatch.setattr(p,'list_private',lambda c,f,owner:page([resource] if owner==f['owner_user_id'] else []))
    accepted={'accepted':{'resource_id':resource,'version_id':version},'pdf_sha256':'a'*64}
    assert p.verify(None,f,accepted)['b_listing_valid_200_without_a_file']
    monkeypatch.setattr(p,'list_private',lambda *a:page([resource]))
    with pytest.raises(v.Refused):p.verify(None,f,accepted)
