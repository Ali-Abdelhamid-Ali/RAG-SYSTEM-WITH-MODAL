"""Native operator orphan recovery: preview first, then owner-approved adoption.

Run on the native authority host. RAG never receives native credentials or a
command. The usual DELETE producers and signed completion route own cleanup.
"""
from __future__ import annotations

import argparse
import base64
import json
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scr.gpu_modal.gateway.acceptance import exclusive_json, private_bytes, require
from tools.acceptance_v2.deploy.controllers import Bench, guarded_main
from tools.acceptance_v2.transport import Live

DOMAIN = b'assistant-orphan-adoption-v1\0'


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


class OrphanBench(Bench):
    METHODS = {'prepare_orphan_adoption', 'orphan_inventory', 'adopt_orphans', 'finish_orphan_adoption'}


class OrphanRecovery:
    def __init__(self, config, *, bench=None, live=None):
        self.config = config
        self.bench = bench or OrphanBench(config['bench_prefix'], kwargs_format=config['bench_kwargs_format'])
        self.live = live or Live(config.get('targets', {}))
        self.selectors = {key: config[key] for key in ('run_id', 'expired_run_id')}

    def preview(self):
        return self.bench.call('orphan_inventory', **self.selectors)

    def adopt(self, preview, approval):
        # A changed/missing preview always requires a new dry run and signature.
        require(preview == self.preview())
        require(all(approval['action'][key] == preview[key] for key in
            ('old_run_id', 'new_run_id', 'inventory_sha256')))
        return self.bench.call('adopt_orphans', **self.selectors, approval=approval)

    def finish(self, adopted, writer_evidence):
        require(adopted['new_run_id'] == self.selectors['run_id']
            and adopted['old_run_id'] == self.selectors['expired_run_id'] and len(adopted['files']) == 1)
        file = adopted['files'][0]
        # Live verifies the response purpose/signature, run/release and replay
        # binding. 202/pending, unsigned responses and missing purge proof refuse.
        reply = self.live.send({'target': 'evidence', 'method': 'GET', 'path': '/v2/acceptance/native_delete',
            'params': {'run_id': self.selectors['run_id'], 'doctype': 'File', 'name': file['name']}},
            self.config['context'])
        require(reply.status == 200)
        proof = reply.body
        require(proof.get('run_id') == self.selectors['run_id'] and proof.get('native_absent') is True
            and type(proof.get('expires_at_ms')) is int and time.time_ns() // 1_000_000 < proof['expires_at_ms']
            and proof.get('state') == 'purged' and proof.get('readback_verified') is True
            and proof.get('writer_fenced') is True and proof.get('producers_drained') is True
            and all(type(proof.get(key)) is int and proof[key] == 0 for key in ('vector_count', 'text_count', 'vault_count'))
            and proof['resource'] == {'site': self.config['context']['site'], 'run_id': self.selectors['run_id'],
                'doctype': 'File', 'name': file['name']}
            and proof['writer_receipt_id'] == writer_evidence['observation']['payload']['writer_receipt_id'])
        return self.bench.call('finish_orphan_adoption', **self.selectors, writer_evidence=writer_evidence)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['prepare', 'list', 'sign', 'adopt', 'finish'])
    parser.add_argument('--config', required=True)
    parser.add_argument('--preview')
    parser.add_argument('--approval')
    parser.add_argument('--unsigned')
    parser.add_argument('--owner-key-file')
    parser.add_argument('--adoption')
    parser.add_argument('--writer-evidence')
    parser.add_argument('--output', required=True)
    args = parser.parse_args()
    config = json.loads(private_bytes(args.config))
    if args.operation == 'sign':
        action = json.loads(private_bytes(args.unsigned))
        preview = json.loads(private_bytes(args.preview))
        require(all(action[key] == preview[key] for key in ('old_run_id', 'new_run_id', 'inventory_sha256')))
        key = Ed25519PrivateKey.from_private_bytes(base64.b64decode(private_bytes(args.owner_key_file), validate=True))
        result = {'action': action, 'signature': base64.b64encode(key.sign(DOMAIN + canonical(action))).decode()}
    else:
        recovery = OrphanRecovery(config)
        if args.operation == 'prepare':
            result = recovery.bench.call('prepare_orphan_adoption', **recovery.selectors)
        elif args.operation == 'list':
            result = recovery.preview()
        elif args.operation == 'adopt':
            result = recovery.adopt(json.loads(private_bytes(args.preview)), json.loads(private_bytes(args.approval)))
        else:
            result = recovery.finish(json.loads(private_bytes(args.adoption)), json.loads(private_bytes(args.writer_evidence)))
    exclusive_json(args.output, result)
    print(json.dumps({'operation': args.operation, 'saved': True}))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
