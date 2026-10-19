"""IDs-only native student selection and immutable Raven question bindings.

Fresh phase budgets begin before the first native read/lock, not the last query.
Observations have residual native-writer races; no linearizability is claimed.
"""
import base64
import hashlib
import io
import json
import os
import stat
import time
import uuid
from pathlib import Path
from urllib.parse import unquote, urlsplit

import frappe
from PIL import Image

from . import config, storage, full_sessions, full_sources as sources, full_academic as academic
from . import personal_conversations as conversations, personal_files, full_files
from . import full_native_control as control, v21_models as m, v21_rules as r

TURN=control.TURN
MAX_PREPARE_BYTES=50*1024*1024
MAX_PREPARE_SECONDS=30


def identifiers(value, *, limit=100):
    if type(value) is str:value=r.parse_json(value.encode(),maximum_bytes=16384)
    if type(value) is not list or len(value)>limit or any(type(item) is not str for item in value):control.deny()
    if len(value)!=len(set(value)):control.deny()
    return value


def routing(aliases):
    """Non-locking own-ledger routing only; release before User/Course locks.

    Returned native names cannot grant anything. Final source rows are compared
    after all sorted Course anchors and their current native graph/File reads.
    """
    result=[]
    storage.begin_fresh()
    try:
        for value in aliases:
            if type(value) is not str or len(value)!=64 or not r.re_digest(value):control.deny()
            rows=frappe.db.get_values(sources.SOURCE,filters={'site':config.site(),'alias':value},
                fieldname=['name','site','alias','kind','native_name','native_course','native_lesson','parent_alias'],
                as_dict=True,for_update=False,cache=False,order_by=None,limit=2)
            if len(rows)!=1:control.deny()
            row=dict(rows[0])
            if row['kind'] not in {'text','pdf'} or row['name']!=value or row['alias']!=value or row['site']!=config.site():control.deny()
            if sources.alias(row['kind'],row['native_name'],row['parent_alias'] or '')!=value:control.deny()
            sources.native_name(row['native_course']);sources.native_name(row['native_lesson'])
            result.append(row)
    finally:storage.release_connection()
    return result


def phase(conversation_id, routes, *, prior_turns=()):
    control.enabled();started,wall=time.monotonic(),storage.now_ms()
    storage.begin_fresh();_,session=full_sessions.current(create=False)
    conversation=m.Conversation.model_validate(conversations.projection(conversation_id))
    if conversation.owner!=session.owner:control.deny()
    if len(prior_turns)>100:control.deny()
    # Historical native messages/C3 roots are checked BEFORE Course/Source locks.
    # Only immutable own-ledger pointers may reach this argument, not body refs.
    for pointer in sorted(prior_turns,key=lambda row:row['job_id']):
        original=m.Binding.model_validate_json(pointer['binding_json'])
        if original.conversation.owner!=session.owner:control.deny()
        old_conversation=m.Conversation.model_validate(conversations.projection(original.conversation.conversation_id))
        if old_conversation!=original.conversation:control.deny()
        message,text,version=_message(pointer['native_message'],old_conversation)
        if (version,hashlib.sha256(text.encode()).hexdigest(),storage.identity('full-question',config.site(),message.name))!=(
            original.source_revision,pointer['question_digest'],original.source_id):control.deny()
    for course in sorted({row['native_course'] for row in routes}):
        sources.one('LMS Course',{'name':course},sorted(sources.NATIVE_FIELDS['LMS Course']))
    control.fresh_budget(started,wall,session)
    return started,wall,session,conversation


def _message(native_message_id,conversation):
    sources.native_name(native_message_id)
    doc=frappe.get_doc('Raven Message',native_message_id,for_update=True)
    if (doc.owner,doc.channel_id)!=(frappe.session.user,conversation.channel_id) or getattr(doc,'is_bot_message',False):control.deny()
    text=doc.text
    if type(text) is not str or not 1<=len(text)<=16000 or not 1<=len(text.encode())<=64000:control.deny()
    revision=storage.microseconds(doc.modified)
    if type(revision) is not int or revision<1:control.deny()
    return doc,text,revision


