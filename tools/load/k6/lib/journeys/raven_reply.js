// Pure reply tracking: Raven edits the placeholder in place, retaining its id.
export class ReplyTracker {
 constructor(root,owner,previous=[],file=false) {
  this.root=root;this.owner=owner;this.previous=new Set(previous.map(row=>row.name));
  this.file=file;this.messageId=null;this.sawPlaceholder=false;this.done=false;this.notice=false;
 }
 related(row) {
  if(row.owner===this.owner)return false;
  if(row.name===this.messageId)return true;
  if(row.linked_message)return row.linked_message===this.root.name;
  if(row.channel_id===this.root.name)return true; // Reply in the root's thread.
  if(this.previous.has(row.name))return false;
  return !row.creation || !this.root.creation || row.creation>=this.root.creation;
 }
 observe(rows) {
  for(const row of rows) {
   if(!this.related(row))continue;
   const text=String(row.content||row.text||'').replace(/<[^>]*>/g,'').trim();
   const pending=text.includes('⏳') || (this.file && text.includes('📄') && !/[✅❌]/.test(text));
   const notice=/[❌⚠🚫]|unavailable|rate.limit|تعذر|غير متاح|حاول|فشل/i.test(text);
   if(this.messageId && row.name!==this.messageId && !notice && row.linked_message!==this.root.name)continue;
   if(!this.messageId)this.messageId=row.name;
   if(text.includes('⏳'))this.sawPlaceholder=true;
   // A first read can already contain the edited answer; seeing ⏳ is optional.
   if(text && !pending && (!this.file || /[✅❌⚠🚫]/.test(text))) {
    this.done=true;this.notice=notice;this.message=row;
   }
  }
  return this.done;
 }
}
