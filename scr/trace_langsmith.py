"""A0 refuses every LangSmith exporter, independent of endpoint or redaction."""
from scr.trace_redaction import TraceConfigurationRefused


def langsmith_trace_exporter_factory(*_args, **_kwargs):
    raise TraceConfigurationRefused("profile_disabled")