def _image(native_file,conversation,source_id,revision):
    sources.native_name(native_file)
    provenance=personal_files.provenance(native_file)
    if provenance is None or provenance.channel_id!=conversation.channel_id:control.deny()
    personal_files.checked(provenance)
    doc=frappe.get_doc('File',native_file,for_update=True)
    if not doc.is_private or doc.is_folder:control.deny()
    parsed=urlsplit(doc.file_url)
    path=unquote(parsed.path)
    if parsed.scheme or parsed.netloc or parsed.query or parsed.fragment or not path.startswith('/private/files/') or path.count('/')!=3:control.deny()
    filename=path.rsplit('/',1)[1]
    if filename in {'','.','..'} or '\\' in filename or any(ord(c)<32 for c in filename):control.deny()
    site_root=Path(frappe.get_site_path()).resolve(strict=True)
    raw_root=site_root/'private'/'files'
    if (site_root/'private').is_symlink() or raw_root.is_symlink():control.deny()
    root=raw_root.resolve(strict=True)
    if not root.is_relative_to(site_root):control.deny()
    target=root/filename
    if target.parent!=root or target.is_symlink():control.deny()
    fd=os.open(target,os.O_RDONLY|os.O_NOFOLLOW)
    with os.fdopen(fd,'rb') as stream:
        before=os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or not 1<=before.st_size<=m.MAX_IMAGE_BYTES:control.deny()
        data=stream.read(m.MAX_IMAGE_BYTES+1)
        after=os.fstat(stream.fileno())
    signature=lambda value:[value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns,value.st_ctime_ns]
    if signature(before)!=signature(after) or signature(after)!=signature(os.stat(target,follow_symlinks=False)) or len(data)!=before.st_size:control.deny()
    decode_started=time.monotonic()
    try:
        with Image.open(io.BytesIO(data)) as image:
            width,height=image.size;frames=getattr(image,'n_frames',1)
            media={'PNG':'image/png','JPEG':'image/jpeg','WEBP':'image/webp'}.get(image.format)
            if media is None or frames!=1 or width*height>m.MAX_IMAGE_PIXELS:control.deny()
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image.load()
    except (OSError,ValueError,Image.DecompressionBombError):
        control.deny()
    if time.monotonic()-decode_started>5:control.deny()
    value=m.QuestionImage(kind='question-image',site=conversation.owner.site,owner_pseudonym=conversation.owner.owner_pseudonym,
        ownership_version=conversation.owner.ownership_version,resource_id=storage.identity('full-question-image',config.site(),native_file),
        resource_version=max(1,storage.microseconds(doc.modified)),native_file_id=storage.identity('full-native-image-file',config.site(),native_file),
        source_id=source_id,source_revision=revision,original_sha256=hashlib.sha256(data).hexdigest(),media_type=media,
        byte_length=len(data),width=width,height=height,frame_count=1,original_authority='native-private-file')
    return {'native_file':native_file,'resource':value,'signature':signature(before),
        'metadata':r.digest([doc.file_url,doc.content_hash,str(doc.modified),provenance.name]),'bytes':data}


def _recheck_image(snapshot,conversation):
    # CPU verification and bytes stay before the final authority phase. Fresh
    # provenance/File metadata/stat are rechecked here without decoding again.
    row=personal_files.provenance(snapshot['native_file'])
    if row is None or row.channel_id!=conversation.channel_id:control.deny()
    personal_files.checked(row)
    doc=frappe.get_doc('File',snapshot['native_file'],for_update=True)
    if not doc.is_private or doc.is_folder or r.digest([doc.file_url,doc.content_hash,str(doc.modified),row.name])!=snapshot['metadata']:control.deny()
    site_root=Path(frappe.get_site_path()).resolve(strict=True)
    raw_root=site_root/'private'/'files'
    if (site_root/'private').is_symlink() or raw_root.is_symlink():control.deny()
    root=raw_root.resolve(strict=True)
    if not root.is_relative_to(site_root):control.deny()
    parsed=urlsplit(doc.file_url);filename=unquote(parsed.path).rsplit('/',1)[-1]
    path=root/filename
    if path.is_symlink() or path.parent!=root:control.deny()
    value=os.stat(path,follow_symlinks=False)
    if [value.st_dev,value.st_ino,value.st_size,value.st_mtime_ns,value.st_ctime_ns]!=snapshot['signature']:control.deny()


