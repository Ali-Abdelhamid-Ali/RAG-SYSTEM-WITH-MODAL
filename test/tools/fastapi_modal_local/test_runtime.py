import hashlib,json,stat
from pathlib import Path
import pytest,yaml
from tools.fastapi_modal_local.provision_runtime import generate,APP_IMAGE,GATEWAY_IMAGE
ROOT=Path(__file__).resolve().parents[3]

def test_fresh_runtime_files_keep_roles_and_no_secret_output(tmp_path):
    private=tmp_path/'private';private.mkdir(mode=0o700)
    model=tmp_path/'models';model.mkdir();bundle=tmp_path/'bundle';bundle.mkdir();(bundle/'fixture.json').write_text('{}')
    files=[]
    for repo,directory,names in [('BAAI/bge-m3','bge-m3',['tokenizer.json']),('prithivMLmods/MedMO-8B-FP8','medmo',['tokenizer.json','tokenizer_config.json','chat_template.jinja'])]:
        (model/directory).mkdir()
        for name in names:
            raw=b'synthetic artifact';(model/directory/name).write_bytes(raw)
            files.append({'repo':repo,'revision':'synthetic','name':name,'sha256':hashlib.sha256(raw).hexdigest()})
    (model/'MANIFEST.json').write_text(json.dumps({'files':files}))
    result=generate(str(private.resolve()),str(ROOT),str(model.resolve()),str(bundle.resolve()))
    assert result['credentials_printed'] is False and result['browser_auth_enabled'] is False
    rings={name:json.loads((private/'runtime-keys'/name).read_text()) for name in ('api-runtime.json','gateway-inbound.json','bridge-fixture.json','validation-runtime.json')}
    assert {r['purpose'] for r in rings['gateway-inbound.json']}=={'gateway'}
    assert {r['purpose'] for r in rings['bridge-fixture.json']}=={'native-read','result-write'}
    for ring in rings.values():
        for record in ring:assert record['secret'] not in repr(result)
    for path in private.rglob('*'):
        if path.is_file():assert stat.S_IMODE(path.stat().st_mode)==0o600
    assert APP_IMAGE in (private/'runtime.compose.env').read_text() and GATEWAY_IMAGE in (private/'runtime.compose.env').read_text()
    with pytest.raises(ValueError,match='runtime_already_exists'):generate(str(private.resolve()),str(ROOT),str(model.resolve()),str(bundle.resolve()))

def test_overlay_binds_actual_gateway_and_preserves_uid_and_model_mount():
    spec=yaml.safe_load((ROOT/'infrastructure/fastapi_modal_local/compose.runtime.yml').read_text())
    gateway=spec['services']['gateway'];assert '${LOCAL_CODE_DIR}/scr/gpu_modal/gateway:/app/gateway:ro' in gateway['volumes']
    assert 'user' not in gateway and 'user' not in spec['services']['api']
    assert all('runtime-keys' not in v or v.endswith(':ro') for service in spec['services'].values() for v in service.get('volumes',[]))
    assert any('/run/model-artifacts:ro' in v for v in spec['services']['api']['volumes'])
    assert spec['services']['bridge-fixture']['networks']['local']['aliases']==['raven-bridge']
    assert spec['services']['init-data']['network_mode']=='none'
    assert len(gateway['env_file'])==3
