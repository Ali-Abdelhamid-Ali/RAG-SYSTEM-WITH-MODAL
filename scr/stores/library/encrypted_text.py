"""AES-256-GCM chunk store; one batch SQL read only after permit consumption."""

from __future__ import annotations

import hashlib
import os
import time
from dataclasses import dataclass
from typing import Callable, Mapping, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import bindparam, text

from contracts.assistant_v2.models import PromptManifest, StagePermit, TupleFilter
from contracts.assistant_v2.ports import PermitConsumer
from contracts.assistant_v2.rules import canonical_json, dependency_hash, validate_start

from .tuple_schema import RetrievalRefused, checked_scope, chunk_id, digest, tuple_tag

RETENTION_MS = 30 * 24 * 60 * 60 * 1000


@dataclass(frozen=True)
class EncryptedChunk:
    tenant: str
    chunk_id: str
    tuple_tag: str
    chunk_index: int
    chunk_digest: str
    key_id: str
    nonce: bytes
    ciphertext: bytes
    created_at_ms: int
    expires_at_ms: int

    def aad(self) -> bytes:
        return canonical_json({k: v for k, v in self.__dict__.items() if k not in {"nonce", "ciphertext"}})


class ChunkRepository(Protocol):
    def put_batch(self, rows: list[EncryptedChunk]) -> list[EncryptedChunk] | None:
        """Immutable insert; return original stored rows on retry, without renewing TTL."""
        ...

    def fetch_batch(self, *, tenant: str, chunk_ids: tuple[str, ...]) -> list[EncryptedChunk]: ...


class SQLChunkRepository:
    """Uses WP3's table, never creates tables or performs DDL.

    connection_factory returns a short-lived SQLAlchemy Connection context;
    put_batch requires an Engine.begin-like committing context.
    """

    def __init__(self, connection_factory):
        self._connect = connection_factory

    def put_batch(self, rows):
        if not rows:
            raise RetrievalRefused("empty_chunk_batch")
        statement = text("""INSERT INTO rag_encrypted_chunks
            (tenant, chunk_id, tuple_tag, chunk_index, chunk_digest, key_id, nonce, ciphertext, created_at_ms, expires_at_ms)
            VALUES (:tenant, :chunk_id, :tuple_tag, :chunk_index, :chunk_digest, :key_id, :nonce, :ciphertext, :created_at_ms, :expires_at_ms)""")
        if len({r.chunk_id for r in rows}) != len(rows) or len({r.tenant for r in rows}) != 1:
            raise RetrievalRefused("chunk_batch_invalid")
        with self._connect() as connection:
            existing = text("""SELECT tenant, chunk_id, tuple_tag, chunk_index, chunk_digest, key_id, nonce, ciphertext, created_at_ms, expires_at_ms FROM rag_encrypted_chunks
                               WHERE tenant=:tenant AND chunk_id IN :ids""").bindparams(bindparam("ids", expanding=True))
            found = {r.chunk_id: r for r in connection.execute(existing, {"tenant": rows[0].tenant, "ids": tuple(r.chunk_id for r in rows)}).mappings()}
            for row in rows:
                previous = found.get(row.chunk_id)
                if previous and (previous.tuple_tag, previous.chunk_index, previous.chunk_digest) != (row.tuple_tag, row.chunk_index, row.chunk_digest):
                    raise RetrievalRefused("immutable_chunk_conflict")
            fresh = [r.__dict__ for r in rows if r.chunk_id not in found]
            if fresh:
                # Concurrent duplicate inserts may lose the SQL uniqueness race;
                # retry the whole publisher, never overwrite a chunk or its TTL.
                connection.execute(statement, fresh)
            return [EncryptedChunk(**dict(found[row.chunk_id])) if row.chunk_id in found else row for row in rows]

    def fetch_batch(self, *, tenant, chunk_ids):
        statement = text("""SELECT tenant, chunk_id, tuple_tag, chunk_index, chunk_digest, key_id, nonce,
                            ciphertext, created_at_ms, expires_at_ms FROM rag_encrypted_chunks
                            WHERE tenant=:tenant AND chunk_id IN :chunk_ids""").bindparams(bindparam("chunk_ids", expanding=True))
        with self._connect() as connection:
            return [EncryptedChunk(**row) for row in connection.execute(statement, {"tenant": tenant, "chunk_ids": chunk_ids}).mappings()]