def prepare_content(conversation_id,routes,image_ids,native_message_id):
    """Bounded per-source CPU transactions; never a bulk native lock lifetime."""
    start=time.monotonic();contents=[];images=[];total=0
    for route in routes:
        started,wall,session,conversation=phase(conversation_id,[route])
        graph=sources.graph(route['native_course'],route['native_lesson'],student=frappe.session.user)
        control.fresh_budget(started,wall,session)  # before opening source bytes
        content=(academic.read_pdf(graph,route['native_name'],student=frappe.session.user) if route['kind']=='pdf'
            else academic.read_lesson(graph,student=frappe.session.user))
        contents.append(content);total+=len(content.original)
        storage.release_connection()
        if total>MAX_PREPARE_BYTES or time.monotonic()-start>MAX_PREPARE_SECONDS:control.deny()
    for file_id in image_ids:
        started,wall,session,conversation=phase(conversation_id,[])
        _,text,revision=_message(native_message_id,conversation)
        source_id=storage.identity('full-question',config.site(),native_message_id)
        control.fresh_budget(started,wall,session)
        image=_image(file_id,conversation,source_id,revision)
        images.append(image);storage.release_connection()
        if sum(item['resource'].byte_length for item in images)>m.MAX_TOTAL_IMAGE_BYTES or time.monotonic()-start>MAX_PREPARE_SECONDS:control.deny()
    return contents,images


def validate_selection(routes,contents,images,private_ids,session,conversation):
    """All native graph/File reads BEFORE Source/Private/Turn locking reads."""
    for content in contents:academic._validate_content(content)
    for image in images:_recheck_image(image,conversation)
    selected=[]
    for route,content in zip(routes,contents,strict=True):
        row=sources.source_row(route['alias'])
        if any(row[key]!=route[key] for key in ('kind','native_name','native_course','native_lesson','parent_alias')):control.deny()
        value=m.AcademicResource.model_validate_json(row['resource_json'])
        if row['state']!='ready' or row['indexed_version']!=row['resource_version']:control.deny()
        comparison=value.model_dump(mode='json');comparison.update(resource_version=1,catalog_generation=1)
        actual=content.resource.model_dump(mode='json');actual.update(resource_version=1,catalog_generation=1)
        if comparison!=actual:control.deny()
        selected.append(value)
    for pointer in private_ids:
        value=full_files.owned(pointer['resource_id'],pointer['resource_version'],session)
        if value.state!='ready':control.deny()
        ready=m.PrivateReady.model_validate_json(value.ready_json)
        receipt,ack=full_files._bound_receipts(value)
        r.validate_private_ready(ready,ack=ack,storage_receipt=receipt)
        selected.append(full_files.resource(value))
    selected.extend(item['resource'] for item in images)
    return selected


def private_pointers(value):
    if type(value) is str:value=r.parse_json(value.encode(),maximum_bytes=16384)
    if type(value) is not list or len(value)>100:control.deny()
    result=[]
    for item in value:
        if type(item) is not dict or set(item)!={'resource_id','resource_version'}:control.deny()
        if type(item['resource_version']) is not int or item['resource_version']<1:control.deny()
        try:
            if str(uuid.UUID(item['resource_id']))!=item['resource_id']:control.deny()
        except (ValueError,TypeError,AttributeError):control.deny()
        result.append(item)
    if len({(item['resource_id'],item['resource_version']) for item in result})!=len(result):control.deny()
    return result


