"""Bounded durable catalog/part push. Extraction belongs to WP4's worker."""
from __future__ import annotations

import hashlib
import os
from datetime import timedelta
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select

from contracts.assistant_v2.models import FILE_PART_BYTES, CatalogVersion, ErrorCode, FilePartReceipt
from contracts.assistant_v2.rules import ContractRefusal, canonical_json, sha256
from scr.DB.crud.jobs import at, db_now, lock_record, millis
from scr.DB.models.assistant_v2 import DerivativeText, TombstoneRow, TupleCatalogRow
from scr.DB.models.rag_library import RagLibraryJob
from scr.shared.assistant_v2 import stable_id
from scr.stores.library.tuple_schema import tuple_tag


def part_key(part):
    return sha256(canonical_json(["assistant-v2", part.site, "library-admin", "part", part.upload_id,
                                 part.part_no, part.catalog_version, part.generation]))


class LibraryPush:
    def __init__(self, session_factory, key_lookup=None):
        self.sessions = session_factory
        self.key_lookup = key_lookup

    def plaintext(self, row):
        if self.key_lookup is None:
            raise ContractRefusal(ErrorCode.UNAVAILABLE)
        _, key = self.key_lookup(row.v2_site, row.v2_key_id)
        return AESGCM(key).decrypt(row.v2_nonce, row.v2_bytes, row.job_key.encode())

    @staticmethod
    def _catalog(session, site, upload_id):
        row = session.scalar(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-catalog",
            RagLibraryJob.v2_site == site, RagLibraryJob.v2_upload_id == upload_id).with_for_update())
        if row is None:
            raise ContractRefusal(ErrorCode.CATALOG_STALE)
        if row.v2_expires_at <= db_now(session):
            raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
        catalog = CatalogVersion.model_validate(row.v2_catalog_json)
        tombstone = session.get(TombstoneRow, (site, catalog.resource.resource_id))
        if tombstone is not None and tombstone.generation >= catalog.generation:
            raise ContractRefusal(ErrorCode.TOMBSTONED)
        if row.v2_expires_at <= db_now(session):
            raise ContractRefusal(ErrorCode.DEADLINE_EXCEEDED)
        return row, catalog

    def event(self, session, *, site, event):
        now = db_now(session)
        if event.type == "catalog":
            c = event.catalog
            tombstone = session.get(TombstoneRow, (site, c.resource.resource_id))
            if tombstone and (c.generation <= tombstone.generation or c.catalog_version <= tombstone.catalog_version):
                raise ContractRefusal(ErrorCode.TOMBSTONED)
            rows = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-catalog", RagLibraryJob.v2_site == site).with_for_update()).all()
            for row in rows:
                previous = CatalogVersion.model_validate(row.v2_catalog_json)
                if row.v2_upload_id == c.upload_id:
                    raise ContractRefusal(ErrorCode.IDEMPOTENCY_CONFLICT)
                if row.v2_resource_id == c.resource.resource_id and (c.catalog_version <= previous.catalog_version or c.generation < previous.generation or c.resource.resource_version < previous.resource.resource_version):
                    raise ContractRefusal(ErrorCode.CATALOG_STALE)
                if row.state == "staging" and row.v2_expires_at > now:
                    raise ContractRefusal(ErrorCode.BUDGET_EXCEEDED)
            tag = tuple_tag(c.resource)
            binding = session.get(TupleCatalogRow, (site, tag), with_for_update=True)
            if binding is not None:
                if binding.resource_json != c.resource.model_dump(mode="json") or binding.generation >= c.generation or binding.state != "active":
                    raise ContractRefusal(ErrorCode.CATALOG_STALE)
                binding.generation, binding.catalog_version = c.generation, c.catalog_version
            else:
                session.add(TupleCatalogRow(site=site, tuple_tag=tag, resource_json=c.resource.model_dump(mode="json"),
                    generation=c.generation, catalog_version=c.catalog_version, state="active"))
            key = sha256(canonical_json([site, "catalog", c.upload_id]))
            session.add(RagLibraryJob(id=UUID(stable_id("catalog", site, c.upload_id)), job_key=key,
                kind="v2-catalog", state="staging", v2_site=site, v2_upload_id=c.upload_id,
                v2_resource_id=c.resource.resource_id, v2_catalog_json=c.model_dump(mode="json"),
                v2_catalog_version=c.catalog_version, v2_generation=c.generation, v2_expires_at=now + timedelta(days=30)))
        elif event.type == "tombstone":
            t = event.tombstone
            row = session.get(TombstoneRow, (site, t.resource_id), with_for_update=True)
            if row is not None and (t.generation <= row.generation or t.catalog_version < row.catalog_version):
                raise ContractRefusal(ErrorCode.CATALOG_STALE)
            # Fence both staged and indexed derivatives before acknowledging.
            for catalog in session.scalars(select(TupleCatalogRow).where(TupleCatalogRow.site == site).with_for_update()):
                if catalog.resource_json.get("resource_id") == t.resource_id:
                    catalog.state = "deleting"
                    catalog.generation = max(catalog.generation, t.generation)
            for job in session.scalars(select(RagLibraryJob).where(RagLibraryJob.v2_site == site, RagLibraryJob.v2_resource_id == t.resource_id).with_for_update()):
                if job.v2_generation >= t.generation:
                    raise ContractRefusal(ErrorCode.CATALOG_STALE)
                job.state = "cancelled"
                job.lease_fence += 1
            for text in session.scalars(select(DerivativeText).where(DerivativeText.site == site).with_for_update()):
                if text.resource_json.get("resource_id") == t.resource_id:
                    text.state = "deleting"
            if row is None:
                row = TombstoneRow(site=site, resource_id=t.resource_id)
                session.add(row)
            row.resource_version, row.catalog_version, row.generation = t.resource_version, t.catalog_version, t.generation
            row.state, row.reason, row.occurred_at = "deleting", t.reason, at(t.occurred_at_ms)
            row.journal_digest = sha256(canonical_json(t.model_dump(mode="json")))
        else:
            u = event.upload
            row, catalog = LibraryPush._catalog(session, site, u.upload_id)
            if (u.catalog_id, u.catalog_version, u.generation, u.source_digest) != (
                catalog.catalog_id, catalog.catalog_version, catalog.generation, catalog.source_digest
            ):
                raise ContractRefusal(ErrorCode.CATALOG_STALE)
            parts = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-part",
                RagLibraryJob.v2_site == site, RagLibraryJob.v2_upload_id == u.upload_id).order_by(RagLibraryJob.v2_part_no)).all()
            if [p.v2_part_no for p in parts] != list(range(catalog.part_count)):
                raise ContractRefusal(ErrorCode.UPLOAD_INCOMPLETE)
            digest = hashlib.sha256()
            for part in parts:
                if (part.v2_catalog_version, part.v2_generation) != (u.catalog_version, u.generation):
                    raise ContractRefusal(ErrorCode.CATALOG_STALE)
                content = self.plaintext(part)
                if sha256(content) != part.v2_digest:
                    raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
                digest.update(content)
            if sum(len(p.v2_bytes) - 16 for p in parts) != catalog.byte_length or digest.hexdigest() != catalog.source_digest:
                raise ContractRefusal(ErrorCode.DEPENDENCY_MISMATCH)
            # Durable ready-for-index intent; never claim index-ready here.
            row.state = "pending"

    def part(self, part, body):
        if len(body) != part.byte_length or sha256(body) != part.digest:
            raise ContractRefusal(ErrorCode.PART_CONFLICT)
        with self.sessions.begin() as session:
            site = lock_record(session, kind="site", identity="admission", site=part.site)
            row, catalog = self._catalog(session, part.site, part.upload_id)
            if (part.catalog_version, part.generation) != (catalog.catalog_version, catalog.generation) or part.part_no >= catalog.part_count:
                raise ContractRefusal(ErrorCode.CATALOG_STALE)
            expected = min(FILE_PART_BYTES, catalog.byte_length - part.part_no * FILE_PART_BYTES)
            if part.byte_length != expected:
                raise ContractRefusal(ErrorCode.PART_CONFLICT)
            key = part_key(part)
            prior = session.scalar(select(RagLibraryJob).where(RagLibraryJob.job_key == key).with_for_update())
            if prior is not None:
                if prior.v2_digest != part.digest or len(prior.v2_bytes) - 16 != part.byte_length:
                    raise ContractRefusal(ErrorCode.PART_CONFLICT)
                outcome = "duplicate"
            else:
                if row.state != "staging":
                    raise ContractRefusal(ErrorCode.CATALOG_STALE)
                limits = dict(site.envelope_json or {})
                now = millis(db_now(session))
                window = [e for e in limits.get("file_bytes", []) if e[0] > now - 1000]
                if sum(e[1] for e in window) + len(body) > 2 * FILE_PART_BYTES:
                    raise ContractRefusal(ErrorCode.BUDGET_EXCEEDED)
                site.envelope_json = {**limits, "file_bytes": [*window, [now, len(body)]]}
                if self.key_lookup is None:
                    raise ContractRefusal(ErrorCode.UNAVAILABLE)
                key_id, secret = self.key_lookup(part.site)
                nonce = os.urandom(12)
                sealed = AESGCM(secret).encrypt(nonce, body, key.encode())
                session.add(RagLibraryJob(id=UUID(stable_id("part", key)), job_key=key, kind="v2-part", state="staged",
                    v2_site=part.site, v2_upload_id=part.upload_id, v2_resource_id=catalog.resource.resource_id,
                    v2_part_no=part.part_no, v2_catalog_version=part.catalog_version, v2_generation=part.generation,
                    v2_digest=part.digest, v2_bytes=sealed, v2_key_id=key_id, v2_nonce=nonce, v2_expires_at=row.v2_expires_at))
                session.flush()
                outcome = "accepted"
            received = session.scalars(select(RagLibraryJob.v2_part_no).where(RagLibraryJob.kind == "v2-part",
                RagLibraryJob.v2_site == part.site, RagLibraryJob.v2_upload_id == part.upload_id).order_by(RagLibraryJob.v2_part_no)).all()
            return FilePartReceipt(part=part, outcome=outcome, received_parts=received)


