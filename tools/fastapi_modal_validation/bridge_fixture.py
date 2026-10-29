"""Synthetic HTTP double only: no Frappe, university, GPU or model implementation."""
from __future__ import annotations
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from .validate import fixture_read, PDF_SHA
from .fixture_scenarios import ScenarioState, CONTROL_PATH, CONTROL_OWNER, PROJECT, view
from .scenario_profiles import SECOND_OWNER, SECOND_CHANNEL, question_for_message
from scr.shared.service_auth import ServiceAuthSettings,ServicePurpose,ServiceAuthRequest,verify_http_request
from scr.integrations.raven_job_contract import RavenDeliveryCallback

SYNC_OWNER='synthetic-lms-sync@service.invalid'
APPROVER='lms-sync'
STAMP='2026-10-16T00:00:00Z'

def catalog(fixture):
    items=[]
    for kind,name,parent,doctype in [('course',fixture['course'],None,'LMS Course'),
            ('chapter',fixture['chapter'],fixture['course'],'Course Chapter'),
            ('lesson',fixture['lesson'],fixture['chapter'],'Course Lesson')]:
        row={'doctype':doctype,'kind':kind,'name':name,'parent':parent,'title':'SYNTHETIC '+kind,
             'title_ar':None,'sort_order':1,'published':True if kind=='course' else None,
             'modified':STAMP,'education_course':None,'programs':[]}
        row['digest']=hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest();items.append(row)
    return {'contract_version':'lms-read-v1','items':items,'next_cursor':None}

def lesson(fixture, size):
    # PDF carries all question-bearing content; the body is merely a fixture label.
    body='SYNTHETIC VALIDATION ONLY. Read the attached numeric-control PDF.'
    return {'contract_version':'lms-read-v1','lesson':fixture['lesson'],'course':fixture['course'],
        'chapter':fixture['chapter'],'modified':STAMP,'body_html':body,'body_format':'markdown',
        'body_digest':hashlib.sha256(body.encode()).hexdigest(),'attachments':[{
        'file':'synthetic-pdf-file-20261016','file_name':'synthetic-numeric-control.pdf',
        'content_type':'application/pdf','size':size,'modified':STAMP,'digest':PDF_SHA}]}

def source(fixture):
    return {'owner_user_id':fixture['owner_user_id'],'assigned_bot_id':fixture.get('assigned_bot_id','synthetic-assistant-bot-20261016'),
        'conversation_channel_id':fixture['channel'],'message_channel_id':fixture['channel'],
        'source_title':'SYNTHETIC validation conversation','channel_created_at':STAMP,'channel_last_activity_at':STAMP,
        'message_id':fixture['question_message_id'],'content':fixture['question'],
        'content_type':'plain','message_created_at':STAMP,'role':'user','source_revision':0}

