from pathlib import Path
import importlib.util
import os
import io
import types
import json
import sys
import pytest
import yaml
C=Path(__file__).resolve().parents[3]
ART=Path(os.environ.get('RAG_TEST_BGE_TOKENIZER_FILE','/nonexistent/public-bge-tokenizer.json'))
s=importlib.util.spec_from_file_location('production_semantic_gate',C/'tools/production/semantic_preflight.py');g=importlib.util.module_from_spec(s);s.loader.exec_module(g)

@pytest.fixture
def public_tokenizer():
    if not os.getenv('RAG_TEST_BGE_TOKENIZER_FILE'):
        pytest.skip('Explicit local pinned public tokenizer required; no download allowed')
    assert g.checked_artifact(ART)==str(ART)
    return ART

def test_effective_compose_policy_and_mount_are_worker_only():
    data=yaml.safe_load((C/'infrastructure/production/compose.yml').read_text());worker=data['services']['library-worker'];e=worker['environment']
    assert e['RAVEN_LIBRARY_CHUNKING_MODE']=='semantic' and e['RAVEN_LIBRARY_SEMANTIC_MAX_TOKENS']=='256'
    assert e['RAVEN_LIBRARY_SEMANTIC_TOKENIZER_SHA256']==g.SHA256 and e['RAVEN_LIBRARY_SEMANTIC_TOKENIZER_REVISION']==g.REVISION
    mount=next(v for v in worker['volumes']if isinstance(v,dict));assert mount['read_only']is True and mount['bind']['create_host_path']is False and mount['target']==g.PATH
    assert worker['command']==['python','-m','tools.production.semantic_preflight','--exec-worker']
    for name in ('api','dispatcher'):assert 'RAVEN_LIBRARY_CHUNKING_MODE'not in data['services'][name]['environment']
    assert all('original'not in str(v)or isinstance(v,str)for v in worker['volumes'])

def test_actual_public_pinned_tokenizer_builds_graph_without_dispatch(public_tokenizer):
    assert g.checked_artifact(ART)==str(ART)
    report=g.check(path=str(ART));assert report['model_calls']==0 and report['max_tokens']==256

@pytest.mark.parametrize('kind',['missing','badbytes','symlink'])
def test_artifact_fail_closed_before_graph_import(tmp_path,monkeypatch,kind):
    f=tmp_path/'tokenizer.json'
    if kind=='badbytes':f.write_bytes(b'wrong')
    if kind=='symlink':f.symlink_to(ART)
    import builtins
    old=builtins.__import__
    def guarded(name,*a,**kw):
        assert name!='scr.stores.library.semantic_ingestion'
        return old(name,*a,**kw)
    monkeypatch.setattr(builtins,'__import__',guarded)
    with pytest.raises((g.Refused,FileNotFoundError)):g.check(path=str(f))

def test_startup_rejects_legacy_or_unexpected_policy_before_worker(monkeypatch):
    from scr.stores.library import semantic_ingestion
    calls=[]
    monkeypatch.setenv('RAVEN_LIBRARY_CHUNKING_MODE','legacy')
    monkeypatch.setattr(g,'checked_artifact',lambda path: calls.append(path) or path)
    def unexpected_graph(**kwargs):
        raise AssertionError('graph construction must not start')
    monkeypatch.setattr(semantic_ingestion,'build_library_ingestion_graph',unexpected_graph)
    path='/synthetic/public-tokenizer.json'
    with pytest.raises(g.Refused,match='semantic_policy'):g.check(startup=True,path=path)
    assert calls == [path]

def test_install_gate_before_database_activation_and_image_has_gate():
    source=(C/'tools/production/install_release.sh').read_text();gate=source.index('semantic_preflight --check-only')
    assert gate<source.index('database=$("$DOCKER" ps')<source.index('# --- activate:')
    assert '--network none --read-only' in source[:gate] and '--semantic-tokenizer)'in source
    assert 'tools/production/semantic_preflight.py /app/tools/production/semantic_preflight.py'in(C/'infrastructure/raven_isolated/api.Dockerfile').read_text()

def test_no_domain_defaults_or_original_sources_copied():
    from scr.stores.library.semantic_ingestion import LibrarySemanticIngestionSettings
    # Generic default remains legacy. Only the production library worker opts in.
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv('RAVEN_LIBRARY_CHUNKING_MODE',raising=False)
        assert LibrarySemanticIngestionSettings.from_environment().chunking_mode=='legacy'
    assert 'RAG_BGE_TOKENIZER_FILE'in(C/'tools/production/prepare_secrets.py').read_text()

