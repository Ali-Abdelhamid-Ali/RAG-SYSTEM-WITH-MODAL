"""Wire validation and virtual-request signing of HTTP responses."""
from __future__ import annotations

import re
import secrets
import time
from dataclasses import replace

from fastapi import APIRouter, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from contracts.assistant_v2.models import CONTROL_BYTES, ErrorCode, FilePart, FileResponse
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256, validate_control_bytes
from scr.exchange.collector_store import CollectorStore
from scr.exchange.evidence import EvidenceReader, capabilities
from scr.exchange.observations import read_delete_completion
from scr.shared.service_auth import ServicePurpose, http_sfv, sign_http_request, signed_body_limit
from scr.shared.v2_http import refusal_response

router = APIRouter()

def signature_nonce(facts):
    values = http_sfv.Dictionary()
    values.parse(facts.headers["signature-input"].encode("ascii"))
    return str(next(iter(values.values())).params["nonce"])


def signed_response(request, model=None, *, code=None):
    facts = request.state.assistant_request_facts
    if code is not None:
        response = refusal_response(code)
        body = response.body
    else:
        body = canonical_json(model if isinstance(model, dict) else model.model_dump(mode="json"))
        response = Response(body, media_type="application/json")
    if len(body) > min(CONTROL_BYTES, signed_body_limit(ServicePurpose.RESULT_WRITE, method=facts.method, path=facts.path)):
        response = refusal_response(ErrorCode.SIZE_LIMIT)
        body = response.body
    p = request.state.raven_service_auth_principal
    settings = request.app.state.assistant_response_settings
    headers = sign_http_request(replace(facts, body=body, headers={}),
                                key=settings.signing_key(purpose=ServicePurpose.RESULT_WRITE, site=p.site),
                                owner_user_id=p.owner_user_id, channel_id=p.channel_id, nonce=secrets.token_urlsafe(24))
    # Copy signature/routing headers only; virtual request headers must never
    # change actual HTTP response Content-Length or transport metadata.
    for name, value in headers.items():
        if name.lower() in {"signature", "signature-input", "content-digest", "x-raven-version", "x-raven-purpose", "x-raven-site", "x-chat-owner", "x-raven-channel"}:
            response.headers[name] = value
    response.headers["Cache-Control"] = "no-store"
    return response


def evidence_selector(request):
    pairs = list(request.query_params.multi_items())
    if len(pairs) != 2 or {key for key, _ in pairs} != {'source_id', 'source_revision'}:
        raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
    values = dict(pairs)
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', values['source_id']) or not re.fullmatch(r'[1-9][0-9]{0,18}', values['source_revision']):
        raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
    return dict(source_id=values['source_id'], source_revision=int(values['source_revision']))


async def read_evidence(request, *, selector, projection=None):
    try:
        reader = EvidenceReader(request.app.state.assistant_exchange.sessions)
        result = await run_in_threadpool(reader.job, request.state.raven_service_auth_principal, **selector)
        collectors = CollectorStore.configured()
        if collectors is not None and selector.get('source_id'):
            try:
                status = await run_in_threadpool(collectors.read, 'status', request.state.raven_service_auth_principal, selector)
                result['status_evidence'] = status
                result['negative']['status_evidence'] = status
            except ContractRefusal:
                pass  # Native chain also supplies its independent observation.
        response = signed_response(request, result[projection] if projection else result)
        if (projection == 'negative' and not result['negative']['terminal']) or (projection is None and result['state'] not in {'failed', 'expired', 'cancelled', 'uncertain'} and not (result['result'] and result['receipt']['receipt_id'])):
            response.status_code = 202
        return response
    except ContractRefusal as error:
        if projection == 'negative' and selector.get('source_id'):
            collectors = CollectorStore.configured()
            if collectors is not None:
                try:
                    observed = await run_in_threadpool(collectors.read, 'negative', request.state.raven_service_auth_principal, selector)
                    return signed_response(request, observed)
                except ContractRefusal:
                    pass
        if error.code == ErrorCode.NOT_AUTHORIZED and selector.get('source_id'):
            response = signed_response(request, {'state': 'pending'})
            response.status_code = 202
            return response
        return signed_response(request, code=error.code)


@router.get('/v2/bridge/evidence/capabilities')
async def evidence_capabilities(request: Request):
    if request.query_params:
        return signed_response(request, code=ErrorCode.INVALID_CONTRACT)
    return signed_response(request, capabilities())


COLLECTOR_SELECTORS = {
    'native_delete': {'run_id', 'doctype', 'name'}, 'cleanup_intent': {'run_id', 'doctype', 'name'},
    'index': {'run_id'}, 'purge': {'run_id'}, 'hygiene': {'run_id'}, 'error_log': {'run_id'},
    'modal_execution': {'run_id', 'request_id'}, 'failure': {'run_id', 'source_id'},
    'lifecycle': {'run_id', 'source_id', 'source_revision'},
    'revocation_barrier': {'run_id', 'source_id', 'source_revision', 'answer_mode', 'stage'},
}


