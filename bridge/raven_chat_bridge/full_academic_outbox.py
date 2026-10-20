"""Bounded service-only academic plans/outbox. No Student, GPU or cleanup ACK."""
import hashlib
import hmac
import json
import secrets
import time

import frappe
from werkzeug.wrappers import Response

from . import config, full_sessions, full_sources as sources, full_academic as academic
from . import full_file_transport as transport, policy, storage
from . import v21_models as models, v21_rules as rules

EVENT = 'Assistant Full Academic Event'
TRANSFER = 'Assistant Full Academic Transfer'
MAX_SOURCES = 8
MAX_BATCH_BYTES = 50 * 1024 * 1024
PREPARE_SECONDS = 30
APPLY_SECONDS = 1
DEADLINE_MS = 300_000
LEASE_MS = 30_000
TERMINAL = frozenset({'acked', 'refused', 'cancelled', 'dead-letter'})


def deny():
    raise frappe.PermissionError('Full academic operation unavailable')


def enabled():
    if not config.full_academic_transport_enabled():deny()


def rows(doctype, filters, fields, cap=10, *, lock=False):
    if doctype not in {EVENT, TRANSFER} or not 1 <= cap <= 50:deny()
    found = frappe.db.get_values(doctype, filters=filters, fieldname=fields, as_dict=True,
        for_update=lock, cache=False, order_by=None, limit=cap + 1)
    if len(found) > cap:deny()
    return found


def save(doc, **values):
    for key, value in values.items():setattr(doc, key, value)
    with storage.trusted():doc.save(ignore_permissions=True)


def _operator():
    """Explicit native admin POST, independent of student/family authority."""
    enabled()
    request = getattr(frappe.local, 'request', None)
    if request is None or request.method != 'POST' or getattr(frappe.flags, 'read_only', False):deny()
    headers = request.headers
    if (headers.get('Origin') != 'https://' + config.site() or headers.get('Sec-Fetch-Site') not in (None,'same-origin')
            or headers.get('Authorization') or headers.get('X-Frappe-API-Key') or headers.get('X-Frappe-API-Secret')):deny()
    user, sid = frappe.session.user, getattr(frappe.session,'sid',None)
    context = getattr(frappe.local,'session_obj',None)
    data = getattr(frappe.session,'data',None)
    csrf, supplied = getattr(data,'csrf_token',None), headers.get('X-Frappe-CSRF-Token')
    if (user == 'Guest' or type(sid) is not str or not 20 <= len(sid) <= 256 or not sid.isascii()
            or any(ord(c)<=32 or ord(c)==127 for c in sid) or request.cookies.get('sid') != sid
            or context is None or getattr(context,'sid',None)!=sid or getattr(context,'user',None)!=user
            or type(csrf) is not str or not csrf.isascii() or not csrf or type(supplied) is not str or not supplied.isascii()
            or not hmac.compare_digest(csrf,supplied) or getattr(data,'audit_user',None) or getattr(data,'impersonated_by',None)):deny()
    if {'owner','owner_user_id','owner_pseudonym','site','sid','role','service_identity'}.intersection(getattr(frappe,'form_dict',{}) or {}):deny()
    account = frappe.db.get_values('User',filters={'name':user},fieldname=['name','enabled'],
        as_dict=True,for_update=True,cache=False,order_by=None,limit=2)
    if len(account)!=1 or account[0]['name']!=user or account[0]['enabled']!=1:deny()
    full_sessions.primary_session(user)  # Real request SID under User lock, no fake Owner.
    roles = frappe.db.get_values('Has Role',filters={'parent':user,'parenttype':'User','parentfield':'roles'},
        fieldname=['role'],as_dict=True,for_update=True,cache=False,order_by=None,limit=65)
    if len(roles)>64 or not any(row['role']=='System Manager' for row in roles):deny()


def selectors(value):
    if type(value) is str:
        value=rules.parse_json(value.encode('utf-8'),maximum_bytes=8192)
    if type(value) is not list or not 1 <= len(value) <= MAX_SOURCES:deny()
    result=[]
    for item in value:
        if type(item) is not dict or set(item) not in ({'course','lesson'},{'course','lesson','file'}):deny()
        clean={key:sources.native_name(name) for key,name in item.items()}
        result.append(clean)
    result.sort(key=lambda item:rules.canonical_json(item))
    if len({rules.digest(item) for item in result})!=len(result):deny()
    return result


