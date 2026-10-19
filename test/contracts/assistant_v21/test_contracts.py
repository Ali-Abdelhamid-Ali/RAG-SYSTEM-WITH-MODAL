from __future__ import annotations

import base64
import hashlib
import json
from copy import deepcopy

import pytest
from pydantic import ValidationError

from contracts.assistant_v21 import models as m
from contracts.assistant_v21 import rules as r
from .fixtures import (D, E, F, NOW, U, V, W, academic, binding, conversation, deployment, deployments,
                       image, manifest, owner, private, selection, session, span, submit, turn)


def test_valid_native_thread_and_full_manifest():
    assert m.Conversation.model_validate(conversation()).channel_id == "synthetic-thread"
    assert m.PromptManifest.model_validate(manifest()).profile == "full-r1"


@pytest.mark.parametrize("field,value", [("contract", "assistant-v2"), ("profile", "a0"), ("profile", "extended"), ("unknown", 1)])
def test_version_profile_and_unknown_fields_fail_closed(field, value):
    value_dict = manifest()
    value_dict[field] = value
    with pytest.raises(ValidationError):
        m.PromptManifest.model_validate(value_dict)


@pytest.mark.parametrize("field,value", [("ownership_version", 0), ("ownership_version", True), ("ownership_version", "1"), ("assistant_id", "not-a-uuid")])
def test_identity_strictness(field, value):
    value_dict = owner()
    value_dict[field] = value
    with pytest.raises(ValidationError):
        m.Owner.model_validate(value_dict)


@pytest.mark.parametrize("field,value", [("channel_id", "synthetic-parent-dm"), ("is_ai_thread", True), ("thread_bot", "ai"), ("native_kind", "logical-chat")])
def test_native_thread_closure(field, value):
    value_dict = conversation()
    value_dict[field] = value
    with pytest.raises(ValidationError):
        m.Conversation.model_validate(value_dict)


@pytest.mark.parametrize("field,value", [("site", "foreign.example"), ("owner_pseudonym", "other-owner"), ("ownership_version", 2)])
def test_private_selection_cross_owner_or_site(field, value):
    resource = private()
    resource[field] = value
    with pytest.raises(ValidationError):
        m.Selection.model_validate(selection(resource))


def test_selection_exact_duplicate_and_order():
    value = selection()
    value["resources"].append(academic())
    with pytest.raises(ValidationError):
        m.Selection.model_validate(value)
    value["resources"][1]["resource_id"] = "aaa"
    with pytest.raises(ValidationError):
        m.Selection.model_validate(value)


@pytest.mark.parametrize("case", ["missing", "forward", "self", "duplicate", "history-without-ancestry", "foreign-resource", "page-overflow"])
def test_manifest_closure_negatives(case):
    value = manifest()
    dep = value["dependencies"][1]
    if case == "missing":
        dep.update(kind="neighbor", derived_from=["missing"])
    elif case == "forward":
        value["dependencies"][0].update(kind="history", derived_from=["synthetic-chunk"])
    elif case == "self":
        dep.update(kind="neighbor", derived_from=[dep["dependency_id"]])
    elif case == "duplicate":
        dep["dependency_id"] = "synthetic-question"
    elif case == "history-without-ancestry":
        dep.update(kind="history", resource=None, span=None)
    elif case == "foreign-resource":
        dep["resource"]["resource_version"] = 2
    elif case == "page-overflow":
        dep["span"]["page_end"] = 4
    with pytest.raises(ValidationError):
        m.PromptManifest.model_validate(value)


def test_history_summary_memory_require_all_named_ancestors():
    value = manifest()
    for kind in ("history", "summary", "memory"):
        value["dependencies"].append({"dependency_id": "synthetic-" + kind, "kind": kind, "digest": D,
                                      "version": 1, "resource": None, "span": None, "origin_binding": binding() | {"job_id": V},
                                      "ancestor_manifest_digest": D, "provenance_ref": "synthetic-" + kind,
                                      "derived_from": ["synthetic-question", "synthetic-chunk"]})
    assert len(m.PromptManifest.model_validate(value).dependencies) == 5


