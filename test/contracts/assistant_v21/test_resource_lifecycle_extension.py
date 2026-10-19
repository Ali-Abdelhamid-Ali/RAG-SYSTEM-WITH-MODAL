"""Pure lifecycle comparisons; synthetic trusted facts are NOT runtime proof."""
import pytest
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from contracts.assistant_v21.goldens import fixtures as f
from contracts.assistant_v21.goldens import academic_extension_vectors as a
from contracts.assistant_v21.goldens import resource_lifecycle_extension_vectors as v


def changed(value, **fields):
    return type(value).model_validate({**value.model_dump(mode="json"), **fields})


def principal(owner=True):
    return m.SDKPrincipal(site=f.owner()["site"], purpose="library" if owner else "library-admin",
        owner_pseudonym=f.owner()["owner_pseudonym"] if owner else None,
        channel_id=f.owner()["parent_channel_id"] if owner else None)


def negotiation():
    return dict(negotiated_contract_set_digest=f.D, expected_contract_set_digest=f.D)


def private_context(value=None):
    value = value or v.request()
    context = dict(principal=principal(), registered_owner=m.Owner.model_validate(f.owner()), current_session=v.session(),
        registered_resource=m.PrivateResource.model_validate(f.private()), storage_receipt=v.storage(), ownership_ack=v.ack(),
        trusted_deployments=a.deployments(), extraction_manifest_digest=f.D, expected_upload_id=f.W,
        expected_ingest_id=f.U, original_deadline_ms=f.NOW+30000, phase_started_ms=f.NOW, now_ms=f.NOW,
        current_epoch=1, family_revoked=False, resource_current=True, storage_registry_authorized=True,
        c5_activation_authorized=True, checkpoint_used=False, paid_stage_started=False, **negotiation())
    if value.stage == "embedding":
        context["trusted_ready"] = dict(origin="C5-trusted-owned-ready-registry", state="ready-owned-before-embedding",
            owner_digest=r.wire_digest(value.owner), family_id=value.family_id, session_epoch=value.session_epoch,
            upload_id=value.upload_id, ingest_id=value.ingest_id, resource_digest=r.wire_digest(value.resource),
            storage_receipt_digest=value.storage_receipt_digest, ownership_ack_digest=value.ownership_ack_digest,
            extraction_manifest_digest=value.extraction_manifest_digest, deployment_manifest_digest=value.deployment_manifest_digest,
            compute_permit_id=value.compute_permit_id, allocation_handle_digest=value.allocation_handle_digest,
            ready_receipt_digest=value.ready_receipt_digest, paid_stage_started=False, issued_at_ms=f.NOW, expires_at_ms=f.NOW+1000)
    return context


def receipt_context(receipt):
    context = dict(principal=principal(False), trusted_facts=dict(origin="C5-trusted-academic-lifecycle-registry",
        receipt=receipt.model_dump(mode="json"), checked_at_ms=f.NOW, expires_at_ms=f.NOW+1000), now_ms=f.NOW,
        source_current=True, producer_registry_authorized=True, c5_activation_authorized=True,
        cas_authorized=True, receipt_consumed=False, **negotiation())
    if isinstance(receipt, m.AcademicCleanupReceipt):
        context.update(trusted_tombstone=v.tombstone(), expected_source_event_id="synthetic-tombstone-event")
    else:
        context.update(trusted_catalog=a.catalog(), expected_source_event_id="synthetic-catalog-event", expected_ingest_id=f.U,
            transfer_manifest_digest=f.D, extraction_manifest_digest=f.E)
    return context


def receipt_validate(receipt, context):
    validator = r.validate_academic_cleanup_receipt if isinstance(receipt, m.AcademicCleanupReceipt) else r.validate_academic_index_ready_receipt
    validator(receipt, **context)


@pytest.mark.parametrize("stage", ["compute-start", "embedding"])
def test_private_ingest_without_any_question_or_job(stage):
    request = v.request(stage)
    context = private_context(request)
    r.validate_private_ingest_request(request, **context)
    r.validate_private_ingest_permit(v.permit(request), request, **context)
    r.validate_private_ingest_decision(v.decision(request), request, now_ms=f.NOW)
    for value in (request, v.permit(request), v.decision(request)):
        assert not {"binding", "job_id", "question", "conversation"} & set(type(value).model_fields)
    assert [role.role for role in request.deployments.roles] == ["embedding"]