class CallbackStore:
    def __init__(self,path):
        self.path=path
        with self.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS callbacks (job TEXT PRIMARY KEY,digest TEXT NOT NULL,reply TEXT NOT NULL,reply_id TEXT NOT NULL,received TEXT NOT NULL,attempts INTEGER NOT NULL)')
            c.execute('CREATE TABLE IF NOT EXISTS callback_scope (job TEXT PRIMARY KEY,source_json TEXT NOT NULL)')
    def db(self):return sqlite3.connect(self.path,timeout=5)
    def accept(self,payload,source_fixture=None):
        p=RavenDeliveryCallback.model_validate(payload)
        digest=hashlib.sha256(p.model_dump_json().encode()).hexdigest()
        with self.db() as c:
            row=c.execute('SELECT digest FROM callbacks WHERE job=?',(str(p.job_id),)).fetchone()
            if row and row[0]!=digest:raise ValueError('callback_changed')
            if row:c.execute('UPDATE callbacks SET attempts=attempts+1 WHERE job=?',(str(p.job_id),))
            else:c.execute('INSERT INTO callbacks VALUES(?,?,?,?,?,1)',(str(p.job_id),digest,p.reply,str(p.reply_message_id),datetime.now(timezone.utc).isoformat()))
            if source_fixture is not None:
                encoded=json.dumps({key:source_fixture[key] for key in ('owner_user_id','channel','question_message_id','question','assigned_bot_id') if key in source_fixture},sort_keys=True,separators=(',',':'))
                scope=c.execute('SELECT source_json FROM callback_scope WHERE job=?',(str(p.job_id),)).fetchone()
                if scope is not None and scope[0]!=encoded:raise ValueError('callback_scope_changed')
                c.execute('INSERT OR IGNORE INTO callback_scope VALUES(?,?)',(str(p.job_id),encoded))
        return {'job_id':str(p.job_id),'status':'delivered','raven_reply_message_id':str(p.reply_message_id)}
    def assistant_source(self,fixture,message_id):
        with self.db() as c:
            row=c.execute('SELECT reply,reply_id,source_json FROM callbacks LEFT JOIN callback_scope USING(job) WHERE reply_id=?',(message_id,)).fetchone()
        if row is None:return None
        value=source(json.loads(row[2]) if row[2] else fixture);value.update(message_id=row[1],content=row[0],role='assistant',message_created_at='2026-10-16T00:00:01Z',channel_last_activity_at='2026-10-16T00:00:01Z')
        return value
    def question_source_for_reply(self,fixture,message_id):
        with self.db() as c:
            row=c.execute('SELECT source_json FROM callbacks LEFT JOIN callback_scope USING(job) WHERE reply_id=?',(message_id,)).fetchone()
        if row is None:return None
        return source(json.loads(row[0]) if row[0] else fixture)
    def state(self,owner=None,baseline_owner=None):
        if owner is None:
            with self.db() as c:
                return [{'job_id':j,'reply_sha256':hashlib.sha256(r.encode()).hexdigest(),'received':t,'attempts':n} for j,r,t,n in c.execute('SELECT job,reply,received,attempts FROM callbacks ORDER BY job LIMIT 8')]
        with self.db() as c:
            rows=c.execute('SELECT job,reply,received,attempts,source_json FROM callbacks LEFT JOIN callback_scope USING(job) ORDER BY job LIMIT 17').fetchall()
        if len(rows)>=17:raise ValueError('synthetic_callback_bound_exceeded')
        return [{'job_id':j,'reply_sha256':hashlib.sha256(r.encode()).hexdigest(),'received':t,'attempts':n}
            for j,r,t,n,scope in rows if owner is None or (json.loads(scope)['owner_user_id'] if scope else baseline_owner)==owner]