class EncryptedTextStore:
    def __init__(self, *, repository: ChunkRepository, keys: Mapping[str, bytes], active_key_id: str, permits: PermitConsumer, now_ms: Callable[[], int] = lambda: time.time_ns() // 1_000_000, permit_digest=dependency_hash, register=None):
        if active_key_id not in keys or any(not isinstance(k, bytes) or len(k) != 32 for k in keys.values()):
            raise RetrievalRefused("text_key_invalid")
        self._repository = repository
        self._keys = dict(keys)
        self._active_key_id = active_key_id
        self._permits = permits
        self._now = now_ms
        self._permit_digest = permit_digest
        self._register = register

    def seal_batch(self, *, resource, chunks: Mapping[int, bytes], ttl_ms=RETENTION_MS, expires_at_ms=None) -> list[EncryptedChunk]:
        """Publisher persists ciphertext before mediated indexing; no plaintext SQL."""
        if not chunks or type(ttl_ms) is not int or not 0 < ttl_ms <= RETENTION_MS:
            raise RetrievalRefused("chunk_retention_invalid")
        now = self._now()
        expiry = now + ttl_ms if expires_at_ms is None else min(now + ttl_ms, expires_at_ms)
        if type(expiry) is not int or expiry <= now:
            raise RetrievalRefused('chunk_retention_invalid')
        rows = []
        for index, plaintext in chunks.items():
            if not isinstance(plaintext, bytes) or not plaintext:
                raise RetrievalRefused("chunk_invalid")
            row = EncryptedChunk(
                resource.site, chunk_id(resource, index), tuple_tag(resource), index, hashlib.sha256(plaintext).hexdigest(), self._active_key_id, os.urandom(12), b"", now, expiry
            )
            ciphertext = AESGCM(self._keys[row.key_id]).encrypt(row.nonce, plaintext, row.aad())
            rows.append(EncryptedChunk(**{**row.__dict__, "ciphertext": ciphertext}))
        persisted = self._repository.put_batch(rows)
        if persisted is not None:
            rows = persisted
        if self._register is not None:
            self._register(resource=resource, rows=rows)
        return rows

    def read(self, *, permit: StagePermit, manifest: PromptManifest, scope: TupleFilter) -> dict[str, bytes]:
        scope = checked_scope(scope)
        if not isinstance(permit, StagePermit) or not isinstance(manifest, PromptManifest):
            raise RetrievalRefused("text_permit_required")
        try:
            permit = StagePermit.model_validate(permit.model_dump(mode="json"))
            manifest = PromptManifest.model_validate(manifest.model_dump(mode="json"))
        except ValueError:
            raise RetrievalRefused("text_permit_required") from None
        if (scope.site, scope.owner_pseudonym) != (manifest.binding.site, manifest.binding.owner_pseudonym) or permit.policy_version != manifest.pins.policy_version:
            raise RetrievalRefused("dependency_mismatch")
        dependencies = [d for d in manifest.dependencies if d.kind in {"chunk", "neighbor"}]
        if not dependencies or any(d.resource not in scope.any_of or d.version != d.resource.resource_version for d in dependencies):
            raise RetrievalRefused("dependency_mismatch")
        expected = {d.dependency_id: d for d in dependencies}
        now = self._now()
        manifest_digest = self._permit_digest(manifest)
        validate_start(permit, now_ms=now, binding=manifest.binding, stage="text-rerank", digest=manifest_digest, consumer="runner", used=False)
        # This authoritative CAS is mandatory even if the permit object validates.
        self._permits.consume(permit, binding=manifest.binding, stage="text-rerank", dependency_hash=manifest_digest, now_ms=now)
        rows = self._repository.fetch_batch(tenant=scope.site, chunk_ids=tuple(expected))
        if len(rows) != len(expected) or {r.chunk_id for r in rows} != set(expected):
            raise RetrievalRefused("chunks_unavailable")
        result = {}
        for row in rows:
            dep = expected[row.chunk_id]
            if (
                row.tenant != scope.site
                or row.tuple_tag != tuple_tag(dep.resource)
                or row.chunk_id != chunk_id(dep.resource, row.chunk_index)
                or row.chunk_digest != dep.digest
                or not row.created_at_ms <= now < row.expires_at_ms
                or not 0 < row.expires_at_ms - row.created_at_ms <= RETENTION_MS
                or row.key_id not in self._keys
                or len(row.nonce) != 12
            ):
                raise RetrievalRefused("dependency_mismatch")
            try:
                plaintext = AESGCM(self._keys[row.key_id]).decrypt(row.nonce, row.ciphertext, row.aad())
            except (InvalidTag, ValueError):
                raise RetrievalRefused("chunk_authentication_failed") from None
            if hashlib.sha256(plaintext).hexdigest() != digest(dep.digest):
                raise RetrievalRefused("chunk_digest_invalid")
            result[row.chunk_id] = plaintext
        return result
