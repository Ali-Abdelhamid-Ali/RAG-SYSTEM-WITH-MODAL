"""Cleanup configuration never activates the trace exporting path."""
from scr.DB.crud.retirement_job_data import RetirementJobData
from scr.stores.library.retirement_lifecycle_data import LibraryLifecycleData
from pathlib import Path
import tempfile
from unittest.mock import Mock, patch
from scr.stores.access.retirement_trace_client import create_retirement_trace_client
from scr.trace_langsmith import LangSmithSettings, private_project_fingerprint
from scr.trace_redaction import TraceExportSettings
import pytest


def test_disabled_export_still_constructs_cleanup_only_client():
    with tempfile.TemporaryDirectory() as root:
        key = Path(root) / 'key'; key.write_bytes(b'k' * 32); key.chmod(0o600)
        env = {'RAG_TRACE_EXPORT_ENABLED': 'false', 'RAG_TRACE_PSEUDONYM_KEY_FILE': str(key),
               'LANGSMITH_API_KEY': 'synthetic-key', 'LANGSMITH_PROJECT': 'synthetic-project',
               'LANGSMITH_TRACING': 'false', 'LANGCHAIN_TRACING_V2': 'false'}
        original = dict(env); client = Mock(); factory = Mock(return_value=client)
        with patch('scr.trace_langsmith.LangSmithTraceExporter', side_effect=AssertionError('exporter created')):
            service, actual_client = create_retirement_trace_client(env, ledger_root=root, client_factory=factory)
        validated = TraceExportSettings.from_environment(dict(env, RAG_TRACE_EXPORT_ENABLED='true'))
        settings = LangSmithSettings.from_environment(validated, env)
        assert env == original and env['RAG_TRACE_EXPORT_ENABLED'] == 'false'
        assert actual_client is client and service.client is client
        assert service.fingerprint == private_project_fingerprint(settings)
        factory.assert_called_once()
        client.create_run.assert_not_called()
        client.close()
        client.close.assert_called_once()


def test_disabled_export_cleanup_runs_real_service_with_fake_sdk():
    from types import SimpleNamespace
    from uuid import uuid4
    import retirement_sql_fixture as fixture_module
    from scr.DB.models.retirement_trace import (RetirementTraceInventory, RetirementTraceProviderInventory,
        RetirementTraceReceipt, RetirementTraceScopeReceipt)
    fixture = fixture_module.SQLFinalizerFixture()
    fixture.setUp()
    try:
        for model in (RetirementTraceInventory, RetirementTraceProviderInventory,
                      RetirementTraceReceipt, RetirementTraceScopeReceipt):
            model.__table__.create(fixture.engine)
        key = Path(fixture.tmp.name) / 'key'; key.write_bytes(b'k' * 32); key.chmod(0o600)
        env = {'RAG_TRACE_EXPORT_ENABLED': 'false', 'RAG_TRACE_PSEUDONYM_KEY_FILE': str(key),
               'LANGSMITH_API_KEY': 'synthetic-key', 'LANGSMITH_PROJECT': 'synthetic-project'}
        sdk = Mock()
        sdk.read_project.return_value = SimpleNamespace(id=uuid4())
        sdk.request_with_retries.return_value = SimpleNamespace(json=lambda: {'runs': []})
        service, _ = create_retirement_trace_client(env, ledger_root=fixture.tmp.name, client_factory=lambda _: sdk)
        assert service.run(fixture.factory, reference='operation-123', barrier_token=fixture.token, job_data=RetirementJobData(), library_data=LibraryLifecycleData()) == 'trace_cleanup_completed'
        sdk.read_project.assert_called()
        sdk.create_run.assert_not_called()
        sdk.update_run.assert_not_called()
    finally:
        fixture.doCleanups()


@pytest.mark.parametrize('missing', ['LANGSMITH_API_KEY', 'RAG_TRACE_PSEUDONYM_KEY_FILE'])
def test_missing_cleanup_credentials_refuse_before_sdk_or_effects(tmp_path, missing):
    key = tmp_path / 'key'; key.write_bytes(b'k' * 32); key.chmod(0o600)
    env = {'RAG_TRACE_EXPORT_ENABLED': 'false', 'RAG_TRACE_PSEUDONYM_KEY_FILE': str(key),
           'LANGSMITH_API_KEY': 'synthetic-key', 'LANGSMITH_PROJECT': 'synthetic-project'}
    del env[missing]
    original = dict(env); client_factory = Mock()
    from scr.trace_redaction import TraceConfigurationRefused
    with pytest.raises(TraceConfigurationRefused):
        create_retirement_trace_client(env, ledger_root=str(tmp_path), client_factory=client_factory)
    client_factory.assert_not_called()
    assert env == original