def _alias(item):
    return sources.alias('pdf' if 'file' in item else 'text',item.get('file',item['lesson']),sources.alias('lesson',item['lesson']))


def _before(row):
    if row is None:return None
    return {key:row[key] for key in ('resource_version','catalog_generation','state','source_digest','resource_json','pending_json')}


def _fingerprint(content):
    graph={key:value for key,value in content.graph.values().items() if key not in {'membership','progress','locked'}}
    resource=content.resource.model_dump(mode='json')
    return rules.digest([rules.digest(graph),{key:value for key,value in resource.items()
        if key not in {'resource_version','catalog_generation'}},content.taxonomy.model_dump(mode='json')])


def _prepare_one(item):
    """One bounded CPU/source transaction. Never accumulate locks over a batch."""
    storage.begin_fresh()
    try:
        try:
            graph=sources.graph(item['course'],item['lesson'])
            content=academic.read_pdf(graph,item['file']) if 'file' in item else academic.read_lesson(graph)
            # C4a takes native Course/graph locks before any own source row.
            old=sources.source_row(_alias(item),optional=True)
            if old and (old['native_course'],old['native_lesson'])!=(item['course'],item['lesson']):deny()
            fingerprint=_fingerprint(content)
            withdrawal=bool(old and old['resource_json'] and (old['state']=='withdrawn' or old['source_digest']!=fingerprint))
            return {'selector':item,'alias':content.resource.resource_id,'before':_before(old),
                'fingerprint':fingerprint,'withdrawal':withdrawal,'missing':False,'reason':'placement-changed',
                'resource':content.resource.model_dump(mode='json'),'content':content}
        except sources.SourceDenied as error:
            old=sources.source_row(_alias(item),optional=True)
            if old and (old['native_course'],old['native_lesson'])!=(item['course'],item['lesson']):deny()
            if not old or not old['resource_json']:raise
            return {'selector':item,'alias':old['alias'],'before':_before(old),'fingerprint':None,
                'withdrawal':True,'missing':True,'reason':error.code if error.code in {'missing','unpublished','cross-course','ambiguous','placement-changed'} else 'ambiguous',
                'resource':models.AcademicResource.model_validate_json(old['resource_json']).model_dump(mode='json'),'content':None}
    finally:
        # C4a may insert immutable alias rows; only those own-ledger writes commit here.
        storage.release_connection()


def prepare(value):
    start=time.monotonic();scope=selectors(value);prepared=[];total=0
    for item in scope:
        if time.monotonic()-start>PREPARE_SECONDS:deny()
        record=_prepare_one(item);prepared.append(record)
        total+=0 if record['missing'] else record['resource']['byte_length']
        if total>MAX_BATCH_BYTES or time.monotonic()-start>PREPARE_SECONDS:deny()
    if len({record['alias'] for record in prepared})!=len(prepared):deny()
    public=[{key:value for key,value in record.items() if key!='content'} for record in prepared]
    digest=policy.opaque('full-academic-preview-v1',rules.canonical_json(public).decode('utf-8'))
    return scope,prepared,digest,total


def _reply(value):
    return Response(rules.canonical_json({'message':value}),content_type='application/json',
        headers={'Cache-Control':'no-store','Pragma':'no-cache','X-Content-Type-Options':'nosniff'})


@frappe.whitelist(methods=['POST'])
def preview(scope_ids):
    storage.begin_fresh();_operator();storage.release_connection()
    _,prepared,digest,total=prepare(scope_ids)
    storage.begin_fresh();_operator()
    return _reply({'plan_digest':digest,'sources':len(prepared),'withdrawals':sum(row['withdrawal'] for row in prepared),
        'byte_length':total,'preview_only':True,'alias_ledger_writes':True,'content_grant':False})


def _status(plan_id):
    if type(plan_id) is not str or len(plan_id)!=64 or any(c not in '0123456789abcdef' for c in plan_id):deny()
    found=rows(EVENT,{'site':config.site(),'plan_id':plan_id},['state','event_id','safe_code'],MAX_SOURCES)
    return {'plan_id':plan_id,'events':len(found),'states':{state:sum(row['state']==state for row in found)
        for state in ('pending','sending','acked','refused','cancelled','dead-letter')},
        'transport_only':True,'native_ack':False,'index_ready':False}


