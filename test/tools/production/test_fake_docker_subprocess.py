"""Exercise the binding transport as a fresh, isolated Python process."""
from pathlib import Path
import json,os,subprocess,sys
import pytest
ROOT=Path(__file__).resolve().parents[3]
@pytest.mark.parametrize('actual_source,readonly,expected',[
 ('/public/tokenizer.json',True,0),('/public/another.json',True,2),('/public/tokenizer.json',False,2),
])
def test_binding_transport_does_not_depend_on_pytest_import_path(tmp_path,actual_source,readonly,expected):
 state=tmp_path/'state.json';state.write_text(json.dumps({'images':{'fixture-app':'sha256:'+'a'*64},'configs':{},'manifests':{}}))
 config={'services':{'library-worker':{'volumes':[{'type':'bind','source':actual_source,'target':'/run/rag-public/bge-m3-tokenizer.json','read_only':readonly}]}}}
 env={'PATH':os.defpath,'PYTHON_DOTENV_DISABLED':'1','LANGSMITH_TRACING':'false','LANGCHAIN_TRACING':'false','LANGSMITH_TRACING_V2':'false','LANGCHAIN_TRACING_V2':'false','RAG_TRACE_EXPORT_ENABLED':'false','FAKE_DOCKER_STATE':str(state),'FAKE_DOCKER_LOG':str(tmp_path/'calls.jsonl')}
 result=subprocess.run([sys.executable,'-I','-B',str(ROOT/'test/tools/production/fake_docker.py'),'run','--entrypoint','python','fixture-app','-m','tools.production.semantic_preflight','--binding-only','--artifact','/public/tokenizer.json'],input=json.dumps(config),text=True,capture_output=True,cwd=tmp_path,env=env,timeout=15,check=False)
 assert result.returncode==expected,result.stderr
 assert result.stderr==''
 if expected==0:assert json.loads(result.stdout)=={'state':'SEMANTIC_EFFECTIVE_COMPOSE_ARTIFACT_BOUND'}
 else:assert result.stdout==''