@pytest.mark.parametrize("case", ["question-revision", "image-hash", "pixels", "animated", "vision-missing", "vision-for-text"])
def test_images_and_required_roles(case):
    value = manifest()
    resource = image()
    value["intent"] = "image-answer"
    value["selection"] = selection(resource)
    value["dependencies"] = [value["dependencies"][0], {"dependency_id": "synthetic-image", "kind": "image", "digest": D,
        "version": 1, "resource": resource, "derived_from": [], "span": {
            "kind": "image-span", "image_sha256": resource["original_sha256"], "processor_digest": D,
            "x0": 0, "y0": 0, "x1": 1_000_000, "y1": 1_000_000}}]
    value["required_roles"] = ["text-generation", "vision"]
    value["deployments"]["roles"].append(deployment("vision"))
    if case == "question-revision":
        resource["source_revision"] = 2
    elif case == "image-hash":
        value["dependencies"][1]["span"]["image_sha256"] = E
    elif case == "pixels":
        resource.update(width=20_000, height=20_000)
    elif case == "animated":
        resource["frame_count"] = 2
    elif case == "vision-missing":
        value["required_roles"] = ["text-generation"]
    elif case == "vision-for-text":
        value = manifest()
        value["required_roles"] = ["text-generation", "vision"]
    with pytest.raises(ValidationError):
        m.PromptManifest.model_validate(value)


@pytest.mark.parametrize("field,value", [("min_containers", 1), ("max_containers", 4), ("buffer_containers", 1), ("max_concurrency", 2), ("prewarm", True)])
def test_full_deployment_zero_floor_is_literal(field, value):
    value_dict = deployment()
    value_dict[field] = value
    with pytest.raises(ValidationError):
        m.ModelDeployment.model_validate(value_dict)


def test_job_submit_is_ids_only_and_does_not_admit_stale_or_used_authority():
    native = m.NativeTurnAuthority.model_validate(turn())
    client = m.BrowserJobSubmit.model_validate(submit())
    current = m.SessionAuthority.model_validate(session())
    kwargs = dict(session=current, now_ms=NOW, current_epoch=1, family_revoked=False, authority_used=False)
    r.validate_job_submit(client, native, **kwargs)
    for change in ({"authority_used": True}, {"family_revoked": True}, {"current_epoch": 2}, {"now_ms": NOW + 30_000}):
        with pytest.raises(r.Refusal):
            r.validate_job_submit(client, native, **(kwargs | change))
    for field in ("question", "owner_pseudonym", "course_id", "scope", "image_bytes"):
        with pytest.raises(ValidationError):
            m.BrowserJobSubmit.model_validate(submit() | {field: "forbidden"})


def permit_data(stage="generation", epoch=1):
    prompt = m.PromptManifest.model_validate(manifest())
    return {**F, "payload_digest": D if stage in {"generation", "compute-start", "inference-stage"} else None, "domain": "stage.permit", "permit_id": "synthetic-permit", "checkpoint_id": "synthetic-checkpoint",
            "binding": binding(), "current_session": session(epoch), "stage": stage, "compute_mode": "allocate" if stage == "compute-start" else "not-compute", "dependency_hash": r.wire_digest(prompt),
            "deployment_manifest_digest": r.wire_digest(prompt.deployments), "required_roles": ["text-generation"],
            "issued_at_ms": NOW - 1, "start_before_ms": NOW + 999, "consumer": "gateway", "single_use": True}


