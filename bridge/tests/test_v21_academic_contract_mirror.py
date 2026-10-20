"""Additive types remain pure in the standalone package; no Frappe/Big runtime."""
import subprocess
import sys
from pathlib import Path


def test_academic_extension_standalone_types_and_default_closed_rules(tmp_path):
    bridge=Path(__file__).resolve().parents[1]
    code='''import sys
sys.path.insert(0,sys.argv[1])
import raven_chat_bridge.v21_models as m
import raven_chat_bridge.v21_rules as r
for name in ('AcademicPartReceipt','NativeImagePartReceipt','AcademicCheckpointRequest','AcademicCheckpointDecision','AcademicServicePermit'):
    assert getattr(m,name).__module__=='raven_chat_bridge.v21_models'
assert 'contracts' not in sys.modules and 'frappe' not in sys.modules and 'scr' not in sys.modules
try:r.require_academic_extension(negotiated_contract_set_digest=None,expected_contract_set_digest=None)
except r.Refusal:pass
else:raise AssertionError('extension must be closed')
'''
    result=subprocess.run([sys.executable,'-I','-B','-c',code,str(bridge)],cwd=tmp_path,
        capture_output=True,timeout=10,check=False)
    assert result.returncode==0,'academic standalone pure contract failure'
