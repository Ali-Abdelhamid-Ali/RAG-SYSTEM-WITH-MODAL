import importlib.util
from pathlib import Path
import pytest
from scr.trace_langsmith import langsmith_trace_exporter_factory
from scr.trace_redaction import TraceConfigurationRefused


def test_langsmith_exporter_has_no_construction_path():
    with pytest.raises(TraceConfigurationRefused, match="profile_disabled"):
        langsmith_trace_exporter_factory(None)
    source = Path('scr/trace_langsmith.py').read_text()
    assert 'import langsmith' not in source and 'create_run' not in source


@pytest.mark.parametrize("variable", ["RAG_TRACE_EXPORT_ENABLED", "LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"])
def test_ambient_sdk_trace_configuration_is_refused(monkeypatch, variable):
    from scr.trace_export import refuse_trace_configuration
    monkeypatch.setenv(variable, "true")
    with pytest.raises(TraceConfigurationRefused):
        refuse_trace_configuration()
