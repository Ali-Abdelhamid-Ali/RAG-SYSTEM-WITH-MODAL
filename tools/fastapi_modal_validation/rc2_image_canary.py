"""Root-operated synthetic RC2 canaries; importing/preparing makes no network calls.

Fresh Compose -p namespace is mandatory: preserve the older volumes/receipts.
Keep validate.PROJECT/site/database names unchanged inside that new namespace.
Use frozen RC2 source + new dependency image; bootstrap only NEW config/state.
Bootstrap R5 does NOT enable structured output. Root must establish actual v1
transport compatibility, then enable both structured capability settings in the
new owned runtime config. Never assert transport verification just to pass this
check. Existing entry.py trace mode retains the real LangSmith provider config.

Bridge command: uvicorn tools.fastapi_modal_validation.rc2_image_canary:create_app
--factory --host 0.0.0.0 --port 8080 (entry.py bridge). Set
RC2_IMAGE_CANARY_MANIFEST=/state/rc2-canaries/manifest.json in bridge/dispatcher.
Dispatcher command: python -m tools.fastapi_modal_validation.rc2_image_canary dispatcher --owner-approved-live
(entry.py trace). This wrapper records the real worker boundary, changes no
messages/results, and refuses mismatched image bytes before model dispatch.

Root runs prepare once; inspect, submit ONE --case and observe separately.
No action iterates paid submissions. A STARTING receipt is never overwritten;
ambiguity means observe/drain, never a new ID or resubmit. Private PDF upload and
indexing use existing private_upload_probe upload/verify ONCE, then reuse its
accepted receipt in cases 4-6. Empty source lists in cases 1-3 deliberately select
no material (LibraryManagementService contract); they do not broaden retrieval.
After observe delivery Root uses trace_locator.trace_id with the existing
/campaign/ops.py trace command and a fresh receipt. Correlate trace raw completion,
prompt, source-context hashes, local dispatch.run_id, schema hash and final answer;
a local dispatch receipt alone never proves remote trace arrival or all four routes.
The question is about synthetic shapes/colors, never patient/medical accuracy.
All execution, including offline preparation/tests, belongs in Docker Compose.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
from uuid import UUID

from raven_service_auth.service_auth import RedisReplayStore
from scr.shared.service_auth import ServiceAuthSettings, ServicePurpose, ServiceAuthRequest, verify_http_request
from .bridge_fixture import create_app as baseline_app, CallbackStore, source
from .validate import fixture_read
from .fixture_scenarios import ScenarioState
from .scenario_acceptance import runtime_gate
import scr.integrations.raven_job_service as jobs
from .scenario_acceptance import runtime_gate, signed, answer_exists, answer_record, control_state
from . import gateway_metrics
from scr.shared.service_auth import ServicePurpose
from scr.stores.library.contracts import canonical_lms_course_ref
from scr.integrations.raven_job_contract import RavenJobRequest, RavenJobAccepted, deterministic_job_id
from .scenario_acceptance import engine_owned
from scr.DB.models.rag_chat_job import RagChatJob
from .validate import TEXTS, QUESTION, vectors, hybrid_check, rerank_check
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker
from scr.integrations.frappe_native_reader import build_native_raven_runtime_ports
from scr.stores.access import StudentAccessContext
from .private_upload_probe import verify

from sqlalchemy.orm import sessionmaker
from scr.integrations.library_access import (
    RavenLibraryIdentityClient, RavenLibraryIdentityResolver, RavenLibraryIdentitySettings,
)

SCHEMA = 'rc2-synthetic-image-canaries/1'
SPECS = (('png-64', 'PNG', 64, False), ('png-512', 'PNG', 512, False),
         ('jpeg-256', 'JPEG', 256, False), ('jpeg-1024', 'JPEG', 1024, True),
         ('webp-256', 'WEBP', 256, True), ('webp-1024', 'WEBP', 1024, True))
MIMES = {'PNG': 'image/png', 'JPEG': 'image/jpeg', 'WEBP': 'image/webp'}
QUESTIONS = (
    'Describe the visible shape and color in this synthetic image. State any uncertainty. '
    'If selected material is relevant, distinguish its support from image observations.',
    'صف الشكل واللون الظاهرين في هذه الصورة الاصطناعية واذكر عدم اليقين. '
    'إذا كانت المادة المختارة ذات صلة، فميّز ما تدعمه عن ملاحظات الصورة.',
)


def require(ok):
    if not ok:
        raise ValueError('rc2_canary_refused')


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def save(path, value):
    path = Path(path)
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(raw)
        out.flush()
        os.fsync(out.fileno())
    return digest(raw)




def pixel_analysis(raw):
    """Offline decoded-pixel evidence, independent of what the model reports."""
    from PIL import Image
    image = Image.open(BytesIO(raw)).convert('RGB')
    width, height = image.size
    pixels = image.tobytes()
    red_pixels = sum(pixels[i] > 200 and pixels[i+1] < 80 and pixels[i+2] < 80
                     for i in range(0,len(pixels),3))
    return dict(center_rgb=list(image.getpixel((width//2,height//2))),
        corner_rgb=list(image.getpixel((0,0))), red_pixels=red_pixels, total_pixels=width*height,
        measured_red_fraction=red_pixels/(width*height))

def historical_red_circle_png():
    """Byte-exact original failed canary; pinned in earlier signed-read receipt."""
    import struct
    import zlib
    def chunk(kind, data):
        return struct.pack('!I',len(data))+kind+data+struct.pack('!I',zlib.crc32(kind+data)&0xffffffff)
    rows = []
    for y in range(64):
        pixels = b''.join(bytes((255,0,0) if (x-32)**2+(y-32)**2 <= 18**2 else (255,255,255)) for x in range(64))
        rows.append(b'\0'+pixels)
    raw = (b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('!IIBBBBB',64,64,8,2,0,0,0))+
           chunk(b'IDAT',zlib.compress(b''.join(rows)))+chunk(b'IEND',b''))
    require(digest(raw) == 'f0b667160234edb94e5d9012c72c04eb2dd1e852e8cd76467897487be2ac1bc1')
    return raw

def prepare(directory, namespace):
    from PIL import Image, ImageDraw
    require(directory.is_absolute() and not directory.exists() and
            re.fullmatch(r'rc2-[a-z0-9-]{1,40}', namespace) is not None)
    directory.mkdir(mode=0o700, parents=True)
    cases = []
    for index, (case, fmt, size, material) in enumerate(SPECS):
        image = Image.new('RGB', (size, size), 'white')
        draw = ImageDraw.Draw(image)
        radius = round(size * 0.28)
        center = size // 2
        draw.ellipse((center-radius, center-radius, center+radius, center+radius), fill=(255, 0, 0))
        output = BytesIO()
        image.save(output, format=fmt, **({'quality': 95, 'subsampling': 0} if fmt == 'JPEG' else {'lossless': True} if fmt == 'WEBP' else {}))
        raw = historical_red_circle_png() if case == "png-64" else output.getvalue()
        filename = case + '.' + {'PNG': 'png', 'JPEG': 'jpg', 'WEBP': 'webp'}[fmt]
        save(directory / filename, raw)
        message = namespace + '-' + case
        cases.append(dict(case=case, file=filename, mime=MIMES[fmt], width=size, height=size,
                          bytes=len(raw), sha256=digest(raw), message_id=message,
                          attachment_id=message+'-attachment', server_handle=message+'-file',
                          question=QUESTIONS[index % 2], selected_irrelevant_pdf=material, pixel_analysis=pixel_analysis(raw)))
    manifest = dict(schema=SCHEMA, namespace=namespace, synthetic=True, patient_images=False,
                    expected_shape='circle', expected_color='red', cases=cases)
    save(directory / 'manifest.json', manifest)
    return manifest


def load_manifest(path):
    path = Path(path)
    data = json.loads(path.read_bytes())
    require(data.get('schema') == SCHEMA and data.get('synthetic') is True and
            data.get('patient_images') is False and len(data.get('cases', [])) == 6)
    require(re.fullmatch(r'rc2-[a-z0-9-]{1,40}', data.get('namespace', '')) is not None)
    for index, (item, spec) in enumerate(zip(data['cases'], SPECS)):
        case, fmt, size, material = spec
        require(item['case'] == case and item['mime'] == MIMES[fmt] and
                item['width'] == item['height'] == size and item['selected_irrelevant_pdf'] is material and
                item['message_id'] == data['namespace']+'-'+case and item['question'] == QUESTIONS[index % 2] and
                item['attachment_id'] == item['message_id']+'-attachment' and item['server_handle'] == item['message_id']+'-file')
        require(item['file'] == case + '.' + {'PNG':'png', 'JPEG':'jpg', 'WEBP':'webp'}[fmt])
        raw = (path.parent / item['file']).read_bytes()
        require(len(raw) == item['bytes'] and digest(raw) == item['sha256'])
        from PIL import Image
        decoded = Image.open(BytesIO(raw))
        require(decoded.format == fmt and decoded.size == (size,size))
        require(item['pixel_analysis'] == pixel_analysis(raw))
        center = decoded.convert('RGB').getpixel((size//2,size//2))
        require(center[0] > 240 and center[1] < 15 and center[2] < 15)
        if case == 'png-64':
            require(raw == historical_red_circle_png())
    return data


def reference(item):
    return dict(attachment_id=item['attachment_id'], source_message_id=item['message_id'], source_revision=0,
                server_handle=item['server_handle'], media_type=item['mime'], byte_size=item['bytes'], sha256=item['sha256'])


def case_source(fixture, item):
    return dict(fixture, question_message_id=item['message_id'], question=item['question'])


def create_app():
    """Signed synthetic HTTP double; production reader still proves image scope/hash."""
    from fastapi import HTTPException, Request
    # The bridge has a different auth authority, so do not use runner's URL gate here.
    require(os.getenv('VALIDATION_PROJECT') == 'rag-fastapi-modal-20261016' and
            os.getenv('RAVEN_CHAT_SITE') == 'raven.localhost' and
            os.getenv('VALIDATION_EXCLUSIVE_GATEWAY') == 'true')
    manifest_path = Path(os.environ['RC2_IMAGE_CANARY_MANIFEST'])
    manifest = load_manifest(manifest_path)
    fixture = fixture_read(os.environ['VALIDATION_FIXTURE_PATH'])
    auth = ServiceAuthSettings.from_environment()
    require(auth.mode == 'signed' and auth.environment == 'isolated')
    callbacks = CallbackStore(os.environ['VALIDATION_CALLBACK_DB'])
    app = baseline_app()
    require(ScenarioState(os.environ['VALIDATION_CALLBACK_DB']).read()['phase'] == 'baseline')
    by_message = {item['message_id']: item for item in manifest['cases']}
    custom_methods = ('resolve_native_image_reference', 'read_native_image', 'resolve_native_source',
                      'native_history_window', 'native_history_page', 'deliver_job_result')
    # Exact paths precede the baseline wildcard. Baseline owns identity/catalog/
    # controls and conversation; this layer never advances fixture state.
    async def handler(request: Request):
        method = request.url.path.rsplit('.', 1)[-1]
        purpose = ServicePurpose.RESULT_WRITE if method == 'deliver_job_result' else ServicePurpose.NATIVE_READ
        body = await request.body()
        if len(body) > 65536:
            raise HTTPException(413)
        headers = {}
        for key, val in request.scope['headers']:
            key = key.decode('ascii').lower()
            if key in headers:
                raise HTTPException(401)
            headers[key] = val.decode('latin1')
        replay = RedisReplayStore.from_url(auth.replay_redis_url)
        try:
            principal = await verify_http_request(ServiceAuthRequest(request.method, request.url.scheme,
                headers.get('host', ''), request.url.path, request.url.query, headers, body), settings=auth,
                purpose=purpose, expected_site=fixture['site'], replay_store=replay,
                require_owner_channel=True, require_owner=True)
        except Exception:
            raise HTTPException(401) from None
        finally:
            await replay.close()
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(400) from None
        if (not isinstance(payload, dict) or payload.get('owner_user_id') != fixture['owner_user_id'] or
                payload.get('channel_id') != fixture['channel'] or principal.owner_user_id != fixture['owner_user_id'] or
                principal.channel_id != fixture['channel']):
            raise HTTPException(403)
        message = payload.get('question_message_id', payload.get('message_id'))
        item = by_message.get(message)
        if method in ('resolve_native_image_reference', 'read_native_image'):
            if item is None or payload.get('attachment_id') != item['attachment_id'] or payload.get('question_source_revision') != 0:
                raise HTTPException(403)
            ref = reference(item)
            if method == 'read_native_image':
                if any(payload.get(key) != ref[key] for key in ('server_handle','media_type','byte_size','sha256')):
                    raise HTTPException(409)
                raw = (manifest_path.parent / item['file']).read_bytes()
                require(digest(raw) == item['sha256'])
                value = dict(attachment=ref, content_base64=base64.b64encode(raw).decode())
            else:
                value = dict(attachment=ref)
        elif method == 'deliver_job_result':
            if item is None or payload.get('question_digest') != digest(item['question'].encode()):
                raise HTTPException(403)
            try:
                value = callbacks.accept(payload, case_source(fixture, item))
            except ValueError:
                raise HTTPException(409) from None
        else:
            rows = [source(case_source(fixture, item))] if item else []
            if item is None:
                assistant = callbacks.assistant_source(fixture, message)
                question = callbacks.question_source_for_reply(fixture, message)
                if assistant is None or question is None:
                    raise HTTPException(404)
                rows = [question, assistant]
            if any(row['owner_user_id'] != fixture['owner_user_id'] or row['message_channel_id'] != fixture['channel'] for row in rows):
                raise HTTPException(403)
            if method == 'resolve_native_source':
                value = rows[-1]
            elif method == 'native_history_window':
                value = dict(sources=rows, has_more_before=False)
            else:
                value = dict(sources=rows, has_more=False)
        return {'message': value}
    # FastAPI resolves Request annotations from module globals.
    globals()['Request'] = Request
    for method in custom_methods:
        prefix = 'events' if method == 'deliver_job_result' else 'native_reader'
        app.add_api_route('/api/method/raven_chat_bridge.'+prefix+'.'+method, handler, methods=['POST'])
        app.router.routes.insert(0, app.router.routes.pop())
    return app


def record_actual_dispatch(arguments, manifest_path, evidence_dir):
    """Observe exactly the messages passed to the real transport; never construct VerifiedImage."""
    messages = arguments['messages']
    images = [m.image for m in messages if m.image is not None]
    if not images:
        return None
    require(len(images) == 1)
    manifest = load_manifest(manifest_path)
    image = images[0]
    item = next((i for i in manifest['cases'] if i['message_id'] == image.reference.source_message_id), None)
    require(item is not None and json.loads(image.reference.canonical_json) == reference(item))
    require(image.content == (Path(manifest_path).parent / item['file']).read_bytes())
    invocation = arguments['invocation']
    run = str(invocation.run_id)
    UUID(run)
    expected_version = ('raven-native-image-interpretation-mixed-v3' if item['selected_irrelevant_pdf'] else
                        jobs.NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION)
    # Retrieval can exclude irrelevant PDF: preserve NO_CONTEXT rather than forge mixed evidence.
    require(invocation.prompt_version in (expected_version, jobs.NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION))
    schema = arguments.get('response_format')
    require(schema == jobs._structured_answer_response_format(
        image_only=invocation.prompt_version == jobs.NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION, educational_image_v3=True))
    evidence_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    record = dict(case=item['case'], run_id=run, logical_request_id=invocation.logical_request_id,
        prompt_version=invocation.prompt_version, actual_image_sha256=digest(image.content),
        wire_data_uri_sha256=digest(image.data_uri.encode()),
        reference=reference(item), prompt=[dict(role=m.role, content=m.content) for m in messages],
        response_format=schema, schema_sha256=digest(json.dumps(schema,sort_keys=True).encode()),
        source_context='NO_CONTEXT' if invocation.prompt_version == jobs.NATIVE_IMAGE_EDUCATIONAL_PROMPT_VERSION else 'MATERIAL_SENT',
        native_bridge_verified=True, boundary='before_real_generate_with_telemetry', synthetic=True)
    record['prompt_sha256'] = digest(json.dumps(record['prompt'],ensure_ascii=False,sort_keys=True).encode())
    save(evidence_dir / (item['case']+'.dispatch.json'), record)
    return item, evidence_dir / (item['case']+'.raw.json')


def dispatcher(approved):
    runtime_gate(approved)
    import runpy
    require(os.getenv('RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED', '').lower() == 'true' and
            os.getenv('RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED', '').lower() == 'true' and
            os.getenv('RAG_TRACE_EXPORT_ENABLED', '').lower() == 'true' and
            os.getenv('RAG_TRACE_REDACTION_MODE') == 'full')
    manifest = Path(os.environ['RC2_IMAGE_CANARY_MANIFEST'])
    evidence = manifest.parent / 'evidence'
    original = jobs._generate_with_telemetry
    async def observed(*args, **kwargs):
        capture = record_actual_dispatch(kwargs, manifest, evidence)
        result = await original(*args, **kwargs)
        if capture:
            item, output = capture
            raw = result.text
            save(output, dict(case=item['case'], raw_completion=raw, sha256=digest(raw.encode()),
                gateway_request_id=result.gateway_request_id, finish_reason=result.finish_reason))
        return result
    jobs._generate_with_telemetry = observed
    runpy.run_module('scr.integrations.raven_job_dispatcher', run_name='__main__')



def reserve_submission(manifest_path, data, case, receipt):
    """Durable no-retry reservation, independent of operator receipt naming."""
    for previous in data['cases']:
        lock = Path(manifest_path).parent / (previous['case']+'.submit-lock.json')
        done = Path(manifest_path).parent / (previous['case']+'.delivered.json')
        require(not lock.exists() or done.exists())
    item = next(item for item in data['cases'] if item['case'] == case)
    save(Path(manifest_path).parent/(case+'.submit-lock.json'),
         dict(message_id=item['message_id'],receipt=str(receipt),state='NO_RESUBMIT'))


def preflight_library_course(fixture):
    """Fresh signed student identity plus the production canonical-course resolver.

    Image ownership alone is insufficient on a fresh catalogue. This reads our
    DB and the authoritative signed identity only: no accept/retrieve/grants.
    """
    import httpx
    course = canonical_lms_course_ref(fixture['course'])
    engine = engine_owned()
    try:
        with httpx.Client(follow_redirects=False,trust_env=False,timeout=15) as transport:
            identity = RavenLibraryIdentityClient(RavenLibraryIdentitySettings.from_environment(),client=transport)
            resolver = RavenLibraryIdentityResolver(sessionmaker(bind=engine),identity_client=identity)
            actor = resolver.resolve_fresh(owner_user_id=fixture['owner_user_id'])
            require(actor.owner_user_id == fixture['owner_user_id'] and actor.permits_course(course)
                    and 'moderator' not in actor.roles)
            return dict(fresh_signed_identity=True,canonical_course_permitted=True,course_ref=course,
                        owner_user_id=actor.owner_user_id,model_calls=0,retrieval_calls=0)
    finally:
        engine.dispose()

def live_step(action, manifest_path, case, receipt, approved, private_accepted=None, submitted=None):
    import httpx
    runtime_gate(approved)
    require(os.getenv('RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED', '').lower() == 'true' and
            os.getenv('RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED', '').lower() == 'true')
    data = load_manifest(manifest_path)
    item = next(i for i in data['cases'] if i['case'] == case)
    fixture = fixture_read(os.environ['VALIDATION_FIXTURE_PATH'])
    current = case_source(fixture, item)
    course_preflight = preflight_library_course(fixture) if action in ('inspect','submit') else None
    save(receipt, dict(state='STARTING_NO_RETRY', action=action, case=case, synthetic=True))
    with httpx.Client(timeout=20, follow_redirects=False, trust_env=False) as client:
        state = control_state(client)
        require(state['phase'] == 'baseline' and state['revision'] == 0)
        if action in ('inspect', 'submit'):
            ports = build_native_raven_runtime_ports(site=fixture['site'], service_auth_settings=ServiceAuthSettings.from_environment())
            try:
                access = StudentAccessContext(user_id=fixture['owner_user_id'], role='student', course_offering_ids=())
                ref = ports.client.resolve_image_reference(access=access, channel_id=fixture['channel'],
                    question_message_id=item['message_id'], question_source_revision=0, attachment_id=item['attachment_id'])
                image = ports.client.read_verified_image(access=access, channel_id=fixture['channel'], reference=ref)
                require(json.loads(ref.canonical_json) == reference(item) and digest(image.content) == item['sha256'])
            finally:
                ports.close()
        if action == 'inspect':
            result = dict(case=case, reference=reference(item), native_bridge_verified=True, model_calls=0,course_preflight=course_preflight)
        elif action == 'submit':
            require(not answer_exists(current, item['message_id']))
            selection = dict(course_ref=canonical_lms_course_ref(fixture['course']), chapter_refs=[], lesson_refs=[], private_resource_ids=[])
            if item['selected_irrelevant_pdf']:
                require(private_accepted is not None)
                accepted = json.loads(Path(private_accepted).read_bytes())
                require(accepted.get('schema') == 'synthetic-private-upload/1' and accepted.get('native_university') is False)
                verify(client, fixture, accepted)
                selection['private_resource_ids'] = [accepted['accepted']['resource_id']]
            payload = dict(owner_user_id=fixture['owner_user_id'], channel_id=fixture['channel'],
                question_message_id=item['message_id'], question=item['question'], source_revision=0,
                library_selection=selection, image_attachment_id=item['attachment_id'])
            RavenJobRequest.model_validate(payload)
            before = gateway_metrics.snapshot()
            reserve_submission(manifest_path,data,case,receipt)
            save(str(receipt)+'.intent.json', dict(payload=payload, gateway_before=before))
            response = signed(client, '/v1/raven/jobs', payload, ServicePurpose.JOBS,
                owner=fixture['owner_user_id'], channel=fixture['channel'])
            save(str(receipt)+'.http.json', dict(status=response.status_code, body_sha256=digest(response.content)))
            require(response.status_code in (200, 202))
            accepted = RavenJobAccepted.model_validate(response.json()).model_dump(mode='json')
            require(accepted['job_id'] == str(deterministic_job_id(fixture['site'], fixture['channel'], item['message_id'])))
            result = dict(accepted=accepted, payload=payload, gateway_before=before, no_resubmit=True,course_preflight=course_preflight)
        else:
            require(submitted is not None)
            submission = json.loads(Path(submitted).read_bytes())
            payload = submission['payload']
            require(payload['question_message_id'] == item['message_id'] and payload['question'] == item['question'])
            locator = {key:payload[key] for key in ('owner_user_id','channel_id','question_message_id','source_revision')}
            response = signed(client, '/v1/raven/jobs/status', locator, ServicePurpose.JOBS,
                owner=fixture['owner_user_id'], channel=fixture['channel'])
            require(response.status_code == 200)
            state = response.json()
            require(state['job_id'] == submission['accepted']['job_id'])
            result = dict(terminal=state, no_resubmit=True, trace_locator=trace_locator(current),
                gateway_delta=gateway_metrics.delta(submission['gateway_before'],gateway_metrics.snapshot()))
            for suffix, key in (('dispatch','actual_dispatch'),('raw','raw_completion')):
                evidence_path = Path(manifest_path).parent/'evidence'/(case+'.'+suffix+'.json')
                if evidence_path.exists():
                    result[key] = json.loads(evidence_path.read_bytes())
            if state['status'] == 'delivered':
                cites = signed(client, '/v1/raven/jobs/citations', locator, ServicePurpose.JOBS,
                    owner=fixture['owner_user_id'], channel=fixture['channel'])
                require(cites.status_code == 200)
                answer = answer_record(current, item['message_id'])
                dispatch = json.loads((Path(manifest_path).parent/'evidence'/(case+'.dispatch.json')).read_bytes())
                raw = json.loads((Path(manifest_path).parent/'evidence'/(case+'.raw.json')).read_bytes())
                require(raw['sha256'] == digest(raw['raw_completion'].encode()) and dispatch['actual_image_sha256'] == item['sha256'])
                result.update(answer_evidence=answer, citations=cites.json(), actual_dispatch=dispatch, raw_completion=raw,
                    trace_locator=trace_locator(current),
                    final_sha256=digest(answer['synthetic_answer'].encode()),
                    semantic_verdict='ROOT_REVIEW_REQUIRED_COLOR_SHAPE_AND_FALSE_PDF_CITATION',
                    selected_pdf_proof='NO_CONTEXT' if dispatch['source_context']=='NO_CONTEXT' else 'MATERIAL_SENT_NOT_ENTAILMENT_PROOF')
                done = Path(manifest_path).parent/(case+'.delivered.json')
                if not done.exists():
                    save(done, dict(job_id=state['job_id'], run_id=dispatch['run_id'], final_sha256=result['final_sha256']))
            else:
                result['state'] = 'STOP_OBSERVE_OR_DRAIN_NO_NEW_SUBMISSION'
        save(str(receipt)+'.result.json', result)
    return result



def trace_locator(fixture):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    engine = engine_owned()
    try:
        with Session(engine) as session:
            rows = session.scalars(select(RagChatJob).where(
                RagChatJob.site == fixture['site'], RagChatJob.owner_user_id == fixture['owner_user_id'],
                RagChatJob.channel_id == fixture['channel'], RagChatJob.question_message_id == fixture['question_message_id'],
                RagChatJob.kind == 'answer').limit(2)).all()
            require(len(rows) == 1)
            row = rows[0]
            result = dict(job_id=str(row.id), trace_id=str(row.trace_id) if row.trace_id else None, request_id=row.request_id)
            session.rollback()
            return result
    finally:
        engine.dispose()


def retrieval_routes(receipt, approved, manifest_path):
    """Three distinct retrieval routes once; native canary supplies chat proof.

    Does not call live_models(), whose separate text chat would add an unrelated
    paid request. Native PDF retrieval/indexing counters are accounted separately.
    """
    import httpx
    runtime_gate(approved)
    load_manifest(manifest_path)
    save(receipt, dict(state='STARTING_NO_RETRY', action='retrieval-routes'))
    save(Path(manifest_path).parent/'retrieval-routes.lock.json', dict(receipt=str(receipt), state='NO_RETRY'))
    auth = ServiceAuthSettings.from_environment()
    before = gateway_metrics.snapshot()
    with httpx.Client(timeout=httpx.Timeout(120,connect=10),follow_redirects=False,trust_env=False) as client:
        dense = ModalBGEEmbeddingProvider(http_client=client,service_auth_settings=auth).embed_texts(TEXTS)
        save(str(receipt)+'.dense.json', vectors(dense))
        hybrid = ModalBGEHybridEmbeddingProvider(http_client=client,service_auth_settings=auth).embed_texts_with_provenance(TEXTS)
        save(str(receipt)+'.hybrid.json', hybrid_check(hybrid,dense))
        rerank = ModalBGEReranker(http_client=client,service_auth_settings=auth).score_with_provenance(QUESTION,TEXTS)
        save(str(receipt)+'.rerank.json', rerank_check(rerank))
    save(str(receipt)+'.result.json', dict(retrieval_routes_observed=3,
        chat_proof='REQUIRES_NATIVE_IMAGE_DISPATCH_AND_GATEWAY_COUNTER_CORRELATION',
        gateway_delta=gateway_metrics.delta(before,gateway_metrics.snapshot()), harness_automatic_retry=False,
        provider_internal_retries='NOT_OVERRIDDEN_USE_GATEWAY_COUNTERS'))

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['prepare','inspect','submit','observe','dispatcher','retrieval-routes'])
    parser.add_argument('--directory', type=Path)
    parser.add_argument('--namespace')
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--case', choices=[s[0] for s in SPECS])
    parser.add_argument('--receipt', type=Path)
    parser.add_argument('--private-accepted', type=Path)
    parser.add_argument('--submitted', type=Path)
    parser.add_argument('--owner-approved-live', action='store_true')
    args = parser.parse_args(argv)
    try:
        if args.action == 'prepare':
            prepare(args.directory, args.namespace)
        elif args.action == 'dispatcher':
            dispatcher(args.owner_approved_live)
        elif args.action == 'retrieval-routes':
            require(args.receipt is not None and args.receipt.is_absolute() and args.manifest is not None)
            retrieval_routes(args.receipt,args.owner_approved_live,args.manifest)
        else:
            require(args.manifest is not None and args.case is not None and args.receipt is not None and args.receipt.is_absolute())
            live_step(args.action,args.manifest,args.case,args.receipt,args.owner_approved_live,args.private_accepted,args.submitted)
        print(json.dumps(dict(state='CANARY_STEP_COMPLETE', action=args.action, model_calls_automatic_loop=False)))
        return 0
    except Exception as error:
        print(json.dumps(dict(state='STOP_NO_RETRY', error_type=type(error).__name__)))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
