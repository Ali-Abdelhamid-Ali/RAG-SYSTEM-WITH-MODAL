"""Build a cleanup-only LangSmith client without enabling trace export."""
from scr.stores.access.retirement_trace_service import TraceRetirementService
from scr.trace_langsmith import LangSmithSettings, _default_client, private_project_fingerprint
from scr.trace_redaction import TraceExportSettings, TraceRedactor


def create_retirement_trace_client(environ, *, ledger_root, client_factory=None):
    """Validate the original trace destination/key, independently of export state.

    The copied switch only activates the existing settings validation and key
    loading; no environment mutation, exporter, sink, or span submission occurs.
    """
    validation_env = dict(environ)
    validation_env['RAG_TRACE_EXPORT_ENABLED'] = 'true'
    trace = TraceExportSettings.from_environment(validation_env)
    settings = LangSmithSettings.from_environment(trace, environ)
    redactor = TraceRedactor.from_settings(trace)
    client = (client_factory or (lambda config: _default_client(config, synchronous=True)))(settings)
    try:
        service = TraceRetirementService(client=client, project_name=settings.project,
            project_fingerprint=private_project_fingerprint(settings), redactor=redactor, ledger_root=ledger_root)
    except BaseException:
        client.close()
        raise
    return service, client
