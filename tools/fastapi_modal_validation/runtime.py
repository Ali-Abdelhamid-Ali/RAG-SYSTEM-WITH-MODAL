"""Explicit runtime entry point; offline preparation does not import this module."""
from __future__ import annotations
import os
if os.getenv('PYTHON_DOTENV_DISABLED','').lower() not in ('1','true'):
    raise RuntimeError('dotenv_must_be_disabled')
import argparse
import hashlib
import json
import math
import re
import time
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4
from .validate import Refused, PROJECT, TEXTS, QUESTION, PDF_SHA, require, write_new, fixture_read, vectors, isolated_runtime, hybrid_check, rerank_check
from .job_probe import run
from . import gateway_metrics
from scr.stores.documents.extraction import load_pdf_documents_tolerant
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.embeddings.providers.ModalBGEEmbeddingProvider import ModalBGEEmbeddingProvider
from scr.stores.embeddings.providers.ModalBGEHybridEmbeddingProvider import ModalBGEHybridEmbeddingProvider
from scr.stores.rerankers.providers.modal_bge_reranker import ModalBGEReranker
from scr.shared.service_auth import sign_service_request,ServicePurpose
from scr.integrations.raven_chat_service import MedMoHttpChatClient,RavenChatServiceSettings,ChatMessage
from scr.integrations.model_telemetry import ModelInvocation

def extract_fixture(path,receipt):
    fixture=fixture_read(path)
    pdf=Path(path).parent/fixture['pdf']['path']
    require(hashlib.sha256(pdf.read_bytes()).hexdigest()==PDF_SHA)
    require(os.getenv('PYTHON_DOTENV_DISABLED','').lower() in ('1','true'))
    extracted=load_pdf_documents_tolerant(str(pdf))
    pages=[{'text':doc.page_content,'metadata':doc.metadata} for doc in extracted.documents]
    require(bool(pages) and any('12.5' in row['text'] and '125' in row['text'] for row in pages))
    result={'schema':'synthetic-pdf-extraction/1','run_id':fixture['run_id'],
            'actual_local_extractor':True,'model_calls':0,'pages':pages}
    write_new(receipt,result);return result


