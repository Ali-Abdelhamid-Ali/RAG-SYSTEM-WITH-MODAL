"""P15 automated API flow harness (api-flow-marker: p15-harness-v1).

Every operation the rendered OpenAPI schema publishes is exercised here, in
the journey order the schema's own ``x-tagGroups`` declares.  Models, Qdrant,
Redis and the Raven bridge are stubbed behind the ports production uses; the
database is the disposable migrated MariaDB schema.
"""
