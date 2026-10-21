"""Bounded raw samples, operator pipe ONLY; never save stdout to artifacts.

Used by NineComponentSampler. Native log/socket captures run on the native
operator host; no RAG process initiates a connection to Frappe.
"""
from __future__ import annotations

import argparse
import json
import socket
import ssl
from datetime import UTC, datetime

import httpx

from scr.gpu_modal.gateway.acceptance import now_ms, private_bytes, require
from tools.acceptance_v2.deploy.controllers import Approval, bounded_process, guarded_main
from tools.acceptance_v2.deploy.sources import COMPONENTS, iso_time, modal_server

LIMIT = 4 * 1024 * 1024


def capture(source, *, start, end, allow_empty=False):
    kind = source['kind']
    if kind == 'multi':
        sources = source['sources']
        require(isinstance(sources, list) and 1 <= len(sources) <= 4 and all(s['kind'] != 'multi' for s in sources))
        records = [record for child in sources for record in capture(child, start=start, end=end, allow_empty=allow_empty)]
        require(sum(len(s.encode()) for s in records) <= LIMIT)
        return records
    if kind in {'docker', 'command'}:
        if kind == 'docker':
            argv = [*source['docker_prefix'], 'logs', '--timestamps', '--since', iso_time(start), '--until', iso_time(end), source['container']]
        else:
            argv = [s.replace('{start_iso}', iso_time(start)).replace('{end_iso}', iso_time(end)) for s in source['argv']]
            require(any('{start_iso}' in s for s in source['argv']) and any('{end_iso}' in s for s in source['argv']))
        status, output = bounded_process(argv, include_stderr=True, maximum=LIMIT)
        require(status == 0 and (allow_empty or bool(output)))
        return output.decode('utf-8', errors='replace').splitlines()
    if kind == 'https':
        headers = {}
        if source.get('token_file'):
            headers['Authorization'] = 'token ' + private_bytes(source['token_file'], 4096).decode().strip()
        # Configuration is operator-controlled; forbid redirects and proxies.
        require(source['url'].startswith('https://'))
        with httpx.Client(verify=ssl.create_default_context(cafile=source.get('ca_file')), trust_env=False,
                          follow_redirects=False, timeout=20) as client:
            with client.stream('GET', source['url'], headers=headers) as response:
                require(response.status_code in source.get('statuses', [200]))
                data = bytearray()
                for part in response.iter_bytes():
                    data.extend(part)
                    require(len(data) <= LIMIT)
                require(bool(data))
                return ['status=' + str(response.status_code), data.decode('utf-8', errors='replace')]
    require(kind == 'modal')
    with modal_server(source['configuration']) as server:
        records = []
        for stream in ('stdout', 'stderr'):
            for record in server.logs.fetch(since=datetime.fromtimestamp(start / 1000, UTC),
                    until=datetime.fromtimestamp(end / 1000, UTC), source=stream):
                records.append(record.message)
                require(len(records) <= 10000 and sum(len(s) for s in records) <= LIMIT)
        require(allow_empty or bool(records))
        return records


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    parser.add_argument('--component', choices=sorted(COMPONENTS), required=True)
    parser.add_argument('--start-ms', type=int, required=True)
    parser.add_argument('--end-ms', type=int, required=True)
    args = parser.parse_args()
    config = json.loads(private_bytes(args.config))
    approval = Approval(args.action, config['public_key_file'], operation='hygiene', run_id=config['run_id'], binding=config['binding'])
    action = approval.check()
    require(action['parameters'] == {} and action['starts_at_ms'] <= args.start_ms <= args.end_ms <= now_ms() < action['expires_at_ms'])
    source = config['samples'][args.component]
    if source['kind'] in {'realtime', 'memory'}:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(5)
            client.connect(source['socket_file'])
            request = {'run_id': config['run_id'], 'start_ms': args.start_ms, 'end_ms': args.end_ms}
            if source['kind'] == 'memory':
                request['component'] = args.component
            client.sendall(json.dumps(request).encode() + b'\n')
            with client.makefile('rb') as stream:
                raw = stream.readline(LIMIT + 1)
                require(len(raw) <= LIMIT)
                envelope = json.loads(raw)
                require(envelope['component'] == args.component and envelope['run_id'] == config['run_id'] and envelope['complete'] is True)
                print(json.dumps(envelope))
                return
    # Independent source retention/capture supervisor must attest completeness;
    # an empty log or one metrics scrape cannot prove a full retained window.
    coverage = json.loads(private_bytes(source['coverage_file']))
    require(coverage['run_id'] == config['run_id'] and coverage['component'] == args.component and coverage['complete'] is True
        and coverage['started_at_ms'] <= args.start_ms and coverage['finished_at_ms'] >= args.end_ms)
    records = capture(source, start=args.start_ms, end=args.end_ms)
    print(json.dumps({'run_id': config['run_id'], 'component': args.component, 'started_at_ms': args.start_ms,
        'finished_at_ms': args.end_ms, 'complete': True, 'records': records}))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
