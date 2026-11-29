"""Closed operational vocabularies; never derived from request text."""

SQL_TABLES = frozenset(('rag_browser_auth_access', 'rag_browser_auth_families', 'rag_browser_auth_gate', 'rag_browser_auth_identities', 'rag_browser_auth_refresh', 'rag_browser_auth_transactions', 'rag_chat_jobs', 'rag_library_jobs', 'rag_library_nodes', 'rag_library_resource_key_aliases', 'rag_library_resources', 'rag_library_search_leases', 'rag_library_versions', 'rag_student_feedback_events', 'rag_student_feedback_gate'))
SQL_OPERATIONS = frozenset({"select", "insert", "update", "delete", "ddl", "other"})
SQL_QUERY_NAMES = SQL_OPERATIONS | frozenset(f"{op}_{table}" for op in SQL_OPERATIONS for table in SQL_TABLES)
JOB_KINDS = frozenset({"answer", "summary", "title", "index", "reindex", "cleanup", "lms_sync"})
JOB_STATES = frozenset({"none", "pending", "processing", "generating", "answered", "delivering", "delivered", "failed", "uncertain", "cancelled", "unknown"})
FAILURE_KINDS = frozenset({"none", "unknown", "timeout", "transport", "cancelled", "gateway_admission", "source_denied", "incomplete_provider_output", "invalid_provider_response"})
REDIS_OPERATIONS = frozenset({"get", "set", "eval", "publish", "xrange", "xread", "delete", "ping", "subscribe", "psubscribe", "get_message", "exists", "execute"})
QDRANT_OPERATIONS = frozenset({"create_collection", "create_payload_index", "delete", "get_collection", "get_collections", "query_batch_points", "query_points", "retrieve", "scroll", "upsert"})
