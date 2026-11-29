"""Redis-only ephemeral fan-out for durable Raven job state.

The Redis stream is deliberately a preview transport. It is never used to
decide whether an answer exists, whether a callback was delivered, or whether
generation may be retried.
"""

from __future__ import annotations

import json
from typing import Protocol
from uuid import UUID, uuid4

from .contracts import MAX_STREAM_TEXT_BYTES, RavenStreamEvent, RavenStreamSettings
from scr.telemetry.redis import ObservedRedis
from scr.telemetry.otel import get_provider
from scr.operational_metrics import metrics_active
from scr.observability import SafeStageTimer


class RavenStreamEventStore(Protocol):
    async def publish(self, event: RavenStreamEvent) -> RavenStreamEvent: ...
    async def snapshot(self, *, job_id: UUID, site: str) -> RavenStreamEvent | None: ...
    async def events_after(self, *, job_id: UUID, site: str, after: int, after_epoch: str | None) -> tuple[bool, list[RavenStreamEvent]]: ...
    async def close(self) -> None: ...


class RedisRavenStreamEventStore:
    """A bounded, atomic Redis Stream and cumulative recovery snapshot."""

    # Sequence allocation, stream append, cumulative delta snapshot, and TTL
    # renewal share one Redis Lua execution. A process crash cannot reorder a
    # published sequence or leave a later stream record with an older snapshot.
    _PUBLISH_SCRIPT = """
local previous = redis.call('GET', KEYS[3])
if previous then
  local prior = cjson.decode(previous)
  local terminal = prior['state'] == 'delivered' or prior['state'] == 'committed' or prior['state'] == 'failed' or prior['state'] == 'stale' or prior['state'] == 'uncertain'
  if terminal then return previous end
end

local epoch = redis.call('GET', KEYS[4]) or ARGV[4]
local event = cjson.decode(ARGV[1])
local seq = tonumber(redis.call('GET', KEYS[1]) or '0') + 1
event['seq'] = seq
event['epoch'] = epoch

local text = nil
if previous then
  local prior = cjson.decode(previous)
  text = prior['text']
end
if event['type'] == 'delta' then
  text = (text or '') .. (event['text'] or '')
elseif event['type'] == 'generation_finished' then
  text = event['text'] or text
elseif event['type'] == 'started' then
  text = nil
end
if text and string.len(text) > tonumber(ARGV[6]) then
  return redis.error_reply('raven cumulative stream text exceeds limit')
end

-- Lua tables are references: `local snapshot = event` would alias the one
-- table, so the snapshot rewrite below would retype every stream record as
-- 'snapshot' and replace a delta's own fragment with the cumulative text.
-- Copy it, so the XADD record keeps the event's own type and text.
local snapshot = {}
for key, value in pairs(event) do snapshot[key] = value end
local state = event['state'] or event['type']
snapshot['type'] = 'snapshot'
snapshot['state'] = state
if text then snapshot['text'] = text else snapshot['text'] = nil end
local snapshot_encoded = cjson.encode(snapshot)
if string.len(snapshot_encoded) > tonumber(ARGV[5]) then
  return redis.error_reply('raven cumulative stream snapshot exceeds frame limit')
end

if not redis.call('GET', KEYS[4]) then
  redis.call('SET', KEYS[4], epoch, 'EX', ARGV[3])
end
redis.call('SET', KEYS[1], seq, 'EX', ARGV[3])
local encoded = cjson.encode(event)
redis.call('XADD', KEYS[2], 'MAXLEN', ARGV[2], tostring(seq) .. '-0', 'event', encoded)
redis.call('SET', KEYS[3], snapshot_encoded, 'EX', ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
redis.call('EXPIRE', KEYS[4], ARGV[3])
return encoded
"""

    def __init__(self, settings: RavenStreamSettings) -> None:
        try:
            import redis.asyncio as redis
        except ImportError as error:
            raise RuntimeError("redis package is required when Raven streaming is enabled") from error
        self._settings = settings
        self._client = ObservedRedis(redis.from_url(
            settings.redis_url,
            decode_responses=True,
            socket_connect_timeout=3,
            socket_timeout=3,
        ), timer_factory=SafeStageTimer.begin, enabled=lambda: metrics_active() or get_provider() is not None)

    def _prefix(self, job_id: UUID) -> str:
        return f"raven:stream:v1:{self._settings.site}:{job_id}"

    def _stream_key(self, job_id: UUID) -> str:
        return f"{self._prefix(job_id)}:events"

    def _snapshot_key(self, job_id: UUID) -> str:
        return f"{self._prefix(job_id)}:snapshot"

    def _sequence_key(self, job_id: UUID) -> str:
        return f"{self._prefix(job_id)}:sequence"

    def _epoch_key(self, job_id: UUID) -> str:
        return f"{self._prefix(job_id)}:epoch"

    async def publish(self, event: RavenStreamEvent) -> RavenStreamEvent:
        if event.site != self._settings.site:
            raise ValueError("stream event site does not match configured site")
        raw = json.dumps(event.model_dump(mode="json", exclude_none=True), separators=(",", ":"), ensure_ascii=False)
        # Each event must fit the public WebSocket frame. Lua separately
        # verifies the cumulative snapshot before it commits a sequence.
        if len(raw.encode("utf-8")) > self._settings.max_frame_bytes:
            raise ValueError("stream event exceeds frame limit")
        encoded = await self._client.eval(
            self._PUBLISH_SCRIPT,
            4,
            self._sequence_key(event.job_id),
            self._stream_key(event.job_id),
            self._snapshot_key(event.job_id),
            self._epoch_key(event.job_id),
            raw,
            self._settings.stream_maxlen,
            self._settings.snapshot_ttl_seconds,
            uuid4().hex,
            self._settings.max_frame_bytes,
            MAX_STREAM_TEXT_BYTES,
        )
        return RavenStreamEvent.model_validate_json(encoded)

    async def snapshot(self, *, job_id: UUID, site: str) -> RavenStreamEvent | None:
        if site != self._settings.site:
            return None
        raw = await self._client.get(self._snapshot_key(job_id))
        return RavenStreamEvent.model_validate_json(raw) if raw is not None else None

    async def events_after(self, *, job_id: UUID, site: str, after: int, after_epoch: str | None) -> tuple[bool, list[RavenStreamEvent]]:
        """Read a bounded tail by sequence and signal when trim made it incomplete."""
        if site != self._settings.site:
            return False, []
        key = self._stream_key(job_id)
        first = await self._client.xrange(key, min="-", max="+", count=1)
        if not first:
            return False, []
        first_sequence = int(str(first[0][0]).split("-", 1)[0])
        current_epoch = RavenStreamEvent.model_validate_json(first[0][1]["event"]).epoch
        gap = (after_epoch is not None and after_epoch != current_epoch) or after < first_sequence - 1
        rows = await self._client.xrange(
            key,
            min=f"({after}-0",
            max="+",
            count=self._settings.stream_maxlen,
        )
        events = [
            RavenStreamEvent.model_validate_json(fields["event"])
            for _, fields in rows
            if isinstance(fields.get("event"), str)
        ]
        return gap, events

    async def close(self) -> None:
        await self._client.aclose()

    async def ping(self) -> None:
        await self._client.ping()


class RavenStreamPublisher:
    """Non-durable preview publisher; callers must catch transport failures."""

    def __init__(self, store: RavenStreamEventStore | None) -> None:
        self._store = store

    @property
    def enabled(self) -> bool:
        return self._store is not None

    async def publish(self, event: RavenStreamEvent) -> RavenStreamEvent | None:
        return await self._store.publish(event) if self._store is not None else None
