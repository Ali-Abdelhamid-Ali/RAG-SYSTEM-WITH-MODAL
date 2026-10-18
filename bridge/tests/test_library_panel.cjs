'use strict';
const assert=require('node:assert/strict');
const {createLibraryPanel}=require('../raven_chat_bridge/public/js/library_panel.js');
const {createBrowserAdapter}=require('../raven_chat_bridge/public/js/browser_auth.js');
class Element{
 constructor(tag){this.tag=tag;this.children=[];this.listeners={};this.disabled=false;this._value=null;this.textContent='';}
 appendChild(n){n.parent=this;this.children.push(n);return n;}
 replaceChildren(...nodes){for(const n of this.children)n.parent=null;this.children=[];for(const n of nodes)this.appendChild(n);}
 remove(){if(this.parent){this.parent.children=this.parent.children.filter(n=>n!==this);this.parent=null;}}
 setAttribute(k,v){this[k]=v;}
 addEventListener(name,fn){this.listeners[name]=fn;}
 set value(v){this._value=v;}
 get value(){if(this.tag!=='select')return this._value||'';return this.children.some(n=>n.value===this._value)?this._value:(this.children[0]?.value||'');}
 get innerHTML(){throw Error('DOM text scraping forbidden');}set innerHTML(_){throw Error('HTML injection forbidden');}
 trigger(event){if(event==='click'&&this.disabled)return;this.listeners[event]?.();}
}
const walk=n=>[n,...n.children.flatMap(walk)];
function fixture(){
 let active=true;const calls=[];const body=new Element('body'),head=new Element('head');
 const document={body,head,createElement:tag=>new Element(tag),getElementById:id=>walk(body).find(n=>n.id===id)||null};
 const course='lms-course/'+'a'.repeat(64);
 const tree={preference:null,selection_unavailable:false,private_upload_enabled:true,items:[
  {id:'c',parent_id:null,kind:'course',ref:'course-node',course_ref:course,title:'Anatomy'},
  {id:'ch',parent_id:'c',kind:'chapter',ref:'chapter-a',course_ref:course,title:'Chapter A'},
  {id:'ls',parent_id:'ch',kind:'lesson',ref:'lesson-a',course_ref:course,title:'Lesson A'}]};
 const adapter={libraryTree:async channel=>{calls.push(['tree',channel]);return tree;},privateFiles:async(...args)=>{calls.push(['files',...args]);return {items:[{resource_id:'private-resource',title:'<script>own only</script>',status:'active'}]};},saveLibrarySelection:async(...args)=>calls.push(['selection',...args]),nativePdfAttachments:async(...args)=>{calls.push(['attachments',...args]);return {items:[{source_message_id:'native-pdf-message',filename:'<img>.pdf'}],next_cursor:null};},stagePrivatePdf:async(...args)=>{calls.push(['stage',...args]);return {job_id:'private-job'};},libraryStatus:async(...args)=>{calls.push(['status',...args]);return {status:'completed'};}};
 const panel=createLibraryPanel({document,adapter,active:()=>active,channel:()=> 'thread'});
 return {panel,document,calls,tree,course,adapter,setActive:v=>active=v};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
(async()=>{
 const f=fixture();f.setActive(false);await f.panel.activate({parent_channel:'parent',thread_channels:['thread']});assert.deepEqual(f.calls,[]);assert.equal(f.document.body.children.length,0);
 f.setActive(true);await f.panel.activate({parent_channel:'parent',thread_channels:['thread']});
 let nodes=walk(f.document.body);const selects=nodes.filter(n=>n.tag==='select');const [course,chapter,lesson,attachment]=selects;
 course.value=f.course;course.trigger('change');await tick();
 lesson.value='lesson-a';lesson.trigger('change');assert.equal(chapter.value,'chapter-a');
 walk(f.document.body).find(n=>n.tag==='input').checked=true;
 const button=text=>walk(f.document.body).find(n=>n.tag==='button'&&n.textContent===text);
 button('حفظ المصادر للسؤال التالي').trigger('click');await tick();
 assert.deepEqual(f.calls.find(n=>n[0]==='selection'),['selection','thread',[{course_ref:f.course,chapter_refs:['chapter-a'],lesson_refs:['lesson-a'],private_resource_ids:['private-resource']}]]);
 button('تحديث مرفقات PDF').trigger('click');await tick();attachment.value='native-pdf-message';
 assert.equal(attachment.children[1].textContent,'<img>.pdf');
 button('معالجة PDF المرفق').trigger('click');await tick();assert.deepEqual(f.calls.find(n=>n[0]==='stage'),['stage','thread','native-pdf-message',f.course]);
 button('تحديث حالة المعالجة').trigger('click');await tick();assert.ok(f.calls.some(n=>n[0]==='status'&&n[2]==='private-job'));
 button('إلغاء المصادر المختارة').trigger('click');await tick();assert.deepEqual(f.calls.filter(n=>n[0]==='selection').at(-1),['selection','thread',[]]);
 f.setActive(false);f.panel.deactivate();assert.equal(f.document.body.children.length,0);
 const late=fixture();let release;late.adapter.libraryTree=()=>new Promise(resolve=>release=resolve);const work=late.panel.activate({parent_channel:'parent',thread_channels:['thread']});late.setActive(false);late.panel.deactivate();release(late.tree);await work;assert.equal(late.document.body.children.length,0);assert.deepEqual(late.calls,[]);
 // Real SDK methods send only opaque IDs with Bearer and omit ambient cookies.
 const requests=[];const response=body=>({ok:true,status:200,json:async()=>body});
 const sdk=createBrowserAdapter({active:()=>true,fetch:async(url,options)=>{requests.push([url,options]);if(url.endsWith('/auth/session'))return response(options.method==='GET'?{authenticated:true,csrf_token:'csrf'}:{access_token:'memory-token',token_type:'Bearer',expires_in:120});return response({});}});
 await sdk.saveLibrarySelection('thread',[]);await sdk.stagePrivatePdf('thread','native-pdf-message',f.course);
 for(const [url,options]of requests.filter(n=>n[0].includes('/v1/library/'))){assert.equal(options.credentials,'omit');assert.equal(options.headers.Authorization,'Bearer memory-token');assert.equal(Object.hasOwn(JSON.parse(options.body),'owner_user_id'),false);}
 console.log('OWN_RAVEN_LIBRARY_CONSUMER_PASS');
})().catch(error=>{console.error(error);process.exitCode=1;});
