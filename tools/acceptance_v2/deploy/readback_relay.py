"""Fixed read-only relay code for a configured writer-authority exec prefix.

The operator supplies the inspected argv prefix, never binding/scope data. Only
reviewed code crosses exec; private JSON travels through an anonymous stdin file.
Polling lives in the operator process so an old dispatcher image needs no roll.
"""
from __future__ import annotations

import argparse
import json

from scr.gpu_modal.gateway.acceptance import AdapterRefused, private_bytes
from tools.acceptance_v2.deploy.completion import CompletionRefused, WaitBudget, wait_job
from tools.acceptance_v2.deploy.controller_runner import ControllerFailure, decode_failure
from tools.acceptance_v2.deploy.controllers import bounded_process, guarded_main

# Use the deployed metadata reader, never its one-shot completion assumptions.
REMOTE = '''import json, sys
from contracts.assistant_v2.models import ErrorCode
from tools.acceptance_v2.deploy import readback
from scr.exchange.evidence import EvidenceReader
x = json.load(sys.stdin)
try:
 if x['mode'] == 'binding':
  from types import SimpleNamespace
  sessions = readback.create_session_factory()
  try:
   b = x['value']
   principal = SimpleNamespace(site=b['site'], owner_user_id=b['owner_pseudonym'], channel_id=b['channel_id'])
   print(json.dumps(EvidenceReader(sessions).job(principal, job_id=b['job_id'])))
  finally: sessions.kw['bind'].dispose()
 else:
  print(json.dumps(readback.evidence(x['value'])))
except Exception as exc:
 # Do not emit raw SQL, provider diagnostics, prompts or identifiers.
 kinds = {'AssertionError', 'ValueError', 'KeyError', 'RuntimeError', 'TimeoutError',
  'ContractRefusal', 'AdapterRefused', 'OperationalError', 'IntegrityError', 'ValidationError', 'Exception'}
 messages = {'controller_refused', 'completion_required', 'execution_receipt_required'} | {code.value for code in ErrorCode}
 kind = type(exc).__name__
 message = str(exc) if kind in kinds and str(exc) in messages else 'diagnostic_redacted'
 print(json.dumps({'schema':'acceptance-readback-failure-v1', 'reason':'controller_refused',
  'stage':'job', 'exception_type':kind if kind in kinds else 'Exception',
  'message':message, 'budget_seconds':0}))
 sys.exit(1)
'''


def snapshot(prefix, *, mode, value, timeout):
    try:
        status, output = bounded_process([*prefix, '-c', REMOTE],
            input_bytes=json.dumps({'mode': mode, 'value': value}).encode(), timeout=min(20, timeout))
    except AdapterRefused:
        raise CompletionRefused('controller_refused') from None
    try:
        frame = json.loads(output)
    except (ValueError, UnicodeError):
        raise CompletionRefused('controller_refused') from None
    if isinstance(frame, dict) and frame.get('schema') == 'acceptance-readback-failure-v1':
        # Validation is shared with launch; stderr is never forwarded.
        raise ControllerFailure(decode_failure(frame))
    if status:
        raise CompletionRefused('controller_refused')
    return frame


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--binding-file')
    group.add_argument('--scope-file')
    parser.add_argument('--deadline-ms', required=True, type=int)
    parser.add_argument('--snapshot', action='store_true')
    parser.add_argument('prefix', nargs=argparse.REMAINDER, help='Inspected exec argv ending in python; follow --')
    args = parser.parse_args()
    prefix = args.prefix[1:] if args.prefix[:1] == ['--'] else args.prefix
    if not prefix:
        raise CompletionRefused('controller_refused')
    value = json.loads(private_bytes(args.binding_file or args.scope_file))
    budget = WaitBudget(expires_at_ms=args.deadline_ms)
    mode = 'binding' if args.binding_file else 'scope'
    def read():
        return snapshot(prefix, mode=mode, value=value, timeout=budget.remaining())
    if budget.remaining() <= 0:
        raise CompletionRefused('not_yet_complete')
    result = wait_job(read, binding=value, budget=budget) if args.binding_file and not args.snapshot else read()
    print(json.dumps(result))


if __name__ == '__main__':
    raise SystemExit(guarded_main(main))
