"""Closed execution receipts and startup markers through a dedicated pipe.

The Modal parent relays these metadata-only records to platform logs. A receipt
ID identifies this server execution; it is not a fabricated Modal FunctionCall
ID. Independent account/container/network collection remains required.
"""
from __future__ import annotations

import json
import math
import os
import re
from uuid import uuid4

from scr.gpu_modal.query_path_inference.startup_timeline import PHASES

DEPLOYMENT_KEYS = ('app_name', 'deployment_id', 'workspace', 'model_id', 'content_manifest_sha256',
    'tokenizer_sha256', 'image_digest', 'template_digest', 'policy_version', 'policy_digest', 'compute_region',
    'routing_region', 'gpu', 'approval_version', 'cold_start_policy', 'cold_start_approval_version',
    'min_containers', 'max_containers', 'buffer_containers', 'target_concurrency', 'max_concurrency')
KEYS = {'schema', 'request_id', 'http_request_id', 'execution_id', 'started_at_ms', 'completed_at_ms', 'deployment'}
IDENTIFIER = re.compile(r'(?:[0-9a-f]{32}|[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})')


def execution_receipt(manifest, *, request_id, http_request_id, started_at_ms, completed_at_ms):
    if not isinstance(request_id, str) or not isinstance(http_request_id, str) or not all(
            IDENTIFIER.fullmatch(value) for value in (request_id, http_request_id)):
        return None
    if completed_at_ms < started_at_ms:
        return None
    return {'schema': 'university-generation-execution-v1', 'request_id': request_id, 'http_request_id': http_request_id,
        'execution_id': 'exec-' + uuid4().hex, 'started_at_ms': started_at_ms, 'completed_at_ms': completed_at_ms,
        'deployment': {key: (manifest.runtime_image_digest if key == 'image_digest' else getattr(manifest, key)) for key in DEPLOYMENT_KEYS}}


def emit(receipt):
    descriptor = os.environ.get('ASSISTANT_EXECUTION_AUDIT_FD')
    if receipt is None or descriptor is None or not descriptor.isdecimal():
        return False
    raw = json.dumps(receipt, sort_keys=True, separators=(',', ':')).encode() + b'\n'
    if len(raw) > 4096:
        return False
    try:
        fd = int(descriptor)
        os.set_blocking(fd, False)
        return os.write(fd, raw) == len(raw)
    except OSError:
        return False


def relay(fd, expected, sink=print):
    """Only records from the dedicated child descriptor can reach stdout."""
    with os.fdopen(fd, 'rb') as stream:
        while True:
            raw = stream.readline(4097)
            if not raw:
                return
            if len(raw) > 4096 or not raw.endswith(b'\n'):
                continue
            try:
                value = json.loads(raw)
                if (set(value) == {'coldstart_phase', 'unix'} and value['coldstart_phase'] in PHASES
                        and type(value['unix']) in (int, float) and math.isfinite(value['unix']) and value['unix'] >= 0):
                    sink(json.dumps(value, sort_keys=True, separators=(',', ':')), flush=True)
                    continue
                valid = (set(value) == KEYS and value['schema'] == 'university-generation-execution-v1'
                    and value['deployment'] == {key: (expected.runtime_image_digest if key == 'image_digest' else getattr(expected, key)) for key in DEPLOYMENT_KEYS}
                    and all(IDENTIFIER.fullmatch(value[key]) for key in ('request_id', 'http_request_id'))
                    and re.fullmatch('exec-[0-9a-f]{32}', value['execution_id'])
                    and all(type(value[key]) is int for key in ('started_at_ms', 'completed_at_ms'))
                    and 0 <= value['started_at_ms'] <= value['completed_at_ms'])
                if valid:
                    sink(json.dumps(value, sort_keys=True, separators=(',', ':')), flush=True)
            except (ValueError, TypeError, KeyError, OverflowError):
                continue
