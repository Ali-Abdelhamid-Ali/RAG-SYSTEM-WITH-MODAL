import {json,request} from '../http.js';
import {config} from '../config.js';
import encoding from 'k6/encoding';
const path=s=>'/_load/raven/dm/'+encodeURIComponent(s)+'/messages';
export const raven={
 send:(s,b)=>json('POST',path(s),b,{base:config.raven,expected:[201],endpoint:'/_load/raven/dm/{student}/messages'}),
 read:(s,after='')=>request('GET',path(s)+'?after='+encodeURIComponent(after),null,{base:config.raven,endpoint:'/_load/raven/dm/{student}/messages'}),
 edit:(s,id,text)=>json('PUT',path(s)+'/'+id,{text},{base:config.raven,endpoint:'/_load/raven/dm/{student}/messages/{message_id}'}),
 attachment:(s,file,type='File',text='')=>raven.send(s,{text,message_type:type,filename:file.name,base64:encoding.b64encode(file.bytes)}),
};
