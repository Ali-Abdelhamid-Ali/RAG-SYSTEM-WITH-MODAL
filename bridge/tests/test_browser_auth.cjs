const {test} = require('node:test');
const assert = require('node:assert/strict');
const {createBrowserAdapter} = require(process.env.BRIDGE_BROWSER_ASSET);
const context = {schema_version:1,parent_channel:'parent',thread_channels:['thread']};
const token = value => ({access_token:value,token_type:'Bearer',expires_in:120});
const reply = (body,status=200) => ({ok:status>=200&&status<300,status,json:async()=>body});
function fixture(custom) {
 const calls=[],events=[],navigations=[];
 let serial=0;
 const adapter=createBrowserAdapter({prefix:'/assistant-api',emit:(name,detail)=>events.push({name,detail}),navigate:path=>navigations.push(path),fetch:async(url,options)=>{
   calls.push({url,options});
   if(custom){const result=await custom(url,options,calls);if(result)return result;}
   if(url.endsWith('/auth/session')&&options.method==='GET')return reply({authenticated:true,csrf_token:'csrf-secret'});
   if(url.endsWith('/auth/session')||url.endsWith('/auth/refresh'))return reply(token('access-secret-'+(++serial)));
   if(url.endsWith('/auth/logout'))return reply({logged_out:true});
   if(url.endsWith('/v1/context'))return reply(context);
   return reply({job_id:'job',status:'queued',updated_at:'now',terminal:null});
 }});
 return {adapter,calls,events,navigations};
}
test('initial handoff token remains memory-only; production context contains no identity or test-only fields',async()=>{
 const f=fixture();assert.deepEqual(await f.adapter.initialize(),context);
 assert.deepEqual(f.navigations,[]);
 assert.equal(JSON.stringify(f.events).includes('secret'),false);
 assert.equal(JSON.stringify(f.events).includes('must-not-leak'),false);
 assert.equal(JSON.stringify(f.adapter).includes('secret'),false);
 assert.deepEqual(f.calls.map(c=>c.options.credentials),['same-origin','same-origin','omit']);
 assert.equal(f.calls[1].options.headers['X-CSRF-Token'],'csrf-secret');
 assert.equal(f.calls[1].options.body,'{}');
 assert.equal(f.calls[2].options.headers.Authorization,'Bearer access-secret-1');
 assert.ok(f.calls.every(c=>c.options.redirect==='error'&&c.options.cache==='no-store'));
});
test('unauthenticated visit does not redirect or try exchange; explicit start navigates fixed path',async()=>{
 const f=fixture(async(url,options)=>url.endsWith('/auth/session')&&options.method==='GET'?reply({authenticated:false,csrf_token:null}):null);
 assert.equal(await f.adapter.initialize(),null);assert.equal(f.calls.length,1);assert.deepEqual(f.navigations,[]);
 assert.ok(f.events.every(e=>e.name==='raven-bridge:auth-required'));
 f.adapter.start();assert.deepEqual(f.navigations,['/assistant-api/auth/start']);
});
test('concurrent access handoff and refresh share one exchange',async()=>{
 const f=fixture();await Promise.all([f.adapter.context(),f.adapter.context(),f.adapter.context()]);
 assert.equal(f.calls.filter(c=>c.url.endsWith('/auth/session')&&c.options.method==='POST').length,1);
 await Promise.all([f.adapter.refresh(),f.adapter.refresh()]);
 assert.equal(f.calls.filter(c=>c.url.endsWith('/auth/refresh')).length,1);
});
test('401 concurrent requests refresh once and retry once',async()=>{
 const f=fixture(async(url,options)=>url.endsWith('/v1/context')&&options.headers.Authorization==='Bearer access-secret-1'?reply({},401):null);
 await Promise.all([f.adapter.context(),f.adapter.context()]);
 assert.equal(f.calls.filter(c=>c.url.endsWith('/auth/refresh')).length,1);
});
test('logout fences in-flight refresh before revocation and blocks future API calls',async()=>{
 let release,entered;const ready=new Promise(r=>entered=r);const gate=new Promise(r=>release=r);
 const f=fixture(async(url)=>{if(url.endsWith('/auth/refresh')){entered();await gate;return reply(token('refresh-late-secret'));}});
 await f.adapter.context();const refreshing=f.adapter.refresh();await ready;const logout=f.adapter.logout();release();
 await assert.rejects(refreshing,/session_changed/);await logout;
 const count=f.calls.length;await assert.rejects(f.adapter.context(),/authentication_required/);assert.equal(f.calls.length,count);
 assert.ok(f.calls.find(c=>c.url.endsWith('/auth/logout')));
 assert.equal(JSON.stringify(f.events).includes('secret'),false);
});
test('status body contains only job_id and rejects caller supplied identity object',async()=>{
 const f=fixture();await f.adapter.status('job');
 const call=f.calls.find(c=>c.url.endsWith('/v1/jobs/status'));assert.deepEqual(JSON.parse(call.options.body),{job_id:'job'});assert.equal(call.options.credentials,'omit');
 await assert.rejects(f.adapter.status({owner:'other'}),/invalid_job_id/);
 assert.ok(!Object.keys(f.adapter).some(k=>k.includes('token')));
});
test('reject unsafe prefix and malformed token envelopes without leakage',async()=>{
 for(const prefix of ['https://evil.invalid','//evil','/api/../evil','/a?x=y','/nested/api','/Upper','/under_score'])assert.throws(()=>createBrowserAdapter({prefix}),/invalid_prefix/);
 const f=fixture(async(url,options)=>url.endsWith('/auth/session')&&options.method==='POST'?reply({access_token:'bad-secret',token_type:'Bearer',expires_in:9999}):null);
 assert.equal(await f.adapter.initialize(),null);assert.equal(f.calls.filter(c=>c.url.endsWith('/v1/context')).length,0);assert.equal(JSON.stringify(f.events).includes('secret'),false);
});

