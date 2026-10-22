"""Exercise the real invocation builder against Frappe's eval-based CLI contract."""
import ast
import json
import sys

import pytest

from scr.gpu_modal.gateway.acceptance import AdapterRefused
from tools.acceptance_v2.deploy.controllers import Bench
from tools.acceptance_v2.deploy.runtime import DeleteBench


@pytest.mark.parametrize('adapter,method', [
    *[(Bench, method) for method in sorted(Bench.METHODS)],
    *[(DeleteBench, method) for method in sorted(DeleteBench.METHODS)],
])
def test_bench_literal_round_trip_through_frappe_eval(tmp_path, adapter, method):
    fake_bench = tmp_path / 'fake bench.py'
    fake_bench.write_text(
        'import ast, json, sys\n'
        'assert sys.argv[1:4] == ["--site", "university.test", "execute"]\n'
        'assert sys.argv[5] == "--kwargs" and len(sys.argv) == 7\n'
        # Deliberately match Frappe's eval, including its builtins.
        'kwargs = eval(sys.argv[6])\n'
        'assert kwargs == ast.literal_eval(sys.argv[6])\n'
        'print(json.dumps({"argv": sys.argv[1:], "kwargs": kwargs}))\n',
        encoding='utf-8',
    )
    marker = tmp_path / 'injection-executed'
    injection = f'\"); __import__("pathlib").Path({str(marker)!r}).touch(); #'
    payload = {
        'run_id': 'synthetic-run',
        'writer_receipt': {
            'verified': True, 'pending': False, 'answer_id': None,
            'resources': [{'drained': True, 'count': 0, 'ratio': 1.25}],
            'label': 'إيصال حذف "مكتمل" و\'موثق\'\n\\path\t',
            'injection': injection,
            'shell': f'$(touch "{marker}") `touch "{marker}"` ; & | < >',
        },
    }
    prefix = [sys.executable, str(fake_bench), '--site', 'university.test']
    result = adapter(prefix, kwargs_format='python-literal-v1').call(method, **payload)
    assert result['kwargs'] == payload
    assert result['argv'][:5] == [
        '--site', 'university.test', 'execute',
        'raven_chat_bridge.commissioning.' + method, '--kwargs',
    ]
    assert ast.literal_eval(result['argv'][5]) == payload
    assert not marker.exists()


class InjectedRepr:
    called = False

    def __repr__(self):
        self.called = True
        return '__import__("sys").exit(99)'


class StringSubclass(str):
    def __repr__(self):
        raise AssertionError('untrusted repr executed')


class SpoofedType(type):
    def __eq__(cls, other):
        return True


class SpoofedRepr(InjectedRepr, metaclass=SpoofedType):
    pass


@pytest.mark.parametrize('invalid', [
    InjectedRepr(), SpoofedRepr(), StringSubclass('text'), {1: 'non-string key'},
    (True, None), {1, 2}, b'bytes', float('nan'), float('inf'), float('-inf'),
    {'nested': [InjectedRepr()]}, {StringSubclass('key'): True},
])
@pytest.mark.parametrize('adapter', [Bench, DeleteBench])
def test_non_plain_payload_is_refused_before_invocation(adapter, invalid):
    calls = []
    bench = adapter(['bench'], kwargs_format='python-literal-v1', invoke=lambda argv: calls.append(argv) or b'{}')
    with pytest.raises(AdapterRefused, match='^acceptance_adapter_refused$'):
        bench.call('bind_resource', receipt=invalid)
    assert calls == []
    if type(invalid) is InjectedRepr:
        assert invalid.called is False


@pytest.mark.parametrize('adapter', [Bench, DeleteBench])
def test_cyclic_payload_and_method_injection_are_refused(adapter):
    calls = []
    bench = adapter(['bench'], kwargs_format='python-literal-v1', invoke=lambda argv: calls.append(argv) or json.dumps({}).encode())
    cyclic = []
    cyclic.append(cyclic)
    with pytest.raises(AdapterRefused):
        bench.call('bind_resource', receipt=cyclic)
    with pytest.raises(AdapterRefused):
        bench.call('purge_delete_vaults; __import__("sys").exit(99)')
    assert calls == []
