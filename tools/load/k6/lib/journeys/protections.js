import {check} from 'k6';
import {mobile} from '../clients/mobile.js';
import {raven} from '../clients/raven.js';
import {actor} from '../auth.js';
import {ask} from './mobile.js';
import {uuid} from '../data.js';
import {request} from '../http.js';
import {retryAfter,isBackoff,phase} from '../http.js';
import {Poller} from '../polling.js';
import {parse} from '../schemas/index.js';
import {timedOut} from '../metrics.js';
import {config} from '../config.js';
export function mixed(t){const {student}=actor(t);ask(t);raven.send(student,{text:'/عام'});raven.send(student,{text:'Explain cornea'});}
export function protections(t){
 let r=mobile.ask('invalid-load-token',{request_id:uuid(),question:'test',material:'none'},[401]);
 check(r,{'invalid token 401':x=>x.status===401});
 for(let i=0;i<12;i++){r=mobile.ask(t,{request_id:uuid(),question:'Explain cornea',material:'none'},[200,429,503]);}
 check(r,{'student limit 429':x=>x.status===429,'Retry-After valid':x=>retryAfter(x,-1)>=0});
 r=mobile.ask(t,{request_id:uuid(),material:'selection'},[417]);check(r,{'invalid selection 417':x=>x.status===417});
 r=mobile.remove(t,config.foreignFile,[404]);check(r,{'foreign file 404':x=>x.status===404});
}
export function sharedLimit(t){
 const {student}=actor(t);
 for(let i=0;i<5;i++)ask(t,{material:'none'},0,'mixed_limit');
 for(let i=0;i<5;i++)raven.send(student,{text:`Explain cornea ${i}`});
 // Inbox acceptance is asynchronous: give all five Raven questions time to arrive.
 const end=Date.now()+config.pollSeconds*1000,poll=new Poller(end);
 let noticed=false;
 while(true){
  const response=poll.next(options=>raven.read(student,'',options));
  if(!response)break;
  if(isBackoff(response))continue;
  const d=parse(response,'raven');
  const ids=new Set((d?d.messages:[]).filter(m=>m.owner!==actor(t).owner && (m.content||'').includes('⏳')).map(m=>m.name));
  if(ids.size>=5){noticed=true;break;}
 }
 if(!noticed)timedOut.add(1,{journey:'shared_limit',phase:phase()});
 check(null,{'five Raven questions accepted':()=>noticed});
 const r=mobile.ask(t,{request_id:uuid(),question:'Limit probe',material:'none'},[429]);
 check(r,{'shared channel limit 429':x=>x.status===429});
}
export function queueProtection(t){
 if(!config.protectionQueueFull){check(null,{'queue-full fixture must be armed by orchestrator':()=>false});return;}
 const r=mobile.ask(t,{request_id:uuid(),question:'Queue capacity probe',material:'none'},[503]);
 check(r,{'queue full 503':x=>x.status===503,'queue Retry-After':x=>retryAfter(x,-1)>=0});
}