@pytest.mark.parametrize("flag", ["resource_current", "storage_registry_authorized", "c5_activation_authorized"])
def test_private_ingest_closed_unless_independent_facts_enabled(flag):
    context = private_context()
    context.pop(flag)
    with pytest.raises(r.Refusal, match="^private-ingest-closed$"):
        r.validate_private_ingest_request(v.request(), **context)


@pytest.mark.parametrize("flag", ["checkpoint_used", "paid_stage_started"])
def test_private_ingest_single_use_defaults_closed(flag):
    context = private_context()
    context.pop(flag)
    with pytest.raises(r.Refusal, match="^private-ingest-replay$"):
        r.validate_private_ingest_request(v.request(), **context)


@pytest.mark.parametrize("field,value", [("expected_upload_id", f.V), ("expected_ingest_id", f.W),
    ("original_deadline_ms", f.NOW+30001), ("extraction_manifest_digest", f.E)])
def test_private_ingest_trusted_registry_mismatch(field, value):
    context = private_context(); context[field] = value
    with pytest.raises(r.Refusal, match="^private-ingest-binding$"):
        r.validate_private_ingest_request(v.request(), **context)


@pytest.mark.parametrize("field,value", [("purpose", "jobs"), ("owner_pseudonym", "other-owner"),
    ("channel_id", "other-thread"), ("site", "other.example")])
def test_private_ingest_actual_sdk_claim_mapping(field, value):
    context = private_context(); context["principal"] = changed(principal(), **{field:value})
    with pytest.raises(r.Refusal, match="^private-ingest-principal$"):
        r.validate_private_ingest_request(v.request(), **context)


def test_private_ingest_rejected_ownership_ack_cannot_be_rehashed_into_a_grant():
    ack = changed(v.ack(), accepted=False, code="not-authorized")
    request = changed(v.request(), ownership_ack_digest=r.wire_digest(ack))
    context = private_context(request); context["ownership_ack"] = ack
    with pytest.raises(r.Refusal, match="^ownership-not-accepted$"):
        r.validate_private_ingest_request(request, **context)


def test_private_ingest_storage_mismatch_even_with_recomputed_receipt_and_ack_digests():
    storage = changed(v.storage(), original_sha256=f.E)
    ack = changed(v.ack(), storage_receipt_digest=r.wire_digest(storage))
    request = changed(v.request(), storage_receipt_digest=r.wire_digest(storage), ownership_ack_digest=r.wire_digest(ack))
    context = private_context(request); context.update(storage_receipt=storage, ownership_ack=ack)
    with pytest.raises(r.Refusal, match="^private-ingest-storage-binding$"):
        r.validate_private_ingest_request(request, **context)


def test_private_ingest_deployment_registry_is_not_body_pins():
    deployment = a.deployments().model_dump(mode="json")
    deployment["roles"][0]["model_digest"] = f.E
    request = changed(v.request(), deployments=deployment,
        deployment_manifest_digest=r.wire_digest(m.DeploymentManifest.model_validate(deployment)))
    with pytest.raises(r.Refusal, match="^private-ingest-binding$"):
        r.validate_private_ingest_request(request, **private_context())


@pytest.mark.parametrize("field,value", [("resource_digest", f.E), ("family_id", f.W), ("session_epoch", 2),
    ("allocation_handle_digest", f.D), ("compute_permit_id", "other-permit"), ("origin", "payload-asserted"),
    ("paid_stage_started", True)])
def test_embedding_rejects_cross_scope_or_untrusted_ready_registry(field, value):
    request = v.request("embedding"); context = private_context(request)
    context["trusted_ready"][field] = value
    with pytest.raises(r.Refusal, match="^private-ingest-ready-binding$"):
        r.validate_private_ingest_request(request, **context)


def test_embedding_missing_readiness_is_not_implicit_ready():
    request = v.request("embedding"); context = private_context(request); context["trusted_ready"] = None
    with pytest.raises(r.Refusal, match="^private-ingest-ready-closed$"):
        r.validate_private_ingest_request(request, **context)


def test_embedding_expired_ready_is_not_reused():
    request = v.request("embedding"); context = private_context(request)
    context["trusted_ready"].update(issued_at_ms=f.NOW-1000, expires_at_ms=f.NOW)
    with pytest.raises(r.Refusal, match="^authority-expired$"):
        r.validate_private_ingest_request(request, **context)


