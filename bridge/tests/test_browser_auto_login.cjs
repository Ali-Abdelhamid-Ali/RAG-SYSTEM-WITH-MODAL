const {test}=require('node:test');
const assert=require('node:assert/strict');
const vm=require('node:vm'),fs=require('node:fs');
const asset=process.env.BRIDGE_BROWSER_ASSET;
const {createRouteScope}=require(asset);
const response=(body,status=200)=>({ok:status>=200&&status<300,status,json:async()=>body});
async function bootstrap({path='/raven/dm-channel/parent',thread='',hash='',answer={authenticated:false,csrf_token:null},status=200,onEvent}={}) {
 const calls=[],navigations=[],events=[],replaced=[];let observed;
 const root={location:{pathname:path,search:'',hash,assign:value=>navigations.push(value)},history:{state:null,replaceState:(_,__,url)=>{replaced.push(url);root.location.hash='';}},document:{currentScript:{dataset:{parentChannel:'parent',initialThread:thread,apiPrefix:'/assistant-api'}},documentElement:{},addEventListener(){}},fetch:async(url,options)=>{calls.push({url,options});return response(answer,status);},CustomEvent:class{constructor(name,init){this.type=name;this.detail=init.detail;}},dispatchEvent:event=>{events.push(event);if(onEvent)onEvent(root,event);},requestAnimationFrame:fn=>fn(),addEventListener(){},MutationObserver:class{constructor(callback){observed=callback;}observe(){}}};
 vm.runInNewContext(fs.readFileSync(asset,'utf8'),{window:root});
 await new Promise(resolve=>setImmediate(resolve));
 return {root,calls,navigations,events,replaced,observe:()=>observed()};
}
test('own assistant missing session starts existing OAuth once, peer stays inert',async()=>{
 const peer=await bootstrap({path:'/raven/dm-channel/peer'});assert.equal(peer.calls.length,0);assert.deepEqual(peer.navigations,[]);
 const own=await bootstrap();assert.deepEqual(own.navigations,['/assistant-api/auth/start']);
 own.root.location.pathname='/raven/dm-channel/peer';own.observe();own.root.location.pathname='/raven/dm-channel/parent';own.observe();await new Promise(resolve=>setImmediate(resolve));
 assert.deepEqual(own.navigations,['/assistant-api/auth/start']);
});
test('only server-bound current thread becomes an encoded navigation intent',async()=>{
 const own=await bootstrap({path:'/raven/dm-channel/parent/thread/native%20thread',thread:'native thread'});
 assert.deepEqual(own.navigations,['/assistant-api/auth/start?thread=native%20thread']);
 const forged=await bootstrap({path:'/raven/dm-channel/parent/thread/foreign',thread:'allowed'});assert.deepEqual(forged.navigations,[]);assert.equal(forged.calls.length,0);
});
test('callback return marker fences cookie-blocked redirects and is removed',async()=>{
 const value=await bootstrap({hash:'#raven-assistant-auth-return'});
 assert.deepEqual(value.navigations,[]);assert.deepEqual(value.replaced,['/raven/dm-channel/parent']);assert.equal(value.root.location.hash,'');
});
for(const sample of [{status:503},{status:403},{status:401},{answer:{unexpected:true}},{answer:{authenticated:false,csrf_token:'invalid'}}]) {
 test('no automatic login for service error or malformed session '+JSON.stringify(sample),async()=>{
  const value=await bootstrap(sample);assert.deepEqual(value.navigations,[]);
 });
}
test('route exit during missing-session event prevents navigation',async()=>{
 const value=await bootstrap({onEvent:(root,event)=>{if(event.type==='raven-bridge:auth-required')root.location.pathname='/raven/dm-channel/peer';}});
 assert.deepEqual(value.navigations,[]);
});
test('fresh native context removes revoked initial thread from active routes',()=>{
 const route=createRouteScope({parent:'parent',thread:'revoked',path:()=>'/raven/dm-channel/parent/thread/revoked'});
 assert.equal(route.active(),true);route.accept({parent_channel:'parent',thread_channels:[]});assert.equal(route.active(),false);
});
