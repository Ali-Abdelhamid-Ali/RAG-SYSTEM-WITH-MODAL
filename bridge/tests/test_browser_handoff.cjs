'use strict';
const assert=require('node:assert/strict');
const {createHandoffConsumer}=require('../raven_chat_bridge/public/js/browser_auth.js');
function fixture(){
 let active=true;const calls=[],events=[],handlers={};
 const context={parent_channel:'parent',thread_channels:['thread']};
 const socket={on:(name,fn)=>{handlers[name]=fn;},connect:()=>calls.push('connect'),disconnect:()=>calls.push('disconnect')};
 const adapter={context:async()=>{calls.push('context');return context;},pending:async(channel,cursor)=>{calls.push(['pending',channel,cursor]);return {items:[{question_message_id:'source',source_revision:1}],next_cursor:null};},submit:async(body)=>{calls.push(['submit',body]);return {job_id:'job'};}};
 const consumer=createHandoffConsumer({adapter,active:()=>active,connectSocket:async()=>socket,emit:(...args)=>events.push(args)});
 return {consumer,calls,events,handlers,adapter,context,setActive:v=>active=v};
}
(async()=>{
 const f=fixture();f.setActive(false);await f.consumer.activate(f.context);assert.deepEqual(f.calls,[]);
 f.setActive(true);await f.consumer.activate(f.context);
 assert.deepEqual(f.calls.find(x=>Array.isArray(x)&&x[0]==='submit'),['submit',{channel_id:'thread',question_message_id:'source',source_revision:1}]);
 assert.equal(f.events[0][0],'raven-bridge:job-accepted');
 const before=f.calls.length;await f.handlers.raven_assistant_handoff({channel_id:'foreign',question_message_id:'other',source_revision:1});await new Promise(resolve=>setImmediate(resolve));
 assert.deepEqual(f.calls.slice(before),['context']);
 f.setActive(false);f.consumer.deactivate();const after=f.calls.length;
 f.handlers.raven_assistant_handoff({channel_id:'thread',question_message_id:'source',source_revision:1});await new Promise(resolve=>setImmediate(resolve));assert.equal(f.calls.length,after);
 const late=fixture();let release;late.adapter.submit=()=>new Promise(resolve=>{release=resolve;});
 const operation=late.consumer.activate(late.context);await new Promise(resolve=>setImmediate(resolve));late.setActive(false);late.consumer.deactivate();release({job_id:'late-job'});await operation;assert.deepEqual(late.events,[]);
 const bound=fixture();bound.adapter.pending=async()=>({items:Array.from({length:32},(_,i)=>({question_message_id:'m'+i,source_revision:1})),next_cursor:'next'});
 await assert.rejects(bound.consumer.activate(bound.context),/invalid_pending_page/);
 console.log('HANDOFF_CONSUMER_5_CASES_PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