def _enqueue(plan_id,scope_digest,payload,selector):
    event=models.ControlEvent(event_id=rules.digest(['academic-event-v1',plan_id,rules.event_key(payload)]),
        idempotency_key=rules.event_key(payload),payload=payload)
    name=storage.identity('full-academic-event',config.site(),event.event_id)
    if rows(EVENT,{'name':name},['name'],1,lock=True):deny()
    resource=payload.resource
    generation=payload.generation if isinstance(payload,models.AcademicTombstone) else resource.catalog_generation
    storage.insert(EVENT,name,site=config.site(),plan_id=plan_id,scope_digest=scope_digest,source_alias=resource.resource_id,
        resource_version=resource.resource_version,catalog_generation=generation,event_id=event.event_id,event_digest=rules.wire_digest(event),
        event_json=event.model_dump_json(),selector_json=rules.canonical_json(selector).decode(),state='pending',attempts=0,
        fence=0,lease_until_ms=0,next_eligible_ms=0,expires_at_ms=storage.now_ms()+DEADLINE_MS,safe_code='')
    if isinstance(payload,models.AcademicCatalog):
        transfer_id=storage.identity('full-academic-transfer',config.site(),plan_id,event.event_id)
        storage.insert(TRANSFER,transfer_id,site=config.site(),plan_id=plan_id,event_name=name,source_alias=resource.resource_id,
            resource_version=resource.resource_version,catalog_generation=generation,resource_json=resource.model_dump_json(),
            selector_json=rules.canonical_json(selector).decode(),contract_set_digest=config.full_contract_set_digest(),
            state='pending',part_index=0,part_count=(resource.byte_length+academic.PART_BYTES-1)//academic.PART_BYTES,
            attempts=0,fence=0,lease_until_ms=0,next_eligible_ms=0,expires_at_ms=storage.now_ms()+DEADLINE_MS,
            receipts_json='[]',safe_code='')
    frappe.enqueue('raven_chat_bridge.full_academic_outbox.tick',queue=config.queue(),timeout=30,
        enqueue_after_commit=True,job_id='full-academic:'+config.site()+':'+name,deduplicate=True)


def _anchor_courses(scope):
    # Every native graph starts with this same primary Course row. Acquire all
    # present roots in a stable order before Source, including multi-course plans.
    # An absent root is only a bounded observation, never a gap/phantom grant.
    for course in sorted({item['course'] for item in scope}):
        found=sources.rows('LMS Course',{'name':course},sorted(sources.NATIVE_FIELDS['LMS Course']),1)
        if len(found)>1:deny()


@frappe.whitelist(methods=['POST'])
def confirm(scope_ids,plan_digest,confirm_mass_withdrawal=False):
    storage.begin_fresh();_operator();scope=selectors(scope_ids)
    existing=rows(EVENT,{'site':config.site(),'plan_id':plan_digest},['scope_digest'],MAX_SOURCES)
    if existing:
        if any(row['scope_digest']!=rules.digest(scope) for row in existing):deny()
        return _reply(_status(plan_digest))
    storage.release_connection()
    _,prepared,current,_=prepare(scope)
    if current!=plan_digest or (any(row['withdrawal'] for row in prepared) and confirm_mass_withdrawal is not True):deny()
    started=time.monotonic()
    storage.begin_fresh()
    try:
        _operator()
        _anchor_courses(scope)
        # Native roots/graph/body checks precede Source CAS. These held Course
        # anchors also precede C4a.publish's repeated native checks below.
        # No source lock is held while waiting for a different root Course.
        # Final checks all complete BEFORE the first withdrawal.
        for record in prepared:
            if time.monotonic()-started>APPLY_SECONDS:deny()
            if record['missing']:
                absent=False
                try:
                    graph=sources.graph(record['selector']['course'],record['selector']['lesson'])
                    public=academic._public_row(graph)
                    if 'file' in record['selector']:
                        _,path=academic._file(graph,record['selector']['file'],public)
                        try:path.lstat()
                        except FileNotFoundError:absent=True
                    else:academic.canonical_public(public)
                except sources.SourceDenied:absent=True
                if not absent:deny()  # Missing/denied source changed: require a new preview.
            else:academic._validate_content(record['content'])
        if time.monotonic()-started>APPLY_SECONDS:deny()
        for record in sorted(prepared,key=lambda item:item['alias']):
            if _before(sources.source_row(record['alias'],optional=True))!=record['before']:deny()
        for record in sorted(prepared,key=lambda item:item['alias']):
            payload=sources.withdraw(record['alias'],reason=record['reason']) if record['missing'] else academic.publish(record['content'])
            _enqueue(plan_digest,rules.digest(scope),payload,record['selector'])
            if time.monotonic()-started>APPLY_SECONDS:deny()
        result=_status(plan_digest)
    except BaseException:
        frappe.db.rollback();raise
    storage.release_connection()
    return _reply(result)


