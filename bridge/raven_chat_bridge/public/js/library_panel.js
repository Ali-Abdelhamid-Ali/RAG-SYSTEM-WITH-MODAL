/* Own-assistant material controls; questions and file upload stay native Raven. */
(function(root){
  'use strict';
  function createLibraryPanel(options){
    const doc=options.document,adapter=options.adapter;
    let epoch=0,element=null,stylesheet=null;
    function deactivate(){epoch+=1;if(element)element.remove();if(stylesheet)stylesheet.remove();element=null;stylesheet=null;}
    async function activate(context){
      deactivate();const generation=epoch;
      const channel=options.channel(context);
      const current=()=>generation===epoch&&options.active();
      if(!current()||![context.parent_channel,...context.thread_channels].includes(channel))return;
      if(doc.getElementById('raven-bridge-study-panel'))throw new Error('study_panel_mount_conflict');
      function node(tag,text){const n=doc.createElement(tag);if(text!==undefined)n.textContent=text;return n;}
      const box=node('details');box.id='raven-bridge-study-panel';element=box;
      box.appendChild(node('summary','مواد المساعد'));
      const content=node('section');box.appendChild(content);
      const status=node('p','جارٍ قراءة المواد المصرح بها…');status.setAttribute('role','status');content.appendChild(status);
      doc.body.appendChild(box);
      if(options.stylesheet){stylesheet=node('link');stylesheet.rel='stylesheet';stylesheet.href=options.stylesheet;stylesheet.referrerPolicy='no-referrer';doc.head.appendChild(stylesheet);}
      const say=text=>{if(current())status.textContent=text;};
      const action=(button,fn,enabled=()=>true)=>button.addEventListener('click',()=>{
        if(!current())return;
        button.disabled=true;
        Promise.resolve().then(fn).catch(()=>say('تعذر تنفيذ العملية؛ تحقق من صلاحياتك ثم أعد فتح المساعد.')).finally(()=>{if(current())button.disabled=!enabled();});
      });
      let tree;
      try { tree=await adapter.libraryTree(channel); }
      catch (_) { say('موادك غير متاحة حالياً. أعد فتح المساعد بعد التحقق من صلاحياتك.'); return; }
      if(!current())return;
      if(!tree||!Array.isArray(tree.items)||tree.items.length>2048||typeof tree.private_upload_enabled!=='boolean'||(tree.preference!==null&&!Array.isArray(tree.preference)))throw new Error('invalid_library_tree');
      const items=tree.items;
      if(items.some(n=>!n||typeof n.id!=='string'||typeof n.ref!=='string'||typeof n.title!=='string'||n.title.length>512||typeof n.kind!=='string'))throw new Error('invalid_library_tree');
      function select(label){const wrap=node('label',label),input=node('select');wrap.appendChild(input);content.appendChild(wrap);return input;}
      function choice(input,value,label){const option=node('option',label);option.value=value;input.appendChild(option);}
      function reset(input){input.replaceChildren();}
      const course=select('المقرر '),chapter=select('الفصل '),lesson=select('الدرس ');
      const courseMap=new Map(items.filter(n=>n.kind==='course'&&typeof n.course_ref==='string').map(n=>[n.course_ref,n]));
      choice(course,'','اختر مقرراً');for(const [ref,row]of courseMap)choice(course,ref,row.title);
      const privateBox=node('fieldset');privateBox.appendChild(node('legend','ملفاتي الخاصة الجاهزة'));content.appendChild(privateBox);
      const privateChoices=[];
      async function privateFiles(preselected=[]){
        privateChoices.length=0;privateBox.replaceChildren(node('legend','ملفاتي الخاصة الجاهزة'));
        if(!course.value)return;
        const ref=course.value,result=await adapter.privateFiles(channel,ref);
        if(!current()||course.value!==ref)return;
        if(!result||!Array.isArray(result.items)||result.items.length>50)throw new Error('private_file_selector_bound');
        for(const file of result.items){
          if(typeof file.resource_id!=='string'||typeof file.title!=='string')throw new Error('invalid_private_file');
          const label=node('label'),check=node('input');check.type='checkbox';check.value=file.resource_id;
          check.disabled=file.status!=='active';check.checked=!check.disabled&&preselected.includes(file.resource_id);
          label.appendChild(check);label.appendChild(node('span',file.title+' — '+file.status));privateBox.appendChild(label);privateChoices.push(check);
        }
      }
      function lessonOptions(){
        reset(lesson);choice(lesson,'','كل الدروس في الفصول المختارة');
        const selectedChapter=items.find(n=>n.kind==='chapter'&&n.course_ref===course.value&&n.ref===chapter.value);
        for(const row of items.filter(n=>n.kind==='lesson'&&n.course_ref===course.value&&(!selectedChapter||n.parent_id===selectedChapter.id)))choice(lesson,row.ref,row.title);
      }
      async function courseOptions(pref){
        reset(chapter);choice(chapter,'','كل الفصول');
        for(const row of items.filter(n=>n.kind==='chapter'&&n.course_ref===course.value))choice(chapter,row.ref,row.title);
        if(pref&&pref.chapter_refs&&pref.chapter_refs.length===1)chapter.value=pref.chapter_refs[0];
        lessonOptions();if(pref&&pref.lesson_refs&&pref.lesson_refs.length===1)lesson.value=pref.lesson_refs[0];
        await privateFiles(pref&&pref.private_resource_ids||[]);
      }
      course.addEventListener('change',()=>{if(current())courseOptions(null).catch(()=>say('ملفات المقرر غير متاحة.'));});
      chapter.addEventListener('change',()=>{if(current())lessonOptions();});
      lesson.addEventListener('change',()=>{
        if(!current()||!lesson.value)return;
        const selected=items.find(n=>n.kind==='lesson'&&n.course_ref===course.value&&n.ref===lesson.value);
        const parent=selected&&items.find(n=>n.id===selected.parent_id&&n.kind==='chapter'&&n.course_ref===course.value);
        if(parent){const ref=lesson.value;chapter.value=parent.ref;lessonOptions();lesson.value=ref;}
      });
      const save=node('button','حفظ المصادر للسؤال التالي');save.type='button';content.appendChild(save);
      action(save,async()=>{
        if(!course.value)throw new Error('course_required');
        const chapters=chapter.value?[chapter.value]:items.filter(n=>n.kind==='chapter'&&n.course_ref===course.value).map(n=>n.ref);
        const entry={course_ref:course.value,chapter_refs:chapters,lesson_refs:lesson.value?[lesson.value]:[],private_resource_ids:privateChoices.filter(n=>n.checked&&!n.disabled).map(n=>n.value)};
        if(entry.chapter_refs.length+entry.lesson_refs.length+entry.private_resource_ids.length>50)throw new Error('selection_bound');
        await adapter.saveLibrarySelection(channel,[entry]);say('حُفظ الاختيار. اكتب سؤالك في محرر Raven وأرسله كالمعتاد.');
      });
      const clear=node('button','إلغاء المصادر المختارة');clear.type='button';content.appendChild(clear);
      action(clear,async()=>{await adapter.saveLibrarySelection(channel,[]);if(!current())return;course.value='';await courseOptions(null);say('أُلغي الاختيار صراحةً؛ الأسئلة الجديدة لا تعود إلى مصادر سابقة.');});
      content.appendChild(node('p','لرفع PDF خاص: أرفقه أولاً من مشبك Raven وأرسله، ثم حدّث قائمة المرفقات هنا.'));
      const attachment=select('PDF المرفق ');choice(attachment,'','لم تُحمّل المرفقات');
      let cursor=null,job=null;
      const reload=node('button','تحديث مرفقات PDF'),next=node('button','المرفقات التالية'),stage=node('button','معالجة PDF المرفق'),jobStatus=node('button','تحديث حالة المعالجة');
      for(const button of[reload,next,stage,jobStatus]){button.type='button';content.appendChild(button);}
      reload.disabled=next.disabled=stage.disabled=!tree.private_upload_enabled;jobStatus.disabled=true;
      async function attachments(nextPage){
        if(!tree.private_upload_enabled||!course.value)throw new Error('private_upload_disabled');
        const page=await adapter.nativePdfAttachments(channel,nextPage?cursor:null);
        if(!current())return;
        if(!page||!Array.isArray(page.items)||page.items.length>32)throw new Error('invalid_attachments');
        reset(attachment);choice(attachment,'','اختر PDF مرفقاً');
        for(const file of page.items){if(typeof file.source_message_id!=='string'||typeof file.filename!=='string')throw new Error('invalid_attachment');choice(attachment,file.source_message_id,file.filename);}
        cursor=page.next_cursor;next.disabled=cursor===null;
        say(page.items.length?'اختر المرفق ثم اضغط معالجة.':'لا يوجد PDF خاص مرسل في هذه المحادثة.');
      }
      action(reload,()=>attachments(false));action(next,()=>attachments(true),()=>tree.private_upload_enabled&&cursor!==null);
      action(stage,async()=>{
        if(!tree.private_upload_enabled||!course.value||!attachment.value)throw new Error('native_pdf_required');
        const result=await adapter.stagePrivatePdf(channel,attachment.value,course.value);
        if(!current())return;
        if(!result||typeof result.job_id!=='string')throw new Error('invalid_library_receipt');
        job=result.job_id;jobStatus.disabled=false;say('قُبل الملف للمعالجة. حدّث الحالة ثم اختره من ملفاتك الجاهزة واحفظ المصادر.');
      });
      action(jobStatus,async()=>{if(!job)throw new Error('library_job_required');const result=await adapter.libraryStatus(channel,job);if(!current())return;say('حالة معالجة الملف: '+result.status);await privateFiles();});
      const pref=Array.isArray(tree.preference)&&tree.preference.length?tree.preference[0]:null;
      if(pref&&courseMap.has(pref.course_ref)){course.value=pref.course_ref;await courseOptions(pref);}else await courseOptions(null);
      if(!current())return;
      say(tree.selection_unavailable?'الاختيار السابق لم يعد متاحاً؛ اختر مصادر جديدة أو ألغِ الاختيار صراحةً.':tree.preference===null?'لم تحفظ اختياراً هنا؛ أوامر المواد في المحادثة تبقى فعالة حتى تحفظ أو تلغي.':tree.preference.length>1?'يوجد اختيار محفوظ متعدد المقررات؛ الحفظ هنا يستبدله بالمقرر المعروض.':'اختيار المصادر لا يؤثر في سؤال سبق إرساله.');
      if(!tree.private_upload_enabled)content.appendChild(node('p','إضافة ملفات خاصة غير مفعّلة في هذه البيئة.'));
    }
    return Object.freeze({activate,deactivate});
  }
  if(typeof module!=='undefined'&&module.exports)module.exports={createLibraryPanel};
  if(root)Object.defineProperty(root,'ravenBridgeLibraryPanel',{value:{createLibraryPanel},configurable:false});
})(typeof window==='undefined'?null:window);
