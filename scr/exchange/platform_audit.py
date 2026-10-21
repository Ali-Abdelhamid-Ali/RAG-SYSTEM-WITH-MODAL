"""Read-only Modal Server log collector, run only in the operator process.

Accept an authenticated SDK Server handle from the approved workspace. Never
import the SDK into the API, copy its credentials, or fetch platform payloads.
Only closed execution-receipt metadata is retained from platform log records.
"""
import json
from datetime import UTC, datetime

from scr.exchange.observations import modal_execution, require

RECEIPT_KEYS = {'schema', 'request_id', 'http_request_id', 'execution_id', 'started_at_ms', 'completed_at_ms', 'deployment'}


def collect_modal(*, server, workspace, approved_server_id, approved_url, approved_image_ref, approved_image_id,
                  deployment, run_id, gateway, network, started_at_ms, finished_at_ms):
    require(network.get('execution_id') == gateway['execution_id'] and bool(gateway['execution_id']))
    info = server.info(refresh=True)
    require(server.object_id == approved_server_id and workspace == deployment['workspace'])
    require(info.server_url == approved_url and info.unauthenticated is False
        and bool(approved_image_id) and info.image_info.image_id == approved_image_id
        and info.image_info.image_name in (None, approved_image_ref)
        and info.routing_region == deployment['routing_region']
        and info.compute_regions == [deployment['compute_region']])
    matches = []
    count = 0
    for entry in server.logs.fetch(since=datetime.fromtimestamp(started_at_ms / 1000, UTC),
                                  until=datetime.fromtimestamp(finished_at_ms / 1000, UTC), source='stdout'):
        count += 1
        require(count <= 10000)
        if entry.object_id != approved_server_id or not any(c.startswith('ta-') for c in entry.context_ids):
            continue
        try:
            record = json.loads(entry.message)
        except (ValueError, TypeError):
            continue
        if not isinstance(record, dict) or set(record) != RECEIPT_KEYS or record['schema'] != 'university-generation-execution-v1':
            continue
        # Modal owns X-Request-ID and may rewrite it. Our body request ID and
        # the execution receipt ID bind the independent platform observation.
        if (record['request_id'], record['execution_id']) != (
                gateway['request_id'], gateway['execution_id']):
            continue
        require(record['deployment'] == deployment and started_at_ms <= record['started_at_ms'] <= record['completed_at_ms'] <= finished_at_ms)
        require(record['completed_at_ms'] <= int(entry.timestamp.timestamp() * 1000) <= finished_at_ms)
        matches.append(record)
    require(len(matches) == 1)
    record = matches[0]
    platform = {'run_id': run_id, 'workspace': workspace, **{key: record[key] for key in
        ('request_id', 'http_request_id', 'execution_id', 'deployment', 'started_at_ms', 'completed_at_ms')}}
    return modal_execution(run_id=run_id, gateway=gateway, platform=platform, network=network)