@frappe.whitelist(methods=['POST'])
def status(plan_id):
    storage.begin_fresh();_operator()
    return _reply(_status(plan_id))


def _source(doc, *, tombstone=False):
    row=sources.source_row(doc.source_alias)
    if (row['resource_version'],row['catalog_generation'])!=(doc.resource_version,doc.catalog_generation):deny()
    if tombstone:
        if row['state']!='withdrawn':deny()
    elif row['state'] not in {'pending','ready'}:deny()
    actual=models.AcademicResource.model_validate_json(row['resource_json'])
    claimed=models.AcademicResource.model_validate_json(doc.resource_json) if doc.doctype==TRANSFER else models.ControlEvent.model_validate_json(doc.event_json).payload.resource
    if claimed!=actual:deny()
    return row


def _candidate(doctype):
    found=frappe.db.get_values(doctype,filters={'site':config.site(),'state':['in',['pending','sending']],
        'next_eligible_ms':['<=',storage.now_ms()],'lease_until_ms':['<=',storage.now_ms()]},
        fieldname=['name','source_alias','selector_json'],as_dict=True,for_update=False,cache=False,order_by='creation asc',limit=10)
    return found[0] if found else None


def _parent(event,doc):
    payload=models.ControlEvent.model_validate_json(event.event_json).payload
    if (event.site,event.plan_id,event.source_alias,event.resource_version,event.catalog_generation)!=(
        doc.site,doc.plan_id,doc.source_alias,doc.resource_version,doc.catalog_generation):deny()
    if not isinstance(payload,models.AcademicCatalog) or payload.resource!=models.AcademicResource.model_validate_json(doc.resource_json):deny()


def _claim(doctype,item):
    storage.begin_fresh()
    sources.source_row(item['source_alias'])  # Source -> Event -> Transfer, never reversed.
    if doctype==TRANSFER:
        routing=rows(TRANSFER,{'name':item['name']},['event_name'],1)
        if len(routing)!=1:deny()
        event=frappe.get_doc(EVENT,routing[0]['event_name'],for_update=True)
        if event.state!='acked':
            if event.state in TERMINAL:
                blocked=frappe.get_doc(TRANSFER,item['name'],for_update=True)
                save(blocked,state='cancelled',safe_code='parent-refused',lease_until_ms=0,fence=blocked.fence+1)
            return None
    doc=frappe.get_doc(doctype,item['name'],for_update=True)
    if doctype==TRANSFER:_parent(event,doc)
    now=storage.now_ms()
    if (doc.site,doc.source_alias)!=(config.site(),item['source_alias']):deny()
    if doc.state not in {'pending','sending'} or doc.lease_until_ms>now or doc.next_eligible_ms>now:return None
    if doc.attempts>=3 or now>=doc.expires_at_ms:
        save(doc,state='dead-letter',safe_code='deadline');return None
    tombstone=doctype==EVENT and models.ControlEvent.model_validate_json(doc.event_json).payload.domain=='academic.tombstone'
    _source(doc,tombstone=tombstone)
    save(doc,state='sending',attempts=doc.attempts+1,fence=doc.fence+1,lease_until_ms=min(now+LEASE_MS,doc.expires_at_ms))
    return doc


