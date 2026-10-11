"""Durable global dispatch cap across smoke, UI and evaluation attempts.

A reservation is never refunded: a crash may have happened after billing.
No prompts, credentials or student identifiers belong in this ledger.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import tempfile
from datetime import datetime, timezone


class BudgetRefused(RuntimeError):
    """Dispatch is forbidden because its budget cannot be proven."""


@contextmanager
def _locked(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd = os.open(str(path) + ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def reserve_answer(path: Path, *, attempt_id: str, policy_digest: str) -> int:
    """Atomically reserve one of 60 calls; repeated intent is NOT permission to retry."""
    if not attempt_id or len(attempt_id) > 200 or len(policy_digest) != 64 or any(
        char not in "0123456789abcdef" for char in policy_digest
    ):
        raise BudgetRefused("invalid attempt or policy digest")
    with _locked(path):
        if path.is_symlink():
            raise BudgetRefused("budget must not be a symlink")
        if path.exists():
            if path.stat().st_mode & 0o077:
                raise BudgetRefused("budget must be private")
            try:
                data = json.loads(path.read_text())
            except (OSError, ValueError) as error:
                raise BudgetRefused("invalid budget ledger") from error
        else:
            data = {"version": 1, "limit": 60, "attempts": []}
        if not isinstance(data, dict) or data.get("version") != 1 or data.get("limit") != 60 or not isinstance(data.get("attempts"), list):
            raise BudgetRefused("invalid budget ledger")
        rows = data["attempts"]
        if any(not isinstance(row, dict) or not isinstance(row.get("attempt_id"), str) for row in rows):
            raise BudgetRefused("invalid budget ledger rows")
        if any(row["attempt_id"] == attempt_id for row in rows):
            raise BudgetRefused("attempt already reserved; inspect evidence before any new dispatch")
        if len(rows) >= 60:
            raise BudgetRefused("answer call cap reached")
        rows.append({"attempt_id": attempt_id, "policy_digest": policy_digest,
                     "reserved_at": datetime.now(timezone.utc).isoformat()})
        fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".budget-")
        try:
            with os.fdopen(fd, "w") as stream:
                json.dump(data, stream, sort_keys=True)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return len(rows)


def reserve_configured_answer(*, attempt_id: str, policy_digest: str) -> None:
    """Opt-in cap for the new isolated round; historical offline tests stay unchanged."""
    if os.environ.get("RAVEN_EVALUATION_ALLOCATION_PATH"):
        # v2 counts actual upstream dispatches centrally at Gateway. The
        # evaluator's own durable dispatch intent still prevents case replay.
        path = require_configured_v2_budget()
        approved_allocation(path, policy_digest=policy_digest)
        return
    configured = os.environ.get("RAVEN_EVALUATION_BUDGET_PATH")
    if configured:
        reserve_answer(Path(configured), attempt_id=attempt_id, policy_digest=policy_digest)


def require_configured_budget() -> Path:
    """Live entrypoints must require the global cap, even without the wrapper."""
    value = os.environ.get("RAVEN_EVALUATION_BUDGET_PATH", "").strip()
    if not value:
        raise BudgetRefused("a global answer budget is required")
    path = Path(value)
    if path.is_symlink() or (path.exists() and (not path.is_file() or path.stat().st_mode & 0o077)):
        raise BudgetRefused("budget must be a private regular file")
    return path

# Explicitly approved v2 allocations are separate files. Never rewrite or reset
# historical v1 ledgers. Money below is an operational estimate, not a bill cap.
V2_CATEGORIES = {'answer': 60, 'auxiliary': 6, 'embedding': 100, 'rerank': 120}
V3_WHO_CATEGORIES = {'answer': 4, 'auxiliary': 0, 'embedding': 1200, 'rerank': 4}
V3_WHO_RATES = {'answer': 650_000, 'auxiliary': 650_000, 'embedding': 100_000, 'rerank': 200_000}
V3_WHO_KIND = 'who-raven-four-questions-20261004'
V3_WHO_MAX_WINDOW_SECONDS = 2 * 3600
V3_WHO_MAX_ESTIMATED_MICRO_USD = 123_400_000


def _private_json(path: Path):
    if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
        raise BudgetRefused('allocation must be an existing private regular file')
    if path.stat().st_size > 4_000_000:
        raise BudgetRefused('allocation file exceeds limit')
    try:
        return json.loads(path.read_text())
    except (ValueError, OSError) as error:
        raise BudgetRefused('invalid allocation JSON') from error


def _utc(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None or parsed.utcoffset().total_seconds() != 0:
            raise ValueError()
        return parsed
    except (TypeError, ValueError, AttributeError) as error:
        raise BudgetRefused('allocation timestamp must be UTC') from error


def approved_allocation(path: Path, *, policy_digest: str, now=None):
    from hashlib import sha256
    data = _private_json(path)
    now = now or datetime.now(timezone.utc)
    required = {'version', 'allocation_id', 'approval', 'policy_digest', 'historical_ledger_sha256', 'historical_ledger_path',
                'starts_at', 'expires_at', 'limits', 'estimated_micro_usd_per_call',
                'max_estimated_micro_usd', 'auxiliary_key_ids'}
    if not isinstance(data, dict) or type(data.get('version')) is not int:
        raise BudgetRefused('invalid allocation schema')
    version = data['version']
    if version == 2:
        if set(data) != required:
            raise BudgetRefused('invalid v2 allocation schema')
        category_caps = V2_CATEGORIES
        max_window_seconds = 4 * 3600
        max_cost = 10_000_000
    elif version == 3:
        if set(data) != required | {'approval_scope'}:
            raise BudgetRefused('invalid v3 allocation schema')
        category_caps = V3_WHO_CATEGORIES
        max_window_seconds = V3_WHO_MAX_WINDOW_SECONDS
        max_cost = V3_WHO_MAX_ESTIMATED_MICRO_USD
    else:
        raise BudgetRefused('unsupported allocation schema')
    if data['approval'] != 'explicitly-approved' or not isinstance(data['allocation_id'], str) or not 1 <= len(data['allocation_id']) <= 128:
        raise BudgetRefused('explicit allocation approval is required')
    for key in ['policy_digest', 'historical_ledger_sha256']:
        value = data[key]
        if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
            raise BudgetRefused('invalid allocation fingerprint')
    if data['policy_digest'] != policy_digest:
        raise BudgetRefused('allocation policy mismatch')
    history_path = data['historical_ledger_path']
    if not isinstance(history_path, str) or not Path(history_path).is_absolute():
        raise BudgetRefused('historical ledger path must be absolute')
    history_path = Path(history_path)
    history = _private_json(history_path)
    if not isinstance(history, dict) or type(history.get('version')) is not int or history['version'] != 1 or history.get('limit') != 60 or not isinstance(history.get('attempts'), list) or len(history['attempts']) > 60:
        raise BudgetRefused('invalid historical v1 ledger')
    if sha256(history_path.read_bytes()).hexdigest() != data['historical_ledger_sha256']:
        raise BudgetRefused('historical ledger changed; approval review required')
    starts, expires = _utc(data['starts_at']), _utc(data['expires_at'])
    if not 0 < (expires-starts).total_seconds() <= max_window_seconds or not starts <= now < expires:
        raise BudgetRefused('allocation is inactive or expired')
    limits, costs = data['limits'], data['estimated_micro_usd_per_call']
    if not isinstance(limits, dict) or not isinstance(costs, dict) or set(limits) != set(V2_CATEGORIES) or set(costs) != set(V2_CATEGORIES):
        raise BudgetRefused('all allocation categories must be declared')
    for category, maximum in category_caps.items():
        if type(limits[category]) is not int or not 0 <= limits[category] <= maximum:
            raise BudgetRefused('invalid allocation category limit')
        if type(costs[category]) is not int or costs[category] <= 0:
            raise BudgetRefused('per-call estimate must be positive integer micro USD')
    if type(data['max_estimated_micro_usd']) is not int or not 0 < data['max_estimated_micro_usd'] <= max_cost:
        raise BudgetRefused('invalid estimated cost cap')
    if version == 3:
        if limits != V3_WHO_CATEGORIES or costs != V3_WHO_RATES:
            raise BudgetRefused('WHO allocation must exactly match the approved category bounds')
        expected_cost = sum(limits[category] * costs[category] for category in V3_WHO_CATEGORIES)
        if data['max_estimated_micro_usd'] != expected_cost:
            raise BudgetRefused('WHO allocation cost must exactly bind declared calls')
        _validated_who_scope(
            data['approval_scope'],
            limits=limits,
            costs=costs,
            max_cost=data['max_estimated_micro_usd'],
            window_seconds=int((expires - starts).total_seconds()),
        )
    keys = data['auxiliary_key_ids']
    if not isinstance(keys, list) or len(keys)>4 or any(not isinstance(k,str) or not 1<=len(k)<=128 or any(c not in 'abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-' for c in k) for k in keys) or len(set(keys))!=len(keys):
        raise BudgetRefused('invalid auxiliary principal mapping')
    if limits['auxiliary'] and not keys:
        raise BudgetRefused('auxiliary allocation requires dedicated authenticated principal IDs')
    digest = sha256(json.dumps(data,sort_keys=True,separators=(',',':')).encode()).hexdigest()
    return data, digest


def _validated_who_scope(scope, *, limits, costs, max_cost, window_seconds):
    """Validate the separately approved, bounded WHO envelope without widening v2."""
    required = {'kind', 'source_sha256', 'approval_record_path', 'approval_sha256'}
    if not isinstance(scope, dict) or set(scope) != required:
        raise BudgetRefused('invalid WHO approval scope')
    if scope['kind'] != V3_WHO_KIND:
        raise BudgetRefused('unsupported approval scope')
    for field in ('source_sha256', 'approval_sha256'):
        value = scope[field]
        if not isinstance(value, str) or len(value) != 64 or any(c not in '0123456789abcdef' for c in value):
            raise BudgetRefused('invalid WHO approval fingerprint')
    path_value = scope['approval_record_path']
    if not isinstance(path_value, str) or not Path(path_value).is_absolute():
        raise BudgetRefused('WHO approval record path must be absolute')
    approval_path = Path(path_value)
    approval = _private_json(approval_path)
    from hashlib import sha256
    if sha256(approval_path.read_bytes()).hexdigest() != scope['approval_sha256']:
        raise BudgetRefused('WHO approval record changed; approval review required')
    required_approval = {
        'format', 'source_sha256', 'limits', 'estimated_micro_usd_per_call',
        'max_estimated_micro_usd', 'window_seconds',
    }
    if not isinstance(approval, dict) or not required_approval <= set(approval) or approval.get('format') != 'who-explicit-user-approval-v1':
        raise BudgetRefused('WHO approval record is invalid')
    if (
        approval['source_sha256'] != scope['source_sha256']
        or approval['limits'] != limits
        or approval['estimated_micro_usd_per_call'] != costs
        or approval['max_estimated_micro_usd'] != max_cost
        or approval['window_seconds'] != window_seconds
    ):
        raise BudgetRefused('WHO approval record does not bind allocation scope')


def require_configured_v2_budget():
    if os.environ.get('RAVEN_EVALUATION_BUDGET_V2_ENABLED', 'false').lower() != 'true':
        raise BudgetRefused('v2 dispatch enforcement must be explicitly enabled')
    value = os.environ.get('RAVEN_EVALUATION_ALLOCATION_PATH','').strip()
    policy = os.environ.get('RAVEN_EVALUATION_POLICY_DIGEST','').strip()
    if not value:
        raise BudgetRefused('an explicitly approved v2 allocation is required')
    path = Path(value)
    approved_allocation(path,policy_digest=policy)
    return path


def _write_private_json(path, data):
    fd, temporary = tempfile.mkstemp(dir=path.parent,prefix='.allocation-')
    try:
        with os.fdopen(fd,'w') as stream:
            json.dump(data,stream,sort_keys=True); stream.flush(); os.fsync(stream.fileno())
        os.replace(temporary,path)
        directory_fd=os.open(path.parent,os.O_RDONLY)
        try: os.fsync(directory_fd)
        finally: os.close(directory_fd)
    finally:
        if os.path.exists(temporary):os.unlink(temporary)


def reserve_allocation_call(path: Path, *, category: str, attempt_id: str, policy_digest: str, now=None):
    if not isinstance(category,str) or category not in V2_CATEGORIES or not isinstance(attempt_id,str) or not 1<=len(attempt_id)<=200:
        raise BudgetRefused('invalid allocation attempt')
    ledger = Path(str(path)+'.ledger.json')
    with _locked(ledger):
        now = now or datetime.now(timezone.utc)
        allocation, digest = approved_allocation(path,policy_digest=policy_digest,now=now)
        data = _private_json(ledger) if ledger.exists() or ledger.is_symlink() else {'version':2,'allocation_digest':digest,'reservations':[],'last_seen_at':now.isoformat()}
        if not isinstance(data,dict) or set(data)!={'version','allocation_digest','reservations','last_seen_at'} or type(data['version']) is not int or data['version']!=2 or data['allocation_digest']!=digest or not isinstance(data['reservations'],list):
            raise BudgetRefused('invalid allocation ledger or changed allocation')
        if now < _utc(data['last_seen_at']):
            raise BudgetRefused('allocation clock moved backwards')
        rows=data['reservations']; ids=set(); counts={key:0 for key in V2_CATEGORIES}; cost=0
        for row in rows:
            if not isinstance(row,dict) or set(row)!={'category','attempt_id','estimated_micro_usd','reserved_at'}:
                raise BudgetRefused('invalid reservation row')
            cat=row['category']; aid=row['attempt_id']
            if not isinstance(cat,str) or cat not in counts or not isinstance(aid,str) or not 1<=len(aid)<=200 or aid in ids or type(row['estimated_micro_usd']) is not int or row['estimated_micro_usd']!=allocation['estimated_micro_usd_per_call'][cat]:
                raise BudgetRefused('invalid reservation row')
            _utc(row['reserved_at']); ids.add(aid);counts[cat]+=1;cost+=row['estimated_micro_usd']
        if any(counts[c]>allocation['limits'][c] for c in counts) or cost>allocation['max_estimated_micro_usd']:
            raise BudgetRefused('allocation ledger exceeds approved caps')
        if attempt_id in ids:
            raise BudgetRefused('attempt already reserved; uncertain work is never refunded')
        if counts[category]>=allocation['limits'][category]:
            raise BudgetRefused('allocation category cap reached')
        estimate=allocation['estimated_micro_usd_per_call'][category]
        if cost+estimate>allocation['max_estimated_micro_usd']:
            raise BudgetRefused('estimated allocation cost cap reached')
        rows.append({'category':category,'attempt_id':attempt_id,'estimated_micro_usd':estimate,'reserved_at':now.isoformat()})
        data['last_seen_at']=now.isoformat();_write_private_json(ledger,data)
        return counts[category]+1