def require_index_ready(sessions, scope):
    """A successful zero-hit search is no-evidence only for indexed tuples.

    Missing/unfinished catalog, stale generations, expiry and revocation
    never become a general answer. SQL publication is completed only after
    the writer has indexed and verified the vectors.
    """
    with sessions() as session:
        now = db_now(session)
        for resource in scope.any_of:
            raw = resource.model_dump(mode="json")
            tag = sha256(canonical_json(raw))
            catalog = session.get(TupleCatalogRow, (scope.site, tag))
            tombstone = session.get(TombstoneRow, (scope.site, resource.resource_id))
            if (catalog is None or catalog.state != "active" or catalog.resource_json != raw
                    or (tombstone and tombstone.generation >= catalog.generation)):
                raise ContractRefusal(ErrorCode.CATALOG_STALE)
            jobs = session.scalars(select(RagLibraryJob).where(RagLibraryJob.kind == "v2-catalog",
                RagLibraryJob.v2_site == scope.site, RagLibraryJob.v2_resource_id == resource.resource_id,
                RagLibraryJob.v2_catalog_version == catalog.catalog_version,
                RagLibraryJob.v2_generation == catalog.generation).limit(2)).all()
            if (len(jobs) != 1 or jobs[0].state != "complete" or jobs[0].v2_expires_at <= now
                    or jobs[0].v2_catalog_json.get("resource") != raw):
                raise ContractRefusal(ErrorCode.CATALOG_STALE)