def _finish(doctype,name,fence,*,outcome,code=None,retry=None,part=None):
    storage.begin_fresh()
    routing=rows(doctype,{'name':name},['source_alias'],1)
    if len(routing)!=1:deny()
    sources.source_row(routing[0]['source_alias'])
    if doctype==TRANSFER:
        route=rows(TRANSFER,{'name':name},['event_name'],1)
        event=frappe.get_doc(EVENT,route[0]['event_name'],for_update=True)
        if event.state!='acked':deny()
    doc=frappe.get_doc(doctype,name,for_update=True)
    if doctype==TRANSFER:_parent(event,doc)
    now=storage.now_ms()
    if doc.state!='sending' or doc.fence!=fence or now>=doc.lease_until_ms or now>=doc.expires_at_ms:deny()
    tombstone=doctype==EVENT and models.ControlEvent.model_validate_json(doc.event_json).payload.domain=='academic.tombstone'
    _source(doc,tombstone=tombstone)
    if outcome in {'accepted','duplicate'}:
        if doctype==TRANSFER:
            if part is None or part.part_index!=doc.part_index or part.transfer_id!=doc.name:deny()
            receipts=json.loads(doc.receipts_json)
            if len(receipts)!=doc.part_index:deny()
            receipts.append({'part_index':part.part_index,'part_sha256':part.part_sha256,'byte_length':part.byte_length})
            next_index=doc.part_index+1
            save(doc,state='acked' if next_index==doc.part_count else 'pending',part_index=next_index,
                attempts=0,lease_until_ms=0,next_eligible_ms=now,receipts_json=rules.canonical_json(receipts).decode(),safe_code='')
        else:save(doc,state='acked',lease_until_ms=0,safe_code='')
        # Progress only: enqueue a fresh bounded CPU/transport tick AFTER this
        # cursor/ACK commits. No automatic paid dispatch or failed-HTTP loop.
        # A minute scheduler alone cannot deliver fifty parts inside five minutes.
        if doctype==EVENT or doc.state=='pending':
            frappe.enqueue('raven_chat_bridge.full_academic_outbox.tick',queue=config.queue(),timeout=30,
                enqueue_after_commit=True,job_id='full-academic-progress:'+config.site()+':'+doc.name+':'+str(fence),
                deduplicate=True)
        return
    if (retry is not None and code=='unavailable' and retry.mode=='retry-identical-transport'
            and retry.remaining_attempts>0):
        floor=max(doc.attempts,3-retry.remaining_attempts)
        if floor<3 and now+retry.retry_after_ms<doc.expires_at_ms:
            save(doc,state='pending',attempts=floor,next_eligible_ms=now+retry.retry_after_ms,lease_until_ms=0,safe_code='unavailable');return
    save(doc,state='refused',lease_until_ms=0,safe_code=code if code in {'unavailable','expired','source-changed','conflict','tombstoned','revoked','profile-disabled'} else 'unavailable')


def _cancel_source(doctype,item):
    storage.begin_fresh()
    sources.source_row(item['source_alias'])
    if doctype==TRANSFER:
        route=rows(TRANSFER,{'name':item['name']},['event_name'],1)
        if not route:return
        frappe.get_doc(EVENT,route[0]['event_name'],for_update=True)
    doc=frappe.get_doc(doctype,item['name'],for_update=True)
    if doc.site!=config.site() or doc.source_alias!=item['source_alias']:deny()
    if doc.state in {'pending','sending'}:
        save(doc,state='cancelled',safe_code='source-changed',lease_until_ms=0,fence=doc.fence+1)
    storage.release_connection()


