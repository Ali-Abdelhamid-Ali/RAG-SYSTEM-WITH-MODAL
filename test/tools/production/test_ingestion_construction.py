"""The shared construction port keeps artifact validation ahead of heavy imports."""
import ast,json,subprocess,sys
from pathlib import Path
import pytest
ROOT=Path(__file__).resolve().parents[3]
def test_public_import_is_lightweight_in_fresh_process():
 code="import sys;sys.path.insert(0,sys.argv[1]);from scr.stores.library import ingestion_construction;assert 'scr.stores.library.semantic_ingestion' not in sys.modules;assert 'scr.stores.documents.ingestion_graph' not in sys.modules;print('LIGHTWEIGHT')"
 result=subprocess.run([sys.executable,'-I','-B','-c',code,str(ROOT)],check=True,capture_output=True,text=True)
 assert result.stdout.strip()=='LIGHTWEIGHT'
@pytest.mark.parametrize("checkpoint_settings", [None, object()])
def test_same_settings_single_read_and_original_builder(monkeypatch, checkpoint_settings):
 from scr.stores.library import ingestion_construction as port,semantic_ingestion as implementation
 calls=[];settings=object();graph=object()
 monkeypatch.setattr(implementation.LibrarySemanticIngestionSettings,'from_environment',classmethod(lambda cls:calls.append('environment')or settings))
 def build(**kw):calls.append(kw);return graph
 monkeypatch.setattr(implementation,'build_library_ingestion_graph',build)
 provider=object();assert port.build_configured_library_ingestion_graph(hybrid_embedder=provider,embedding_timeout_seconds=660,checkpoint_settings=checkpoint_settings)is graph
 assert calls==['environment',dict(hybrid_embedder=provider,embedding_timeout_seconds=660,settings=settings,checkpoint_settings=checkpoint_settings)]
def test_explicit_policy_denial_before_builder(monkeypatch):
 from scr.stores.library import ingestion_construction as port,semantic_ingestion as implementation
 monkeypatch.setattr(implementation,'build_library_ingestion_graph',lambda **kw:pytest.fail('policy must fail before graph'))
 fields=dict(chunking_mode='legacy',tokenizer_revision='',tokenizer_sha256='',tokenizer_path=None,legacy_distance_configured=False,document_timeout_seconds='600',min_tokens='64',max_tokens='256',breakpoint_threshold_type='percentile',breakpoint_threshold_amount='95',buffer_size='1')
 with pytest.raises(port.SemanticConfigurationMismatch):port.build_configured_library_ingestion_graph(hybrid_embedder=None,settings_values=fields,expected_settings={'chunking_mode':'semantic'})
def test_ownership_and_order_not_import_evasion():
 tool=(ROOT/'tools/production/semantic_preflight.py').read_text();worker=(ROOT/'scr/stores/library/worker.py').read_text();port=(ROOT/'scr/stores/library/ingestion_construction.py').read_text()
 assert 'importlib'not in port and 'runpy'not in port
 assert tool.index('checked_artifact(path)')<tool.index('build_configured_library_ingestion_graph(\n')
 assert worker.index('ingestion_graph = build_configured_library_ingestion_graph(')<worker.index('session_factory = create_session_factory(DatabaseSettings.from_environment())')
 assert '.semantic_ingestion import'not in worker
 tree=ast.parse(port);fn=next(n for n in tree.body if isinstance(n,ast.FunctionDef));imports=[n for n in ast.walk(fn)if isinstance(n,ast.ImportFrom)];assert len(imports)==1 and imports[0].module=='semantic_ingestion'
