"""Reviewed recording handoff; commands/mutations stay in approved adapters."""
from __future__ import annotations

import json

from tools.acceptance_v2.deploy.completion import EXCEPTION_TYPES, FAILURES, SAFE_MESSAGES, CompletionRefused, WaitBudget, wait_job
from tools.acceptance_v2.deploy.controllers import bounded_process

SCHEMA = 'acceptance-readback-failure-v1'
KINDS = EXCEPTION_TYPES | {'CompletionRefused'}
MESSAGES = SAFE_MESSAGES | {'terminal_failure_' + state for state in FAILURES}


class ControllerFailure(CompletionRefused):
    def __init__(self, frame):
        super().__init__(frame['reason'], stage=frame['stage'], budget_seconds=frame['budget_seconds'])
        self.exception_type, self.message = frame['exception_type'], frame['message']
        self.args = (f'{self.reason}:{self.exception_type}:{self.message}',)

    def envelope(self):
        return {**super().envelope(), 'exception_type': self.exception_type, 'message': self.message}


def decode_failure(value):
    if (set(value) == {'schema', 'reason', 'stage', 'exception_type', 'message', 'budget_seconds'}
            and value['schema'] == SCHEMA
            and value['exception_type'] in KINDS and value['message'] in MESSAGES
            and type(value['budget_seconds']) in (int, float) and 0 <= value['budget_seconds'] <= 900):
        return value
    raise CompletionRefused('controller_refused')


def launch(argv, *, timeout=125):
    status, raw = bounded_process(argv, timeout=timeout, include_stderr=True)
    try:
        value = json.loads(raw)
    except (ValueError, UnicodeError):
        raise CompletionRefused('controller_refused') from None
    if isinstance(value, dict) and value.get('schema') == SCHEMA:
        raise ControllerFailure(decode_failure(value))
    if status:
        raise CompletionRefused('controller_refused')
    return value


def record_source(*, binding, recording, read_backend, collect_network, collect_modal,
                  read_modal, read_native, expires_at_ms, timeout=120, budget=None):
    """Call only after ONE approved recording. Retry reads, never generation.

    read_modal must use Live.send (signed response verification); callbacks keep
    authority credentials separate. All reads and observer commands must accept
    this same remaining budget at their process/HTTP boundary.
    """
    budget = budget or WaitBudget(expires_at_ms=expires_at_ms, timeout=timeout)
    backend = wait_job(lambda: read_backend(budget.remaining()), binding=binding, budget=budget)
    gateway = backend['gateway']
    if any(gateway.get(k) != recording.get(k) for k in ('request_id', 'execution_id', 'http_request_id')):
        raise CompletionRefused('controller_refused')
    collect_network(gateway, budget.remaining())
    if budget.remaining() <= 0:
        raise CompletionRefused('not_yet_complete', stage='modal_execution', budget_seconds=budget.seconds)
    collect_modal(gateway, budget.remaining())

    def modal_ready(reply):
        state = reply.body.get('state')
        if state in FAILURES:
            raise CompletionRefused('terminal_failure', stage='modal_execution', terminal_state=state)
        if state == 'controller_refused':
            raise CompletionRefused('controller_refused', stage='modal_execution')
        if reply.status not in {200, 202}:
            raise CompletionRefused('controller_refused', stage='modal_execution')
        if reply.status == 202 or state == 'not_yet_complete':
            return False
        if (reply.body.get('request_id'), reply.body.get('execution_id')) != (gateway['request_id'], gateway['execution_id']):
            raise CompletionRefused('controller_refused', stage='modal_execution')
        return True
    modal = budget.wait(lambda: read_modal(budget.remaining()), modal_ready, stage='modal_execution')

    def native():
        value = read_native(budget.remaining())
        if not isinstance(value, dict) or value.get('binding') != binding:
            raise CompletionRefused('controller_refused')
        receipt = value.get('receipt') or {}
        if receipt.get('current_gate') == 'refused' or receipt.get('outcome') in {'refused', 'failed'}:
            raise CompletionRefused('terminal_failure', stage='vault')
        return value

    def vault_ready(value):
        receipt, seal = value.get('receipt') or {}, value.get('sealed_result') or {}
        return (bool(receipt.get('vault_id')) and receipt.get('result_id') == backend['result']['result_id']
            and seal.get('result_id') == receipt['result_id'] and receipt.get('current_gate') == 'allow'
            and seal.get('ciphertext_digest') == backend['result'].get('ciphertext_digest')
            and seal.get('aad_digest') == backend['result'].get('aad_digest'))
    vault = budget.wait(native, vault_ready, stage='vault')

    def card_ready(value):
        receipt = value.get('receipt') or {}
        return (vault_ready(value) and receipt.get('vault_id') == vault['receipt']['vault_id']
            and receipt.get('card_count') == receipt.get('receipt_count') == 1
            and bool(receipt.get('card_id')) and receipt.get('reference_only') is True
            and bool(value.get('assistant_creation_metadata')))
    card = budget.wait(native, card_ready, stage='card')
    return {'binding': binding, 'modal_execution': modal.body,
        'sealed_result': vault['sealed_result'], 'receipt': card['receipt'],
        'assistant_creation_metadata': card['assistant_creation_metadata'], 'content_free': True}