@frappe.whitelist(methods=['POST'])
def prepare(conversation_id,native_message_id,academic_ids,private_ids,image_file_ids,request_id):
    control.enabled()
    aliases=identifiers(academic_ids);private=private_pointers(private_ids);image_ids=identifiers(image_file_ids,limit=4)
    if not 1<=len(aliases)+len(private)+len(image_ids)<=100:control.deny()
    try:
        if str(uuid.UUID(request_id))!=request_id:control.deny()
    except (ValueError,TypeError,AttributeError):control.deny()
    routes=routing(aliases)
    contents,images=prepare_content(conversation_id,routes,image_ids,native_message_id)
    started,wall,session,conversation=phase(conversation_id,routes)
    message,question,revision=_message(native_message_id,conversation)
    source_id=storage.identity('full-question',config.site(),message.name)
    for image in images:
        if (image['resource'].source_id,image['resource'].source_revision)!=(source_id,revision):control.deny()
    selected=validate_selection(routes,contents,images,private,session,conversation)
    request_digest=r.digest([conversation_id,native_message_id,request_id,revision,hashlib.sha256(question.encode()).hexdigest(),
        [value.model_dump(mode='json') for value in selected]])
    name=storage.identity('full-turn',session.owner.site,r.wire_digest(session.owner),request_id)
    old=control.rows(TURN,{'name':name},['name'],1)
    if old:
        doc=frappe.get_doc(TURN,name,for_update=True)
        if doc.request_digest!=request_digest or doc.family_id!=session.family_id or doc.session_epoch!=session.session_epoch:control.deny()
        if storage.now_ms()>=doc.expires_at_ms:control.deny()
        control.fresh_budget(started,wall,session)
        return control.reply({'submit':json.loads(doc.submit_json),'state':doc.state,'handoff_state':doc.handoff_state})
    now,end=control.fresh_budget(started,wall,session)
    selection=m.Selection(owner=session.owner,selection_id=str(uuid.uuid4()),selection_version=1,resources=selected,
        native_acl_checked_at_ms=now,native_authority_id=str(uuid.uuid4()))
    authority_id=str(uuid.uuid4())
    binding=m.Binding(limits=m.Limits(limits_id='full-r1-limits-1',pdf_max_bytes=m.MAX_PDF_BYTES,pdf_max_pages=m.MAX_PDF_PAGES,
        image_max_count=m.MAX_IMAGES,image_max_bytes=m.MAX_IMAGE_BYTES,image_total_bytes=m.MAX_TOTAL_IMAGE_BYTES,
        image_max_pixels=m.MAX_IMAGE_PIXELS,control_bytes=m.CONTROL_BYTES,native_part_bytes=524288,part_bytes=1048576,
        part_body_bytes=m.PART_BODY_BYTES,native_part_body_bytes=m.CONTROL_BYTES,gateway_part_bytes=65536,
        gateway_http_body_bytes=98304,staging_max_parts=400,staging_ttl_ms=300000,staging_upload_window_ms=30000,
        prompt_max_bytes=m.MAX_PROMPT_BYTES,inference_body_bytes=m.INFERENCE_BYTES,
        activation='requires-explicit-full-profile-activation'),
        conversation=conversation,job_id=str(uuid.uuid4()),source_id=source_id,source_revision=revision,
        selection_id=selection.selection_id,selection_version=selection.selection_version,
        submission_session_epoch=session.session_epoch,native_turn_authority_id=authority_id)
    authority=m.NativeTurnAuthority(**control.F,domain='native.turn-authority',authority_id=authority_id,binding=binding,
        session=session,selection=selection,question_sha256=hashlib.sha256(question.encode()).hexdigest(),question_byte_length=len(question.encode()),
        image_resource_ids=[item['resource'].resource_id for item in images],issued_at_ms=now,
        expires_at_ms=min(now+30000,session.expires_at_ms),single_use=True)
    envelope=m.NativeJobEnvelope(**control.F,domain='native.turn',authority=authority,question=question,deadline_ms=now+300000)
    submit=m.BrowserJobSubmit(**control.F,domain='browser.job-submit',authority_id=authority_id,job_id=binding.job_id,
        conversation_id=conversation_id,source_id=source_id,source_revision=revision,selection_id=selection.selection_id,
        selection_version=1,request_id=request_id)
    doc=storage.insert(TURN,name,site=session.owner.site,native_owner=frappe.session.user,owner_json=session.owner.model_dump_json(),
        owner_digest=r.wire_digest(session.owner),family_id=session.family_id,session_epoch=session.session_epoch,
        conversation_id=conversation_id,native_message=message.name,request_id=request_id,request_digest=request_digest,
        job_id=binding.job_id,source_id=source_id,source_revision=revision,question_digest=authority.question_sha256,
        question_bytes=authority.question_byte_length,selection_json=selection.model_dump_json(),binding_json=binding.model_dump_json(),
        authority_json=authority.model_dump_json(),submit_json=submit.model_dump_json(),envelope_digest=r.wire_digest(envelope),
        image_bindings_json=r.canonical_json([{k:(v.model_dump(mode='json') if hasattr(v,'model_dump') else v)
            for k,v in item.items() if k!='bytes'} for item in images]).decode(),
        state='pending',handoff_state='pending',revision=1,fence=0,created_at_ms=now,expires_at_ms=envelope.deadline_ms,status_json='',trusted_ancestry_json='{}',poll_attempts=0,lease_until_ms=0,
        image_cursor_json=r.canonical_json({'image':0,'part':0,'attempts':0,'receipts':[]}).decode())
    control.enqueue(envelope,owner=session.owner,family=session,parent_kind='turn',parent_id=doc.name,deadline_ms=authority.expires_at_ms)
    control.fresh_budget(started,wall,session)
    storage.release_connection()
    progress=checkpoints.progress(conversation_id,binding.job_id)
    return control.reply({'submit':submit.model_dump(mode='json'),'state':progress['state'],
        'handoff_state':progress.get('handoff_state','pending'),'api_admission':False})


