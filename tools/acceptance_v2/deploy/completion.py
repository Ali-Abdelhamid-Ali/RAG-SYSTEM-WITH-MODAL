"""Bounded metadata waits and closed diagnostics for commissioning collectors."""
from __future__ import annotations

import time

from contracts.assistant_v2.models import ErrorCode

DEFAULT_WAIT_SECONDS = 120
STAGES = frozenset({'job', 'modal_execution', 'vault', 'card'})
FAILURES = frozenset({'refused', 'failed', 'expired', 'cancelled', 'uncertain'})
EXCEPTION_TYPES = frozenset({'AssertionError', 'ValueError', 'KeyError', 'RuntimeError', 'TimeoutError',
    'ContractRefusal', 'AdapterRefused', 'OperationalError', 'IntegrityError', 'ValidationError', 'Exception'})
SAFE_MESSAGES = frozenset({'controller_refused', 'completion_required', 'execution_receipt_required',
    'diagnostic_redacted', 'not_yet_complete', 'terminal_failure'}) | {code.value for code in ErrorCode}


class CompletionRefused(RuntimeError):
    def __init__(self, reason, *, stage='job', budget_seconds=0, terminal_state=None):
        if reason not in {'controller_refused', 'not_yet_complete', 'terminal_failure'} or stage not in STAGES:
            raise ValueError('invalid_completion_reason')
        self.reason, self.stage, self.budget_seconds = reason, stage, budget_seconds
        self.message = ('terminal_failure_' + terminal_state) if terminal_state in FAILURES else reason
        super().__init__(self.message)

    def envelope(self):
        return {'schema': 'acceptance-readback-failure-v1', 'reason': self.reason,
            'stage': self.stage, 'exception_type': 'CompletionRefused', 'message': self.message,
            'budget_seconds': self.budget_seconds}


def failure_envelope(exc):
    """Never echo arbitrary exception strings: SQL/provider errors contain data."""
    if isinstance(exc, CompletionRefused):
        return exc.envelope()
    kind = type(exc).__name__
    message = str(exc) if kind in EXCEPTION_TYPES and str(exc) in SAFE_MESSAGES else 'diagnostic_redacted'
    return {'schema': 'acceptance-readback-failure-v1', 'reason': 'controller_refused',
        'stage': 'job', 'exception_type': kind if kind in EXCEPTION_TYPES else 'Exception',
        'message': message, 'budget_seconds': 0}


class WaitBudget:
    """One deadline across job, signed execution, Vault and card; never renew it."""
    def __init__(self, *, expires_at_ms=None, timeout=DEFAULT_WAIT_SECONDS, interval=0.25,
                 clock=time.monotonic, sleep=time.sleep, wall=lambda: time.time_ns() // 1_000_000):
        if (type(timeout) not in (int, float) or not 0 < timeout <= 900
            or type(interval) not in (int, float) or not 0 < interval <= 5):
            raise CompletionRefused('controller_refused')
        self.clock, self.sleep, self.wall, self.interval = clock, sleep, wall, interval
        self.expires_at_ms = expires_at_ms
        remaining = max(timeout, DEFAULT_WAIT_SECONDS)
        if expires_at_ms is not None:
            if type(expires_at_ms) is not int:
                raise CompletionRefused('controller_refused')
            remaining = min(remaining, max(0, (expires_at_ms - wall()) / 1000))
        self.seconds = remaining
        self.deadline = clock() + remaining

    def remaining(self):
        remaining = max(0, self.deadline - self.clock())
        if self.expires_at_ms is not None:
            remaining = min(remaining, max(0, (self.expires_at_ms - self.wall()) / 1000))
        return remaining

    def wait(self, read, ready, *, stage='job'):
        while self.remaining() > 0:
            value = read()
            if self.remaining() <= 0:
                break
            state = value.get('state') if isinstance(value, dict) else None
            if state in FAILURES:
                raise CompletionRefused('terminal_failure', stage=stage, terminal_state=state)
            if ready(value):
                return value
            self.sleep(min(self.interval, self.remaining()))
        raise CompletionRefused('not_yet_complete', stage=stage, budget_seconds=self.seconds)


def completed_job(value):
    return (isinstance(value, dict) and value.get('state') in {'generated', 'delivered', 'completed'}
        and bool(value.get('transitions', {}).get('completed_at_ms'))
        and bool((value.get('gateway') or {}).get('execution_id'))
        and (value.get('result') or {}).get('execution_id') == value['gateway']['execution_id'])


def wait_job(read, *, binding, budget):
    def snapshot():
        value = read()
        if not isinstance(value, dict) or value.get('binding') != binding:
            raise CompletionRefused('controller_refused')
        return value
    return budget.wait(snapshot, completed_job)