def tick():
    """At most one service event and one part. No student or service GPU authority."""
    if not config.full_academic_transport_enabled():return
    for doctype in (EVENT,TRANSFER):
        storage.begin_fresh();item=_candidate(doctype)
        if not item:storage.release_connection();continue
        prepared=None
        try:
            # Prepare bytes/source before taking own Event/Transfer claim locks.
            if doctype==TRANSFER:
                prepared=_prepare_one(selectors([json.loads(item['selector_json'])])[0])
                if prepared['missing']:deny()
            doc=_claim(doctype,item)
            if doc is None:storage.release_connection();continue
            name,fence=doc.name,doc.fence
            storage.release_connection()  # Claim/fence/slot durable BEFORE CPU or HTTP.
            if doctype==EVENT:
                event=models.ControlEvent.model_validate_json(doc.event_json)
                if rules.wire_digest(event)!=doc.event_digest or event.idempotency_key!=rules.event_key(event.payload):deny()
                if isinstance(event.payload,models.AcademicCatalog):
                    content=_prepare_one(selectors([json.loads(doc.selector_json)])[0])
                    if content['missing'] or content['resource']!=event.payload.resource.model_dump(mode='json'):deny()
                    # Preparation released locks; reacquire Source -> Event and recheck original fence.
                    storage.begin_fresh();sources.source_row(doc.source_alias)
                    doc=frappe.get_doc(EVENT,name,for_update=True)
                    if doc.state!='sending' or doc.fence!=fence or storage.now_ms()>=doc.lease_until_ms:deny()
                    _source(doc)
                request=models.FullControl(contract='assistant-v2.1',profile='full-r1',domain='control.full',
                    site=config.site(),purpose='library-admin',owner=None,channel_id=None,direction='native-to-rag',
                    poll_nonce=secrets.token_hex(24),events=[event])
                response=transport.control(request);ack=response.acks[0]
                if isinstance(event.payload,models.AcademicCatalog):
                    # Peer ACK is not authority that the native source stayed live.
                    # Reuse EXACT sent snapshot; this precedes own finish/CAS locks.
                    academic._validate_content(content['content'])
                _finish(EVENT,name,fence,outcome=ack.outcome,code=ack.refusal_code,retry=ack.retry)
            else:
                resource=models.AcademicResource.model_validate_json(doc.resource_json)
                if prepared['content'].resource!=resource:deny()
                part=academic.part(prepared['content'],name,doc.part_index)
                # Academic.part revalidates native state; transport commits before HTTP.
                receipt=transport.put_part(part,contract_set_digest=doc.contract_set_digest)
                # Recheck native body/File after HTTP before accepting the cursor ACK.
                academic._validate_content(prepared['content'])
                _finish(TRANSFER,name,fence,outcome=receipt.outcome,code=receipt.refusal_code,retry=receipt.retry,part=part)
            storage.release_connection()
        except (sources.SourceDenied,frappe.PermissionError):
            frappe.db.rollback()
            try:_cancel_source(doctype,item)
            except Exception:frappe.db.rollback()
            storage.release_connection()
        except Exception:
            # No raw exception, bytes or paths. Claimed slot remains consumed; expiry
            # permits bounded transport retry under a new fence, never a paid retry.
            frappe.db.rollback();storage.release_connection()