@router.get('/v2/acceptance/{kind}')
async def collector_evidence(request: Request, kind: str):
    expected = COLLECTOR_SELECTORS.get(kind)
    pairs = list(request.query_params.multi_items())
    if expected is None or len(pairs) != len(expected) or {k for k, _ in pairs} != expected:
        return signed_response(request, code=ErrorCode.INVALID_CONTRACT)
    values = dict(pairs)
    for key, value in values.items():
        pattern = '[0-9a-f]{32}' if key == 'run_id' else '[1-9][0-9]{0,18}' if key == 'source_revision' else '[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}'
        if (key == 'doctype' and value not in ('File', 'LMS Enrollment')) or (key != 'doctype' and not re.fullmatch(pattern, value)):
            return signed_response(request, code=ErrorCode.INVALID_CONTRACT)
    if 'source_revision' in values:
        values['source_revision'] = int(values['source_revision'])
    try:
        collectors = CollectorStore.configured()
        if collectors is None:
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        principal = request.state.raven_service_auth_principal
        if kind == 'native_delete':
            observed = await run_in_threadpool(read_delete_completion, store=collectors, principal=principal,
                selectors=values, now_ms=time.time_ns() // 1_000_000)
        else:
            observed = await run_in_threadpool(collectors.read, kind, principal, values)
        return signed_response(request, observed)
    except (ContractRefusal, FileNotFoundError):
        response = signed_response(request, {'state': 'pending'})
        response.status_code = 202
        return response


@router.get('/v2/bridge/evidence')
async def evidence_source(request: Request):
    try:
        return await read_evidence(request, selector=evidence_selector(request))
    except ContractRefusal as error:
        return signed_response(request, code=error.code)


@router.get('/v2/bridge/evidence/negative')
async def evidence_negative(request: Request):
    try:
        return await read_evidence(request, selector=evidence_selector(request), projection='negative')
    except ContractRefusal as error:
        return signed_response(request, code=error.code)


@router.get('/v2/bridge/evidence/jobs/{job_id}')
async def evidence_job(request: Request, job_id: str):
    if request.query_params or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', job_id):
        return signed_response(request, code=ErrorCode.INVALID_CONTRACT)
    return await read_evidence(request, selector={'job_id': job_id})




@router.post("/v2/bridge/control")
async def control(request: Request):
    try:
        if request.headers.get("content-type", "").split(";")[0] != "application/json":
            raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
        body = request.state.assistant_raw_body
        payload = validate_control_bytes(body)
        if payload.poll_nonce != signature_nonce(request.state.assistant_request_facts):
            raise ContractRefusal(ErrorCode.RESPONSE_MISMATCH)
        response = await run_in_threadpool(request.app.state.assistant_exchange.exchange, payload,
            principal=request.state.raven_service_auth_principal, request_body=body)
        return signed_response(request, response)
    except (ValidationError, ValueError, RecursionError) as error:
        code = error.code if isinstance(error, ContractRefusal) else ErrorCode.INVALID_CONTRACT
        return signed_response(request, code=code)


@router.put("/v2/bridge/files/{upload_id}/parts/{part_no}")
async def file_part(request: Request, upload_id: str, part_no: str):
    try:
        if request.headers.get("content-type") != "application/octet-stream":
            raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
        raw = request.state.assistant_request_facts.query
        # No decoding, duplicate keys, signs or leading-zero aliases.
        pairs = raw.split("&")
        values = {}
        for pair in pairs:
            match = re.fullmatch(r"(catalog_version|generation)=([1-9][0-9]{0,18})", pair)
            if not match or match[1] in values:
                raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
            values[match[1]] = int(match[2])
        if set(values) != {"catalog_version", "generation"} or not re.fullmatch(r"0|[1-9][0-9]?", part_no):
            raise ContractRefusal(ErrorCode.INVALID_CONTRACT)
        body = request.state.assistant_raw_body
        p = request.state.raven_service_auth_principal
        part = FilePart(site=p.site, upload_id=upload_id, part_no=int(part_no), byte_length=len(body), digest=sha256(body), **values)
        receipt = await run_in_threadpool(request.app.state.assistant_library.part, part, body)
        response = FileResponse(contract="assistant-v2", site=p.site, poll_nonce=signature_nonce(request.state.assistant_request_facts),
                                request_digest=sha256(body), receipt=receipt)
        return signed_response(request, response)
    except (ValidationError, ValueError) as error:
        return signed_response(request, code=error.code if isinstance(error, ContractRefusal) else ErrorCode.INVALID_CONTRACT)
