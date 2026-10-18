"""Wire validation and virtual-request signing of HTTP responses."""
from __future__ import annotations

import re
import secrets
from dataclasses import replace
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.responses import Response

from contracts.assistant_v2.models import CONTROL_BYTES, ErrorCode, FilePart, FileResponse, Refusal
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256, validate_control_bytes
from scr.shared.service_auth import ServicePurpose, http_sfv, sign_http_request

router = APIRouter()
STATUS = {
    "invalid_contract": 400, "client_owner_forbidden": 400, "cursor_invalid": 400,
    "auth_invalid": 401, "replay": 401, "purpose_denied": 403, "not_authorized": 403,
    "cloud_class_denied": 403, "retired_route": 404, "size_limit": 413,
    "permit_expired": 410, "deadline_exceeded": 410, "profile_disabled": 422,
    "deployment_mismatch": 422, "permit_not_yet_valid": 422, "budget_exceeded": 429,
    "unavailable": 503, "replay_unavailable": 503,
}


def refusal_response(code, status=None):
    body = Refusal(contract="assistant-v2", code=code, request_id=uuid4().hex,
                   retryable=code in {ErrorCode.UNAVAILABLE, ErrorCode.REPLAY_UNAVAILABLE, ErrorCode.BUDGET_EXCEEDED})
    return Response(canonical_json(body.model_dump(mode="json")), status_code=status or STATUS.get(code.value, 409), media_type="application/json")


def signature_nonce(facts):
    values = http_sfv.Dictionary()
    values.parse(facts.headers["signature-input"].encode("ascii"))
    return str(next(iter(values.values())).params["nonce"])


def signed_response(request, model=None, *, code=None):
    if code is not None:
        response = refusal_response(code)
        body = response.body
    else:
        body = canonical_json(model.model_dump(mode="json"))
        response = Response(body, media_type="application/json")
    if len(body) > CONTROL_BYTES:
        response = refusal_response(ErrorCode.SIZE_LIMIT)
        body = response.body
    facts = request.state.assistant_request_facts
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
