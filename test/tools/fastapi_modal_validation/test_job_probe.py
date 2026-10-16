"""Harness contract doubles only; real DB/Qdrant/Modal are never claimed."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4
import httpx
from tools.fastapi_modal_validation import validate as v,job_probe as j
class JobProbe(unittest.TestCase):
 def test_real_request_schema_signed_http_and_repeat_counters(self):
  from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,ServiceKey
  auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='api:8080',keys=tuple(ServiceKey('synthetic-'+p.value,p,'raven.localhost',b'j'*32) for p in [ServicePurpose.JOBS,ServicePurpose.CHAT_METADATA,ServicePurpose.NATIVE_READ]),replay_redis_url='redis://unused',allow_insecure_same_host_http=True)
  job=str(j.deterministic_job_id('raven.localhost','synthetic-assistant-20261016','synthetic-job-question'));reply=str(j.deterministic_reply_id('raven.localhost','synthetic-assistant-20261016','synthetic-job-question'));http_calls=[]
  before={'resources':[{'id':'r','active_version_id':'v','publication_state':'published'}],'versions':[{'id':'v'}],'index_jobs':[{'id':'index1','attempts':1}],'qdrant_points':{'university_materials':2},'answer_jobs':[]}
  after=copy.deepcopy(before);after['answer_jobs']=[{'id':job,'state':'delivered','attempts':1}]
  def handler(request):
   self.assertIn('signature',request.headers);payload=json.loads(request.content);http_calls.append((request.url.path,payload))
   if request.url.path.endswith('/jobs'):return httpx.Response(202,json={'job_id':job,'reply_message_id':reply,'status':'delivered','source_revision':0})
   if request.url.path.endswith('/status'):return httpx.Response(200,json={'job_id':job,'status':'delivered','terminal':{'outcome':'model','finish_reason':'stop','fallback_status':'none'}})
   if request.url.path.endswith('/citations'):return httpx.Response(200,json={'state':'available','citations':[{'page_number_zero_based':0,'title':'SYNTHETIC PDF'}]})
   if request.url.path.endswith('validation_fixture_state'):return httpx.Response(200,json={'message':{'callbacks':[{'job_id':job,'attempts':1}]}})
   raise AssertionError('unknown fixture route')
  Client=httpx.Client
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'bundle';v.offline(d,'synthetic-job');fixture=v.fixture_read(d/'fixture.json')
   with patch.dict(os.environ,{'VALIDATION_EXCLUSIVE_GATEWAY':'true'}),patch.object(j,'auxiliary_state',side_effect=[[],[{'id':'summary','kind':'summary','state':'delivered','attempts':1}],[{'id':'summary','kind':'summary','state':'delivered','attempts':1}]]),patch.object(j.gateway_metrics,'snapshot',return_value={'process_start_time_seconds':1,'counters':{}}),patch.object(j,'scoped_snapshot',side_effect=[before,after,after]),patch.object(ServiceAuthSettings,'from_environment',return_value=auth),patch.object(httpx,'Client',side_effect=lambda **kw:Client(transport=httpx.MockTransport(handler),**kw)),patch.object(j.time,'sleep'):
    result=j.run(fixture,Path(t)/'receipt',True)
   self.assertTrue(result['repeat_same_job']);self.assertEqual(0,result['document_index_work_delta']);self.assertEqual(5,len(http_calls))
   selection=http_calls[0][1]['library_selection'];self.assertTrue(selection['course_ref'].startswith('lms-course/'));self.assertTrue(selection['lesson_refs'][0].startswith('lms:lesson:'))
 def test_auxiliary_pending_or_failed_stops_before_repeat_baseline(self):
  for state in ['pending','failed','uncertain']:
   with patch.object(j,'auxiliary_state',return_value=[{'kind':'summary','state':state}]),patch.object(j.time,'sleep'):
    with self.assertRaises(v.Refused):j.wait_auxiliary({},1,1)
  rows=[{'kind':'summary','state':'delivered','attempts':1}]
  with patch.object(j,'auxiliary_state',side_effect=[[{'kind':'summary','state':'generating'}],rows]),patch.object(j.time,'sleep'):
   self.assertEqual(rows,j.wait_auxiliary({},1,2))
 def test_unapproved_or_missing_index_stops_before_receipt(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t)/'receipt'
   with self.assertRaises(v.Refused):j.run({},p,False)
   self.assertFalse(p.exists())
 def test_only_local_expected_services_and_no_url_credentials(self):
  for url in ['https://university.example','http://user:secret@api:8080','http://api:8080/?token=secret','http://api:8080/unexpected']:
   with patch.dict(os.environ,{'VALIDATION_API_URL':url}):
    with self.assertRaises(v.Refused):j.target_url('VALIDATION_API_URL',{'api'},'http://api:8080')
if __name__=='__main__':unittest.main()
