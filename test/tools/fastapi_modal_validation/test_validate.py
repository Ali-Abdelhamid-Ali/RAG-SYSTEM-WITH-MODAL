import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import os
from tools.fastapi_modal_validation import validate as v, runtime
class Validation(unittest.TestCase):
 def test_fixture_is_synthetic_exact_and_no_overwrite(self):
  with tempfile.TemporaryDirectory() as t:
   d=Path(t).resolve()/'bundle';r=v.offline(d,'synthetic-unit')
   self.assertEqual(0,r['model_calls']);self.assertEqual(v.PDF_SHA,v.hashlib.sha256((d/'synthetic-numeric-control.pdf').read_bytes()).hexdigest())
   self.assertTrue(v.fixture_read(d/'fixture.json')['synthetic'])
   with self.assertRaises(v.Refused):v.offline(d,'synthetic-unit')
 def test_unsafe_name_rejected_before_writes(self):
  with tempfile.TemporaryDirectory() as t:
   d=Path(t)/'x'
   with self.assertRaises(v.Refused):v.offline(d,'../../bad')
   self.assertFalse(d.exists())
 def test_vectors_reject_count_dimensions_nan_and_bad_norm(self):
  good=[[1.]+[0.]*1023]*2;self.assertEqual(1024,v.vectors(good)['dimensions'])
  for rows in [good[:1],[[1.]*5]*2,[[float('nan')]*1024]*2,[[0.]*1024]*2]:
   with self.assertRaises(v.Refused):v.vectors(rows)
 def test_live_requires_approval_before_receipt_or_import(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t)/'r'
   with self.assertRaises(v.Refused):runtime.live_models({'run_id':'synthetic-unit'},p,False)
   self.assertFalse(p.exists())
 def test_receipt_is_exclusive(self):
  with tempfile.TemporaryDirectory() as t:
   p=Path(t)/'r';v.write_new(p,{'x':1})
   with self.assertRaises(FileExistsError):v.write_new(p,{'x':2})
   self.assertEqual({'x':1},json.loads(p.read_text()))
 def test_readiness_single_probe_and_explicit_wake(self):
  import httpx
  Client=httpx.Client;seen=[]
  def handler(request):
   seen.append(str(request.url))
   return httpx.Response(200,json={'verified':bool(request.url.query),'pools':{'chat+embedding':{'upstream':'ready','circuit':'closed'}}})
  with tempfile.TemporaryDirectory() as t,patch.dict(os.environ,{'VALIDATION_PROJECT':v.PROJECT,'MODEL_GATEWAY_URL':'http://gateway:8000','RAVEN_CHAT_SITE':'raven.localhost','PYTHON_DOTENV_DISABLED':'1'}),patch.object(httpx,'Client',side_effect=lambda **kw:Client(transport=httpx.MockTransport(handler),**kw)):
   a=runtime.readiness(Path(t)/'shallow',True);b=runtime.readiness(Path(t)/'wake',True,True)
   self.assertFalse(a['verified']);self.assertTrue(b['verified']);self.assertEqual(2,len(seen))
   self.assertNotIn('?',seen[0]);self.assertTrue(seen[1].endswith('?probe=upstream'))
 def test_runtime_rejects_wrong_project_or_gateway_before_dispatch(self):
  for project,url in [('other','http://gateway:8000'),(v.PROJECT,'https://actual.example.invalid')]:
   with patch.dict(os.environ,{'VALIDATION_PROJECT':project,'MODEL_GATEWAY_URL':url,'RAVEN_CHAT_SITE':'raven.localhost','PYTHON_DOTENV_DISABLED':'1'}):
    with self.assertRaises(v.Refused):v.isolated_runtime()
 def test_offline_entry_does_not_import_application_or_runtime(self):
  import subprocess,sys
  code="import sys; import tools.fastapi_modal_validation.validate; assert not any(n.startswith('scr.') for n in sys.modules); assert 'tools.fastapi_modal_validation.runtime' not in sys.modules"
  self.assertEqual(0,subprocess.run([sys.executable,'-c',code],check=False).returncode)
 def test_live_cli_rejects_unapproved_before_runtime_subprocess(self):
  with patch.dict(os.environ,{'PYTHON_DOTENV_DISABLED':'1'}),patch('subprocess.run') as run:
   with self.assertRaises(v.Refused):v.main(['live-models'])
   run.assert_not_called()
if __name__=='__main__':unittest.main()
