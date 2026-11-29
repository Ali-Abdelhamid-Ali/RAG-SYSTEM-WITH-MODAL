import {json,request} from '../http.js';
import {config} from '../config.js';
import encoding from 'k6/encoding';
const path=s=>'/_load/raven/dm/'+encodeURIComponent(s)+'/messages';
export const raven={
 send:(s,b,settings={})=>json('POST',path(s),b,{base:config.raven,expected:[201],...settings,endpoint:'/_load/raven/dm/{student}/messages'}),
 read:(s,after='',settings={})=>request('GET',path(s)+'?after='+encodeURIComponent(after),null,{base:config.raven,...settings,endpoint:'/_load/raven/dm/{student}/messages'}),
 edit:(s,id,text,settings={})=>json('PUT',path(s)+'/'+id,{text},{base:config.raven,...settings,endpoint:'/_load/raven/dm/{student}/messages/{message_id}'}),
 message:(id,settings={})=>request('GET','/_load/raven/messages/'+encodeURIComponent(id),null,{base:config.raven,...settings,endpoint:'/_load/raven/messages/{id}'}),
 attachment:(s,file,type='File',text='')=>raven.send(s,{text,message_type:type,filename:file.name,base64:encoding.b64encode(file.bytes)}),
};