test('accepts short remaining family lifetime without an automatic refresh loop',async()=>{
 const f=fixture(async(url,options)=>url.endsWith('/auth/session')&&options.method==='POST'?reply({access_token:'short-secret',token_type:'Bearer',expires_in:1}):null);
 assert.deepEqual(await f.adapter.initialize(),context);
 assert.equal(f.calls.filter(c=>c.url.endsWith('/auth/refresh')).length,0);
 assert.equal(f.events.filter(e=>e.name==='raven-bridge:ready').length,1);
});
test('lost refresh response fails closed without retrying refresh or leaking token',async()=>{
 const f=fixture(async(url)=>{if(url.endsWith('/auth/refresh'))throw new Error('network_failed');});
 await f.adapter.context();await assert.rejects(f.adapter.refresh(),/network_failed/);
 assert.equal(f.calls.filter(c=>c.url.endsWith('/auth/refresh')).length,1);
 assert.equal(JSON.stringify(f.events).includes('secret'),false);
 assert.ok(f.events.some(e=>e.name==='raven-bridge:auth-required'));
});

test('actual browser bootstrap is inert on peer route and fences late context on SPA exit',async()=>{
 const vm=require('node:vm'),fs=require('node:fs');
 const calls=[],events=[];let observed,releaseContext;
 const pendingContext=new Promise(resolve=>releaseContext=resolve);
 const root={location:{pathname:'/raven/dm-channel/peer',assign:()=>assert.fail('no automatic navigation')},document:{currentScript:{dataset:{apiPrefix:'/assistant-api',parentChannel:'parent',initialThread:''}},documentElement:{},addEventListener:()=>{}},fetch:async(url,options)=>{
  calls.push({url,options});
  if(url.endsWith('/auth/session')&&options.method==='GET')return reply({authenticated:true,csrf_token:'csrf'});
  if(url.endsWith('/auth/session'))return reply(token('private-access-secret'));
  if(url.endsWith('/v1/context'))return pendingContext;
 },dispatchEvent:event=>events.push(event),CustomEvent:class{constructor(type,init){this.type=type;this.detail=init.detail;}},requestAnimationFrame:fn=>fn(),addEventListener:()=>{},MutationObserver:class{constructor(fn){observed=fn;}observe(_,options){assert.deepEqual(options,{childList:true,subtree:true});}}};
 // Avoid cross-realm prototype comparisons in observer options.
 root.MutationObserver=class{constructor(fn){observed=fn;}observe(_,options){assert.equal(JSON.stringify(options),JSON.stringify({childList:true,subtree:true}));}};
 vm.runInNewContext(fs.readFileSync(process.env.BRIDGE_BROWSER_ASSET,'utf8'),{window:root});
 assert.equal(calls.length,0);
 root.location.pathname='/raven/dm-channel/parent';observed();
 await new Promise(resolve=>setImmediate(resolve));assert.equal(calls.length,3);
 root.location.pathname='/raven/dm-channel/doctor';observed();
 const count=calls.length;releaseContext(reply(context));await new Promise(resolve=>setImmediate(resolve));
 assert.equal(events.filter(e=>e.type==='raven-bridge:ready').length,0);
 await assert.rejects(root.ravenChatBridgeBrowser.context(),/assistant_inactive/);
 assert.equal(calls.length,count);
});
test('route IDs decode once, exact parent and explicitly authorized threads only',()=>{
 const {createRouteScope}=require(process.env.BRIDGE_BROWSER_ASSET);let path='/raven/dm-channel/parent';
 const route=createRouteScope({parent:'parent',thread:null,path:()=>path});assert.equal(route.active(),true);
 for(const denied of ['/raven/dm-channel/Parent','/raven/dm-channel/peer','/raven/dm-channel/parent/thread/forged','/raven/dm-channel/%2570arent']){path=denied;assert.equal(route.active(),false);}
 route.accept(context);path='/raven/dm-channel/parent/thread/thread';assert.equal(route.active(),true);
 assert.throws(()=>route.accept({...context,parent_channel:'peer'}),/native_binding_mismatch/);
});

test('reject simulation or overbroad context without exposing it',async()=>{
 for(const invalid of [{...context,test_only:true},{...context,owner_user_id:'peer'},{...context,parent_channel:''},{...context,parent_channel:'bad\n'},
   {...context,thread_channels:Array(65).fill('thread')},{...context,thread_channels:['x','x']}]){
  const f=fixture(async(url)=>url.endsWith('/v1/context')?reply(invalid):null);
  await assert.rejects(f.adapter.context(),/invalid_context_response/);
  assert.ok(!JSON.stringify(f.events).includes('peer'));
 }
});
