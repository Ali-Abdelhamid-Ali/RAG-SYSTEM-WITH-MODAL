"""Content-free v2 HTTP refusal rendering; no application/database imports."""
from uuid import uuid4

from starlette.responses import Response

from contracts.assistant_v2.models import ErrorCode, Refusal
from contracts.assistant_v2.rules import canonical_json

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
