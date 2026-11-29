import http from 'k6/http';
import {request,json} from '../http.js';
import {config} from '../config.js';
import {multipart,images} from '../data/assets.js';
const prefix='/v1/assistant';
const auth=t=>({Authorization:`Bearer ${t}`});
const enc=encodeURIComponent;
export const mobile={
 ask:(t,b,expected,settings={})=>json('POST',prefix+'/ask',b,{headers:auth(t),expected,...settings}),
 image:(t,b,n=1,settings={})=>{const form=multipart(b,Array.from({length:n},(_,i)=>({field:'image',name:i%2?'image.jpg':'image.png',type:i%2?'image/jpeg':'image/png',bytes:images[i%2]})));return request('POST',prefix+'/ask',form.body,{...settings,headers:{...auth(t),'Content-Type':form.type}});},
 turn:(t,id,c,settings={})=>request('GET',prefix+`/turns/${enc(id)}${c?'?conversation_id='+enc(c):''}`,null,{headers:auth(t),...settings,endpoint:prefix+'/turns/{request_id}'}),
 turns:(t,c)=>request('GET',prefix+'/turns?course='+enc(c||config.course),null,{headers:auth(t)}),
 conversations:(t,c)=>request('GET',prefix+'/conversations?course='+enc(c||config.course),null,{headers:auth(t)}),
 status:t=>request('GET',prefix+'/status',null,{headers:auth(t)}),
 courses:t=>request('GET',prefix+'/courses',null,{headers:auth(t)}),
 lessons:t=>request('GET',prefix+'/courses/'+enc(config.course)+'/lessons',null,{headers:auth(t),endpoint:prefix+'/courses/{course}/lessons'}),
 files:(t,settings={})=>request('GET',prefix+'/files?course='+enc(config.course),null,{headers:auth(t),...settings}),
 upload:(t,id,file)=>request('POST',prefix+'/files',{course:config.course,request_id:id,file:http.file(file.bytes,file.name,file.type)},{headers:auth(t)}),
 remove:(t,id,expected)=>request('DELETE',prefix+'/files/'+enc(id),null,{headers:auth(t),endpoint:prefix+'/files/{file_id}',expected}),
};