def current_turn(conversation_id,job_id,session):
    found=control.rows(TURN,{'site':session.owner.site,'owner_digest':r.wire_digest(session.owner),
        'conversation_id':conversation_id,'job_id':job_id},['name'],1)
    if len(found)!=1:control.deny()
    doc=frappe.get_doc(TURN,found[0]['name'],for_update=True)
    if doc.native_owner!=frappe.session.user:control.deny()
    return doc


@frappe.whitelist(methods=['POST'])
def poll(conversation_id,job_id):
    # Import cycle is module-only and local calls never import dynamically.
    return control.reply(_poll(conversation_id,job_id))


def _poll(conversation_id,job_id):
    # Wiring is installed below after both module namespaces are defined.
    return checkpoints.progress(conversation_id,job_id)


@frappe.whitelist(methods=['POST'])
def library_tree(conversation_id,course_alias=None,cursor=None):
    control.enabled()
    if cursor is not None and (type(cursor) is not str or not r.re_digest(cursor)):control.deny()
    # Routing is non-authoritative and no Source lock is retained before User.
    storage.begin_fresh()
    selected_course=None
    if course_alias is not None:
        if not r.re_digest(course_alias):control.deny()
        raw=frappe.db.get_values(sources.SOURCE,filters={'site':config.site(),'alias':course_alias,'kind':'course'},
            fieldname=['native_name'],as_dict=True,for_update=False,cache=False,order_by=None,limit=2)
        if len(raw)!=1:control.deny()
        selected_course=raw[0]['native_name']
    storage.release_connection()
    started,wall,session,conversation=phase(conversation_id,[])
    enrolled=sources.rows('LMS Enrollment',{'member':frappe.session.user},['name','course','member'],64)
    courses=sorted({row['course'] for row in enrolled})
    if selected_course is not None:
        if selected_course not in courses:control.deny()
        courses=[selected_course]
    for name in courses:sources.one('LMS Course',{'name':name},sorted(sources.NATIVE_FIELDS['LMS Course']))
    filters={'site':config.site(),'state':'ready','kind':['in',['text','pdf']],'native_course':['in',courses]}
    if cursor is not None:filters['alias']=['>',cursor]
    found=frappe.db.get_values(sources.SOURCE,filters=filters,fieldname=['alias','native_course','native_lesson','native_name','kind'],
        as_dict=True,for_update=False,cache=False,order_by='alias asc',limit=21)
    visible=[]
    for row in found[:20]:
        graph=sources.graph(row['native_course'],row['native_lesson'],student=frappe.session.user)
        if row['kind']=='pdf':academic._file(graph,row['native_name'],academic._public_row(graph))
        resource_row=sources.source_row(row['alias'])
        if resource_row['state']!='ready' or resource_row['indexed_version']!=resource_row['resource_version']:control.deny()
        value=m.AcademicResource.model_validate_json(resource_row['resource_json'])
        visible.append({'resource':value.model_dump(mode='json'),'taxonomy':json.loads(resource_row['taxonomy_json'])})
    control.fresh_budget(started,wall,session)
    return control.reply({'items':visible,'next_cursor':found[19]['alias'] if len(found)>20 else None,'content_grant':False})


from . import full_checkpoints as checkpoints