def create_app():
    # Only root-running compose invokes the factory; no connection on module import.
    from raven_service_auth.service_auth import RedisReplayStore
    fixture_path=Path(os.environ['VALIDATION_FIXTURE_PATH']);fixture=fixture_read(fixture_path)
    raw=(fixture_path.parent/fixture['pdf']['path']).read_bytes()
    if hashlib.sha256(raw).hexdigest()!=PDF_SHA:raise ValueError('synthetic_pdf_changed')
    auth=ServiceAuthSettings.from_environment()
    if auth.mode!='signed':raise ValueError('signed_fixture_required')
    callbacks=CallbackStore(os.environ['VALIDATION_CALLBACK_DB'])
    control_enabled = os.environ.get('VALIDATION_FIXTURE_CONTROL_ENABLED') == 'true'
    if control_enabled and (os.environ.get('VALIDATION_PROJECT') != PROJECT or auth.environment != 'isolated'
            or fixture['site'] != 'raven.localhost'):
        raise ValueError('synthetic_control_requires_owned_isolated_project')
    control_key_id = os.environ.get('VALIDATION_FIXTURE_CONTROL_KEY_ID', '')
    if control_enabled:
        if not control_key_id:
            raise ValueError('synthetic_controller_key_id_required')
        control_key = auth.key(control_key_id, purpose=ServicePurpose.LIBRARY_ADMIN, site=fixture['site'])
        if control_key.status != 'active':
            raise ValueError('synthetic_controller_key_must_be_active')
    scenarios = ScenarioState(os.environ['VALIDATION_CALLBACK_DB']) if control_enabled else None
    app=FastAPI(title='Synthetic bridge HTTP double; not native Frappe',docs_url=None,redoc_url=None)
    async def authenticate(request, purpose, owner_only):
        body=await request.body()
        if len(body)>32768:raise HTTPException(413)
        headers={}
        for key,value in request.scope['headers']:
            key=key.decode('ascii').lower()
            if key in headers:raise HTTPException(401)
            headers[key]=value.decode('latin1')
        replay=RedisReplayStore.from_url(auth.replay_redis_url)
        try:
            principal=await verify_http_request(ServiceAuthRequest(request.method,request.url.scheme,headers.get('host',''),request.url.path,request.url.query,headers,body),settings=auth,purpose=purpose,expected_site=fixture['site'],replay_store=replay,require_owner_channel=not owner_only,require_owner=True,allow_owner_without_channel=owner_only)
        except Exception as error:raise HTTPException(401,detail={'error_type':type(error).__name__}) from None
        finally:await replay.close()
        return body, principal

    @app.post(CONTROL_PATH)
    async def synthetic_control(request: Request):
        if scenarios is None:
            raise HTTPException(404)
        body, principal = await authenticate(request, ServicePurpose.LIBRARY_ADMIN, True)
        if (principal.key_id != control_key_id or principal.owner_user_id != CONTROL_OWNER
                or principal.channel_id is not None):
            raise HTTPException(403)
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400) from None
        if not isinstance(payload, dict) or payload.get('owner_user_id') != CONTROL_OWNER:
            raise HTTPException(403)
        if set(payload) == {'owner_user_id'}:
            return scenarios.read()
        if set(payload) != {'owner_user_id', 'expected_revision', 'phase'}:
            raise HTTPException(400)
        try:
            return scenarios.advance(payload['expected_revision'], payload['phase'])
        except (ValueError, TypeError, IndexError):
            raise HTTPException(409, detail='synthetic_transition_refused') from None

    @app.post('/api/method/{method:path}')
    async def route(method:str,request:Request):
        known={'raven_chat_bridge.native_reader.'+n for n in ['library_identity','resolve_native_source','native_history_window','native_history_page','native_conversation','validation_fixture_state']}
        known|={'raven_chat_bridge.lms_read.'+n for n in ['lms_catalog','lms_lesson_content','lms_file']}
        known.add('raven_chat_bridge.events.deliver_job_result')
        known.add('raven_chat_bridge.api.native_browser_context')
        if method not in known:raise HTTPException(404)
        purpose=ServicePurpose.RESULT_WRITE if method.endswith('deliver_job_result') else ServicePurpose.NATIVE_READ
        owner_only=method.endswith(('library_identity','native_browser_context')) or '.lms_read.' in method
        body, principal = await authenticate(request, purpose, owner_only)
        try:payload=json.loads(body)
        except ValueError:raise HTTPException(400) from None
        if not isinstance(payload, dict):raise HTTPException(400)
        owner=payload.get('owner_user_id')
        active_fixture=fixture
        if control_enabled and owner==SECOND_OWNER:
            active_fixture=dict(fixture,owner_user_id=SECOND_OWNER,channel=SECOND_CHANNEL,assigned_bot_id='synthetic-second-assistant-bot-20261016')
        expected_owner=SYNC_OWNER if '.lms_read.' in method else active_fixture['owner_user_id']
        if method.endswith('library_identity') and owner==APPROVER:expected_owner=APPROVER
        if owner!=expected_owner or principal.owner_user_id!=owner:raise HTTPException(403)
        if not owner_only:
            if payload.get('channel_id')!=active_fixture['channel'] or principal.channel_id!=active_fixture['channel']:raise HTTPException(403)
        state = scenarios.read() if scenarios else {'phase':'baseline'}
        catalogue, lessons, files = view(fixture, raw, state, catalog, lesson)
        if method.endswith('native_browser_context'):
            if set(payload)!={'owner_user_id'}:raise HTTPException(400)
            value={'schema_version':1,'owner_user_id':owner,'parent_channel':active_fixture['channel'],'thread_channels':[]}
        elif method.endswith('library_identity'):
            value={'owner_user_id':owner,'enabled':True,'roles':['Moderator'] if owner==APPROVER else ['Student'],
                   'program':None,'course_source_ids':[],'lms_course_ids':[] if state['phase'] == 'revoked' and owner == fixture['owner_user_id'] else [fixture['course']],
                   'has_student_record':owner!=APPROVER}
        elif method.endswith('lms_catalog'):
            if payload.get('cursor') is not None:raise HTTPException(400)
            value=catalogue
        elif method.endswith('lms_lesson_content'):
            if payload.get('lesson') not in lessons:raise HTTPException(404)
            value=lessons[payload['lesson']]
        elif method.endswith('lms_file'):
            if payload.get('file') not in files:raise HTTPException(404)
            file_raw=files[payload['file']]
            offset=payload.get('offset');length=payload.get('length')
            if type(offset) is not int or type(length) is not int or not 0<=offset<len(file_raw) or not 1<=length<=1048576:raise HTTPException(400)
            return Response(file_raw[offset:offset+length],media_type='application/octet-stream')
        elif method.endswith('deliver_job_result'):
            matched=question_for_message(fixture,payload.get('question_message_id'),enabled=control_enabled)
            if (matched is None or matched['owner_user_id']!=owner or matched['channel']!=payload.get('channel_id')
                    or payload.get('question_digest')!=hashlib.sha256(matched['question'].encode()).hexdigest()):raise HTTPException(403)
            try:value=callbacks.accept(payload,matched if control_enabled else None)
            except ValueError:raise HTTPException(409) from None
        elif method.endswith('native_conversation'):
            value={'owner_user_id':owner,'site':fixture['site'],'conversation_channel_id':active_fixture['channel'],
                   'assigned_bot_id':active_fixture.get('assigned_bot_id','synthetic-assistant-bot-20261016'),'created_at':STAMP,'last_activity_at':STAMP,'last_activity_is_creation_fallback':False}
        elif method.endswith('validation_fixture_state'):value={'synthetic':True,'callbacks':callbacks.state(owner,fixture['owner_user_id']) if control_enabled else callbacks.state()}
        elif method.endswith('resolve_native_source'):
            message_id=payload.get('message_id')
            matched=question_for_message(fixture,message_id,enabled=control_enabled)
            value=source(matched) if matched is not None else callbacks.assistant_source(fixture,message_id)
            if value is None:raise HTTPException(404)
            if value['owner_user_id']!=owner or value['message_channel_id']!=active_fixture['channel']:raise HTTPException(403)
        else:
            message_id=payload.get('message_id',fixture['question_message_id'])
            matched=question_for_message(fixture,message_id,enabled=control_enabled)
            rows=[source(matched)] if matched is not None else []
            if matched is None:
                assistant=callbacks.assistant_source(fixture,message_id)
                if assistant is None:raise HTTPException(404)
                if assistant['owner_user_id']!=owner or assistant['message_channel_id']!=active_fixture['channel']:raise HTTPException(403)
                question_source=callbacks.question_source_for_reply(fixture,message_id)
                if question_source is None:raise HTTPException(404)
                rows.append(question_source)
                rows.append(assistant)
            if any(row['owner_user_id']!=owner or row['message_channel_id']!=active_fixture['channel'] for row in rows):raise HTTPException(403)
            value={'sources':rows,'has_more_before':False} if method.endswith('native_history_window') else {'sources':rows,'has_more':False}
        return {'message':value}
    return app
