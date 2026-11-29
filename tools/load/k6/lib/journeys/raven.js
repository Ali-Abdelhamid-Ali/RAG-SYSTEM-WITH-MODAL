import {check,sleep} from 'k6';
import {actor} from '../auth.js';
import {raven} from '../clients/raven.js';
import {parse} from '../schemas/index.js';
import {documents,images} from '../data/assets.js';
import {config} from '../config.js';
import {phase} from '../http.js';
import {journeyTime,offered,completed,timedOut,placeholders} from '../metrics.js';
const commands=['/مواد','/مادة 1','/دروس','/درس 1','/ملفاتي','/ملف 1','/امسح','/عام','/مساعدة'];
export function commandJourney(t){const {student}=actor(t);for(const text of commands)sendAndWait(t,{text},false);}
export function sendAndWait(t,body={text:'اشرح وظيفة القرنية'},answer=true){
 const {student,owner}=actor(t),start=Date.now(),tags={journey:answer?'raven_question':'raven_command',phase:phase()};
 const previous=parse(raven.read(student),'raven');
 let cursor=previous?previous.cursor:'';
 const posted=parse(raven.send(student,body),'raven',false,[201]);
 if(!posted)return null;
 const root=posted.messages.find(m=>m.message_type==='Text') || posted.messages[0];
 if(body.edit)parse(raven.edit(student,root.name,body.edit),'object');
 if(answer)offered.add(1,tags);
 const seen=new Set();let pending=false,done=false;
 while(Date.now()<start+config.pollSeconds*1000){
  const d=parse(raven.read(student,cursor),'raven');
  if(d){cursor=d.cursor;for(const row of d.messages){
   if(row.owner===owner)continue;
   const text=row.content||row.text||'';
   if(text.includes('⏳')){pending=true;placeholders.add(1,tags);}
   const file=body.message_type==='File';
   if(file ? text.includes('✅') : (!text.includes('⏳') && text.trim() && (!answer || pending)))done=true;
   seen.add(row.name);
  }}
  if(done)break;sleep(config.pollInterval);
 }
 check(null,{'Raven delivered':()=>done,'Raven placeholder before answer':()=>!answer||pending});
 if(answer){if(done)completed.add(1,tags);else timedOut.add(1,tags);}
 journeyTime.add(Date.now()-start,tags);
 return root;
}
export function ravenImage(t){return sendAndWait(t,{batch:[{text:'اشرح الصورة'},{message_type:'Image',filename:'image.png'}]});}
export function ravenFile(t){const {student}=actor(t);sendAndWait(t,{text:'/مادة 1'},false);sendAndWait(t,{message_type:'File',filename:'sample.txt'},false);}
export function ravenThread(t){return sendAndWait(t,{text:'Explain refraction in this thread',thread:true});}
export function ravenEdited(t){return sendAndWait(t,{text:'Explain retina',edit:'Explain cornea instead'});}
export function ravenBurst(t){for(let i=0;i<3;i++)sendAndWait(t,{text:`Explain cornea ${i}`});}

export function ravenQuestion(t){sendAndWait(t,{text:'/مادة 1'},false);return sendAndWait(t);}
