"""Verify every signed checkpoint; only consumed permits prove a release."""
import re

from pydantic import ValidationError

from contracts.assistant_v2.models import StagePermit

CONSUMERS = {'scope': 'runner', 'text-rerank': 'runner', 'generation': 'gateway', 'delivery': 'bridge', 'view': 'bridge'}


def checkpoint_outcome(point, binding, *, policy_version, started_ms, now_ms, legacy=False):
    """Expiry/void explain unused attempts, never authorize an operation or drain."""
    if (any(point.get(k) != v for k, v in binding.items()) or not point.get('checkpoint_id')
        or point.get('stage') not in CONSUMERS or point.get('policy_version') != policy_version
        or not isinstance(point.get('dependency_hash'), str)
        or re.fullmatch('[0-9a-f]{64}', point['dependency_hash']) is None):
        return None
    voided = point.get('state') == 'voided'
    if voided and point.get('permit_id') is None:
        if any(point.get(k) is not None for k in ('consumer', 'issued_at_ms', 'start_before_ms')):
            return None
        permit = None
    else:
        try:
            permit = StagePermit.model_validate({
                'contract': 'assistant-v2', 'binding': binding,
                **{k: point.get(k) for k in ('checkpoint_id', 'permit_id', 'stage', 'dependency_hash',
                                           'policy_version', 'issued_at_ms', 'start_before_ms')},
                'consumer': point.get('consumer', CONSUMERS[point['stage']] if legacy else None),
            })
        except ValidationError:
            return None
        if point.get('decision') != 'allow' or not started_ms <= permit.issued_at_ms <= now_ms:
            return None
    if voided:
        decided = point.get('decided_at_ms')
        if (point.get('refusal_code') == 'job_terminal' and point.get('consumed_at_ms') is None
            and point.get('decision') == ('allow' if permit else 'voided')
            and type(decided) is int and started_ms <= decided <= now_ms):
            return 'voided', 'job_terminal'
        return None
    consumed = point.get('consumed_at_ms')
    if type(consumed) is int:
        if (point.get('state', 'allowed' if legacy else None) in {'allowed', 'consumed'}
            and permit.issued_at_ms <= consumed < permit.start_before_ms and consumed <= now_ms):
            return 'consumed', 'permit_consumed'
        return None
    if (consumed is None and point.get('state') in {'allowed', 'cancelled', 'expired'}
        and permit.start_before_ms <= now_ms):
        return 'expired', 'permit_expired'
    return None
