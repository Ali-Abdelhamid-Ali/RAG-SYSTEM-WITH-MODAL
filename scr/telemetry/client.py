"""Measure fixed synchronous client methods without observing their data."""
from functools import wraps

__all__ = ["ObservedSyncClient"]


class ObservedSyncClient:
    def __init__(self, client, *, timer_factory, enabled, stage, provider, operations, operation_field):
        self._client = client
        self._timer_factory = timer_factory
        self._enabled = enabled
        self._stage = stage
        self._provider = provider
        self._operations = operations
        self._operation_field = operation_field

    def __getattr__(self, name):
        method = getattr(self._client, name)
        if name not in self._operations:
            return method

        @wraps(method)
        def observed(*args, **kwargs):
            if not self._enabled():
                return method(*args, **kwargs)
            with self._timer_factory(self._stage, provider=self._provider, **{self._operation_field: name}):
                return method(*args, **kwargs)

        return observed
