"""Ownership ports, not adapters. Services implement these without mutual imports."""
from __future__ import annotations

from typing import Protocol

from contracts.assistant_v2.models import Binding, EncryptedResult, InferenceRequest, PromptManifest, StagePermit, TupleFilter


class PermitConsumer(Protocol):
    def consume(self, permit: StagePermit, *, binding: Binding, stage: str, dependency_hash: str, now_ms: int) -> None:
        """WP3: atomic current-time check + single-use CAS; reject lost/stale state."""
        ...


class AuthorizedTextStore(Protocol):
    def read(self, *, permit: StagePermit, manifest: PromptManifest, scope: TupleFilter) -> dict[str, bytes]:
        """WP4: consume pre-text permit before decrypting; exact dependency IDs only."""
        ...


class GenerationGateway(Protocol):
    def generate(self, request: InferenceRequest) -> EncryptedResult:
        """WP5: verify manifest, admission, pins and consume permit at actual start.

        Encrypt output immediately via the result sealer; return no plaintext to
        the durable outbox. No tools, prompt logs, streaming or provider fallback.
        """
        ...


class ResultSealer(Protocol):
    def seal(self, *, result_id: str, manifest: PromptManifest, plaintext: bytes, now_ms: int, provenance=None) -> EncryptedResult:
        """WP3/WP5: isolated per-site Vault key; fresh AES-GCM nonce; AAD binding."""
        ...