@pytest.mark.parametrize("field,value", [("family_revoked", True), ("current_epoch", 2)])
def test_private_ingest_native_revocation(field, value):
    context = private_context(); context[field] = value
    with pytest.raises(r.Refusal, match="^session-revoked$"):
        r.validate_private_ingest_request(v.request(), **context)


def test_fresh_native_session_does_not_restart_phase_after_lock_wait():
    context = private_context()
    context.update(now_ms=f.NOW+1000, current_session=changed(v.session(), issued_at_ms=f.NOW+1000))
    with pytest.raises(r.Refusal, match="^private-ingest-phase-expired$"):
        r.validate_private_ingest_request(v.request(), **context)


def test_saved_session_authority_is_not_fresh_native_observation():
    context = private_context(); context["current_session"] = m.SessionAuthority.model_validate(f.session())
    with pytest.raises(r.Refusal, match="^private-ingest-session-not-fresh$"):
        r.validate_private_ingest_request(v.request(), **context)


def test_permit_window_uses_first_query_not_last_query():
    context = private_context(); context["now_ms"] = f.NOW+999
    permit = changed(v.permit(), issued_at_ms=f.NOW+999, start_before_ms=f.NOW+1999)
    with pytest.raises(r.Refusal, match="^private-ingest-permit-phase$"):
        r.validate_private_ingest_permit(permit, v.request(), **context)


def test_same_owner_new_login_keeps_resource_but_requires_new_session_bound_request():
    request = changed(v.request(), family_id=f.W, session_epoch=2)
    session = changed(v.session(), family_id=f.W, session_epoch=2)
    context = private_context(request); context.update(current_session=session, current_epoch=2)
    permit = changed(v.permit(request), current_session=session)
    r.validate_private_ingest_permit(permit, request, **context)
    assert request.resource == v.request().resource
    with pytest.raises(r.Refusal, match="^private-ingest-binding$"):
        r.validate_private_ingest_request(v.request(), **context)


@pytest.mark.parametrize("field,value", [("request_digest", f.E), ("ingest_id", f.W),
    ("extraction_manifest_digest", f.E), ("storage_receipt_digest", f.E)])
def test_private_permit_exact_request_closure(field, value):
    permit = changed(v.permit(), **{field:value})
    with pytest.raises(r.Refusal, match="^private-ingest-permit-binding$"):
        r.validate_private_ingest_permit(permit, v.request(), **private_context())


def test_decision_deny_has_no_permission_or_implicit_retry():
    decision = changed(v.decision(), outcome="deny", permit=None, code="profile-disabled")
    r.validate_private_ingest_decision(decision, v.request(), now_ms=f.NOW)
    with pytest.raises(ValidationError):
        changed(decision, permit=v.permit().model_dump(mode="json"))
    with pytest.raises(ValidationError):
        changed(v.decision(), permit=None)


def test_decision_request_digest_must_match_even_when_correlated_ids_match():
    decision = changed(v.decision(), request_digest=f.E,
        permit=changed(v.permit(), request_digest=f.E).model_dump(mode="json"))
    with pytest.raises(r.Refusal, match="^private-ingest-decision-binding$"):
        r.validate_private_ingest_decision(decision, v.request(), now_ms=f.NOW)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_academic_lifecycle_positive_comparison_only(factory):
    receipt = factory(); receipt_validate(receipt, receipt_context(receipt))
    assert "owner" not in type(receipt).model_fields and "channel_id" not in type(receipt).model_fields


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
@pytest.mark.parametrize("flag", ["source_current", "producer_registry_authorized", "c5_activation_authorized", "cas_authorized"])
def test_academic_receipt_signature_or_body_not_enough(factory, flag):
    receipt = factory(); context = receipt_context(receipt); context.pop(flag)
    with pytest.raises(r.Refusal, match="^academic-lifecycle-closed$"):
        receipt_validate(receipt, context)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_academic_receipt_consumed_is_not_a_second_transition(factory):
    receipt = factory(); context = receipt_context(receipt); context.pop("receipt_consumed")
    with pytest.raises(r.Refusal, match="^academic-lifecycle-replay$"):
        receipt_validate(receipt, context)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
@pytest.mark.parametrize("field,value", [("owner_pseudonym", "synthetic-owner"), ("purpose", "library"),
    ("channel_id", "synthetic-parent"), ("site", "other.example")])
def test_academic_receipt_verified_sdk_scope_must_be_ownerless(factory, field, value):
    receipt = factory(); context = receipt_context(receipt)
    context["principal"] = changed(principal(False), **{field:value})
    with pytest.raises(r.Refusal, match="^academic-lifecycle-principal$"):
        receipt_validate(receipt, context)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
