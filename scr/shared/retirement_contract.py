"""Neutral identity-retirement errors, identifiers and lease capability.

These contracts have no knowledge of jobs, library, conversations, persistence
models or HTTP composition. Data adapters share them without importing siblings.
"""
import fcntl
import os
import re

REFERENCE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._:-]{7,63}\Z")
EPOCH = re.compile(r"\A[0-9a-f]{64}\Z")
RETAINED_ALIAS = re.compile(r"retired-[0-9a-f]{32}@account\.invalid\Z")


class RetirementOperationConflict(ValueError):
    """The operation or proven subject binding cannot safely advance."""


class RetirementSubjectRace(RetirementOperationConflict):
    """Concurrent creation requires a complete transaction retry."""


class RetirementLease:
    """The concrete descriptor handle issued by the existing flock adapter.

    This is not an extension point. The worker's historical ``_Lock`` is the
    same class, so moving the handle cannot admit an unrelated implementation.
    """
    def __init_subclass__(cls, **kwargs):
        raise TypeError('retirement lease handles cannot be subclassed')

    def __init__(self, fd):
        self.fd = fd
        self.root = None
        self.retirement_reference = None

    def close(self):
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
