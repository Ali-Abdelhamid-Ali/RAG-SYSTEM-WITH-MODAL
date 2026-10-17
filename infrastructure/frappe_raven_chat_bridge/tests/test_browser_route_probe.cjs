'use strict';
const assert=require('node:assert/strict');
const {createRouteScope,createBrowserAdapter}=require('../raven_chat_bridge/public/js/browser_auth.js');
(async()=>{
 let path='/raven/dm-channel/parent';
 const route=createRouteScope({parent:'parent',path:()=>path});
 route.accept({parent_channel:'parent',thread_channels:[]});
 path='/raven/dm-channel/parent/thread/new-thread';
 assert.equal(route.active(),false);const token=route.beginProbe();assert.ok(token);assert.equal(route.beginProbe(),null);assert.equal(route.credentialsActive(),true);
 let contextCalls=0;let resolveContext;const events=[];
 const fetch=async(url,init)=>({ok:true,status:200,json:async()=>{
  if(url.endsWith('/auth/session'))return init.method==='GET'?{authenticated:true,csrf_token:'csrf'}:{access_token:'opaque',token_type:'Bearer',expires_in:120};
  if(url.endsWith('/v1/context')){contextCalls++;return new Promise(resolve=>{resolveContext=resolve;});}
  throw Error('business operation during probe');
 }});
 const adapter=createBrowserAdapter({fetch,active:route.credentialsActive,businessActive:route.active,acceptContext:route.accept,emit:(...args)=>events.push(args)});
 const operation=adapter.initialize();await new Promise(resolve=>setImmediate(resolve));
 await assert.rejects(adapter.submit({channel_id:'new-thread',question_message_id:'m',source_revision:1}),/assistant_inactive/);
 assert.equal(events.length,0);resolveContext({schema_version:1,parent_channel:'parent',thread_channels:['new-thread']});await operation;route.endProbe(token);
 assert.equal(contextCalls,1);assert.equal(route.active(),true);assert.equal(events[0][0],'raven-bridge:ready');
 path='/raven/dm-channel/parent/thread/foreign';const foreign=route.beginProbe();assert.ok(foreign);route.accept({parent_channel:'parent',thread_channels:['new-thread']});route.endProbe(foreign);assert.equal(route.active(),false);assert.equal(route.beginProbe(),null);
 for(const bad of ['/raven/dm-channel/peer/thread/a','/raven/dm-channel/doctor','/raven/dm-channel/parent/thread/%2Fsecret','/raven/dm-channel/parent/thread/%252Fsecret']){path=bad;assert.equal(route.beginProbe(),null);assert.equal(route.credentialsActive(),false);}
 path='/raven/dm-channel/parent/thread/another';assert.ok(route.beginProbe());route.forget();assert.equal(route.credentialsActive(),false);assert.equal(route.beginProbe(),null);
 // A route exit invalidates the credential scope while an old result is pending.
 path='/raven/dm-channel/parent';route.accept({parent_channel:'parent',thread_channels:[]});path='/raven/dm-channel/parent/thread/late';const lateToken=route.beginProbe();const late=adapter.initialize();await new Promise(resolve=>setImmediate(resolve));
 path='/raven/dm-channel/peer';adapter.deactivate();const previous=events.length;resolveContext({schema_version:1,parent_channel:'parent',thread_channels:['late']});await late;route.endProbe(lateToken);assert.equal(events.length,previous);assert.equal(route.active(),false);
 console.log('BOUNDED_OWN_PARENT_PROBE_PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
