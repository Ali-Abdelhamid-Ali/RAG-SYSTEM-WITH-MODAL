"""Operator-host Socket.IO sampler, raw frames in bounded memory only.

Start before the harness; capture.py reads through a 0600 local Unix socket.
The session is an existing approved canary user; never initiate from RAG API.
No raw frames are logged/spooled. A disconnect invalidates the entire window.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import socketserver
import ssl
import threading
from urllib.parse import urlsplit

from websockets.sync.client import connect

from scr.gpu_modal.gateway.acceptance import now_ms, private_bytes, private_directory, require
from tools.acceptance_v2.deploy.controllers import Approval, guarded_main
from tools.acceptance_v2.deploy.sources import COMPONENTS

LIMIT = 4 * 1024 * 1024


class RealtimeSample:
    def __init__(self, run_id):
        self.run_id, self.started, self.finished = run_id, None, None
        self.records, self.size, self.failed = [], 0, False
        self.lock = threading.Lock()

    def event(self, frame):
        with self.lock:
            self.size += len(frame.encode())
            require(self.size <= LIMIT and len(self.records) < 10000)
            self.records.append(frame)

    def snapshot(self, start, end):
        with self.lock:
            require(not self.failed and self.started is not None and self.started <= start <= end <= (self.finished or now_ms()))
            require(bool(self.records))
            return {'run_id': self.run_id, 'component': 'realtime', 'started_at_ms': self.started,
                'finished_at_ms': self.finished or now_ms(), 'complete': True, 'records': list(self.records)}


def listen(config, approval, sample, stop, *, connector=connect):
    logging.getLogger('websockets').handlers = [logging.NullHandler()]
    logging.getLogger('websockets').propagate = False
    logging.getLogger('websockets').setLevel(logging.CRITICAL)
    origin = urlsplit(config['origin'])
    require(origin.scheme == 'https' and origin.hostname and origin.path in ('', '/') and not origin.query and not origin.fragment
        and not origin.username and not origin.password and origin.hostname == config['binding']['site'])
    namespace = '/' + origin.hostname
    token = private_bytes(config['token_file'], 4096).decode().strip()
    try:
        with connector('wss://' + origin.netloc + '/socket.io/?EIO=4&transport=websocket',
                origin='https://' + origin.netloc, additional_headers={'Authorization': 'token ' + token},
                ssl=ssl.create_default_context(cafile=config.get('ca_file')), proxy=None,
                open_timeout=20, close_timeout=5, max_size=LIMIT, logger=None) as websocket:
            hello = websocket.recv(timeout=20)
            require(isinstance(hello, str) and hello.startswith('0'))
            handshake = json.loads(hello[1:])
            require(bool(handshake['sid']))
            websocket.send('40' + namespace + ',')
            while not stop.is_set():
                approval.check()
                try:
                    frame = websocket.recv(timeout=0.25)
                except TimeoutError:
                    continue
                require(isinstance(frame, str))
                if frame == '2':
                    websocket.send('3')
                elif frame.startswith('40' + namespace + ','):
                    with sample.lock:
                        sample.started = now_ms()
                elif frame.startswith('42' + namespace + ','):
                    require(sample.started is not None)
                    # Scan every received event frame, not just fields that an
                    # allowlist would remove before observing a possible leak.
                    sample.event(frame)
                else:
                    require(not frame.startswith(('1', '41', '44')))
            with sample.lock:
                sample.finished = now_ms()
    except Exception:  # noqa: BLE001 -- a gap/overflow/auth error invalidates coverage without logging frames
        with sample.lock:
            sample.failed = True
        stop.set()


def serve(config, approval):
    require(approval.check()['parameters'] == {})
    path = config['socket_file']
    private_directory(os.path.dirname(path))
    sample, stop = RealtimeSample(approval.run_id), threading.Event()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.connection.settimeout(5)
            try:
                approval.check()
                request = json.loads(self.rfile.readline(4097))
                require(set(request) == {'start_ms', 'end_ms', 'run_id'} and request['run_id'] == approval.run_id)
                response = sample.snapshot(request['start_ms'], request['end_ms'])
            except Exception:  # noqa: BLE001 -- local protocol gets no diagnostics/raw failures
                response = {'complete': False}
            self.wfile.write(json.dumps(response).encode() + b'\n')

    class Server(socketserver.UnixStreamServer):
        allow_reuse_address = False

    thread = threading.Thread(target=listen, args=(config, approval, sample, stop), daemon=True)
    # Do not unlink a socket from another active capture; exclusive bind fails.
    with Server(path, Handler) as server:
        os.chmod(path, 0o600)
        server.timeout = 0.25
        try:
            thread.start()
            while not stop.is_set():
                approval.check()
                server.handle_request()
        finally:
            stop.set()
            thread.join(timeout=25)
            os.unlink(path)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--config', required=True)
    parser.add_argument('--action', required=True)
    args = parser.parse_args()
    config = json.loads(private_bytes(args.config))
    require('realtime' in COMPONENTS)
    approval = Approval(args.action, config['public_key_file'], operation='hygiene', run_id=config['run_id'], binding=config['binding'])
    serve(config, approval)


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
