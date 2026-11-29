import {token} from './auth.js';
import {ask,browse,fileJourney,followup} from './journeys/mobile.js';
import {sendAndWait,commandJourney,ravenImage,ravenFile,ravenThread,ravenEdited,ravenBurst,ravenQuestion} from './journeys/raven.js';
import {ingestion,administration} from './journeys/library.js';
import {chats} from './journeys/chats.js';
import {mixed,protections,sharedLimit,queueProtection} from './journeys/protections.js';
import {gateway} from './clients/gateway.js';
import {health} from './clients/health.js';
import exec from 'k6/execution';
import {sleep} from 'k6';
import {phaseClock,journeyTotal} from './metrics.js';
import {phase,phaseBounds,setJourney} from './http.js';
import {config} from './config.js';
import {mobile} from './clients/mobile.js';
// A selection must name a real lesson of the course: read the course's own lesson list once per VU
// (LESSON overrides), so the selection never depends on a naming convention.
let selectionLesson=__ENV.LESSON||null;
function realLesson(t){
 if(selectionLesson)return selectionLesson;
 try{
  const body=JSON.parse(mobile.lessons(t).body||'{}');const data=(body.message&&body.message.data)||body.data||{};
  for(const chapter of data.chapters||[])for(const lesson of chapter.lessons||[])if(lesson.has_material){selectionLesson=lesson.lesson;return selectionLesson;}
 }catch(_){/* fall through to the course */}
 return null;
}
export const journeys={
 mobile_none:t=>ask(t,{course:null,material:'none'},0,'mobile_none'),
 mobile_course:t=>ask(t),mobile_selection:t=>{const lesson=realLesson(t);return lesson?ask(t,{material:'selection',lessons:[lesson]},0,'mobile_selection'):ask(t,{},0,'mobile_selection');},
 mobile_images:t=>{for(let n=1;n<=4;n++)ask(t,{},n,'mobile_images');},
 mobile_image_only:t=>ask(t,{course:null,material:'none',question:''},1,'mobile_image_only'),
 mobile_file:fileJourney,mobile_browse:browse,mobile_followup:followup,
 raven_question:ravenQuestion,raven_commands:commandJourney,raven_thread:ravenThread,raven_image:ravenImage,
 raven_file:ravenFile,raven_edit:ravenEdited,raven_burst:ravenBurst,mixed,shared_limit:sharedLimit,
 ingestion,admin:administration,chats,gateway,health,
};
const weights=JSON.parse(config.mix);
const entries=Object.entries(weights);
if(!entries.length || entries.some(([name,w])=>!journeys[name]||!Number.isFinite(w)||w<=0))throw new Error('Invalid MIX');
const total=entries.reduce((n,[_,w])=>n+w,0);
export function mix(){let p=Math.random()*total;for(const [name,w] of entries){p-=w;if(p<=0)return execute(name,token());}}
function execute(name,t){const start=Date.now(),previous=setJourney(name);try{return journeys[name](t);}finally{setJourney(previous);journeyTotal.add(Date.now()-start,{journey:name,phase:phase()});}}
export function run(profile){
 const [start,end]=phaseBounds();
 phaseClock.add(exec.instance.currentTestRunDuration,{phase:phase(),phase_start_ms:String(start),phase_end_ms:String(end)});
 if(['contract','contract-all'].includes(profile)){let i=0;for(const [name,fn] of Object.entries(journeys)){if(['shared_limit'].includes(name))continue;execute(name,token(i++));}return;}
 if(profile==='recovery'){health();sleep(5);return;}
 if(profile==='smoke')return journeys.mobile_course(token());
 if(profile==='raven-load')return ravenQuestion(token());
 if(profile==='gateway')return gateway();
 if(profile==='mixed-channels')return sharedLimit(token());
 if(profile==='protections'){protections(token());return queueProtection(token());}
 if(profile==='ingestion-under-load'){ingestion(token());return ask(token());}
 return mix();
}
