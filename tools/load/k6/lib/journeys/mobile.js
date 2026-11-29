import {check,sleep} from 'k6';
import exec from 'k6/execution';
import {mobile} from '../clients/mobile.js';
import {parse} from '../schemas/index.js';
import {config} from '../config.js';
import {uuid,question} from '../data.js';
import {documents} from '../data/assets.js';
import {retryAfter,phase} from '../http.js';
import {journeyTime,offered,completed,timedOut,serverTiming} from '../metrics.js';
export function ask(t,extra={},imageCount=0,name='mobile_course') {
 const start=Date.now(), tags={journey:name,phase:phase()};
 const body={request_id:uuid(),course:config.course,question:question(exec.scenario.iterationInTest),material:'course',...extra};
 if(body.course===null)delete body.course;
 offered.add(1,tags);
 let r=imageCount?mobile.image(t,body,imageCount):mobile.ask(t,body);
 let d=parse(r,'turn',true);
 const deadline=start+config.pollSeconds*1000;
 while(d && d.status==='request_in_progress' && Date.now()<deadline){
  const wait=retryAfter(r,config.pollInterval);
  if(Date.now()+wait*1000>=deadline)break;
  sleep(wait);r=mobile.turn(t,body.request_id,body.conversation_id);d=parse(r,'turn',true);
 }
 const ok=!!d && ['answered','answer_partial','no_sources','no_answer'].includes(d.status);
 check(d,{'question completed':()=>ok,'turn request matches':()=>!!d && d.request_id===body.request_id});
 if(ok){completed.add(1,tags);serverTiming(d,tags);}else if(d && d.status==='request_in_progress')timedOut.add(1,tags);
 journeyTime.add(Date.now()-start,tags);
 return d;
}
export function browse(t){
 parse(mobile.status(t),'status',true);parse(mobile.courses(t),'courses',true);parse(mobile.lessons(t),'lessons',true);
 parse(mobile.turns(t),'turns',true);parse(mobile.conversations(t),'conversations',true);parse(mobile.files(t),'files',true);
}
export function fileJourney(t,index=0){
 const d=parse(mobile.upload(t,uuid(),documents[index]),'files',true,[202]);
 if(!d || !d.files.length){check(null,{'upload returned file':()=>false});return;}
 const id=d.files[0].file_id,deadline=Date.now()+config.pollSeconds*1000;
 let ready=false;
 while(Date.now()<deadline){const page=parse(mobile.files(t),'files',true);const f=page && page.files.find(f=>f.file_id===id);if(f && ['ready','indexed','active'].includes(f.status)){ready=true;break;}if(f && ['failed','rejected'].includes(f.status))break;sleep(1);}
 check(null,{'file indexed':()=>ready});
 if(ready)ask(t,{material:'selection',files:[id],question:'Explain the uploaded cornea document'},0,'mobile_file');
 parse(mobile.remove(t,id),'object',true,[202]);
}
export function followup(t){const id=uuid();ask(t,{conversation_id:id});ask(t,{conversation_id:id,question:'اشرحلي النقطة دي بالتفصيل'},0,'mobile_followup');}
