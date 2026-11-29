"""Compare k6 signer's exact headers with service_auth on synthetic keys only."""
import base64
from datetime import UTC, datetime
import json
from pathlib import Path
import shutil
import subprocess

import pytest

from scr.shared.service_auth import ServiceAuthRequest, ServiceKey, ServicePurpose, sign_http_request

SIGNER = Path(__file__).resolve().parents[4] / 'tools/load/k6/lib/clients/signer.js'


@pytest.mark.parametrize('method,path,body,owner,channel',[
    ('GET','/v1/chats/one?before=abc%20def','', 's1@load-test.invalid','قناة / 1'),
    ('PATCH','/v1/chats/one','{"title":"العين"}', 's2@load-test.invalid', 'DM'),
    ('POST','/v1/data/documents', b'--boundary\r\n\x89PNG\r\n--boundary--', None, None),
])
def test_k6_signer_matches_real_rfc9421_signer(method,path,body,owner,channel):
    if not shutil.which('node'):
        pytest.skip('node unavailable for k6 crypto shim')
    secret = bytes(range(32))
    raw = body.encode() if isinstance(body,str) else body
    purpose = ServicePurpose.LIBRARY if 'data/' in path else ServicePurpose.CHAT_METADATA
    key = ServiceKey('isolated-test',purpose,'load.invalid',secret)
    created = datetime(2026,11,29,tzinfo=UTC)
    nonce = 'test-nonce-0123456789abcdef'
    expected = sign_http_request(ServiceAuthRequest(method,'http','127.0.0.1:18080',path.split('?')[0],path.split('?',1)[1] if '?' in path else '',{},raw),
        key=key,owner_user_id=owner,channel_id=channel,nonce=nonce,created=created)
    script = r'''
const fs=require('fs'), vm=require('vm'), c=require('crypto');
const input=JSON.parse(fs.readFileSync(0,'utf8'));
const source=fs.readFileSync(input.source,'utf8').replace(/^import .*;\n/gm,'').replace(/^export /gm,'');
const crypto={sha256:(data,enc)=>c.createHash('sha256').update(Buffer.from(data)).digest(enc),hmac:(algo,key,data,enc)=>c.createHmac(algo,key).update(data).digest(enc)};
const encoding={b64decode:s=>Buffer.from(s,'base64')};
const context={crypto,encoding,config:{},__ENV:{},input,result:null,ArrayBuffer,Uint8Array};
const sandbox={...context,BufferBytes:input.bytes};
vm.runInNewContext(source+'\nresult=sign(input.method,input.url,Uint8Array.from(BufferBytes).buffer,input.key,input.owner,input.channel,input.nonce,input.created);',sandbox);
process.stdout.write(JSON.stringify(sandbox.result));
'''
    payload = {'source':str(SIGNER),'method':method,'url':'http://127.0.0.1:18080'+path,'bytes':list(raw),
        'key':{'key_id':key.key_id,'purpose':purpose.value,'site':key.site,'secret_b64':base64.b64encode(secret).decode()},
        'owner':owner,'channel':channel,'nonce':nonce,'created':int(created.timestamp())}
    result = subprocess.run(['node','-e',script],input=json.dumps(payload),capture_output=True,text=True,check=True)
    actual = json.loads(result.stdout)
    assert actual == {name:value for name,value in expected.items() if name.lower() in {k.lower() for k in actual}}