def validate_turn(doc):
    control.validate_ledger(doc)
    owner=m.Owner.model_validate_json(doc.owner_json)
    binding=m.Binding.model_validate_json(doc.binding_json)
    authority=m.NativeTurnAuthority.model_validate_json(doc.authority_json)
    submit=m.BrowserJobSubmit.model_validate_json(doc.submit_json)
    selection=m.Selection.model_validate_json(doc.selection_json)
    if (owner.site,r.wire_digest(owner),binding,selection,authority.binding.job_id,authority.question_sha256,
        authority.question_byte_length,authority.session.family_id,authority.session.session_epoch)!=(
        doc.site,doc.owner_digest,authority.binding,authority.selection,doc.job_id,doc.question_digest,
        doc.question_bytes,doc.family_id,doc.session_epoch):control.deny()
    if (binding.conversation.owner,binding.conversation.conversation_id,binding.source_id,binding.source_revision,
        submit.job_id,submit.request_id,submit.authority_id)!=(owner,doc.conversation_id,doc.source_id,doc.source_revision,
        doc.job_id,doc.request_id,authority.authority_id):control.deny()
    if doc.state not in {'pending','queued','running','succeeded','failed','cancelled','uncertain'}:control.deny()
    if doc.handoff_state not in {'pending','accepted','refused','expired'}:control.deny()
    for name in ('revision','source_revision','created_at_ms','expires_at_ms','poll_attempts','lease_until_ms'):
        if type(doc.get(name)) is not int or not 0<=doc.get(name)<2**63:control.deny()
    if not 0<=doc.poll_attempts<=3 or doc.revision<1 or not doc.created_at_ms<doc.expires_at_ms<=doc.created_at_ms+300000:control.deny()
    images=r.parse_json(doc.image_bindings_json.encode(),maximum_bytes=32768)
    if type(images) is not list or len(images)>4:control.deny()
    for image in images:
        if set(image)!={'native_file','resource','signature','metadata'}:control.deny()
        value=m.QuestionImage.model_validate(image['resource'])
        if value not in selection.resources or (value.source_id,value.source_revision)!=(binding.source_id,binding.source_revision):control.deny()
        sources.native_name(image['native_file'])
    cursor=r.parse_json(doc.image_cursor_json.encode(),maximum_bytes=32768)
    if type(cursor) is not dict or set(cursor)!={'image','part','attempts','receipts'}:control.deny()
    if any(type(cursor[field]) is not int or cursor[field]<0 for field in ('image','part','attempts')):control.deny()
    if cursor['image']>len(images) or cursor['attempts']>3 or type(cursor['receipts']) is not list or len(cursor['receipts'])>32:control.deny()
    trusted=r.parse_json(doc.trusted_ancestry_json.encode(),maximum_bytes=1048576)
    if type(trusted) is not dict or len(trusted)>100:control.deny()
    for key,value in trusted.items():
        node=m.AncestorNode.model_validate(value)
        if key!=r.wire_digest(node.manifest) or node.manifest.binding.conversation.owner!=owner:control.deny()
    if doc.status_json:
        status=m.JobStatus.model_validate_json(doc.status_json)
        if status.binding!=binding:control.deny()
    before=doc.get_doc_before_save()
    if before:
        mutable={'handoff_state','state','revision','fence','status_json','trusted_ancestry_json','poll_attempts','lease_until_ms','image_cursor_json'}
        fixed=('site','native_owner','owner_json','owner_digest','family_id','session_epoch','conversation_id','native_message',
            'request_id','request_digest','job_id','source_id','source_revision','question_digest','question_bytes','selection_json',
            'binding_json','authority_json','submit_json','envelope_digest','image_bindings_json','created_at_ms','expires_at_ms')
        if any(doc.get(key)!=before.get(key) for key in fixed):control.deny()
        if before.handoff_state!='pending' and doc.handoff_state!=before.handoff_state:control.deny()
        if doc.revision<before.revision or doc.fence<before.fence:control.deny()
        if before.state in {'succeeded','failed','cancelled','uncertain'} and doc.state!=before.state:control.deny()
        old=r.parse_json(before.trusted_ancestry_json.encode())
        if any(trusted.get(key)!=value for key,value in old.items()):control.deny()
