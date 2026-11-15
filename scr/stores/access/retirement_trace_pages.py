"""Exhaust project root pages and reject broken or repeating cursors."""
import json
from scr.stores.access.retirement_operation import RetirementOperationConflict


def project_roots(client, project_id, fields):
    yield from trace_pages(client, project_id, fields, roots_only=True)


def trace_pages(client, project_id, fields, *, roots_only=False, trace_id=None):
    query = {'session': [str(project_id)], 'select': fields, 'limit': 100}
    if roots_only: query['is_root'] = True
    if trace_id is not None: query['trace'] = str(trace_id)
    seen = set()
    while True:
        response = client.request_with_retries('POST', '/runs/query',
            request_kwargs={'data': json.dumps(query).encode()})
        page = response.json()
        if not isinstance(page, dict) or not isinstance(page.get('runs'), list):
            raise RetirementOperationConflict('trace project page invalid')
        cursors = page.get('cursors') or {}
        if not isinstance(cursors, dict):
            raise RetirementOperationConflict('trace project cursor invalid')
        cursor = cursors.get('next')
        if cursor and (not isinstance(cursor, str) or cursor in seen or not page['runs']):
            raise RetirementOperationConflict('trace project cursor invalid')
        yield from page['runs']
        if not cursor:
            return
        seen.add(cursor)
        query['cursor'] = cursor
