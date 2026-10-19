"""Resource lifecycle extension remains a pure standalone contract mirror."""
import ast
import subprocess
import sys
from pathlib import Path

BRIDGE = Path(__file__).resolve().parents[1]
CANONICAL = BRIDGE / "contracts/assistant_v21"
if not CANONICAL.is_dir():
    CANONICAL = BRIDGE.parent / "contracts/assistant_v21"


def test_resource_lifecycle_exact_mirrors_and_new_registration():
    package = BRIDGE / "raven_chat_bridge"
    assert (CANONICAL / "models.py").read_bytes() == (package / "v21_models.py").read_bytes()
    assert (CANONICAL / "rules.py").read_bytes().replace(
        b"from contracts.assistant_v21.models import (", b"from raven_chat_bridge.v21_models import ("
    ) == (package / "v21_rules.py").read_bytes()
    tree = ast.parse((package / "v21_models.py").read_text())
    names = {node.name for node in tree.body if isinstance(node, ast.ClassDef)}
    assert {"PrivateIngestRequest", "PrivateIngestPermit", "PrivateIngestDecision",
            "AcademicCleanupReceipt", "AcademicIndexReadyReceipt"} <= names


def test_lifecycle_standalone_import_and_opt_in_closed(tmp_path):
    code = """import sys
sys.path.insert(0, sys.argv[1])
import raven_chat_bridge.v21_models as m
import raven_chat_bridge.v21_rules as r
for name in ('PrivateIngestRequest','PrivateIngestPermit','PrivateIngestDecision','AcademicCleanupReceipt','AcademicIndexReadyReceipt'):
    model = getattr(m, name)
    assert model.__module__ == 'raven_chat_bridge.v21_models'
    assert model in m.SCHEMA_MODELS.values()
assert 'contracts' not in sys.modules and 'frappe' not in sys.modules and 'scr' not in sys.modules
for name in ('validate_private_ingest_request','validate_private_ingest_permit','validate_private_ingest_decision',
             'validate_academic_cleanup_receipt','validate_academic_index_ready_receipt','validate_resource_lifecycle_control'):
    assert callable(getattr(r,name))
try:r.require_academic_extension(negotiated_contract_set_digest=None, expected_contract_set_digest=None)
except r.Refusal:pass
else:raise AssertionError('lifecycle negotiation must default closed')
assert m.PURPOSE_BY_DOMAIN['private.ingest-request'] == 'library'
assert m.PURPOSE_BY_DOMAIN['private.ingest-decision'] == 'library'
assert m.PURPOSE_BY_DOMAIN['academic.cleanup-receipt'] == 'library-admin'
assert m.PURPOSE_BY_DOMAIN['academic.index-ready'] == 'library-admin'
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code, str(BRIDGE)], cwd=tmp_path,
        capture_output=True, timeout=10, check=False)
    assert result.returncode == 0, "standalone lifecycle contract failed"