def validate_ledger(doc, *, transfer):
    """DocType invariants; generic access is denied before this by AssistantDocument."""
    before=doc.get_doc_before_save()
    immutable=['site','plan_id','source_alias','resource_version','catalog_generation','selector_json','expires_at_ms']
    immutable+=['event_name','resource_json','contract_set_digest','part_count'] if transfer else ['scope_digest','event_id','event_digest','event_json']
    if before:
        if any(doc.get(key)!=before.get(key) for key in immutable):deny()
        if before.state in TERMINAL and doc.state!=before.state:deny()
        if doc.fence<before.fence:deny()
        if transfer:
            if doc.part_index not in {before.part_index,before.part_index+1}:deny()
            if doc.part_index==before.part_index and doc.attempts<before.attempts:deny()
        elif doc.attempts<before.attempts:deny()
    if doc.site!=config.site() or doc.state not in {'pending','sending','acked','refused','cancelled','dead-letter'}:deny()
    for key in ('resource_version','catalog_generation','attempts','fence','lease_until_ms','next_eligible_ms','expires_at_ms'):
        if type(doc.get(key)) is not int or not 0<=doc.get(key)<2**63:deny()
    if doc.resource_version<1 or doc.catalog_generation<1 or not 0<=doc.attempts<=3:deny()
    if doc.state=='sending' and (doc.attempts<1 or doc.fence<1 or not 0<doc.lease_until_ms<=doc.expires_at_ms):deny()
    selected=selectors([json.loads(doc.selector_json)])[0]
    if _alias(selected)!=doc.source_alias:deny()
    if type(doc.plan_id) is not str or len(doc.plan_id)!=64 or any(c not in '0123456789abcdef' for c in doc.plan_id):deny()
    if transfer:
        resource=models.AcademicResource.model_validate_json(doc.resource_json)
        if (resource.site,resource.resource_id,resource.resource_version,resource.catalog_generation)!=(doc.site,doc.source_alias,doc.resource_version,doc.catalog_generation):deny()
        if (type(doc.part_index) is not int or type(doc.part_count) is not int or not 0<=doc.part_index<=doc.part_count<=50
                or doc.part_count!=(resource.byte_length+academic.PART_BYTES-1)//academic.PART_BYTES):deny()
        receipts=rules.parse_json(doc.receipts_json.encode(),maximum_bytes=16384)
        if type(receipts) is not list or len(receipts)!=doc.part_index:deny()
        for index,item in enumerate(receipts):
            if (type(item) is not dict or set(item)!={'part_index','part_sha256','byte_length'} or item['part_index']!=index
                    or type(item['part_index']) is not int or type(item['byte_length']) is not int
                    or item['byte_length']!=min(academic.PART_BYTES,resource.byte_length-index*academic.PART_BYTES)
                    or type(item['part_sha256']) is not str or not rules.re_digest(item['part_sha256'])):deny()
        if before:
            old=json.loads(before.receipts_json)
            if receipts[:len(old)]!=old:deny()
        if (doc.state=='acked')!=(doc.part_index==doc.part_count):deny()
        if type(doc.contract_set_digest) is not str or not rules.re_digest(doc.contract_set_digest):deny()
    else:
        value=models.ControlEvent.model_validate_json(doc.event_json)
        if value.payload.domain not in {'academic.catalog','academic.tombstone'}:deny()
        resource=value.payload.resource
        generation=value.payload.generation if isinstance(value.payload,models.AcademicTombstone) else resource.catalog_generation
        if ((resource.site,resource.resource_id,resource.resource_version,generation)!=(doc.site,doc.source_alias,doc.resource_version,doc.catalog_generation)
                or (value.event_id,rules.wire_digest(value),value.idempotency_key)!=(doc.event_id,doc.event_digest,rules.event_key(value.payload))):deny()


def apply_automatic(scope,prepared,plan_digest,*,lease=None,notice=None):
    """Internal service application, NOT an admin RPC or student authority.

    The caller supplied a complete bounded forecast. All graph/content/Source
    checks precede every withdrawal. Dirty is checked LAST under its durable fence
    before commit; a concurrent notice rolls back the whole own-ledger batch.
    """
    if not config.full_academic_sync_enabled():deny()
    if not prepared or len(prepared)>MAX_SOURCES or len(prepared)!=len(scope):deny()
    if sum(0 if item['missing'] else item['resource']['byte_length'] for item in prepared)>MAX_BATCH_BYTES:deny()
    # No import cycle and no body-derived assertion: rederive the exact forecast
    # policy from the trusted notice and known own-source set before transaction.
    if any(item['withdrawal'] for item in prepared):
        if (lease is None or type(notice) is not dict or notice.get('origin')!='native-hook'
                or notice.get('event') not in {'after_insert','on_update','on_trash'}
                or len({item['selector']['lesson'] for item in prepared})!=1):deny()
    started=time.monotonic()
    storage.begin_fresh()
    try:
        _anchor_courses(scope)
        for item in prepared:
            if time.monotonic()-started>=APPLY_SECONDS:deny()
            if item['missing']:
                absent=False
                try:
                    graph=sources.graph(item['selector']['course'],item['selector']['lesson'])
                    public=academic._public_row(graph)
                    if 'file' in item['selector']:
                        _,path=academic._file(graph,item['selector']['file'],public)
                        try:path.lstat()
                        except FileNotFoundError:absent=True
                    else:academic.canonical_public(public)
                except sources.SourceDenied:absent=True
                if not absent:deny()
            else:academic._validate_content(item['content'])
        for item in sorted(prepared,key=lambda value:value['alias']):
            if _before(sources.source_row(item['alias'],optional=True))!=item['before']:deny()
        if time.monotonic()-started>=APPLY_SECONDS:deny()
        existing=rows(EVENT,{'site':config.site(),'plan_id':plan_digest},['scope_digest'],MAX_SOURCES)
        if existing:
            if len(existing)!=len(prepared) or any(row['scope_digest']!=rules.digest(scope) for row in existing):deny()
        else:
            for item in sorted(prepared,key=lambda value:value['alias']):
                payload=(sources.withdraw(item['alias'],reason=item['reason']) if item['missing'] else academic.publish(item['content']))
                _enqueue(plan_digest,rules.digest(scope),payload,item['selector'])
        # Source -> Event -> Transfer -> Dirty. No HTTP or native writer mutation.
        if lease:
            dirty=frappe.get_doc('Assistant Full Academic Dirty',lease[0],for_update=True)
            if (dirty.fence,dirty.revision,dirty.state)!=(lease[1],lease[2],'claimed') or storage.now_ms()>=dirty.lease_until_ms:deny()
            if any(item['withdrawal'] for item in prepared):
                if dirty.record_kind!='target' or rules.parse_json(dirty.notice_json.encode())!=notice:deny()
            save(dirty,state='clean',lease_until_ms=0,safe_code='')
        if time.monotonic()-started>=APPLY_SECONDS:deny()
    except BaseException:
        frappe.db.rollback();raise
    storage.release_connection()
