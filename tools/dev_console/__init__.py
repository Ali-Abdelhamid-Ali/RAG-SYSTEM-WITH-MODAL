"""Local development signing console for the isolated Raven API (synthetic site only).

Swagger UI in a browser cannot mint the RFC 9421 envelope every non-health API
route demands.  This console serves Swagger UI for the real API's own OpenAPI
document and signs each request it relays exactly as the Raven bridge would,
with the purpose the API's own gate (``service_route_policy``) assigns to the
path.  It also serves a read-only view of a library version's chunks.

It is a development tool for ``raven.localhost`` only: it listens on
``127.0.0.1:18090`` (or on a private Unix socket inside its container), signs
only for synthetic ``@example.invalid`` identities, and never prints a key.
See ``infrastructure/raven_isolated/DEV_CONSOLE.md``.
"""