def test_same_size_wrong_sha_is_rejected(tmp_path,public_tokenizer):
    data=bytearray(ART.read_bytes());data[-1]^=1;f=tmp_path/'changed-tokenizer.json';f.write_bytes(data)
    with pytest.raises(g.Refused,match='artifact_sha'):g.checked_artifact(f)

def test_effective_compose_binding_accepts_same_file_and_rejects_other_valid_artifact():
    config={'services':{'library-worker':{'volumes':[{'type':'bind','source':'/public/version/tokenizer.json','target':g.PATH,'read_only':True}]}}}
    assert g.check_binding(config,'/public/version/tokenizer.json')['state']=='SEMANTIC_EFFECTIVE_COMPOSE_ARTIFACT_BOUND'
    with pytest.raises(g.Refused):g.check_binding(config,'/other-valid-copy/tokenizer.json')
    config['services']['library-worker']['volumes'][0]['read_only']=False
    with pytest.raises(g.Refused):g.check_binding(config,'/public/version/tokenizer.json')

def exact_environment(monkeypatch):
    names={'chunking_mode':'CHUNKING_MODE','tokenizer_revision':'SEMANTIC_TOKENIZER_REVISION','tokenizer_sha256':'SEMANTIC_TOKENIZER_SHA256','tokenizer_path':'SEMANTIC_TOKENIZER_PATH','document_timeout_seconds':'SEMANTIC_DOCUMENT_TIMEOUT_SECONDS','min_tokens':'SEMANTIC_MIN_TOKENS','max_tokens':'SEMANTIC_MAX_TOKENS','breakpoint_threshold_type':'SEMANTIC_BREAKPOINT_TYPE','breakpoint_threshold_amount':'SEMANTIC_BREAKPOINT_AMOUNT','buffer_size':'SEMANTIC_BUFFER_SIZE'}
    for key,value in g.settings_values(str(ART)).items():
        if key in names:monkeypatch.setenv('RAVEN_LIBRARY_'+names[key],value)
    monkeypatch.delenv('RAVEN_LIBRARY_SEMANTIC_DISTANCE',raising=False)

def test_actual_exact_startup_policy_positive_builds_without_models(monkeypatch,public_tokenizer):
    exact_environment(monkeypatch)
    assert g.check(startup=True,path=str(ART))['state']=='SEMANTIC_PUBLIC_ARTIFACT_GRAPH_READY_NO_MODELS'

def test_exec_worker_only_after_actual_success_and_exact_argv(monkeypatch,public_tokenizer):
    exact_environment(monkeypatch)
    actual=g.check
    calls=[]
    def checked(*,startup=False):
        assert startup is True
        calls.append('graph_checked');return actual(startup=True,path=str(ART))
    monkeypatch.setattr(g,'check',checked)
    class ReplacedProcess(BaseException):pass
    def execv(executable,argv):
        assert calls==['graph_checked'];assert executable==sys.executable
        assert argv==[sys.executable,'-m','scr.integrations.lms_sync_app']
        raise ReplacedProcess
    monkeypatch.setattr(g.os,'execv',execv);monkeypatch.setattr(sys,'argv',['semantic_preflight','--exec-worker'])
    with pytest.raises(ReplacedProcess):g.main()

def test_binding_before_graph_and_database_source_order():
    source=(C/'tools/production/install_release.sh').read_text()
    assert source.index('config --format json')<source.index('--binding-only')<source.index('semantic_preflight --check-only')<source.index('database=$("$DOCKER" ps')
    assert '"$root/config/.env.production"'in source and '"$release/infrastructure/production/release.env"'in source

@pytest.mark.parametrize('mounts',[[],[{'type':'volume','source':'/public/t.json','target':g.PATH,'read_only':True}],[{'type':'bind','source':'/public/t.json','target':g.PATH,'read_only':True}]*2])
def test_binding_rejects_missing_volume_or_duplicate_target(mounts):
    with pytest.raises(g.Refused):g.check_binding({'services':{'library-worker':{'volumes':mounts}}},'/public/t.json')

@pytest.mark.parametrize('key,bad',[('RAVEN_LIBRARY_SEMANTIC_TOKENIZER_REVISION','0'*40),('RAVEN_LIBRARY_SEMANTIC_TOKENIZER_SHA256','0'*64)])
def test_wrong_revision_or_config_sha_denied_before_worker(monkeypatch,public_tokenizer,key,bad):
    exact_environment(monkeypatch);monkeypatch.setenv(key,bad)
    with pytest.raises(g.Refused,match='semantic_policy'):g.check(startup=True,path=str(ART))

