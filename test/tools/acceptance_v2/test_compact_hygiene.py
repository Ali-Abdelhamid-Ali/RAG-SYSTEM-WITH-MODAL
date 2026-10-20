"""Live hygiene uses count/hash projections; raw logs remain operator-local."""
import json

import pytest

from scr.exchange.observations import hygiene
from test.tools.acceptance_v2 import test_harness as support
from tools.acceptance_v2.run import FIXTURE


@pytest.mark.parametrize('tamper', [None, 'canaries', 'matches', 'content'])
def test_compact_hygiene_is_bound_to_both_run_nonces_and_identities(tmp_path, monkeypatch, tamper):
    scenario = json.loads(FIXTURE.read_bytes())
    original = support.FailureReplay.send
    def send(self, spec, context):
        reply = original(self, spec, context)
        if spec == scenario['plan']['operations']['hygiene']:
            old = reply.body
            reply.body = hygiene(run_id=context['run_id'], samples={s['component']: [s['content']] for s in old['samples']},
                canaries=[context[k] for k in ('grounded_nonce','general_nonce','user_a','user_b')],
                connections=old['backend_to_frappe_connections'], error_window=old['error_log'])
            if tamper == 'canaries': reply.body['scanned_canary_digests'] = ['a' * 64] * 4
            if tamper == 'matches': reply.body['samples'][0]['forbidden_matches'] = 1
            if tamper == 'content': reply.body['samples'][0]['content'] = 'PRIVATE-CANARY'
        return reply
    monkeypatch.setattr(support.FailureReplay, 'send', send)
    report, _, _ = support.execute(scenario, tmp_path)
    assert (report['status'] == 'PASS') is (tamper is None)
    assert 'PRIVATE-CANARY' not in json.dumps(report)
