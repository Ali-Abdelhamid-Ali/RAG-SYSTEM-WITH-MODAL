"""Pure deterministic identities and stage hashes shared by SQL and runner."""
from __future__ import annotations

from uuid import UUID, uuid5

from contracts.assistant_v2.models import Binding, PromptDependency, Stage
from contracts.assistant_v2.rules import canonical_json, sha256

NAMESPACE = UUID("6e0b4d40-0dfd-5a56-9760-1df29b4e380b")


def stable_id(kind: str, *parts) -> str:
    return str(uuid5(NAMESPACE, canonical_json(["assistant-v2", kind, *parts]).decode()))


def stage_hash(binding: Binding, stage: Stage, policy_version: str, dependencies: list[PromptDependency]) -> str:
    return sha256(canonical_json({"binding": binding.model_dump(mode="json"), "stage": stage,
                                  "policy_version": policy_version,
                                  "dependencies": [d.model_dump(mode="json") for d in sorted(dependencies, key=lambda d: d.dependency_id)]}))