@pytest.mark.parametrize("stage", ["compute-start", "generation"])
def test_fresh_start_permits_and_single_use(stage):
    prompt = m.PromptManifest.model_validate(manifest())
    permit = m.StagePermit.model_validate(permit_data(stage))
    kwargs = dict(expected_compute_mode="allocate" if stage == "compute-start" else "not-compute", expected_payload_digest=D, stage=stage, consumer="gateway", now_ms=NOW, current_epoch=1, family_revoked=False, used=False)
    r.validate_start(permit, prompt, **kwargs)
    for change in ({"used": True}, {"family_revoked": True}, {"current_epoch": 2}, {"now_ms": NOW + 999}, {"stage": "view"}):
        with pytest.raises(r.Refusal):
            r.validate_start(permit, prompt, **(kwargs | change))


def test_historical_view_new_login_preserves_old_binding_and_aad():
    old = m.Binding.model_validate(binding())
    value = {**F, "domain": "history.view", "current_session": session(2), "original_binding": binding(),
             "original_job_binding_digest": r.wire_digest(old), "result_id": "synthetic-result", "result_version": 1,
             "dependency_hash": D, "authority_id": "synthetic-view", "issued_at_ms": NOW - 1, "expires_at_ms": NOW + 999}
    authority = m.ViewAuthority.model_validate(value)
    args = dict(binding=old, result_id="synthetic-result", result_version=1, dependency_hash=D, now_ms=NOW,
                current_epoch=2, family_revoked=False)
    r.validate_historical_view(authority, **args)
    assert authority.original_binding.submission_session_epoch == 1
    with pytest.raises(r.Refusal):
        r.validate_historical_view(authority, **(args | {"current_epoch": 3}))
    value["current_session"]["owner"]["owner_pseudonym"] = "other-owner"
    with pytest.raises(ValidationError):
        m.ViewAuthority.model_validate(value)


def auth_fixture():
    code, verifier, state = "c" * 43, "v" * 43, "s" * 43
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    auth = {**F, "domain": "browser.bootstrap", "owner": owner(), "session_epoch": 1, "transaction_id": U,
            "family_id": V, "code_digest": hashlib.sha256(code.encode()).hexdigest(), "pkce_challenge": challenge,
            "nonce_digest": D, "state_digest": hashlib.sha256(state.encode()).hexdigest(), "audience": "assistant-api",
            "origin_site": owner()["site"], "issued_at_ms": NOW - 1, "expires_at_ms": NOW + 59_999, "single_use": True}
    exchange = {**F, "domain": "browser.auth-exchange", "transaction_id": U, "code": code, "verifier": verifier, "state": state}
    return auth, exchange


def test_browser_pkce_domain_replay_and_no_raw_code_in_control():
    auth, exchange = auth_fixture()
    authority = m.BrowserAuthAuthority.model_validate(auth)
    browser = m.BrowserAuthExchange.model_validate(exchange)
    kwargs = dict(now_ms=NOW, owner=m.Owner.model_validate(owner()), current_epoch=1, transaction_id=U,
                  cookie_transaction_verified=True, state_digest=auth["state_digest"], nonce_digest=D, code_used=False)
    r.validate_browser_exchange(authority, browser, **kwargs)
    for change in ({"code_used": True}, {"cookie_transaction_verified": False}, {"current_epoch": 2}, {"nonce_digest": E}):
        with pytest.raises(r.Refusal):
            r.validate_browser_exchange(authority, browser, **(kwargs | change))
    with pytest.raises(r.Refusal, match="pkce-mismatch"):
        r.validate_browser_exchange(authority, m.BrowserAuthExchange.model_validate(exchange | {"verifier": "x" * 43}), **kwargs)
    event = {"event_id": "synthetic-event", "idempotency_key": D, "payload": exchange}
    with pytest.raises(ValidationError):
        m.ControlEvent.model_validate(event)


