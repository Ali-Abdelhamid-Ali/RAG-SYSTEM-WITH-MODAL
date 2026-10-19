"""Synthetic lifecycle vectors. No actual source, storage, index or GPU facts."""
from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens import fixtures as f
from contracts.assistant_v21.goldens import academic_extension_vectors as a


def storage():
    resource = f.private()
    return m.PrivateStorageReceipt(**f.F, domain="private.storage-receipt", owner=f.owner(), upload_id=f.W,
        resource_id=resource["resource_id"], resource_version=resource["resource_version"],
        storage_receipt_id=resource["storage_receipt_id"], original_sha256=resource["original_sha256"],
        byte_length=resource["byte_length"], page_count=resource["page_count"], media_type="application/pdf",
        encrypted_at_rest=True, file_validation="server-verified-pdf", ready_for_reuse=False)


def ack():
    value = storage()
    return m.PrivateOwnershipAck(**f.F, domain="private.ownership-ack", owner=value.owner, upload_id=value.upload_id,
        resource_id=value.resource_id, resource_version=value.resource_version, storage_receipt_id=value.storage_receipt_id,
        storage_receipt_digest=r.wire_digest(value), native_ownership_ack_id=f.private()["native_ownership_ack_id"],
        accepted=True, code=None)


def request(stage="compute-start"):
    ready = dict(ready_receipt_digest=None, allocation_handle_digest=None, compute_permit_id=None)
    if stage == "embedding":
        ready.update(ready_receipt_digest=f.D, allocation_handle_digest=f.E, compute_permit_id="synthetic-private-prior-compute")
    return m.PrivateIngestRequest(**f.F, domain="private.ingest-request", owner=f.owner(), family_id=f.V,
        session_epoch=1, resource=f.private(), upload_id=f.W, ingest_id=f.U, checkpoint_id="synthetic-private-"+stage,
        storage_receipt_digest=r.wire_digest(storage()), ownership_ack_digest=r.wire_digest(ack()),
        extraction_manifest_digest=f.D, deployments=a.deployments(), deployment_manifest_digest=r.wire_digest(a.deployments()),
        stage=stage, required_roles=["embedding"], consumer="gateway", original_deadline_ms=f.NOW+30000,
        requested_at_ms=f.NOW, deadline_ms=f.NOW+1000, transport_attempt=1, activation="requires-C5-activation",
        readiness_origin="requires-C5-trusted-ready-registry", automatic_paid_dispatch=False, **ready)


def session():
    return m.SessionAuthority.model_validate({**f.session(), "issued_at_ms": f.NOW})


def permit(value=None):
    value = value or request()
    fields = ("resource", "upload_id", "ingest_id", "checkpoint_id", "storage_receipt_digest", "ownership_ack_digest",
        "extraction_manifest_digest", "deployment_manifest_digest", "stage", "required_roles", "consumer",
        "original_deadline_ms", "activation", "readiness_origin", "ready_receipt_digest", "allocation_handle_digest", "compute_permit_id")
    return m.PrivateIngestPermit(**f.F, domain="private.ingest-permit", current_session=session(),
        permit_id="synthetic-private-permit-"+value.stage, request_digest=r.wire_digest(value),
        issued_at_ms=f.NOW, start_before_ms=f.NOW+1000, single_use=True,
        **{field:getattr(value, field) for field in fields})


def decision(value=None):
    value = value or request()
    return m.PrivateIngestDecision(**f.F, domain="private.ingest-decision", owner=value.owner,
        family_id=value.family_id, session_epoch=value.session_epoch, resource=value.resource, ingest_id=value.ingest_id,
        checkpoint_id=value.checkpoint_id, request_digest=r.wire_digest(value), stage=value.stage,
        outcome="allow", permit=permit(value), code=None, retry=a.retry(), decided_at_ms=f.NOW)


def tombstone():
    return m.AcademicTombstone(**f.F, domain="academic.tombstone", site=a.catalog().site,
        resource=a.catalog().resource, tombstone_id="synthetic-withdrawal", generation=2,
        reason="placement-changed", effect="deny-and-withdraw-before-restage")


def cleanup():
    value = tombstone()
    return m.AcademicCleanupReceipt(**f.F, domain="academic.cleanup-receipt", site=value.site,
        service_identity="academic-library-worker", receipt_id="synthetic-cleanup-receipt", resource=value.resource,
        source_event_id="synthetic-tombstone-event", source_idempotency_key=r.event_key(value),
        operation_id=value.tombstone_id, operation_fence=value.generation, tombstone_digest=r.wire_digest(value),
        state="complete", remaining_old_vectors=0, remaining_active_resource_rows=0, remaining_readable_parts=0,
        observed_at_ms=f.NOW)


def index_ready():
    value = a.catalog()
    return m.AcademicIndexReadyReceipt(**f.F, domain="academic.index-ready", site=value.site,
        service_identity="academic-library-worker", receipt_id="synthetic-index-receipt", ingest_id=f.U,
        resource=value.resource, source_event_id="synthetic-catalog-event", source_idempotency_key=r.event_key(value),
        operation_id=value.catalog_event_id, operation_fence=value.resource.catalog_generation, catalog_digest=r.wire_digest(value),
        transfer_manifest_digest=f.D, extraction_manifest_digest=f.E, parser_digest=f.D, chunker_digest=f.E,
        embedding_digest=f.D, tokenizer_digest=f.E, schema_version=1, artifact_fingerprint=f.D,
        indexed_chunk_count=1, remaining_index_tasks=0, state="ready", observed_at_ms=f.NOW)


def vectors():
    return {type(value):value.model_dump(mode="json") for value in (request(), permit(), decision(), cleanup(), index_ready())}
