"""Actual client serialization against in-process HTTP doubles; zero Modal calls."""
import contextlib
import importlib
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import httpx
from tools.fastapi_modal_validation import runtime as v

class ActualClients(unittest.TestCase):
 def test_all_actual_provider_wires_and_chat_invocation(self):
  from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,ServiceKey
  from scr.integrations.raven_chat_service import RavenChatServiceSettings
  modules=[importlib.import_module(x) for x in ['scr.stores.embeddings.providers.ModalBGEEmbeddingProvider','scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider','scr.stores.rerankers.providers.modal_bge_reranker','scr.integrations.raven_chat_service']]
  auth=ServiceAuthSettings(mode='signed',environment='isolated',authority='gateway:8000',keys=(ServiceKey('synthetic-gateway',ServicePurpose.GATEWAY,'raven.localhost',b'g'*32),),replay_redis_url='redis://unused:6379/0',allow_insecure_same_host_http=True)
  settings=RavenChatServiceSettings(site='raven.localhost',service_token='s'*32,database_url='mysql+pymysql://unused/db',redis_url='redis://unused:6379/0',model_gateway_url='http://gateway:8000',model_gateway_api_key='',cursor_secret='c'*32)
  seen=[];replays=set();vector=[1.]+[0.]*1023
  def handler(request):
   body=json.loads(request.content);seen.append((request.url.path,body,dict(request.headers)))
   if 'signature' not in request.headers:return httpx.Response(401)
   if body.get('model')=='synthetic-invalid-model':
    signature=request.headers['signature']
    status=401 if signature in replays else 400;replays.add(signature);return httpx.Response(status)
   common={'x-request-id':'synthetic-http-observation'}
   if request.url.path=='/v1/embeddings':return httpx.Response(200,headers=common,json={'data':[{'index':i,'embedding':vector} for i in range(2)]})
   if request.url.path=='/v1/hybrid/embeddings':return httpx.Response(200,headers=common,json={'model':'bge-m3-hybrid-v1','model_revision':'5617a9f61b028005a4858fdac845db406aefb181','data':[{'index':i,'embedding':vector,'sparse_embedding':{'indices':[1],'values':[0.5]}} for i in range(2)]})
   if request.url.path=='/v1/rerank':return httpx.Response(200,headers=common,json={'model':'bge-reranker-v2-m3','model_revision':'953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e','results':[{'index':0,'relevance_score':0.9},{'index':1,'relevance_score':0.1}]})
   if request.url.path=='/v1/chat/completions':
    self.assertTrue(body['stream']);self.assertEqual(body['model'],'medmo-8b-fp8');self.assertEqual(body['max_tokens'],64);self.assertIn('request_id',body)
    return httpx.Response(200,headers={**common,'content-type':'text/event-stream'},content=b'data: {"model":"medmo-8b-fp8","choices":[{"index":0,"delta":{"content":"12.5 mg"},"finish_reason":"stop"}]}\n\ndata: {"usage":{"prompt_tokens":8,"completion_tokens":4,"total_tokens":12},"choices":[]}\n\ndata: [DONE]\n\n')
   raise AssertionError('unexpected route')
  Client=httpx.Client;AsyncClient=httpx.AsyncClient
  def sync(*a,**kw):return Client(transport=httpx.MockTransport(handler),**kw)
  def asynchronous(*a,**kw):return AsyncClient(transport=httpx.MockTransport(handler),**kw)
  with tempfile.TemporaryDirectory() as t,contextlib.ExitStack() as stack:
   stack.enter_context(patch.object(v.gateway_metrics,'snapshot',return_value={'process_start_time_seconds':1,'counters':{}}))
   stack.enter_context(patch.dict(os.environ,{'VALIDATION_PROJECT':v.PROJECT,'MODEL_GATEWAY_URL':'http://gateway:8000','RAVEN_CHAT_SITE':'raven.localhost','PYTHON_DOTENV_DISABLED':'1'}))
   stack.enter_context(patch.object(ServiceAuthSettings,'from_environment',return_value=auth))
   stack.enter_context(patch.object(RavenChatServiceSettings,'from_environment',return_value=settings))
   for m in modules:stack.enter_context(patch.object(m,'paid_call_guard',side_effect=lambda *a,**k:contextlib.nullcontext()))
   stack.enter_context(patch.object(httpx,'Client',side_effect=sync));stack.enter_context(patch.object(httpx,'AsyncClient',side_effect=asynchronous))
   result=v.live_models({'run_id':'synthetic-wire'},Path(t)/'receipt.json',True)
   self.assertTrue(result['all_four_observed'],result)
   self.assertEqual(result['routes']['rerank']['top_index'],0)
   self.assertEqual(result['routes']['hybrid']['dense_parity_max_absolute_difference'],0)
   self.assertEqual([x[1]['model'] for x in seen if x[1].get('model') not in (None,'synthetic-invalid-model')],['bge-m3','bge-m3-hybrid-v1','bge-reranker-v2-m3','medmo-8b-fp8'])
 def test_semantic_rerank_and_parity_mismatch_fail(self):
  from types import SimpleNamespace as N
  with self.assertRaises(v.Refused):v.rerank_check(N(scores=(0.1,0.9),model_revision='953dc6f6f85a1b2dbfca4c34a2796e7dde08d41e'))
  dense=[[1.]+[0.]*1023]*2
  bad=N(model_revision='5617a9f61b028005a4858fdac845db406aefb181',embeddings=[N(dense=[0.,1.]+[0.]*1022,sparse_indices=(1,),sparse_values=(0.1,))]*2)
  with self.assertRaises(v.Refused):v.hybrid_check(bad,dense)
if __name__=='__main__':unittest.main()
