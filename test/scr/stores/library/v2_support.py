"""Local fakes for v2 contracts; no sockets, production secrets or native data."""

import hashlib
import os
import warnings

from qdrant_client import QdrantClient

from contracts.assistant_v2.models import AcademicTuple, Binding, PromptManifest, StagePermit, TupleFilter
from contracts.assistant_v2.rules import validate_start
from scr.stores.library.encrypted_text import EncryptedTextStore
from scr.stores.library.qdrant_boundary import IndexPoint, QdrantBoundary
from scr.stores.library.tuple_schema import EmbeddingSchema, RetrievalRefused, chunk_id, chunk_payload, tuple_tag

SCHEMA = EmbeddingSchema("a" * 64, "b" * 64)
VECTOR = (0.1,) * 1024
NOW = 10000


def resource(**changes):
    return AcademicTuple(
        **{
            "site": "test.invalid",
            "resource_id": "resource-one",
            "resource_version": 1,
            "course_id": "course-one",
            "lesson_id": "lesson-one",
            "placement_id": "placement-one",
            "semester_id": "semester-one",
            **changes,
        }
    )


def scope(*resources, owner="owner-test", site="test.invalid"):
    return TupleFilter(site=site, owner_pseudonym=owner, any_of=list(resources) or [resource()])


def binding(**changes):
    return Binding(**{"site": "test.invalid", "owner_pseudonym": "owner-test", "channel_id": "channel-test", "source_id": "source-test", "source_revision": 1, "job_id": "job-test", **changes})


def permit(*, stage="text-rerank", hash="c" * 64, bound=None, identifier="permit-test", now=NOW):
    return StagePermit(
        contract="assistant-v2",
        permit_id=identifier,
        checkpoint_id="checkpoint-test",
        binding=bound or binding(),
        stage=stage,
        dependency_hash=hash,
        policy_version="policy-test",
        issued_at_ms=now,
        start_before_ms=now + 1000,
        consumer="gateway" if stage == "generation" else "runner",
    )


def manifest(*dependencies, bound=None):
    question = hashlib.sha256(b"query").hexdigest()
    return PromptManifest(
        contract="assistant-v2",
        binding=bound or binding(),
        dependencies=[{"dependency_id": "question-test", "kind": "question", "digest": question, "version": 1}, *dependencies],
        pins={
            "model_digest": "d" * 64,
            "tokenizer_digest": "e" * 64,
            "image_digest": "f" * 64,
            "template_version": "template-test",
            "template_digest": "1" * 64,
            "policy_version": "policy-test",
            "policy_digest": "2" * 64,
            "embedding_digest": SCHEMA.model_digest,
            "reranker_digest": "3" * 64,
        },
        deployment={
            "workspace_id": "workspace-test",
            "app_id": "app-test",
            "deployment_id": "deployment-test",
            "compute_region": "region-test",
            "routing_region": "region-test",
            "data_class": "test",
            "approval_version": "approval-test",
        },
        assembled_prompt_digest="4" * 64,
    )


class Permits:
    """Authoritative issued set, separate from the caller-presented object."""

    def __init__(self):
        self.issued = {}
        self.used = set()
        self.calls = []

    def issue(self, value):
        self.issued[value.permit_id] = value
        return value

    def consume(self, value, **kwargs):
        if self.issued.get(value.permit_id) != value:
            raise RetrievalRefused("permit_unissued")
        validate_start(value, binding=kwargs["binding"], stage=kwargs["stage"], digest=kwargs["dependency_hash"], now_ms=kwargs["now_ms"], consumer="runner", used=value.permit_id in self.used)
        self.used.add(value.permit_id)
        self.calls.append(value.permit_id)


class Chunks:
    def __init__(self):
        self.rows = {}
        self.reads = []
        self.writes = []

    def put_batch(self, rows):
        self.writes.append(rows)
        for row in rows:
            previous = self.rows.get((row.tenant, row.chunk_id))
            if previous and (previous.chunk_digest, previous.tuple_tag) != (row.chunk_digest, row.tuple_tag):
                raise RetrievalRefused("immutable_chunk_conflict")
            self.rows.setdefault((row.tenant, row.chunk_id), row)

    def fetch_batch(self, *, tenant, chunk_ids):
        self.reads.append((tenant, chunk_ids))
        return [self.rows[(tenant, key)] for key in chunk_ids if (tenant, key) in self.rows]


def text_store(*, chunks=None, permits=None, clock=None, keys=None):
    return EncryptedTextStore(repository=chunks or Chunks(), keys=keys or {"key-test": os.urandom(32)}, active_key_id="key-test", permits=permits or Permits(), now_ms=clock or (lambda: NOW))


def point(res=None, index=0, raw=b"chunk"):
    res = res or resource()
    return IndexPoint(chunk_id(res, index), chunk_payload(res, chunk_index=index, chunk_digest=hashlib.sha256(raw).hexdigest()), VECTOR, (3,), (0.5,))


def index():
    client = QdrantClient(":memory:")

    class MemoryBoundary(QdrantBoundary):
        # Qdrant local mode does not implement payload indexes. Remote schema
        # readiness is tested separately using explicit server metadata.
        def _validate_indexes(self, _info):
            return None

    boundary = MemoryBoundary(client=client, schema=SCHEMA, writable=True)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        boundary.provision()
        boundary.provision(hybrid=True)
    return boundary, client


class Ledger:
    """Models persistent slots/tombstones; share across writer instances."""

    def __init__(self):
        self.slots = {}
        self.tombstones = set()
        self.events = []
        self.generation = 1
        self.counter = 0
        self.on_check = None

    def begin_write(self, *, scope, generation):
        self.events.append("begin")
        if generation != self.generation or any(tuple_tag(r) in self.tombstones for r in scope.any_of):
            raise RetrievalRefused("tombstoned")
        self.counter += 1
        token = str(self.counter)
        self.slots[token] = (scope, "inflight")
        return token

    def check_write(self, token):
        self.events.append("check")
        if self.on_check:
            self.on_check(self, token)
        if any(tuple_tag(r) in self.tombstones for r in self.slots[token][0].any_of):
            raise RetrievalRefused("tombstoned")

    def end_write(self, token, *, uncertain):
        self.events.append("end-unknown" if uncertain else "end")
        if uncertain:
            self.slots[token] = (self.slots[token][0], "unknown")
        else:
            del self.slots[token]

    def pause(self, *, scope, generation):
        self.events.append("pause")
        self.tombstones.update(tuple_tag(r) for r in scope.any_of)
        return "fence-test"

    def drained(self, fence):
        self.events.append("drain")
        return not self.slots

    def check_fence(self, fence):
        self.events.append("fence")

    def mark_purged(self, fence):
        self.events.append("purged")

    def resume(self, fence):
        self.events.append("resume")


class Derivatives:
    def __init__(self):
        self.calls = []

    def purge(self, *, scope):
        self.calls.append(scope)