def test_unreadable_by_effective_uid_stops_before_pipeline(monkeypatch):
    def refused(*a,**kw):raise PermissionError('synthetic file permission denial')
    monkeypatch.setattr(g.os,'open',refused)
    with pytest.raises(PermissionError):g.check(path='/public/versioned/tokenizer.json')

def test_runtime_uid_and_ro_mount_contract():
    image=(C/'infrastructure/raven_isolated/api.Dockerfile').read_text()
    assert 'useradd --create-home --uid 10001 appuser'in image
    assert '\nUSER 10001\n'in image
    compose=yaml.safe_load((C/'infrastructure/production/compose.yml').read_text())
    worker=compose['services']['library-worker']
    assert 'user'not in worker or str(worker['user'])in('10001','10001:10001')
    artifact=next(v for v in worker['volumes']if isinstance(v,dict)and v.get('target')==g.PATH)
    assert artifact['read_only']is True and artifact['bind']['create_host_path']is False
    # This is a source contract, not an actual container UID/readability claim.

@pytest.mark.parametrize('readonly,exit_code',[(True,0),(False,2)])
def test_actual_cli_binding_only_no_config_echo(monkeypatch,capsys,readonly,exit_code):
    config={'services':{'library-worker':{'environment':{'DO_NOT_ECHO':'synthetic-marker'},'volumes':[{'type':'bind','source':'/public/t.json','target':g.PATH,'read_only':readonly}]}}}
    monkeypatch.setattr(sys,'argv',['semantic_preflight','--binding-only','--artifact','/public/t.json'])
    monkeypatch.setattr(sys,'stdin',types.SimpleNamespace(buffer=io.BytesIO(json.dumps(config).encode())))
    assert g.main()==exit_code
    output=capsys.readouterr().out
    assert 'synthetic-marker'not in output and '/public/t.json'not in output
    assert json.loads(output)['state']==('SEMANTIC_EFFECTIVE_COMPOSE_ARTIFACT_BOUND'if readonly else'STOP_SEMANTIC_DEPLOYMENT_GATE')

def test_release_fixture_compose_and_binding_use_actual_gate(monkeypatch,tmp_path,capsys):
    # Pure CLI transport double; never launches Docker or invokes a graph.
    spec=importlib.util.spec_from_file_location('semantic_release_transport',C/'test/tools/production/fake_docker.py')
    fake=importlib.util.module_from_spec(spec);spec.loader.exec_module(fake)
    state=tmp_path/'images.json';state.write_text(json.dumps({'images':{'fixture-app':'sha256:'+'a'*64},'configs':{},'manifests':{}}))
    monkeypatch.setenv('FAKE_DOCKER_STATE',str(state));monkeypatch.setenv('FAKE_DOCKER_LOG',str(tmp_path/'calls.jsonl'))
    monkeypatch.setenv('FAKE_DOCKER_SEMANTIC_ARTIFACT','/public/versioned/tokenizer.json')
    assert fake.main(['compose','--env-file','/not-read/config.env','config','--format','json'])==0
    config=json.loads(capsys.readouterr().out)
    monkeypatch.setattr(sys,'stdin',io.StringIO(json.dumps(config)))
    assert fake.main(['run','--entrypoint','python','fixture-app','-m','tools.production.semantic_preflight','--binding-only','--artifact','/public/versioned/tokenizer.json'])==0
    assert json.loads(capsys.readouterr().out)['state']=='SEMANTIC_EFFECTIVE_COMPOSE_ARTIFACT_BOUND'
    monkeypatch.setattr(sys,'stdin',io.StringIO(json.dumps(config)))
    assert fake.main(['run','--entrypoint','python','fixture-app','-m','tools.production.semantic_preflight','--binding-only','--artifact','/different/tokenizer.json'])==2


def test_release_fixture_explicit_image_graph_gate_failure(monkeypatch,tmp_path):
    spec=importlib.util.spec_from_file_location('semantic_release_transport_failure',C/'test/tools/production/fake_docker.py')
    fake=importlib.util.module_from_spec(spec);spec.loader.exec_module(fake)
    state=tmp_path/'images.json';state.write_text(json.dumps({'images':{'fixture-app':'sha256:'+'a'*64},'configs':{},'manifests':{}}))
    monkeypatch.setenv('FAKE_DOCKER_STATE',str(state));monkeypatch.setenv('FAKE_DOCKER_LOG',str(tmp_path/'calls.jsonl'));monkeypatch.setenv('FAKE_DOCKER_SEMANTIC_READY','0')
    assert fake.main(['run','--entrypoint','python','fixture-app','-m','tools.production.semantic_preflight','--check-only'])==2
