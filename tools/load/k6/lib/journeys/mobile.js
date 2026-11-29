import {check} from 'k6';
import exec from 'k6/execution';
import {mobile} from '../clients/mobile.js';
import {parse} from '../schemas/index.js';
import {config} from '../config.js';
import {uuid,question,usesQuestionBank,bankQuestion} from '../data.js';
import {documents} from '../data/assets.js';
import {phase,isBackoff,currentJourney} from '../http.js';
import {Poller} from '../polling.js';
import {journeyTime,offered,completed,timedOut,serverTiming} from '../metrics.js';
export function ask(t,extra={},imageCount=0,name=null) {
 const start=Date.now(),tags={journey:name||(currentJourney()==='api'?'mobile_course':currentJourney()),phase:phase()};
 const row=usesQuestionBank && extra.question===undefined?bankQuestion('mobile'):null;
 const body={request_id:uuid(),course:config.course,question:row?row.text:(usesQuestionBank?'':question(exec.scenario.iterationInTest)),material:'course',...extra};
 if(row){
  body.question=row.text;body.course=row.course;delete body.files;delete body.lesson;delete body.lessons;
  body.material=row.lesson?'selection':'course';
  if(row.lesson)body.lessons=[row.lesson];
 }
 if(body.course===null)delete body.course;
 const deadline=start+config.pollSeconds*1000,settings={deadline,backoff:true,journey:tags.journey};
 offered.add(1,tags);
 // Reuse the idempotency id and exact selections/images on admission backoff.
 const submit=options=>imageCount?mobile.image(t,body,imageCount,{...settings,...options}):mobile.ask(t,body,undefined,{...settings,...options});
 let r=submit({}),d=null,admitted=false,waiting=false;
 const poll=new Poller(deadline,r);
 while(r){
  if(isBackoff(r))waiting=true;
  else{
   d=parse(r,'turn',true);
   if(!d || d.status!=='request_in_progress'){waiting=false;break;}
   admitted=true;waiting=true;
  }
  r=poll.next(options=>admitted?mobile.turn(t,body.request_id,body.conversation_id,{...settings,...options}):submit(options));
 }
 const ok=!!d && ['answered','answer_partial','no_sources','no_answer'].includes(d.status);
 check(d,{'question completed':()=>ok,'turn request matches':()=>!!d && d.request_id===body.request_id});
 if(ok){completed.add(1,tags);serverTiming(d,tags);}
 else if(waiting)timedOut.add(1,tags);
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
 const poll=new Poller(deadline);
 let ready=false,failed=false;
 while(true){
  const response=poll.next(options=>mobile.files(t,options));
  if(!response)break;
  if(isBackoff(response))continue;
  const page=parse(response,'files',true),f=page && page.files.find(f=>f.file_id===id);
  if(f && ['ready','indexed','active'].includes(f.status)){ready=true;break;}
  if(f && ['failed','rejected'].includes(f.status)){failed=true;break;}
 }
 check(null,{'file indexed':()=>ready});
 if(!ready && !failed)timedOut.add(1,{journey:'mobile_file',phase:phase()});
 if(ready)ask(t,{material:'selection',files:[id],question:'Explain the uploaded cornea document'},0,'mobile_file');
 parse(mobile.remove(t,id),'object',true,[202]);
}
export function followup(t){const id=uuid();ask(t,{conversation_id:id});ask(t,{conversation_id:id,question:'اشرحلي النقطة دي بالتفصيل'},0,'mobile_followup');}
