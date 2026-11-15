"""Remove one independently bound LangSmith trace; no account-completion claim."""
from dataclasses import dataclass
from uuid import UUID
from scr.stores.access.retirement_operation import RetirementOperationConflict
from scr.stores.access.retirement_worker_barrier import _Lock

MAX_TRACE_RUNS = 500
MAX_FEEDBACK = 500


@dataclass(frozen=True, slots=True)
class TraceRetirementTarget:
    reference: str
    project_id: UUID
    root_id: UUID
    job_id: UUID
    student_pseudonym: str


def _get(row, name):
    return row.get(name) if isinstance(row, dict) else getattr(row, name, None)


def remove_verified_trace(client, *, target: TraceRetirementTarget, barrier_token) -> str:
    """Bounded exact-project removal; caller supplies committed operation binding.

    A returned 'absent' proves only this root is absent in this project now.
    This function does not inventory old projects or establish account completion.
    """
    if (not isinstance(target, TraceRetirementTarget) or not target.reference
            or any(not isinstance(value, UUID) for value in (target.project_id, target.root_id, target.job_id))
            or not isinstance(target.student_pseudonym, str) or not target.student_pseudonym
            or not isinstance(barrier_token, _Lock) or barrier_token.fd is None
            or barrier_token.retirement_reference != target.reference):
        raise RetirementOperationConflict('trace retirement binding invalid')
    select = ['id', 'session_id', 'parent_run_id', 'trace_id', 'extra']
    roots = list(client.list_runs(project_id=target.project_id, run_ids=[target.root_id], select=select, limit=2))
    if not roots:
        if list(client.list_runs(project_id=target.project_id, trace_id=target.root_id, select=select, limit=1)):
            raise RetirementOperationConflict('trace tree remains without root')
        return 'absent'
    if len(roots) != 1:
        raise RetirementOperationConflict('trace root binding conflicts')
    root = roots[0]
    metadata = (_get(root, 'extra') or {}).get('metadata') or {}
    if (str(_get(root, 'id')) != str(target.root_id) or str(_get(root, 'session_id')) != str(target.project_id)
            or _get(root, 'parent_run_id') is not None or str(_get(root, 'trace_id')) != str(target.root_id)
            or str(metadata.get('job_id')) != str(target.job_id)
            or metadata.get('student_pseudonym') != target.student_pseudonym):
        raise RetirementOperationConflict('trace root binding conflicts')
    runs = list(client.list_runs(project_id=target.project_id, trace_id=target.root_id,
                                 select=select, limit=MAX_TRACE_RUNS + 1))
    if (not runs or len(runs) > MAX_TRACE_RUNS or not any(str(_get(row, 'id')) == str(target.root_id) for row in runs)
            or any(str(_get(row, 'session_id')) != str(target.project_id)
                   or str(_get(row, 'trace_id')) != str(target.root_id) for row in runs)):
        raise RetirementOperationConflict('trace tree binding conflicts')
    ids = [UUID(str(_get(row, 'id'))) for row in runs]
    feedback = list(client.list_feedback(run_ids=ids, limit=MAX_FEEDBACK + 1))
    if len(feedback) > MAX_FEEDBACK or any(str(_get(row, 'run_id')) not in {str(value) for value in ids} for row in feedback):
        raise RetirementOperationConflict('trace feedback binding conflicts')
    for row in feedback:
        client.delete_feedback(UUID(str(_get(row, 'id'))))
    client.request_with_retries('POST', '/api/v1/runs/delete/traces',
        request_kwargs={'json': {'session_id': str(target.project_id), 'trace_ids': [str(target.root_id)]}},
        stop_after_attempt=1)
    if list(client.list_runs(project_id=target.project_id, trace_id=target.root_id, select=select, limit=1)):
        raise RetirementOperationConflict('trace removal is not yet verified')
    if list(client.list_feedback(run_ids=ids, limit=1)):
        raise RetirementOperationConflict('trace feedback removal is not yet verified')
    return 'removed'
