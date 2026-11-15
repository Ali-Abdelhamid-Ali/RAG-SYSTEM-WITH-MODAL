"""Private trace attempts survive failures without persisting student content."""
import json
import os
from uuid import uuid4
import pytest
from scr.trace_attempt_ledger import TraceAttemptLedger
from scr.trace_langsmith import LangSmithSettings, LangSmithTraceExporter
from test.scr import test_trace_export as fixtures


def test_attempt_is_fsynced_unknown_then_accepted_and_scoped(tmp_path):
    ledger = TraceAttemptLedger(str(tmp_path))
    attempt = ledger.begin(site='site', owner='student@example.invalid', epoch='a'*64, project_fingerprint='a'*64,
                           root_id=uuid4(), job_id=uuid4(), kind='answer')
    row = ledger.list_subject(site='site', owner='student@example.invalid', epoch='a'*64)[0]
    assert row['state'] == 'unknown'
    assert ledger.list_subject(site='site', owner='other@example.invalid', epoch='a'*64) == ()
    assert ledger.list_subject(site='site', owner='student@example.invalid', epoch='b'*64) == ()
    data = next((tmp_path/'.retirement-trace-attempts').glob('*.json')).read_text()
    assert 'student@example.invalid' not in data
    ledger.accepted(attempt)
    assert ledger.list_subject(site='site', owner='student@example.invalid', epoch='a'*64)[0]['state'] == 'accepted'
    assert os.stat(next((tmp_path/'.retirement-trace-attempts').glob('*.json'))).st_mode & 0o777 == 0o600


def test_private_sync_timeout_leaves_unknown_and_success_keeps_accepted(tmp_path, monkeypatch):
    class Client:
        _pyo3_client = tracing_queue = compressed_traces = _process_buffered_run_ops = otel_exporter = None
        def __init__(self): self.fail = True
        def create_run(self, **kwargs):
            if self.fail: raise TimeoutError('unknown remote outcome')
    client = Client()
    monkeypatch.setattr('scr.trace_langsmith._default_client', lambda *args, **kwargs: client)
    exporter = LangSmithTraceExporter(LangSmithSettings(endpoint='https://example.invalid', api_key='synthetic'),
                                      client_factory=lambda settings: object())
    item = fixtures.record(); trace = fixtures.redactor().redact_trace(fixtures.build_job_trace(item))
    ledger = TraceAttemptLedger(str(tmp_path))
    args = dict(ledger=ledger, site=item.site, owner=item.owner_user_id, epoch='a'*64, job_id=item.job_id, kind='answer')
    with pytest.raises(TimeoutError): exporter.export_private(trace, **args)
    client.fail = False; exporter.export_private(trace, **args)
    assert {row['state'] for row in ledger.list_subject(site=item.site, owner=item.owner_user_id, epoch='a'*64)} == {'unknown', 'accepted'}


def test_buffered_client_refused_before_attempt_or_write(tmp_path, monkeypatch):
    class Client:
        _pyo3_client = compressed_traces = _process_buffered_run_ops = otel_exporter = None
        tracing_queue = object()
        def create_run(self, **kwargs): pytest.fail('must not write')
    monkeypatch.setattr('scr.trace_langsmith._default_client', lambda *args, **kwargs: Client())
    exporter = LangSmithTraceExporter(LangSmithSettings(endpoint='https://example.invalid', api_key='synthetic'),
                                      client_factory=lambda settings: object())
    item = fixtures.record(); trace = fixtures.redactor().redact_trace(fixtures.build_job_trace(item))
    ledger = TraceAttemptLedger(str(tmp_path))
    with pytest.raises(RuntimeError):
        exporter.export_private(trace, ledger=ledger, site=item.site, owner=item.owner_user_id, epoch='a'*64, job_id=item.job_id, kind='answer')
    assert ledger.list_subject(site=item.site, owner=item.owner_user_id, epoch='a'*64) == ()


def test_unknown_blocks_and_accepted_does_not_hide_other_attempts(tmp_path):
    ledger = TraceAttemptLedger(str(tmp_path))
    args = dict(site='site', owner='student@example.invalid', epoch='a'*64, project_fingerprint='a'*64,
                root_id=uuid4(), job_id=uuid4(), kind='answer')
    first = ledger.begin(**args); second = ledger.begin(**args)
    ledger.accepted(first)
    with pytest.raises(ValueError): ledger.require_no_unknown(site=args['site'], owner=args['owner'], epoch=args['epoch'])
    ledger.accepted(second)
    ledger.require_no_unknown(site=args['site'], owner=args['owner'], epoch=args['epoch'])
