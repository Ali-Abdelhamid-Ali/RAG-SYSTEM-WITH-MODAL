import {config} from '../config.js';
import crypto from 'k6/crypto';
import encoding from 'k6/encoding';
const components=['@method','@authority','@target-uri','content-digest','x-raven-version','x-raven-purpose','x-raven-site','x-chat-owner','x-raven-channel'];
function quote(s){return '"'+String(s).replace(/\\/g,'\\\\').replace(/"/g,'\\"')+'"';}
function claim(s){return s?encodeURIComponent(s).replace(/[!'()*]/g,c=>'%'+c.charCodeAt(0).toString(16).toUpperCase()):'';}
export function sign(method,url,body,key,owner,channel,nonce,created=Math.floor(Date.now()/1000)) {
 const m=/^(https?):\/\/([^/]+)(\/.*)?$/.exec(url);
 if(!m || !key || !key.key_id || !key.site || !key.purpose || !key.secret_b64)throw new Error('Signing configuration missing');
 const headers={'content-digest':`sha-256=:${crypto.sha256(body||'','base64')}:`,'x-raven-version':'1','x-raven-purpose':key.purpose,'x-raven-site':key.site,'x-chat-owner':claim(owner),'x-raven-channel':claim(channel)};
 const params=`(${components.map(quote).join(' ')});created=${created};keyid=${quote(key.key_id)};alg="hmac-sha256";expires=${created+300};nonce=${quote(nonce)};tag="raven-s2s-v1"`;
 const values={'@method':method.toUpperCase(),'@authority':m[2],'@target-uri':url,...headers};
 const base=components.map(c=>`${quote(c)}: ${values[c]}`).concat([`"@signature-params": ${params}`]).join('\n');
 const secret=encoding.b64decode(key.secret_b64);
 headers['Signature-Input']='pyhms='+params;
 headers.Signature='pyhms=:'+crypto.hmac('sha256',secret,base,'base64')+':';
 return headers;
}
const keyrings={};
export function keyFor(purpose) {
 if(!keyrings[purpose]) {
  if(!config.keysFile)throw new Error('SERVICE_KEYS_FILE required for signed journeys');
  throw new Error('No isolated signing key for '+purpose);
 }
 return keyrings[purpose];
}
// k6 open() is init-only: keys are loaded once before VU execution.
if(config.keysFile)JSON.parse(open(config.keysFile)).forEach(k=>{if(!k.status||k.status==='active'){if(keyrings[k.purpose])throw new Error('Ambiguous signing key');keyrings[k.purpose]=k;}});
export function headers(method,url,body,purpose,owner,channel,nonce) {return sign(method,url,body,keyFor(purpose),owner,channel,nonce);}