@pytest.mark.parametrize("case", ["missing", "origin", "receipt", "bool-counter", "extra"])
def test_academic_requires_exact_independent_producer_facts(factory, case):
    receipt = factory(); context = receipt_context(receipt)
    if case == "missing": context["trusted_facts"] = None
    elif case == "origin": context["trusted_facts"]["origin"] = "signature-only"
    elif case == "extra": context["trusted_facts"]["extra"] = True
    elif case == "bool-counter":
        field = "remaining_old_vectors" if factory is v.cleanup else "remaining_index_tasks"
        context["trusted_facts"]["receipt"][field] = False
    else: context["trusted_facts"]["receipt"]["resource"]["original_sha256"] = f.E
    with pytest.raises(r.Refusal, match="^academic-lifecycle-facts$"):
        receipt_validate(receipt, context)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_stale_receipt_can_only_use_fresh_retained_physical_facts_and_current_cas(factory):
    receipt = changed(factory(), observed_at_ms=f.NOW-10000)
    context = receipt_context(receipt)
    receipt_validate(receipt, context)
    context["trusted_facts"].update(checked_at_ms=f.NOW-1000, expires_at_ms=f.NOW)
    with pytest.raises(r.Refusal, match="^authority-expired$"):
        receipt_validate(receipt, context)


@pytest.mark.parametrize("field,value", [("operation_id", "other-operation"), ("operation_fence", 3),
    ("source_event_id", "other-event"), ("source_idempotency_key", f.E), ("tombstone_digest", f.E)])
def test_cleanup_exact_trusted_tombstone_event_generation_even_rehashed_facts(field, value):
    receipt = changed(v.cleanup(), **{field:value})
    with pytest.raises(r.Refusal, match="^academic-cleanup-binding$"):
        receipt_validate(receipt, receipt_context(receipt))


@pytest.mark.parametrize("field,value", [("operation_id", "other-operation"), ("source_event_id", "other-event"),
    ("source_idempotency_key", f.E), ("ingest_id", f.W), ("catalog_digest", f.E),
    ("transfer_manifest_digest", f.E), ("extraction_manifest_digest", f.D)])
def test_ready_exact_source_and_ingest_even_rehashed_facts(field, value):
    receipt = changed(v.index_ready(), **{field:value})
    with pytest.raises(r.Refusal, match="^academic-index-binding$"):
        receipt_validate(receipt, receipt_context(receipt))


def test_new_source_version_cannot_use_old_ready_or_cleanup_receipt():
    ready = v.index_ready(); context = receipt_context(ready)
    catalog = a.catalog().model_dump(mode="json")
    catalog["resource"].update(resource_version=2, catalog_generation=2)
    context["trusted_catalog"] = m.AcademicCatalog.model_validate(catalog)
    with pytest.raises(r.Refusal, match="^academic-index-binding$"):
        receipt_validate(ready, context)
    cleanup = v.cleanup(); context = receipt_context(cleanup)
    context["trusted_tombstone"] = changed(v.tombstone(), generation=3)
    with pytest.raises(r.Refusal, match="^academic-cleanup-binding$"):
        receipt_validate(cleanup, context)


def control(payload):
    academic = isinstance(payload, (m.AcademicCleanupReceipt, m.AcademicIndexReadyReceipt))
    return m.FullControl(**f.F, domain="control.full", direction="native-to-rag" if isinstance(payload, m.PrivateIngestDecision) else "rag-to-native",
        site=f.owner()["site"], purpose="library-admin" if academic else "library",
        owner=None if academic else f.owner(), channel_id=None if academic else f.owner()["parent_channel_id"],
        poll_nonce="synthetic-lifecycle-poll", events=[dict(event_id="synthetic-lifecycle-event", idempotency_key=r.event_key(payload), payload=payload)])


@pytest.mark.parametrize("factory", [v.request, v.decision, v.cleanup, v.index_ready])
def test_explicit_negotiated_transport_registry(factory):
    payload = factory(); request = control(payload); academic = request.purpose == "library-admin"
    kwargs = dict(principal=principal(not academic), registered_owner=None if academic else m.Owner.model_validate(f.owner()),
        expected_direction=request.direction, producer_registry_authorized=academic, **negotiation())
    r.validate_resource_lifecycle_control(request, **kwargs)
    kwargs["negotiated_contract_set_digest"] = None
    with pytest.raises(r.Refusal, match="^academic-extension-not-negotiated$"):
        r.validate_resource_lifecycle_control(request, **kwargs)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_ownerless_transport_alone_requires_trusted_producer_registry(factory):
    request = control(factory())
    with pytest.raises(r.Refusal, match="^lifecycle-producer-closed$"):
        r.validate_resource_lifecycle_control(request, principal=principal(False), registered_owner=None,
            expected_direction=request.direction, **negotiation())


