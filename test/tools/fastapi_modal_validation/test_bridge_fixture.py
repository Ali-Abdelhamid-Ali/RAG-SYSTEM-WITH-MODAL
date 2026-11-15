"""Real RFC signature verification and actual schemas, synthetic ASGI only."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import httpx
from scr.shared.lms_access import LMS_ACCESS_CONTRACT
from tools.fastapi_modal_validation import validate as v
from tools.fastapi_modal_validation import bridge_fixture as b
class Fixture(unittest.TestCase):
 def test_actual_delivery_client_signed_asgi_confirms_requested_reply_uuid(self):
  from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose
  from scr.integrations.raven_job_contract import RavenBridgeDeliveryClient,RavenDeliverySettings,RavenDeliveryCallback
  from raven_service_auth.service_auth import RedisReplayStore
  class Replay:
   async def consume(self,**kwargs):return True
   async def close(self):pass
  auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='raven.localhost',keys=(ServiceKey('synthetic-result',ServicePurpose.RESULT_WRITE,'raven.localhost',b'r'*32),),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'bundle';v.offline(d,'synthetic-delivery');fixture=v.fixture_read(d/'fixture.json')
   payload=RavenDeliveryCallback(job_id=uuid4(),reply_message_id=uuid4(),owner_user_id=fixture['owner_user_id'],channel_id=fixture['channel'],question_message_id=fixture['question_message_id'],question_digest=hashlib.sha256(fixture['question'].encode()).hexdigest(),reply='SYNTHETIC ONLY: 12.5 mg, not 125 mg.',lms_access_contract=LMS_ACCESS_CONTRACT,lms_source_lessons=[])
   with patch.dict(os.environ,{'VALIDATION_FIXTURE_PATH':str(d/'fixture.json'),'VALIDATION_CALLBACK_DB':str(d/'callback.sqlite')}),patch.object(ServiceAuthSettings,'from_environment',return_value=auth),patch.object(RedisReplayStore,'from_url',return_value=Replay()):
    app=b.create_app()
    async def run():
     async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
      settings=RavenDeliverySettings(callback_url='http://bridge-fixture:8080/api/method/raven_chat_bridge.events.deliver_job_result',callback_token='s'*32,callback_host='raven.localhost')
      delivery=RavenBridgeDeliveryClient(settings,client=client,service_auth_settings=auth,site=fixture['site'])
      first=await delivery.deliver(payload);again=await delivery.deliver(payload)
      self.assertEqual(str(payload.reply_message_id),first.raven_reply_message_id);self.assertEqual(first,again)
    asyncio.run(run())
 def test_actual_lms_reader_catalog_lesson_pdf_against_asgi(self):
  from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose
  from scr.integrations.lms_reader import FrappeLmsReader,LmsReaderSettings
  from raven_service_auth.service_auth import RedisReplayStore
  import scr.shared.service_auth as auth_module
  original_verify=auth_module.verify_http_request
  auth_errors=[]
  async def debug_verify(*args,**kwargs):
   try:return await original_verify(*args,**kwargs)
   except auth_module.ServiceAuthError as error:
    auth_errors.append(str(error));raise
  class Replay:
   def __init__(self):self.seen=set()
   async def consume(self,*,key,ttl_seconds):
    if key in self.seen:return False
    self.seen.add(key);return True
   async def close(self):pass
  auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='raven.localhost',keys=(ServiceKey('synthetic-native',ServicePurpose.NATIVE_READ,'raven.localhost',b'n'*32),),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'bundle';v.offline(d,'synthetic-lms');f=v.fixture_read(d/'fixture.json')
   with patch.dict(os.environ,{'VALIDATION_FIXTURE_PATH':str(d/'fixture.json'),'VALIDATION_CALLBACK_DB':str(d/'cb.sqlite')}),patch.object(ServiceAuthSettings,'from_environment',return_value=auth),patch.object(RedisReplayStore,'from_url',return_value=Replay()),patch.object(auth_module,'verify_http_request',side_effect=debug_verify):
    app=b.create_app()
    def forward(request):
     async def run():
      async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
       r=await client.post(str(request.url),content=request.content,headers=request.headers)
       self.assertEqual(200,r.status_code,(r.text,auth_errors))
       return httpx.Response(r.status_code,headers=r.headers,content=r.content)
     return asyncio.run(run())
    base='http://bridge-fixture:8080/api/method/raven_chat_bridge.lms_read.'
    settings=LmsReaderSettings(catalog_url=base+'lms_catalog',lesson_content_url=base+'lms_lesson_content',file_url=base+'lms_file',site=f['site'],principal=b.SYNC_OWNER,service_auth_settings=auth,bridge_host='raven.localhost')
    with httpx.Client(transport=httpx.MockTransport(forward)) as client:
     reader=FrappeLmsReader(settings,client=client)
     self.assertEqual(3,len(list(reader.catalog_pages())[0].items))
     lesson=reader.lesson_content(f['lesson']);attachment=lesson.attachments[0]
     raw=reader.file_bytes(attachment.file,attachment.size,digest=attachment.digest)
     self.assertEqual(v.PDF_SHA,hashlib.sha256(raw).hexdigest())
 def test_catalog_lesson_and_source_actual_contracts(self):
  from scr.integrations.lms_contract import LmsCatalogPage,LmsLessonContent
  from scr.integrations.frappe_native_reader import _candidate
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'bundle';v.offline(d,'synthetic-fixture');f=v.fixture_read(d/'fixture.json')
   page=LmsCatalogPage.model_validate(b.catalog(f));self.assertEqual(3,len(page.items))
   lesson=LmsLessonContent.model_validate(b.lesson(f,12));self.assertEqual(f['lesson'],lesson.lesson)
   self.assertEqual(f['question_message_id'],_candidate(b.source(f),site=f['site']).message_id)
 def test_callback_dedup_and_changed_payload_rejection(self):
  with tempfile.TemporaryDirectory() as t:
   store=b.CallbackStore(str(Path(t)/'cb.sqlite'))
   p={'job_id':str(uuid4()),'owner_user_id':'synthetic-owner','channel_id':'synthetic-channel','question_message_id':'synthetic-question','source_revision':0,'reply_message_id':str(uuid4()),'question_digest':'a'*64,'reply':'SYNTHETIC reply',
      'lms_access_contract':LMS_ACCESS_CONTRACT,'lms_source_lessons':[]}
   self.assertEqual(p['reply_message_id'],store.accept(p)['raven_reply_message_id']);self.assertEqual(store.accept(p),store.accept(p));self.assertEqual(1,len(store.state()));self.assertEqual(3,store.state()[0]['attempts'])
   with self.assertRaises(ValueError):store.accept(dict(p,reply='changed'))
   d=Path(t)/'bundle';v.offline(d,'synthetic-history');fixture=v.fixture_read(d/'fixture.json')
   assistant=store.assistant_source(fixture,p['reply_message_id'])
   self.assertEqual('assistant',assistant['role']);self.assertEqual(p['reply'],assistant['content'])
   self.assertEqual(p['reply_message_id'],assistant['message_id'])
   self.assertIsNone(store.assistant_source(fixture,'foreign-message'))
 def test_signed_real_verifier_owner_binding_and_replay(self):
  from scr.shared.service_auth import ServiceAuthSettings,ServiceKey,ServicePurpose,sign_service_request
  from raven_service_auth.service_auth import RedisReplayStore
  class Replay:
   def __init__(self):self.seen=set()
   async def consume(self,*,key,ttl_seconds):
    if key in self.seen:return False
    self.seen.add(key);return True
   async def close(self):pass
  keys=tuple(ServiceKey('synthetic-'+purpose.value,purpose,'raven.localhost',b'k'*32) for purpose in [ServicePurpose.NATIVE_READ,ServicePurpose.RESULT_WRITE,ServicePurpose.LIBRARY_ADMIN])
  settings=ServiceAuthSettings(mode='signed',environment='isolated',authority='raven.localhost',keys=keys,replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
  async def run(app,f):
   path='/api/method/raven_chat_bridge.native_reader.resolve_native_source';url='http://bridge-fixture:8080'+path
   payload={'owner_user_id':f['owner_user_id'],'channel_id':f['channel'],'message_id':f['question_message_id'],'expected_role':'user'}
   raw=json.dumps(payload,separators=(',',':')).encode()
   headers=sign_service_request(settings=settings,purpose=ServicePurpose.NATIVE_READ,site=f['site'],method='POST',transport_url=url,body=raw,owner_user_id=f['owner_user_id'],channel_id=f['channel'],effective_authority='raven.localhost')
   async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://bridge-fixture:8080') as client:
    self.assertEqual(401,(await client.post(path,content=raw)).status_code)
    response=await client.post(path,content=raw,headers=headers);self.assertEqual(200,response.status_code,response.text)
    self.assertEqual(f['question'],response.json()['message']['content'])
    self.assertEqual(401,(await client.post(path,content=raw,headers=headers)).status_code)
    payload['owner_user_id']='foreign-student';raw=json.dumps(payload,separators=(',',':')).encode()
    headers=sign_service_request(settings=settings,purpose=ServicePurpose.NATIVE_READ,site=f['site'],method='POST',transport_url=url,body=raw,owner_user_id='foreign-student',channel_id=f['channel'],effective_authority='raven.localhost')
    self.assertEqual(403,(await client.post(path,content=raw,headers=headers)).status_code)
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'bundle';v.offline(d,'synthetic-auth');f=v.fixture_read(d/'fixture.json')
   with patch.dict(os.environ,{'VALIDATION_FIXTURE_PATH':str(d/'fixture.json'),'VALIDATION_CALLBACK_DB':str(d/'callback.sqlite')}),patch.object(ServiceAuthSettings,'from_environment',return_value=settings),patch.object(RedisReplayStore,'from_url',return_value=Replay()):
    asyncio.run(run(b.create_app(),f))
if __name__=='__main__':unittest.main()