def live_models(fixture, receipt: Path, approved: bool):
    require(approved)
    isolated_runtime()
    # Reserve before imports or any network: interruption cannot silently authorize retry.
    write_new(receipt, {'state':'STARTING_NO_RETRY','run_id':fixture['run_id']})
    import httpx
    auth=ServiceAuthSettings.from_environment(); require(auth.mode=='signed')
    gateway_before=gateway_metrics.snapshot()
    observations=[]; dispatches=[]
    def request_hook(request):
        # Model requests contain synthetic data, but keep only shape and model names here.
        try:body=json.loads(request.content)
        except ValueError:body={}
        dispatches.append({'timestamp':datetime.now(timezone.utc).isoformat(),
                           'route':request.url.path,'model':body.get('model'),
                           'input_count':len(body.get('input',[])) if isinstance(body.get('input'),list) else None})
    def response_hook(response):
        # Never retain headers, URLs, credentials or response body from failures.
        request_id=response.headers.get('x-request-id')
        if not request_id or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}',request_id):request_id=None
        observations.append({'timestamp':datetime.now(timezone.utc).isoformat(),
                             'status':response.status_code,'request_id':request_id})
    result={'schema':'fastapi-modal-model-observation/1','run_id':fixture['run_id'],
            'actual_model_calls_requested':True,'native_university':False,'routes':{},
            'scale_down':'NOT_MEASURED_ROOT_CLI_AFTER_IDLE_NO_HEALTH_WAKE',
            'harness_automatic_retry':False, 'provider_gateway_internal_retry':'POSSIBLE; observed HTTP is client-side, upstream count requires gateway telemetry', 'ledger_created':False}
    dense_rows=[]
    def dense_call(client):
        dense_rows.extend(ModalBGEEmbeddingProvider(http_client=client,service_auth_settings=auth).embed_texts(TEXTS))
        return vectors(dense_rows)
    def hybrid_call(client):
        value=ModalBGEHybridEmbeddingProvider(http_client=client,service_auth_settings=auth).embed_texts_with_provenance(TEXTS)
        return hybrid_check(value,dense_rows)
    with httpx.Client(event_hooks={'request':[request_hook],'response':[response_hook]},timeout=httpx.Timeout(120,connect=10),follow_redirects=False) as client:
        result['auth_refusals']=auth_refusals(client,auth)
        for name,call in [
            ('dense',lambda: dense_call(client)),
            ('hybrid',lambda: hybrid_call(client)),
            ('rerank',lambda: rerank_check(ModalBGEReranker(http_client=client,service_auth_settings=auth).score_with_provenance(QUESTION,TEXTS)))]:
            start=time.monotonic();before=len(observations)
            try: value=call(); result['routes'][name]={'passed':True,**value}
            except Exception as error:
                result['routes'][name]={'passed':False,'error_type':type(error).__name__}
                # A failed/uncertain real dispatch stops subsequent paid work.
                result['routes'][name].update(elapsed_seconds=time.monotonic()-start,http=observations[before:]);break
            result['routes'][name].update(elapsed_seconds=time.monotonic()-start,http=observations[before:])
    if len(result['routes'])==3 and all(v['passed'] for v in result['routes'].values()):
        import asyncio
        result['routes']['chat']=asyncio.run(chat_check(auth))
    result['all_four_observed']=len(result['routes'])==4 and all(v['passed'] for v in result['routes'].values())
    result['retrieval_client_http_dispatches']=dispatches
    result['retrieval_http_attempt_count']=len(dispatches)
    gateway_after=gateway_metrics.snapshot()
    result['gateway_metrics_before']=gateway_before
    result['gateway_metrics_after']=gateway_after
    result['gateway_counter_delta']=gateway_metrics.delta(gateway_before,gateway_after)
    result['counter_attribution']='owned gateway process; other concurrent calls must be excluded by operator'
    result['upstream_modal_attempt_count']='See gateway_upstream_requests_total delta, including health/network statuses separately'
    # Separate immutable outcome; STARTING is retained as the dispatch audit marker.
    write_new(Path(str(receipt)+'.result.json'),result)
    return result


def auth_refusals(client,auth):
    url=os.environ['MODEL_GATEWAY_URL'].rstrip('/')+'/v1/embeddings'
    unsigned=client.post(url,content=b'{}',headers={'content-type':'application/json'})
    require(unsigned.status_code==401)
    body=b'{"model":"synthetic-invalid-model","input":["SYNTHETIC ONLY"]}'
    headers=sign_service_request(settings=auth,purpose=ServicePurpose.GATEWAY,site=os.environ['RAVEN_CHAT_SITE'],
        method='POST',transport_url=url,body=body,owner_user_id=None,channel_id=None,
        key_id=os.getenv('RAVEN_CHAT_GATEWAY_KEY_ID') or None)
    wrong=client.post(url,content=body,headers=headers);require(wrong.status_code==400)
    replay=client.post(url,content=body,headers=headers);require(replay.status_code==401)
    return {'unsigned_status':401,'signed_wrong_model_status':400,'replay_status':401,
            'upstream_dispatch_count':'requires gateway counter observation; not inferred solely from status'}