def test_control_purpose_principal_and_idempotency_binding():
    auth, _ = auth_fixture()
    payload = m.BrowserAuthAuthority.model_validate(auth)
    value = {**F, "direction": "native-to-rag", "domain": "control.full", "site": owner()["site"], "purpose": "chat-metadata", "owner": owner(),
             "channel_id": owner()["parent_channel_id"], "poll_nonce": "synthetic-poll",
             "events": [{"event_id": "synthetic-event", "idempotency_key": r.event_key(payload), "payload": auth}]}
    control = r.parse_control(r.canonical_json(value))
    r.validate_control_principal(control, principal=m.SDKPrincipal.model_validate({"site": owner()["site"], "purpose": "chat-metadata", "owner_pseudonym": owner()["owner_pseudonym"], "channel_id": owner()["parent_channel_id"]}), registered_owner=m.Owner.model_validate(owner()))
    for field, bad in (("purpose", "library"), ("channel_id", "other-dm")):
        with pytest.raises(ValidationError):
            m.FullControl.model_validate(value | {field: bad})
    value["events"][0]["idempotency_key"] = D
    with pytest.raises(r.Refusal, match="event-digest"):
        r.parse_control(r.canonical_json(value))


@pytest.mark.parametrize("body", [b'{"x":1,"x":2}', b'{"x":1.5}', b'{"x":NaN}', b'\xff', b'[' * 10000])
def test_wire_json_rejects_ambiguity(body):
    with pytest.raises(r.Refusal):
        r.parse_json(body)


def test_private_ready_fingerprint_ignores_new_chat_but_not_owner_or_parser():
    value = {**F, "domain": "private.ready", "resource": private(), "parser_digest": D, "chunker_digest": D,
             "embedding_digest": D, "tokenizer_digest": D, "schema_version": 1, "artifact_fingerprint": D,
             "derivative_generation": 1, "indexed_chunk_count": 1}
    initial = m.PrivateReady.model_validate(value)
    value["artifact_fingerprint"] = r.private_fingerprint(initial)
    ready = m.PrivateReady.model_validate(value)
    r.validate_private_fingerprint(ready)
    assert "session" not in r.canonical_json(ready.model_dump()).decode()
    for field in ("parser_digest", "embedding_digest"):
        with pytest.raises(r.Refusal):
            r.validate_private_fingerprint(m.PrivateReady.model_validate(value | {field: E}))
    changed = deepcopy(value)
    changed["resource"]["owner_pseudonym"] = "other-owner"
    with pytest.raises(r.Refusal):
        r.validate_private_fingerprint(m.PrivateReady.model_validate(changed))


def test_citations_validate_human_names_and_original_page_bounds():
    citation = {"citation_id": "synthetic-cite", "dependency_id": "synthetic-chunk", "resource": academic(), "span": span(),
                "taxonomy": {"document_title": "Synthetic PDF", "file_display_name": "Synthetic.pdf", "course_title": "Course",
                             "chapter_title": "Chapter", "lesson_title": "Lesson"}, "native_authority_id": "synthetic-citation"}
    value = manifest()
    value["citations"] = [citation]
    m.PromptManifest.model_validate(value)
    citation["span"]["page_end"] = 10
    with pytest.raises(ValidationError):
        m.SourceCitation.model_validate(citation)


def test_feedback_has_no_answer_reexport_or_plaintext_slot():
    value = {**F, "gate": permit_data("feedback") | {"consumer": "bridge", "required_roles": [], "current_session": session(2)}, "authority_id": "synthetic-feedback", "domain": "feedback.record", "binding": binding(), "current_session": session(2), "feedback_id": U,
             "feedback_revision": 1, "result_id": "synthetic-result", "result_version": 1, "answer_digest": D,
             "rating": "helpful", "trace_id": V, "occurred_at_ms": NOW, "export_answer_again": False}
    m.Feedback.model_validate(value)
    for extra in ({"export_answer_again": True}, {"answer": "not-allowed"}):
        with pytest.raises(ValidationError):
            m.Feedback.model_validate(value | extra)


def test_no_a0_imports_or_new_sdk_purposes():
    assert set(m.PURPOSE_BY_DOMAIN.values()) == {"jobs", "chat-metadata", "library", "library-admin", "native-feedback", "result-write"}
    assert "browser-auth" not in m.PURPOSE_BY_DOMAIN.values()
    assert "library-private" not in m.PURPOSE_BY_DOMAIN.values()
