"""Snapshot and replay one verified provider trace with exact feedback IDs."""
from uuid import UUID
from itertools import islice
from langsmith.utils import LangSmithNotFoundError
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.trace_retirement_cleanup import MAX_FEEDBACK, MAX_TRACE_RUNS, _get
from scr.stores.access.retirement_trace_pages import trace_pages

_FIELDS = ['id', 'session_id', 'parent_run_id', 'trace_id', 'extra']


def _runs(client, target):
    return list(islice(trace_pages(client, target.project_id, _FIELDS, trace_id=target.root_id), MAX_TRACE_RUNS + 1))


def _check_runs(rows, target):
    if (len(rows) > MAX_TRACE_RUNS or any(str(_get(row, 'session_id')) != str(target.project_id)
            or str(_get(row, 'trace_id')) != str(target.root_id) for row in rows)):
        raise RetirementOperationConflict('trace tree binding conflicts')
    roots = [row for row in rows if str(_get(row, 'id')) == str(target.root_id)]
    if len(roots) != 1 or _get(roots[0], 'parent_run_id') is not None:
        raise RetirementOperationConflict('trace root binding conflicts')
    metadata = (_get(roots[0], 'extra') or {}).get('metadata') or {}
    if (str(metadata.get('job_id')) != str(target.job_id)
            or metadata.get('student_pseudonym') != target.student_pseudonym):
        raise RetirementOperationConflict('trace root ownership conflicts')
    return sorted(str(UUID(str(_get(row, 'id')))) for row in rows)


def capture_trace_plan(client, target, *, accepted_absent=False):
    """Read full tree and feedback before any provider deletion."""
    runs = _runs(client, target)
    ids = _check_runs(runs, target) if runs else ([str(target.root_id)] if accepted_absent else _check_runs(runs, target))
    feedback = list(client.list_feedback(run_ids=[UUID(value) for value in ids], limit=MAX_FEEDBACK + 1))
    if len(feedback) > MAX_FEEDBACK:
        raise RetirementOperationConflict('trace feedback exceeds bound')
    entries = []
    for row in feedback:
        run_id = str(_get(row, 'run_id'))
        if run_id not in ids:
            raise RetirementOperationConflict('trace feedback binding conflicts')
        entries.append(dict(id=str(UUID(str(_get(row, 'id')))), run_id=run_id))
    return dict(run_ids=ids, feedback=sorted(entries, key=lambda row:row['id']), accepted_absent=accepted_absent and not runs)


def apply_trace_plan(client, target, plan):
    """Delete or verify one previously committed exact plan; safe to retry."""
    ids = plan['run_ids']
    if not ids or str(target.root_id) not in ids:
        raise RetirementOperationConflict('trace plan binding conflicts')
    rows = _runs(client, target)
    if rows and _check_runs(rows, target) != ids:
        raise RetirementOperationConflict('trace tree changed')
    current = list(client.list_feedback(run_ids=[UUID(value) for value in ids], limit=MAX_FEEDBACK + 1))
    permitted = {(row['id'], row['run_id']) for row in plan['feedback']}
    observed = {(str(_get(row, 'id')), str(_get(row, 'run_id'))) for row in current}
    if len(current) > MAX_FEEDBACK or not observed.issubset(permitted):
        raise RetirementOperationConflict('trace feedback changed')
    for ident, _ in observed:
        client.delete_feedback(UUID(ident))
    if rows or plan.get('accepted_absent'):
        client.request_with_retries('POST', '/api/v1/runs/delete',
            request_kwargs={'json': {'session_id':str(target.project_id), 'trace_ids':[str(target.root_id)]}},
            stop_after_attempt=1)
    if _runs(client, target) or list(client.list_feedback(run_ids=[UUID(value) for value in ids], limit=1)):
        raise RetirementOperationConflict('trace removal is not yet verified')
    for entry in plan['feedback']:
        try: client.read_feedback(UUID(entry['id']))
        except LangSmithNotFoundError: continue
        raise RetirementOperationConflict('trace feedback removal is not yet verified')
