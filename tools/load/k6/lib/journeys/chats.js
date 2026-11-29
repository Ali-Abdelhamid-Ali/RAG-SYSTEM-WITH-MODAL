import {check} from 'k6';
import {chatCall} from '../clients/chats.js';
import {parse} from '../schemas/index.js';
import {uuid} from '../data.js';
import {config} from '../config.js';
export function chats(){
 const ctx={...config.chat};
 if(!ctx.chat || !ctx.owner || !ctx.channel || !ctx.message){check(null,{'seeded CHAT_ID/OWNER/CHANNEL/MESSAGE_ID required':()=>false});return;}
 parse(chatCall('GET','',null,ctx));parse(chatCall('GET','/messages',null,ctx));
 parse(chatCall('PATCH','',{title:'Load test'},ctx));
 parse(chatCall('GET','/memory/facts',null,ctx));
 const fact=parse(chatCall('POST','/memory/facts',{source:'native',native_source_message_id:config.chat.sourceMessage,kind:'preference'},ctx,[200,201]));
 if(fact){ctx.fact=fact.id||fact.fact_id;chatCall('DELETE','/memory/facts/'+ctx.fact,null,ctx,[200,204]);}
 parse(chatCall('PATCH','/messages/'+ctx.message+'/feedback',{feedback:'helpful'},ctx));
 parse(chatCall('POST','/events',{ui_session_id:uuid(),event_id:uuid(),event_type:'open'},ctx));
 parse(chatCall('PUT','/library-selection',{lms_course:config.course},ctx));
 parse(chatCall('DELETE','/library-selection',null,ctx));
}
