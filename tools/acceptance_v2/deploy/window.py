"""Operator in-memory capture supervisor for all nine hygiene components.

Poll real source adapters from before the native flow; a failed read/gap/overflow
invalidates coverage. Serve closed, bounded envelopes over a private Unix socket.
There is no plaintext spool, log output or remotely accessible listener.
"""
from __future__ import annotations

import argparse
import json
import os
import socketserver
import threading

from scr.gpu_modal.gateway.acceptance import exclusive_json, now_ms, private_bytes, private_directory, require
from tools.acceptance_v2.deploy.capture import capture
from tools.acceptance_v2.deploy.controllers import Approval, guarded_main
from tools.acceptance_v2.deploy.realtime import RealtimeSample, listen
from tools.acceptance_v2.deploy.sources import COMPONENTS

LIMIT = 4 * 1024 * 1024


class SampleWindow:
    def __init__(self, run_id):
        self.run_id = run_id
        self.samples = {c: [] for c in COMPONENTS}
        self.first, self.last = {}, {}
        self.failed, self.size = False, 0
        self.lock = threading.Lock()

    def append(self, component, records, start, end):
        with self.lock:
            require(all(isinstance(s, str) for s in records))
            self.size += sum(len(s.encode()) for s in records)
            require(self.size <= LIMIT and len(self.samples[component]) + len(records) <= 10000)
            self.samples[component].extend(records)
            self.first.setdefault(component, start)
            self.last[component] = end

    def snapshot(self, component, start, end):
        with self.lock:
            require(not self.failed and self.first[component] <= start <= end <= self.last[component] and self.samples[component])
            return {'run_id': self.run_id, 'component': component, 'started_at_ms': self.first[component],
                'finished_at_ms': self.last[component], 'complete': True, 'records': list(self.samples[component])}


def poll_source(component, source, window, approval, stop, interval):
    cursor = now_ms()
    try:
        while not stop.is_set():
            approval.check()
            end = now_ms()
            records = capture(source, start=cursor, end=end, allow_empty=True)
            window.append(component, records, cursor, end)
            cursor = end
            stop.wait(interval)
    except Exception:  # noqa: BLE001 -- no raw provider/command diagnostic leaves memory
        with window.lock:
            window.failed = True
        stop.set()


def serve(config, approval):
    require(approval.check()['parameters'] == {} and set(config['samples']) == COMPONENTS)
    interval = config.get('interval_seconds', 1)
    require(type(interval) in (int, float) and 0.1 <= interval <= 5)
    path = config['socket_file']
    private_directory(os.path.dirname(path))
    window, stop = SampleWindow(approval.run_id), threading.Event()
    sessions = config['samples']['realtime']['sessions']
    require(isinstance(sessions, list) and len(sessions) == 2 and sessions[0]['token_file'] != sessions[1]['token_file'])
    realtime = [RealtimeSample(approval.run_id) for _ in sessions]
    threads = [threading.Thread(target=poll_source, args=(c, source, window, approval, stop, interval), daemon=True)
        for c, source in config['samples'].items() if c != 'realtime']
    threads.extend(threading.Thread(target=listen, args=(session, approval, sample, stop), daemon=True)
        for session, sample in zip(sessions, realtime, strict=True))

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            try:
                approval.check()
                request = json.loads(self.rfile.readline(4097))
                require(set(request) == {'start_ms', 'end_ms', 'run_id', 'component'} and request['run_id'] == approval.run_id)
                component = request['component']
                require(component in COMPONENTS)
                require(not window.failed)
                if component == 'realtime':
                    snapshots = [sample.snapshot(request['start_ms'], request['end_ms']) for sample in realtime]
                    response = {**snapshots[0], 'started_at_ms': max(s['started_at_ms'] for s in snapshots),
                        'finished_at_ms': min(s['finished_at_ms'] for s in snapshots),
                        'records': [record for s in snapshots for record in s['records']]}
                    require(sum(len(s.encode()) for s in response['records']) <= LIMIT)
                else:
                    response = window.snapshot(component, request['start_ms'], request['end_ms'])
            except Exception:  # noqa: BLE001 -- no raw diagnostic in local protocol
                response = {'complete': False}
            self.wfile.write(json.dumps(response).encode() + b'\n')

    with socketserver.UnixStreamServer(path, Handler) as server:
        os.chmod(path, 0o600)
        server.timeout = 0.25
        try:
            for thread in threads:
                thread.start()
            ready = False
            while not stop.is_set():
                approval.check()
                # A content-free marker lets ops start the harness only after
                # all source readers and the authenticated socket are attached.
                if not ready and set(window.first) == COMPONENTS - {'realtime'} and all(sample.started is not None for sample in realtime):
                    exclusive_json(config['ready_file'], {'run_id': approval.run_id, 'started_at_ms': now_ms()})
                    ready = True
                server.handle_request()
            require(not window.failed and not any(sample.failed for sample in realtime))
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=50)
            os.unlink(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    args = parser.parse_args()
    config = json.loads(private_bytes(args.config))
    approval = Approval(args.action, config['public_key_file'], operation='hygiene', run_id=config['run_id'], binding=config['binding'])
    serve(config, approval)


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
