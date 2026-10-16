import os
import unittest
from unittest.mock import patch
import httpx
from tools.fastapi_modal_validation import gateway_metrics as m
from tools.fastapi_modal_validation.validate import Refused

class GatewayMetrics(unittest.TestCase):
 def test_allowlisted_actual_prometheus_wire_only_and_no_health(self):
  seen=[]
  text='''process_start_time_seconds 123
gateway_upstream_requests_total{service="bge-m3",status="200"} 2
gateway_cold_start_retries_total{service="bge-m3"} 1
gateway_upstream_requests_total{service="https://secret.invalid",status="200"} 99
gateway_tokens_total{tenant="private-key-id",route="chat",kind="prompt"} 5
'''
  Client=httpx.Client
  def handler(req):seen.append(req.url.path);return httpx.Response(200,text=text)
  with patch.dict(os.environ,{'MODEL_GATEWAY_URL':'http://gateway:8080'}),patch.object(httpx,'Client',side_effect=lambda **kw:Client(transport=httpx.MockTransport(handler),**kw)):
   value=m.snapshot()
  self.assertEqual(['/metrics'],seen);self.assertEqual(2,len(value['counters']))
  self.assertNotIn('secret',str(value));self.assertNotIn('private',str(value))
 def test_restart_counter_drop_and_repeat_increment_deny_zero_proof(self):
  before={'process_start_time_seconds':1,'counters':{'a':2}}
  for after in [{'process_start_time_seconds':2,'counters':{'a':2}},{'process_start_time_seconds':1,'counters':{'a':1}}]:
   with self.assertRaises(Refused):m.delta(before,after)
  self.assertEqual({'a':1},m.delta(before,{'process_start_time_seconds':1,'counters':{'a':3}}))
