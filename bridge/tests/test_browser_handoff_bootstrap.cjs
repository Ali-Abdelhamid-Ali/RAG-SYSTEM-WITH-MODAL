'use strict';
const assert=require('node:assert/strict'),vm=require('node:vm'),fs=require('node:fs');
const asset=require('node:path').resolve(__dirname,'../raven_chat_bridge/public/js/browser_auth.js');
const reply=body=>({ok:true,status:200,json:async()=>body});
(async()=>{
 const calls=[],events=[],socketCalls=[],handlers={};let observer;
 const socket={on:(event,fn)=>handlers[event]=fn,connect:()=>socketCalls.push('connect'),disconnect:()=>socketCalls.push('disconnect')};
 const root={location:{pathname:'/raven/dm-channel/peer',origin:'https://campus.invalid',search:'',hash:'',assign:()=>assert.fail('unexpected login')},history:{},document:{currentScript:{dataset:{apiPrefix:'/assistant-api',parentChannel:'parent',initialThread:'',browserDispatch:'true',socketSite:'campus.invalid',socketAsset:'/assets/raven_chat_bridge/js/socket_client.js?v='+'a'.repeat(64)}},documentElement:{},addEventListener(){}},ravenChatBridgeSocketIO:(url,options)=>{socketCalls.push([url,options]);return socket;},fetch:async(url,options)=>{
  calls.push([url,options]);
  if(url.endsWith('/auth/session'))return reply(options.method==='GET'?{authenticated:true,csrf_token:'csrf'}:{access_token:'private-access',token_type:'Bearer',expires_in:120});
  if(url.endsWith('/v1/context'))return reply({schema_version:1,parent_channel:'parent',thread_channels:['thread']});
  if(url.endsWith('/v1/jobs/pending'))return reply({items:[{question_message_id:'source',source_revision:1}],next_cursor:null});
  if(url.endsWith('/v1/jobs'))return reply({job_id:'job'});
  assert.fail(url);
 },dispatchEvent:event=>events.push(event),CustomEvent:class{constructor(type,{detail}){this.type=type;this.detail=detail;}},requestAnimationFrame:fn=>fn(),addEventListener(){},MutationObserver:class{constructor(fn){observer=fn;}observe(){}}};
 vm.runInNewContext(fs.readFileSync(asset,'utf8'),{window:root});
 assert.equal(calls.length,0);assert.equal(socketCalls.length,0);
 root.location.pathname='/raven/dm-channel/parent';observer();await new Promise(resolve=>setImmediate(resolve));
 assert.equal(socketCalls[0][0],'https://campus.invalid/campus.invalid');
 assert.equal(JSON.stringify(socketCalls[0][1]),JSON.stringify({withCredentials:true,reconnectionAttempts:3,autoConnect:false}));
 const submit=calls.find(([url])=>url.endsWith('/v1/jobs'));
 assert.ok(submit);assert.equal(submit[1].credentials,'omit');assert.equal(submit[1].headers.Authorization,'Bearer private-access');assert.deepEqual(JSON.parse(submit[1].body),{channel_id:'thread',question_message_id:'source',source_revision:1});
 assert.equal(JSON.stringify(events).includes('private-access'),false);
 root.location.pathname='/raven/dm-channel/doctor';observer();const count=calls.length;
 assert.equal(socketCalls.at(-1),'disconnect');handlers.raven_assistant_handoff({channel_id:'thread',question_message_id:'source',source_revision:1});await new Promise(resolve=>setImmediate(resolve));assert.equal(calls.length,count);
 console.log('ACTUAL_BOOTSTRAP_DIRECT_HANDOFF_PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
