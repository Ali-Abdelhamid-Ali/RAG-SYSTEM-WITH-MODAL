import { check } from 'k6';
import { askFlow, summary } from '../lib/workload.js';
import { options as makeOptions } from '../lib/options.js';
import { client } from '../lib/client.js';
import { envelope } from '../lib/checks.js';
import { uuid } from '../lib/data.js';
export const options=makeOptions('contract');
export default function () {
 const {t}=askFlow();
 let d=envelope(client.status(t),'status'); check(d,{'status: schema':x=>!!x && typeof x.assistant_grounded==='boolean'});
 d=envelope(client.courses(t),'courses'); check(d,{'courses: schema':x=>!!x && Array.isArray(x.courses)});
 d=envelope(client.turns(t,__ENV.COURSE),'turns'); check(d,{'turns: schema':x=>!!x && Array.isArray(x.turns)});
 const course=__ENV.COURSE;
 if (!course) { check(null,{'COURSE required for lessons and files':()=>false}); return; }
 d=envelope(client.lessons(t,course),'lessons'); check(d,{'lessons: schema':x=>!!x && x.course===course && Array.isArray(x.chapters)});
 d=envelope(client.files(t,course),'files'); check(d,{'files: schema':x=>!!x && x.course===course && Array.isArray(x.files)});
 if (__ENV.CONTRACT_FILES_WRITE === '1') {
   const id=uuid(); d=envelope(client.upload(t,course,id),'files upload',202);
   check(d,{'files upload: schema':x=>!!x && x.request_id===id && Array.isArray(x.files) && x.files.length===1 && typeof x.files[0].file_id==='string'});
   if(d && d.files && d.files[0] && d.files[0].file_id) { const file=d.files[0].file_id; d=envelope(client.remove(t,file),'files delete',202); check(d,{'files delete: schema':x=>!!x && x.file_id===file && x.status==='deleting'}); }
 } else check(null,{'CONTRACT_FILES_WRITE=1 required for upload/delete':()=>false});
}
export const handleSummary=summary;
