"""Transparent Redis command timing; arguments/results are never inspected."""
from __future__ import annotations

from .vocabulary import REDIS_OPERATIONS
from .client import ObservedSyncClient

__all__ = ["ObservedRedis", "ObservedSyncRedis"]


class ObservedSyncRedis(ObservedSyncClient):
    def __init__(self, client, *, timer_factory, enabled):
        super().__init__(client, timer_factory=timer_factory, enabled=enabled,
                         stage="redis_request", provider="redis", operations=REDIS_OPERATIONS,
                         operation_field="redis_operation")

    def __getattr__(self, name):
        if name == "pipeline":
            def pipeline(*args, **kwargs):
                return ObservedSyncClient(self._client.pipeline(*args, **kwargs),
                                          timer_factory=self._timer_factory, enabled=self._enabled,
                                          stage="redis_request", provider="redis", operations={"execute"},
                                          operation_field="redis_operation")
            return pipeline
        return super().__getattr__(name)


class ObservedRedis:
    def __init__(self, client, *, timer_factory, enabled):
        self._client = client
        self._timer_factory = timer_factory
        self._enabled = enabled

    def __getattr__(self, name):
        method = getattr(self._client, name)
        if name == "pubsub":
            def pubsub(*args, **kwargs):
                return ObservedRedis(method(*args, **kwargs), timer_factory=self._timer_factory, enabled=self._enabled)
            return pubsub
        if name not in REDIS_OPERATIONS:
            return method

        async def observed(*args, **kwargs):
            if not self._enabled():
                return await method(*args, **kwargs)
            with self._timer_factory("redis_request", provider="redis", redis_operation=name):
                return await method(*args, **kwargs)

        return observed