@pytest.mark.parametrize("factory", [v.request, v.decision, v.cleanup, v.index_ready])
def test_transport_digest_and_direction_no_fallback(factory):
    request = control(factory()); academic = request.purpose == "library-admin"
    kwargs = dict(principal=principal(not academic), registered_owner=None if academic else m.Owner.model_validate(f.owner()),
        expected_direction=request.direction, producer_registry_authorized=academic, **negotiation())
    wire = request.model_dump(mode="json"); wire["events"][0]["idempotency_key"] = f.E
    with pytest.raises(r.Refusal, match="^event-digest$"):
        r.validate_resource_lifecycle_control(m.FullControl.model_validate(wire), **kwargs)
    kwargs["expected_direction"] = "rag-to-native" if request.direction == "native-to-rag" else "native-to-rag"
    with pytest.raises(r.Refusal, match="^event-direction$"):
        r.validate_resource_lifecycle_control(request, **kwargs)


@pytest.mark.parametrize("model,wire", list(v.vectors().items()))
def test_every_new_type_registered_and_unknown_fields_rejected(model, wire):
    assert model in m.SCHEMA_MODELS.values()
    model.model_validate(wire)
    with pytest.raises(ValidationError): model.model_validate({**wire, "unknown": "synthetic"})


@pytest.mark.parametrize("factory,field,value", [(v.request, "required_roles", ["text-generation"]),
    (v.request, "stage", "generation"), (v.permit, "stage", "ingest"), (v.cleanup, "remaining_old_vectors", 1),
    (v.cleanup, "remaining_readable_parts", False), (v.index_ready, "indexed_chunk_count", 0),
    (v.index_ready, "remaining_index_tasks", 1), (v.index_ready, "operation_fence", 2)])
def test_lifecycle_closed_unions_counts_and_strict_literals(factory, field, value):
    with pytest.raises(ValidationError): changed(factory(), **{field:value})


def test_part_ack_is_never_lifecycle_readiness_or_cleanup():
    part = a.receipt(a.parts()[0]).model_dump(mode="json")
    for model in (m.AcademicCleanupReceipt, m.AcademicIndexReadyReceipt):
        with pytest.raises(ValidationError): model.model_validate(part)
    assert part["index_ready"] is False
    with pytest.raises(ValidationError): control(v.permit())


def test_permit_old_family_cannot_be_rebound_by_matching_only_owner():
    context = private_context()
    other = changed(v.session(), family_id=f.W)
    permit = changed(v.permit(), current_session=other)
    with pytest.raises(r.Refusal, match="^private-ingest-permit-session$"):
        r.validate_private_ingest_permit(permit, v.request(), **context)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_academic_producer_facts_must_not_come_from_future_or_overlong_check(factory):
    receipt = factory(); context = receipt_context(receipt)
    context["trusted_facts"]["expires_at_ms"] = f.NOW+1001
    with pytest.raises(r.Refusal, match="^academic-lifecycle-observation-expired$"):
        receipt_validate(receipt, context)
    context = receipt_context(receipt)
    context["trusted_facts"]["checked_at_ms"] = f.NOW+1
    with pytest.raises(r.Refusal, match="^authority-expired$"):
        receipt_validate(receipt, context)


def test_duplicate_event_ids_or_keys_never_become_two_lifecycle_transitions():
    wire = control(v.request()).model_dump(mode="json")
    wire["events"].append(dict(wire["events"][0]))
    with pytest.raises(ValidationError): m.FullControl.model_validate(wire)


@pytest.mark.parametrize("factory", [v.cleanup, v.index_ready])
def test_owner_body_is_forbidden_for_academic_service_receipts(factory):
    wire = factory().model_dump(mode="json")
    with pytest.raises(ValidationError): type(factory()).model_validate({**wire, "owner": f.owner()})
    envelope = control(factory()).model_dump(mode="json")
    envelope.update(owner=f.owner(), channel_id=f.owner()["parent_channel_id"])
    with pytest.raises(ValidationError): m.FullControl.model_validate(envelope)
