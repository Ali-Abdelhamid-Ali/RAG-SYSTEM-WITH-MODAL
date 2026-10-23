"""Run on the writer authority host; real all-schema readback, no writes."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from types import SimpleNamespace

from qdrant_client import QdrantClient

from contracts.assistant_v2.models import TupleFilter
from scr.DB.database import create_session_factory
from scr.exchange.evidence import EvidenceReader
from scr.gpu_modal.gateway.acceptance import private_bytes, require
from scr.stores.library.mediated_writer import MediatedWriter
from scr.stores.library.qdrant_boundary import QdrantBoundary
from scr.stores.library.sql_v2 import SQLDerivativePurger, SQLWriterLedger
from scr.stores.library.tuple_schema import EmbeddingSchema
from tools.acceptance_v2.deploy.completion import WaitBudget, wait_job
from tools.acceptance_v2.deploy.controllers import guarded_main


def evidence(scope):
    scope = TupleFilter.model_validate(scope)
    configuration = json.loads(private_bytes(os.environ['ASSISTANT_RETRIEVAL_MANIFEST_FILE']))
    schemas = [EmbeddingSchema(**row) for row in configuration['index_schemas']]
    require(bool(schemas))
    client = QdrantClient(url=os.environ['RAVEN_LIBRARY_QDRANT_URL'],
        api_key=private_bytes(os.environ['RAVEN_LIBRARY_QDRANT_API_KEY_FILE']).decode().strip())
    sessions = create_session_factory()
    try:
        boundaries = [QdrantBoundary(client=client, schema=schema, writable=False) for schema in schemas]
        registered = {s.collection(kind, hybrid=hybrid) for s in schemas for kind in ('academic', 'private') for hybrid in (False, True)}
        require({n for n in boundaries[0].list_collections() if n.startswith('assistant_')}.issubset(registered))
        writer = MediatedWriter(boundary=boundaries[0], ledger=SQLWriterLedger(sessions),
            derivatives=SQLDerivativePurger(sessions), purge_boundaries=tuple(boundaries))
        return writer.evidence(scope=scope)
    finally:
        client.close()
        sessions.kw['bind'].dispose()


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--scope-file', type=Path)
    group.add_argument('--binding-file', type=Path)
    parser.add_argument('--snapshot', action='store_true', help='One observation for fault/negative collectors')
    parser.add_argument('--deadline-ms', type=int, help='Signed run expiry; never extended by the 120s floor')
    parser.add_argument('--timeout', type=float, default=120)
    args = parser.parse_args()
    if args.scope_file:
        print(json.dumps(evidence(json.loads(private_bytes(args.scope_file)))))
    else:
        binding = json.loads(private_bytes(args.binding_file))
        sessions = create_session_factory()
        try:
            principal = SimpleNamespace(site=binding['site'], owner_user_id=binding['owner_pseudonym'], channel_id=binding['channel_id'])
            reader = EvidenceReader(sessions)
            def snapshot():
                # EvidenceReader opens/closes a fresh SQL session on every read.
                return reader.job(principal, job_id=binding['job_id'])
            value = (snapshot() if args.snapshot else wait_job(snapshot, binding=binding,
                budget=WaitBudget(expires_at_ms=args.deadline_ms, timeout=args.timeout)))
            require(value['binding'] == binding)
            print(json.dumps(value))
        finally:
            sessions.kw['bind'].dispose()


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
