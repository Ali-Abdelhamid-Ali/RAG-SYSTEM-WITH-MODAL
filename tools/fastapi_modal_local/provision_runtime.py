"""Fresh local runtime keys/env only; no Docker, existing secrets, provider calls or images."""
import argparse,base64,hashlib,json,os,secrets
from pathlib import Path
from .provision import IMAGE,PROJECT,write

PURPOSES=('jobs','chat-metadata','native-read','result-write','gateway','library','library-admin','admin')
APP_IMAGE='sha256:a8ad4dccaec0a34592c9d7f1475038c34bde32f8994d42380aa04e0beae19512'
GATEWAY_IMAGE='sha256:226c8fa98e74348e11b61a7c007206d5df3a68c1a26e23e38f99ccd16b8ac9f6'

def directory(value):
    p=Path(value)
    if not p.is_absolute() or not p.is_dir() or any(x.is_symlink() for x in [p,*p.parents]):raise ValueError('runtime_path_denied')
    return p

def generate(fixture_dir,code_dir,model_dir,bundle_dir):
    out=directory(fixture_dir);code=directory(code_dir);models=directory(model_dir);bundle=directory(bundle_dir)
    if out.stat().st_mode&0o077 or out.stat().st_uid!=os.getuid():raise ValueError('runtime_private_directory_required')
    for p in (code/'scr/gpu_modal/gateway/app.py',code/'scr/main.py',bundle/'fixture.json'):
        if not p.is_file():raise ValueError('runtime_source_missing')
    manifest=json.loads((models/'MANIFEST.json').read_text());files=manifest['files'];pinned={}
    for item in files:
        name=('bge-m3' if item['repo']=='BAAI/bge-m3' else 'medmo')+'/'+item['name'];p=models/name
        if p.is_symlink() or hashlib.sha256(p.read_bytes()).hexdigest()!=item['sha256']:raise ValueError('runtime_artifact_hash_mismatch')
        pinned[name]=item
    needed=('bge-m3/tokenizer.json','medmo/tokenizer.json','medmo/tokenizer_config.json','medmo/chat_template.jinja')
    if set(pinned)!=set(needed):raise ValueError('runtime_artifact_manifest_invalid')
    targets=('app-runtime.env','gateway-runtime.env','bridge-runtime.env','validation-runtime.env','runtime.compose.env')
    if any((out/name).exists() for name in targets) or (out/'runtime-keys').exists() or (out/'runtime-reports').exists():raise ValueError('runtime_already_exists')
    keys=out/'runtime-keys';keys.mkdir(mode=0o700)
    (out/'runtime-reports').mkdir(mode=0o700)
    records={p:{'key_id':'local-'+p+'-v1','purpose':p,'site':'raven.localhost','secret':base64.b64encode(secrets.token_bytes(32)).decode(),'status':'active','not_after':None} for p in PURPOSES}
    def ring(name,purposes):write(keys/name,json.dumps([records[p] for p in purposes],separators=(',',':'))+'\n')
    ring('api-runtime.json',PURPOSES);ring('gateway-inbound.json',('gateway',));ring('bridge-fixture.json',('native-read','result-write'));ring('validation-runtime.json',('jobs','chat-metadata','native-read','gateway','library','library-admin','admin'))
    # Browser secrets are provisioned separately with the actual TLS OAuth client.
    # No invented provider client or fake production issuer is generated here.
    common={'PYTHON_DOTENV_DISABLED':'1','LANGSMITH_TRACING':'false','LANGCHAIN_TRACING':'false','LANGSMITH_TRACING_V2':'false','LANGCHAIN_TRACING_V2':'false','RAG_TRACE_EXPORT_ENABLED':'false','RAVEN_SERVICE_AUTH_MODE':'signed','RAVEN_SERVICE_AUTH_ENVIRONMENT':'isolated','RAVEN_SERVICE_AUTH_ALLOW_INSECURE_SAME_HOST_HTTP':'true','RAVEN_SERVICE_AUTH_REPLAY_REDIS_URL':'redis://auth-replay:6379/0'}
    app={**common,'RAVEN_SERVICE_AUTH_AUTHORITY':'api:8000','RAVEN_SERVICE_AUTH_KEYRING_FILE':'/run/rag-local/api-runtime.json','RAVEN_NATIVE_PERSISTENCE_ENABLED':'true','RAVEN_CHAT_SITE':'raven.localhost','RAVEN_CHAT_SERVICE_TOKEN':secrets.token_hex(32),'RAVEN_CHAT_CURSOR_SECRET':secrets.token_hex(32),'RAVEN_CHAT_REDIS_URL':'redis://redis:6379/2','MODEL_GATEWAY_URL':'http://gateway:8080','MODEL_GATEWAY_API_KEY':secrets.token_hex(32),'RAVEN_CHAT_GATEWAY_KEY_ID':'local-gateway-v1','RAVEN_BRIDGE_CALLBACK_URL':'http://raven-bridge:8080/api/method/raven_chat_bridge.events.deliver_job_result','RAVEN_BRIDGE_CALLBACK_HOST':'raven.localhost','RAVEN_BRIDGE_CALLBACK_TOKEN':secrets.token_hex(32),'RAVEN_STREAM_ENABLED':'false','RAVEN_MODEL_WAKE_ON_OPEN_ENABLED':'false','RAG_LIBRARY_ENABLED':'true','RAVEN_LIBRARY_ORIGINAL_ROOT':'/var/lib/raven-library/originals','RAVEN_LIBRARY_QDRANT_URL':'http://qdrant:6333','RAVEN_LIBRARY_IDENTITY_URL':'http://raven-bridge:8080/api/method/raven_chat_bridge.native_reader.library_identity','RAVEN_LIBRARY_REQUIRE_STUDENT_RECORD':'true','RAVEN_LIBRARY_IDENTITY_CACHE_SECONDS':'0','RAVEN_LMS_SYNC_REPORT_DIR':'/var/lib/validation/lms-sync','RAVEN_LIBRARY_HYBRID_ENABLED':'true','RAVEN_LIBRARY_INGEST_INDEX_PROFILE':'hybrid-v1','RAVEN_LIBRARY_RERANK_ENABLED':'true','RAVEN_LIBRARY_RERANK_CANDIDATES':'20','RAVEN_LIBRARY_RERANK_KEEP':'3','RAVEN_LIBRARY_NEIGHBOR_SEEDS':'3','RAVEN_LIBRARY_MANUAL_UPLOAD_ENABLED':'false','RAVEN_LMS_SYNC_ENABLED':'true','RAVEN_LMS_SYNC_PRINCIPAL':'synthetic-lms-sync@service.invalid','RAVEN_LMS_SYNC_INTERVAL_SECONDS':'3600','RAVEN_BROWSER_AUTH_ENABLED':'false','RAVEN_LIBRARY_CHUNKING_MODE':'semantic','RAVEN_LIBRARY_SEMANTIC_TOKENIZER_REVISION':pinned['bge-m3/tokenizer.json']['revision'],'RAVEN_LIBRARY_SEMANTIC_TOKENIZER_SHA256':pinned['bge-m3/tokenizer.json']['sha256'],'RAVEN_LIBRARY_SEMANTIC_TOKENIZER_PATH':'/run/model-artifacts/bge-m3/tokenizer.json','RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_ENABLED':'true','RAVEN_LIBRARY_EXACT_MEDMO_TOKENIZER_REVISION':pinned['medmo/tokenizer.json']['revision'],'HF_HUB_OFFLINE':'1','TRANSFORMERS_OFFLINE':'1'}
    for name,filename in [('TOKENIZER','tokenizer.json'),('TOKENIZER_CONFIG','tokenizer_config.json'),('CHAT_TEMPLATE','chat_template.jinja')]:
        app['RAVEN_LIBRARY_EXACT_MEDMO_'+name+'_PATH']='/run/model-artifacts/medmo/'+filename;app['RAVEN_LIBRARY_EXACT_MEDMO_'+name+'_SHA256']=pinned['medmo/'+filename]['sha256']
    gateway={**common,'RAVEN_SERVICE_AUTH_AUTHORITY':'gateway:8080','RAVEN_SERVICE_AUTH_KEYRING_FILE':'/run/rag-local/gateway-inbound.json','GATEWAY_SERVICE_AUTH_MODE':'signed','GATEWAY_ENVIRONMENT':'isolated','GATEWAY_SERVICE_AUTH_SITE':'raven.localhost','GATEWAY_API_KEYS':app['MODEL_GATEWAY_API_KEY'],'GATEWAY_READYZ_PROBE_UPSTREAMS':'false'}
    bridge={**common,'RAVEN_SERVICE_AUTH_AUTHORITY':'raven.localhost','RAVEN_SERVICE_AUTH_KEYRING_FILE':'/run/rag-local/bridge-fixture.json','VALIDATION_FIXTURE_PATH':'/run/validation/fixture/fixture.json','VALIDATION_CALLBACK_DB':'/var/lib/validation/callbacks.sqlite'}
    validation={**common,'RAVEN_SERVICE_AUTH_AUTHORITY':'api:8000','RAVEN_SERVICE_AUTH_KEYRING_FILE':'/run/rag-local/validation-runtime.json','VALIDATION_PROJECT':PROJECT,'VALIDATION_DATABASE':'rag_fastapi_modal_20261016','VALIDATION_API_URL':'http://api:8000','VALIDATION_BRIDGE_URL':'http://bridge-fixture:8080','VALIDATION_EXCLUSIVE_GATEWAY':'true','MODEL_GATEWAY_URL':'http://gateway:8080','RAVEN_CHAT_SITE':'raven.localhost'}
    def env(name,values):write(out/name,''.join(k+'='+str(v)+'\n' for k,v in values.items()))
    for name,values in [('app-runtime.env',app),('gateway-runtime.env',gateway),('bridge-runtime.env',bridge),('validation-runtime.env',validation)]:env(name,values)
    env('runtime.compose.env',{'LOCAL_FIXTURE_DIR':str(out),'LOCAL_CODE_DIR':str(code),'LOCAL_MODEL_ARTIFACTS':str(models),'LOCAL_VALIDATION_BUNDLE':str(bundle),'LOCAL_APP_IMAGE':APP_IMAGE,'LOCAL_GATEWAY_IMAGE':GATEWAY_IMAGE})
    return {'state':'LOCAL_RUNTIME_FILES_CREATED','project':PROJECT,'browser_auth_enabled':False,'credentials_printed':False,'docker_executed':False,'worker_start_can_call_models':True}
if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ('fixture-dir','code-dir','model-dir','bundle-dir'):parser.add_argument('--'+name,required=True)
    args=parser.parse_args()
    try:print(json.dumps(generate(args.fixture_dir,args.code_dir,args.model_dir,args.bundle_dir)))
    except Exception as error:print(json.dumps({'state':'STOP','error_type':type(error).__name__}));raise SystemExit(2)