def readiness(receipt,approved,wake=False):
    require(approved)
    isolated_runtime()
    write_new(receipt,{'state':'STARTING_READINESS','wake_requested':wake})
    import httpx
    url=os.environ['MODEL_GATEWAY_URL'].rstrip('/')+'/readyz'+('?probe=upstream' if wake else '')
    started=time.monotonic()
    with httpx.Client(timeout=15,follow_redirects=False) as client:r=client.get(url)
    value={'schema':'fastapi-modal-readiness/1','wake_requested':wake,'status':r.status_code,
           'elapsed_seconds':time.monotonic()-started,'response_sha256':hashlib.sha256(r.content).hexdigest(),
           'cold_end_to_end':'NOT_PROVEN','single_probe_only':True}
    try:
        body=r.json();pools={}
        for name,state in body.get('pools',{}).items():
            if not isinstance(name,str) or not set(name.split('+'))<={'chat','embedding','hybrid','rerank'}:continue
            pools[name]={key:state.get(key) if state.get(key) in allowed else 'UNKNOWN_REDACTED'
                         for key,allowed in [('upstream',{'ready','unverified','not_ready','unavailable','unknown'}),('circuit',{'closed','open','half_open'})]}
        value.update(verified=body.get('verified') is True,pools=pools)
    except (ValueError,AttributeError,TypeError):value['readiness_json_valid']=False
    write_new(Path(str(receipt)+'.result.json'),value);return value


async def chat_check(auth):
    from types import SimpleNamespace
    settings=replace(RavenChatServiceSettings.from_environment(),max_new_tokens=64)
    client=MedMoHttpChatClient(settings,service_auth_settings=auth)
    run_id=uuid4(); invocation=ModelInvocation(run_id=run_id,chat_id=uuid4(),kind='answer',
        configured_model=settings.medmo_model,owner=SimpleNamespace(user_id='fastapi-modal-synthetic-20261016@example.invalid'))
    chunks=[];started=time.monotonic();first=None
    async def delta(text):
        nonlocal first
        if first is None:first=time.monotonic()-started
        chunks.append(text)
    try:
        answer=await client.generate_with_telemetry(user_id='fastapi-modal-synthetic-20261016@example.invalid',chat_id=invocation.chat_id,messages=[ChatMessage(role='user',content='SYNTHETIC TEST ONLY. '+QUESTION+' Document: '+' '.join(TEXTS))],invocation=invocation,on_delta=delta)
        require(bool(answer.text.strip()) and bool(chunks) and answer.finish_reason is not None)
        return {'passed':True,'elapsed_seconds':time.monotonic()-started,'first_content_seconds':first,
                'run_id':str(run_id),'model':answer.returned_model,'gateway_request_id':answer.gateway_request_id,
                'finish_reason':answer.finish_reason,'input_tokens':answer.input_tokens,'output_tokens':answer.output_tokens,
                'synthetic_answer':answer.text,'chunk_count':len(chunks),
                'semantic_answer_verdict':'ROOT_REVIEW_REQUIRED: must distinguish 12.5 mg from 125 mg; nonempty is transport evidence only'}
    except Exception as error:return {'passed':False,'error_type':type(error).__name__,'elapsed_seconds':time.monotonic()-started,'run_id':str(run_id)}
    finally:await client.close()


def main(argv=None):
    p=argparse.ArgumentParser();p.add_argument('phase',choices=['extract','readiness','live-models','live-job'])
    p.add_argument('--directory',type=Path);p.add_argument('--run-id',default='synthetic-modal-20261016')
    p.add_argument('--fixture',type=Path);p.add_argument('--receipt',type=Path);p.add_argument('--owner-approved-live',action='store_true')
    p.add_argument('--wake-upstream',action='store_true')
    a=p.parse_args(argv)
    try:
        if a.phase=='extract':result=extract_fixture(a.fixture,a.receipt)
        elif a.phase=='readiness':result=readiness(a.receipt,a.owner_approved_live,a.wake_upstream)
        elif a.phase=='live-models':result=live_models(fixture_read(a.fixture),a.receipt,a.owner_approved_live)
        else:
            result=run(fixture_read(a.fixture),a.receipt,a.owner_approved_live)
        print(json.dumps(result,sort_keys=True));return 2 if a.phase=='live-models' and not result['all_four_observed'] else 0
    except Exception as error:print(json.dumps({'status':'STOP_NO_RETRY','error_type':type(error).__name__}));return 2


if __name__=='__main__':raise SystemExit(main())
