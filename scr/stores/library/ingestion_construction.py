"""Lightweight public entry point for deferred library graph construction.

Importing this module does not load document frameworks or semantic pipelines.
Both the worker and deployment gate construct through this library-owned port.
"""
class SemanticConfigurationMismatch(ValueError):
    pass


def build_configured_library_ingestion_graph(*, hybrid_embedder, embedding_timeout_seconds=60,
                                             settings_values=None, expected_settings=None, checkpoint_settings=None):
    from .semantic_ingestion import LibrarySemanticIngestionSettings, build_library_ingestion_graph
    settings = (LibrarySemanticIngestionSettings.from_environment() if settings_values is None
                else LibrarySemanticIngestionSettings(**settings_values))
    # Expected values may be raw env strings; compare them in their typed form.
    if expected_settings is not None and any(
        getattr(settings, key) != LibrarySemanticIngestionSettings.coerce(key, value)
        for key, value in expected_settings.items()
    ):
        raise SemanticConfigurationMismatch("semantic_policy")
    return build_library_ingestion_graph(
        hybrid_embedder=hybrid_embedder, embedding_timeout_seconds=embedding_timeout_seconds,
        settings=settings, checkpoint_settings=checkpoint_settings,
    )
