"""Versioned transport contracts. Standard library only: also installed natively.

JSON and Python literals overlap for some values; consumers never autodetect or
fall back. Each boundary decodes exactly the format declared by its transport.
"""
from __future__ import annotations

import ast
import json
import math

PYTHON_LITERAL = 'python-literal-v1'
JSON = 'json-v1'
FORMATS = frozenset({PYTHON_LITERAL, JSON})
RPC_SCHEMA = 'acceptance-rpc-result-v1'
RPC_REASONS = frozenset({'kwargs_json_required', 'kwargs_python_literal_required',
    'kwargs_object_required', 'kwargs_data_invalid', 'kwargs_contract_required',
    'native_approval_refused', 'rpc_unavailable', 'rpc_failed', 'rpc_response_invalid'})


class KwargsRefused(ValueError):
    pass


class TransportFailure(RuntimeError):
    def __init__(self, reason, *, side_effects='unknown'):
        if reason not in RPC_REASONS or side_effects not in {'none', 'unknown'}:
            raise ValueError('rpc_response_invalid')
        self.reason, self.side_effects = reason, side_effects
        super().__init__(reason)

    def envelope(self):
        return {'schema': RPC_SCHEMA, 'reason': self.reason, 'side_effects': self.side_effects}


def validate(value, *, depth=0):
    if depth > 64 or not any(type(value) is plain for plain in (dict, list, str, int, float, bool, type(None))):
        raise KwargsRefused('kwargs_data_invalid')
    if type(value) is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise KwargsRefused('kwargs_data_invalid')
            validate(item, depth=depth + 1)
    elif type(value) is list:
        for item in value:
            validate(item, depth=depth + 1)
    elif type(value) is float and not math.isfinite(value):
        raise KwargsRefused('kwargs_data_invalid')


def encode(value, *, contract):
    if contract not in FORMATS:
        raise KwargsRefused('kwargs_contract_required')
    validate(value)
    if type(value) is not dict:
        raise KwargsRefused('kwargs_object_required')
    return repr(value) if contract == PYTHON_LITERAL else json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise KwargsRefused('kwargs_data_invalid')
        result[key] = value
    return result


def decode(raw, *, contract):
    if contract not in FORMATS:
        raise KwargsRefused('kwargs_contract_required')
    if not isinstance(raw, str) or len(raw.encode('utf-8')) > 1024 * 1024:
        raise KwargsRefused('kwargs_data_invalid')
    try:
        value = (ast.literal_eval(raw) if contract == PYTHON_LITERAL else
            json.loads(raw, object_pairs_hook=unique_object))
    except (ValueError, SyntaxError, RecursionError) as exc:
        reason = 'kwargs_python_literal_required' if contract == PYTHON_LITERAL else 'kwargs_json_required'
        raise KwargsRefused(reason) from exc
    validate(value)
    if type(value) is not dict:
        raise KwargsRefused('kwargs_object_required')
    return value


def rpc_failure(value):
    """Recognise only the closed, content-free RPC failure envelope."""
    if isinstance(value, dict) and value.get('schema') == RPC_SCHEMA:
        if set(value) != {'schema', 'reason', 'side_effects'}:
            raise TransportFailure('rpc_response_invalid')
        raise TransportFailure(value['reason'], side_effects=value['side_effects'])
    return value
