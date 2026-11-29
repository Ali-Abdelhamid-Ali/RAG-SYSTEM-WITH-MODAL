import {signed} from './signed.js';
export function chatCall(method,suffix,body,ctx,expected=[200]) {
 return signed(method,'/v1/chats/'+ctx.chat+suffix,body,'chat-metadata',ctx.owner,ctx.channel,{expected,endpoint:'/v1/chats/{chat_id}'+suffix.replace(ctx.message||'__missing__','{message_id}').replace(ctx.fact||'__missing__','{fact_id}')});
}
