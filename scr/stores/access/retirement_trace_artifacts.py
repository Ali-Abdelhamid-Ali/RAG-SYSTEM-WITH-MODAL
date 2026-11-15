"""Retryable accepted-marker removal after terminal SQL evidence is committed.

The caller supplies the scope digest from its locked, committed finalizing
record, whose tombstone already fences producers. Raw identity need not survive
that commit. This primitive does not grant retirement authority.
"""
import os
import re

from scr.stores.access.retirement_operation import RetirementOperationConflict


def remove_accepted_trace_artifacts(ledger, scope_digest, *, batch_size=100):
    if type(batch_size) is not int or not 1 <= batch_size <= 1000:
        raise ValueError('trace artifact batch size invalid')
    rows = ledger.list_scope_digest(scope_digest)
    pattern = re.compile(re.escape(scope_digest) + r'-[0-9a-f]{32}\.json\Z')
    # Preflight the entire bounded inventory, so an unknown record cannot be
    # hidden behind a successful earlier batch or removed as if it were accepted.
    if any(row['state'] != 'accepted' or not pattern.fullmatch(row['attempt_reference']) for row in rows):
        raise RetirementOperationConflict('trace artifact outcome requires reconciliation')
    directory = ledger._directory()
    removed = 0
    try:
        for row in rows[:batch_size]:
            try:
                os.unlink(row['attempt_reference'], dir_fd=directory)
            except FileNotFoundError:
                # A crash after unlink but before the terminal SQL commit is
                # safe to replay under the same terminal row lock and tombstone.
                continue
            removed += 1
        os.fsync(directory)
    finally:
        os.close(directory)
    return dict(removed=removed, complete=not ledger.list_scope_digest(scope_digest))
