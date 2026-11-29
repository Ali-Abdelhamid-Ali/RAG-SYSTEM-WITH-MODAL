import {check} from 'k6';
import {actor} from '../auth.js';
import {raven} from '../clients/raven.js';
import {parse} from '../schemas/index.js';
import {config} from '../config.js';
import {usesQuestionBank,bankQuestion} from '../data.js';
import {phase,isBackoff,currentJourney} from '../http.js';
import {Poller} from '../polling.js';
import {ReplyTracker} from './raven_reply.js';
import {journeyTime,offered,completed,timedOut,placeholders,protection} from '../metrics.js';
const commands=['/مواد','/مادة 1','/دروس','/درس 1','/ملفاتي','/ملف 1','/امسح','/عام','/مساعدة'];
export function commandJourney(t){for(const text of commands){if(!sendAndWait(t,{text},false))break;}}
export function sendAndWait(t,body={text:'اشرح وظيفة القرنية'},answer=true,capture=false){
 const {student,owner}=actor(t),start=Date.now();
 const tags={journey:currentJourney()==='api'?(answer?'raven_question':'raven_command'):currentJourney(),phase:phase()};
 const deadline=start+config.pollSeconds*1000,settings={deadline,journey:tags.journey,backoff:true};
 const before=raven.read(student,'',settings),previous=isBackoff(before)?null:parse(before,'raven');
 let cursor=previous?previous.cursor:'';
 const posted=parse(raven.send(student,body,settings),'raven',false,[201]);
 if(!posted || !posted.messages.length)return null;
 const root=posted.messages.find(m=>m.message_type==='Text') || posted.messages[0];
 if(body.edit)parse(raven.edit(student,root.name,body.edit,settings),'object');
 if(answer)offered.add(1,tags);
 const tracker=new ReplyTracker(root,owner,previous?previous.messages:[],body.message_type==='File');
 const poll=new Poller(deadline,before);
 let countedPlaceholder=false;
 while(!tracker.done){
  // Once pinned, read that exact message so in-place edits cannot be missed.
  // Alternate with the event feed to see a separate terminal notice too.
  const direct=tracker.messageId && !tracker.readEventsNext;
  const response=poll.next(options=>direct?raven.message(tracker.messageId,{...settings,...options}):raven.read(student,cursor,{...settings,...options}));
  if(!response)break;
  if(isBackoff(response))continue;
  const d=parse(response,direct?'object':'raven');
  if(d){
   if(direct)tracker.observe(d.message?[d.message]:[]);
   else{cursor=d.cursor;tracker.observe(d.messages);}
  }
  tracker.readEventsNext=!!direct;
  if(tracker.sawPlaceholder && !countedPlaceholder){placeholders.add(1,tags);countedPlaceholder=true;}
 }
 check(null,{'Raven delivered':()=>tracker.done});
 if(tracker.notice)protection.add(1,{...tags,reason:'raven_notice'});
 if(!tracker.done)timedOut.add(1,tags);
 if(answer && tracker.done)completed.add(1,tags);
 journeyTime.add(Date.now()-start,tags);
 return tracker.done?(capture?tracker.message:root):null;
}
export function ravenImage(t){return sendAndWait(t,{batch:[{text:'اشرح الصورة'},{message_type:'Image',filename:'image.png'}]});}
export function ravenFile(t){if(!sendAndWait(t,{text:'/مادة 1'},false))return null;sendAndWait(t,{message_type:'File',filename:'sample.txt'},false);}
export function ravenThread(t){return sendAndWait(t,{text:'Explain refraction in this thread',thread:true});}
export function ravenEdited(t){return sendAndWait(t,{text:'Explain retina',edit:'Explain cornea instead'});}
export function ravenBurst(t){for(let i=0;i<3;i++){if(!sendAndWait(t,{text:`Explain cornea ${i}`}))break;}}
export function ravenQuestion(t){
 if(!usesQuestionBank){if(!sendAndWait(t,{text:'/مادة 1'},false))return null;return sendAndWait(t);}
 const row=bankQuestion('raven');
 const menu=sendAndWait(t,{text:'/مواد'},false,true);
 if(!menu)throw new Error('Raven course menu unavailable');
 const normalize=s=>String(s).toLowerCase().replace(/[^a-z0-9]+/g,' ').trim();
 const lines=String(menu.content||menu.text||'').replace(/<br\s*\/?>/gi,'\n').replace(/<[^>]*>/g,'').split('\n');
 const wanted=normalize(row.course),matches=[];
 for(const line of lines){const match=/^\s*(\d+)\.\s*(.*?)(?:\s*✅)?\s*$/.exec(line);if(match && normalize(match[2])===wanted)matches.push(match[1]);}
 if(matches.length!==1)throw new Error(`Raven course menu cannot uniquely select ${row.course}`);
 if(!sendAndWait(t,{text:`/مادة ${matches[0]}`},false))throw new Error('Raven course selection failed');
 return sendAndWait(t,{text:row.text});
}
