'use strict';
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
const {webcrypto}=require('node:crypto');
const source=fs.readFileSync(process.argv[2],'utf8');
assert(!/localStorage|sessionStorage|document\.cookie|console\./.test(source.replace(/\/\*[^]*?\*\//g,'')));
const family='10000000-0000-4000-8000-000000000001',tx='20000000-0000-4000-8000-000000000002';
const calls=[],listeners={};let rotation=0,failNative=false,reuse=false;
const response=value=>{let sent=false;return {ok:true,headers:{get:()=> 'application/json'},body:{getReader:()=>({read:async()=>sent?{done:true}:(sent=true,{done:false,value:new TextEncoder().encode(JSON.stringify(value))}),cancel:async()=>{},releaseLock:()=>{}})}};};
const F={contract:'assistant-v2.1',profile:'full-r1'};
const root={setTimeout,clearTimeout,AbortController,TextDecoder,crypto:webcrypto,btoa:value=>Buffer.from(value,'binary').toString('base64'),frappe:{csrf_token:'native-csrf'},
 addEventListener:(key,fn)=>{listeners[key]=fn;},fetch:async(path,options)=>{
  assert.equal(options.credentials,'same-origin');assert.equal(options.redirect,'error');assert.equal(options.cache,'no-store');
  assert(!('Cookie' in options.headers));assert(!('Authorization' in options.headers));
  const body=JSON.parse(options.body);calls.push({path,body,headers:options.headers});
  if(path.startsWith('/api/method/')){
   assert.equal(options.headers['X-Frappe-CSRF-Token'],'native-csrf');
   assert(!('code' in body));assert(!('verifier' in body));assert(!('owner' in body));assert(!('sid' in body));
   if(failNative)throw Error('synthetic');
   return response({message:path.endsWith('.logout')?{family_id:family,revoked:true,preserve_durable_data:true}:
    {transaction_id:tx,family_id:family,code:'c'.repeat(43),issued_at_ms:10000,expires_at_ms:70000}});
  }
  assert(path.startsWith('/assistant-api/v2/auth/'));
  assert(!('X-Frappe-CSRF-Token' in options.headers));
  if(path.endsWith('/start'))return response({...F,domain:'browser.auth-start-receipt',transaction_id:tx,nonce:'n'.repeat(43),issued_at_ms:10000,expires_at_ms:310000,transaction_transport:'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/'});
  if(path.endsWith('/logout')){assert.equal(options.headers['X-Assistant-CSRF'],'s'.repeat(43));return response({...F,domain:'browser.logout-receipt',family_id:family,request_id:body.request_id,revocation_id:'synthetic',clear_refresh_cookie:true,pending_starts_revoked:true,preserve_durable_data:true});}
  if(path.endsWith('/refresh')&&reuse)return response({...F,domain:'browser.refresh-reuse',family_id:family,consumed_rotation:rotation,revocation_id:'synthetic-revoke',family_revoked:true,rebootstrap_required:true,preserve_durable_data:true});
  assert(path.endsWith('/exchange')||path.endsWith('/refresh'));
  const exchange=body.exchange||body;
  assert.equal(exchange.code,'c'.repeat(43));assert.equal(exchange.verifier.length,43);
  if(body.exchange){assert.equal(options.headers['X-Assistant-CSRF'],'s'.repeat(43));assert.equal(body.family_id,family);}
  rotation++;
  return response({...F,domain:'browser.token-receipt',family_id:family,access_token:'a'.repeat(43),rotation_revision:rotation,
   issued_at_ms:10000,access_expires_at_ms:130000,family_expires_at_ms:910000,access_expires_in_seconds:120,
   refresh_absolute_lifetime_seconds:900,csrf_token:'s'.repeat(43),refresh_transport:'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/'});
 }};
vm.runInNewContext(source,{window:root,TextEncoder,Uint8Array,Error,Promise,Object,JSON,Number,Array,String,Date:{now:()=>10000}});
function streamingProbe() {
 const timers=new Map();let serial=0,mode='ok',cancelled=0,aborted=0,headersSeen=false,bodySeen=false;
 const probe={...root,setTimeout:fn=>{const id=++serial;timers.set(id,fn);return id;},clearTimeout:id=>timers.delete(id)};
 probe.fetch=async(path,options)=>{
  options.signal.addEventListener('abort',()=>{aborted++;});
  if(mode==='ok'||!path.endsWith('/start'))return root.fetch(path,options);
  if(mode==='headers-hang')return new Promise((resolve,reject)=>options.signal.addEventListener('abort',()=>reject(Error('private-header-canary'))));
  headersSeen=true;let index=0,release;
  const valid={...F,domain:'browser.auth-start-receipt',transaction_id:tx,nonce:'n'.repeat(43),issued_at_ms:10000,expires_at_ms:310000,transaction_transport:'HttpOnly-Secure-SameSiteStrict-__Host-cookie-Path-/'};
  let data;
  if(mode==='exact-cap') {const text=JSON.stringify(valid);data=new TextEncoder().encode(text+' '.repeat(16384-new TextEncoder().encode(text).length));}
  else if(mode==='oversize')data=new Uint8Array(16385);
  else if(mode==='invalid-utf8')data=Uint8Array.from([0xc3,0x28]);
  else data=new TextEncoder().encode('private-invalid-json-canary');
  return {ok:true,headers:{get:()=> 'application/json'},body:{getReader:()=>({
   read:async()=>{bodySeen=true;if(mode==='body-hang')return new Promise(resolve=>{release=resolve;});if(mode==='read-error')throw Error('private-read-canary');if(index++)return {done:true};return {done:false,value:data};},
   cancel:async()=>{cancelled++;if(release)release({done:true});},releaseLock:()=>{}
  })}};
 };
 vm.runInNewContext(source,{window:probe,TextEncoder,Uint8Array,Error,Promise,Object,JSON,Number,Array,String,Date:{now:()=>10000}});
 return {probe,setMode:value=>{mode=value;},get timers(){return timers.size;},get bodySeen(){return bodySeen;},get headersSeen(){return headersSeen;},get cancelled(){return cancelled;},get aborted(){return aborted;},fire:()=>{const entries=[...timers.entries()];for(const [id,fn] of entries){timers.delete(id);fn();}}};
}
async function until(predicate) {for(let attempt=0;attempt<2000&&!predicate();attempt++)await new Promise(setImmediate);assert(predicate(),'portable fixture did not reach bounded wait');}
async function streamingCases() {
 for(const mode of ['headers-hang','body-hang','oversize','invalid-utf8','invalid-json','read-error']){
  const h=streamingProbe();await h.probe.AssistantFullAuth.login();assert.equal(h.probe.AssistantFullAuth.status().authenticated,true);
  h.setMode(mode);
  const rejection=assert.rejects(h.probe.AssistantFullAuth.refresh(),error=>error.message==='Full authentication unavailable');
  if(mode==='headers-hang'){await until(()=>h.timers===1);h.fire();}
  else if(mode==='body-hang'){await until(()=>h.bodySeen);assert(h.headersSeen&&h.timers===1);h.fire();}
  await rejection;
  assert.equal(h.probe.AssistantFullAuth.status().authenticated,false);
  assert.equal(h.probe.AssistantFullAuth.status().family_id,null);
  assert.equal(h.timers,0);assert(h.aborted>=1);
  if(mode!=='headers-hang')assert(h.cancelled>=1);
  h.setMode('ok');await h.probe.AssistantFullAuth.login();assert.equal(h.probe.AssistantFullAuth.status().authenticated,true);
  h.probe.AssistantFullAuth.status(); // No raw data or credentials in assertions/output.
 }
 const exact=streamingProbe();exact.setMode('exact-cap');await exact.probe.AssistantFullAuth.login();
 assert.equal(exact.probe.AssistantFullAuth.status().authenticated,true);assert.equal(exact.cancelled,0);assert.equal(exact.timers,0);
}
(async()=>{
 assert.equal(root.AssistantFullAuth.status().authenticated,false);
 await root.AssistantFullAuth.login();assert.equal(root.AssistantFullAuth.status().authenticated,true);
 assert(!JSON.stringify(root.AssistantFullAuth.status()).includes('a'.repeat(43)));
 const native=calls.find(c=>c.path.endsWith('.bootstrap'));
 const exchange=calls.find(c=>c.path.endsWith('/exchange'));
 assert.equal(native.body.pkce_challenge,Buffer.from(await webcrypto.subtle.digest('SHA-256',new TextEncoder().encode(exchange.body.verifier))).toString('base64url'));
 await root.AssistantFullAuth.refresh();assert.equal(root.AssistantFullAuth.status().rotation_revision,2);
 await root.AssistantFullAuth.logout();assert.equal(root.AssistantFullAuth.status().authenticated,false);
 await root.AssistantFullAuth.login();reuse=true;
 await assert.rejects(root.AssistantFullAuth.refresh(),/Full authentication unavailable/);
 assert.equal(root.AssistantFullAuth.status().authenticated,false);
 assert(calls.filter(c=>c.path.endsWith('.logout')).length>=2);reuse=false;
 await root.AssistantFullAuth.login();listeners.pagehide();assert.equal(root.AssistantFullAuth.status().authenticated,false);
 failNative=true;await assert.rejects(root.AssistantFullAuth.login(),/Full authentication unavailable/);
 assert.equal(root.AssistantFullAuth.status().authenticated,false);
 failNative=false;await streamingCases();
 process.stdout.write('Full auth portable fixtures passed\n');
})().catch(()=>{process.stderr.write('Full auth portable fixture failed\n');process.exitCode=1;});
