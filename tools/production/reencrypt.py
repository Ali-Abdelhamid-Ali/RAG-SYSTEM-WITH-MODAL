#!/usr/bin/env python3
"""Offline AES rotation of a fenced, current-schema RAG database.

Default is authentication-only. Apply is one SQL transaction; a failure rolls
back every row. Never upgrades/stamps legacy schemas or mutates native Vault.
Mount recovery rings containing old retiring and new active keys explicitly.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from contracts.assistant_v2.models import Binding
from contracts.assistant_v2.rules import result_aad, validate_result_digests
from infrastructure.production.dr import Refused, drained_check, journal_state, schema_check
from scr.DB.database import create_session_factory
from scr.DB.models.assistant_v2 import Result
from scr.DB.models.library_v2 import DerivativeText, EncryptedChunkRow
from scr.DB.models.rag_chat_job import RagChatJob
from scr.DB.models.rag_library import RagLibraryJob
from scr.exchange.results import result_wire
from scr.shared.secret_keys import load_keys
from scr.stores.library.encrypted_text import EncryptedChunk


def recover_online_jobs(sessions):
    """Fence lost in-flight chat attempts on an isolated restored SQL store.

    Never retry an ambiguous GPU dispatch. Preserve IDs, outboxes, receipts,
    ciphertext and original expiry. Unknown index writers still refuse later
    drained_check/approval; this operation cannot certify a vector writer.
    """
    with sessions.kw['bind'].connect() as connection:
        schema_check(connection)
    count = 0
    with sessions.begin() as session:
        for row in session.scalars(select(RagChatJob).where(RagChatJob.state.in_(
                ['running', 'claimed', 'retrieving', 'generating', 'processing', 'waiting', 'uncertain'])).with_for_update()):
            row.state = 'failed'
            row.failure_kind = 'restore_inflight_fenced'
            row.lease_fence += 1
            row.lease_expires_at = None
            count += 1
    return {'status': 'RESTORED_INFLIGHT_FENCED', 'failed_jobs': count, 'redispatched': 0}


def migrate(sessions, *, text_keys, parts_keys, result_keys, apply=False, verify_only=False):
    counts = dict(chunks=0, derivatives=0, parts=0, results=0, changed=0)
    # Inspect FIRST: DRD1's legacy copy has no writer/ciphertext tables. It is
    # not a successful zero-row rotation and must not cause a ProgrammingError.
    with sessions.kw['bind'].connect() as connection:
        schema_check(connection)
        drained_check(connection)
    with sessions() as session:
        try:
            for model, purpose, lookup, field in (
                (EncryptedChunkRow, 'chunks', text_keys, 'ciphertext'),
                (DerivativeText, 'derivatives', text_keys, 'ciphertext'),
                (RagLibraryJob, 'parts', parts_keys, 'v2_bytes'),
                (Result, 'results', result_keys, 'ciphertext'),
            ):
                statement = select(model).with_for_update()
                if purpose == 'parts':
                    statement = statement.where(RagLibraryJob.kind == 'v2-part', RagLibraryJob.v2_bytes.is_not(None))
                else:
                    statement = statement.where(model.ciphertext != b'')
                for row in session.scalars(statement).yield_per(100):
                    site = row.tenant if purpose == 'chunks' else row.v2_site if purpose == 'parts' else row.site
                    key_field, nonce_field = ('v2_key_id', 'v2_nonce') if purpose == 'parts' else ('key_id', 'nonce')
                    old_id = getattr(row, key_field)
                    if lookup is None:
                        raise Refused('recovery_ring_required: supply all purpose rings; preserve old decrypt-only escrow')
                    _, old_key = lookup(site, old_id)
                    new_id, new_key = lookup(site)
                    if verify_only and old_id != new_id:
                        raise Refused('old_key_references_remain: run dry-run then --apply with overlap recovery rings')
                    if purpose in {'chunks', 'derivatives'}:
                        chunk = row if purpose == 'chunks' else session.get(EncryptedChunkRow, (site, row.dependency_id))
                        if chunk is None or (purpose == 'derivatives' and (row.digest != chunk.chunk_digest or row.version != row.resource_json['resource_version'])):
                            raise Refused('chunk_metadata_mismatch: reconcile encrypted chunks and derivative registry')
                        data = {name: getattr(chunk, name) for name in EncryptedChunk.__dataclass_fields__}
                        # The derivative registry mirrors the chunk ciphertext.
                        # Chunk rotation may already have updated it in this transaction.
                        if purpose == 'derivatives':
                            data.update(key_id=old_id, nonce=row.nonce, ciphertext=row.ciphertext)
                        aad = EncryptedChunk(**data).aad()
                        new_aad = EncryptedChunk(**{**data, 'key_id': new_id}).aad()
                    elif purpose == 'parts':
                        aad = new_aad = row.job_key.encode()
                    else:
                        binding = Binding.model_validate(row.manifest_json['binding'])
                        if (binding.site, binding.job_id, binding.source_revision, binding.owner_pseudonym, binding.channel_id) != (
                                site, row.job_id, row.source_revision, row.owner_pseudonym, row.channel_id):
                            raise Refused('result_binding_mismatch: restore consistent outbox/manifest bindings')
                        wire = result_wire(row, binding)
                        validate_result_digests(wire)
                        aad = result_aad(wire)
                        new_aad = result_aad(wire.model_copy(update={'key_id': new_id}))
                    plaintext = AESGCM(old_key).decrypt(getattr(row, nonce_field), getattr(row, field), aad)
                    if purpose in {'chunks', 'derivatives'} and hashlib.sha256(plaintext).hexdigest() != data['chunk_digest']:
                        raise Refused('chunk_digest_mismatch: restore authenticated content before retry')
                    counts[purpose] += 1
                    if old_id != new_id:
                        counts['changed'] += 1
                        nonce = os.urandom(12)
                        ciphertext = AESGCM(new_key).encrypt(nonce, plaintext, new_aad)
                        if AESGCM(new_key).decrypt(nonce, ciphertext, new_aad) != plaintext:
                            raise Refused('reencryption_readback_failed')
                        if apply:
                            setattr(row, key_field, new_id)
                            setattr(row, nonce_field, nonce)
                            setattr(row, field, ciphertext)
                            if purpose == 'results':
                                row.aad_digest = hashlib.sha256(new_aad).hexdigest()
                                row.ciphertext_digest = hashlib.sha256(ciphertext).hexdigest()
                    del plaintext
            if apply:
                session.commit()
            else:
                session.rollback()
        except BaseException:
            session.rollback()
            raise
    return {'status': 'APPLIED' if apply else 'VERIFIED' if verify_only else 'DRY_RUN', **counts,
            'ciphertext_coverage': sum(counts[k] for k in ('chunks', 'derivatives', 'parts', 'results')) > 0,
            'native_vault_migrated': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--apply', action='store_true')
    mode.add_argument('--verify-only', action='store_true', help='authenticate every retained row under its active key')
    mode.add_argument('--recover-online-jobs', action='store_true', help='fenced restore ONLY: fail lost in-flight chat attempts, never redispatch')
    parser.add_argument('--text-keyring', type=Path, required=True)
    parser.add_argument('--parts-keyring', type=Path, required=True)
    parser.add_argument('--result-keyring', type=Path)
    parser.add_argument('--state-dir', type=Path, default=Path('/run/rag-dr'), help='external journal directory; readiness must be absent')
    args = parser.parse_args(argv)
    sessions = None
    try:
        journal_state(args.state_dir)
        marker = args.state_dir / 'readers-ready.json'
        if marker.exists() or marker.is_symlink():
            raise Refused('readers_not_fenced: stop all application readers/writers and run dr.py fence before rotation')
        sessions = create_session_factory()
        report = recover_online_jobs(sessions) if args.recover_online_jobs else migrate(sessions, text_keys=load_keys(args.text_keyring), parts_keys=load_keys(args.parts_keyring),
                         result_keys=load_keys(args.result_keyring) if args.result_keyring else None,
                         apply=args.apply, verify_only=args.verify_only)
        print(json.dumps(report, sort_keys=True))
        return 0
    except Refused as error:
        print(json.dumps({'status': 'REFUSED', 'reason': str(error)}), file=sys.stderr)
    except Exception:  # noqa: BLE001 -- no exception strings, DSNs, content, or key values
        print(json.dumps({'status': 'REFUSED', 'reason': 'authentication_or_database_failed: check recovery rings and schema; keep fenced'}), file=sys.stderr)
    finally:
        if sessions is not None:
            sessions.kw['bind'].dispose()
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
