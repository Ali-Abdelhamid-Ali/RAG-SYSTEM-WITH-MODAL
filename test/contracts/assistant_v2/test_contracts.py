from __future__ import annotations

import ast
import base64
import json
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from jsonschema import Draft202012Validator
from jsonschema import ValidationError as SchemaError
from pydantic import ValidationError

from contracts.assistant_v2.generate_schemas import schema_for
from contracts.assistant_v2.models import (
    CONTROL_BYTES,
    INFERENCE_BYTES,
    SCHEMA_MODELS,
    ControlRequest,
    ControlResponse,
    EncryptedResult,
    InferenceRequest,
    PromptManifest,
    StagePermit,
    TupleFilter,
)
from contracts.assistant_v2.rules import (
    ContractRefusal,
    canonical_hmac,
    canonical_json,
    dependency_hash,
    hmac_signature,
    idempotency_key,
    parse_json,
    qdrant_filter,
    replay_outcome,
    result_aad,
    sha256,
    validate_control_bytes,
    validate_control_principal,
    validate_inference_bytes,
    validate_response_binding,
    validate_response_bytes,
    validate_result_digests,
    validate_start,
)
from scr.shared.service_auth import ServiceAuthRequest, ServiceKey, ServicePurpose, sign_http_request

ROOT = Path(__file__).resolve().parents[3]
CONTRACTS = ROOT / "contracts/assistant_v2"
VALID = json.loads((CONTRACTS / "vectors/valid.json").read_text())
NEGATIVE = json.loads((CONTRACTS / "vectors/negative.json").read_text())
SEMANTICS = json.loads((CONTRACTS / "vectors/semantics.json").read_text())
HMAC = json.loads((CONTRACTS / "vectors/hmac.json").read_text())


def vector(name: str) -> dict:
    return deepcopy(next(v["value"] for v in VALID if v["schema"] == name))


@pytest.mark.parametrize("record", VALID, ids=lambda x: x["schema"])
def test_golden_structural_schema_and_typed_validation(record):
    schema = json.loads((CONTRACTS / f"schemas/{record['schema']}.schema.json").read_text())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(record["value"])
    SCHEMA_MODELS[record["schema"]].model_validate(record["value"])


@pytest.mark.parametrize("name", SCHEMA_MODELS)
def test_frozen_schema_is_generated_draft202012_without_remote_references(name):
    schema = json.loads((CONTRACTS / f"schemas/{name}.schema.json").read_text())
    assert schema == schema_for(name)
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert '"$ref": "http' not in json.dumps(schema)
    assert any(v["schema"] == name for v in VALID), "Every root schema needs a golden vector"


@pytest.mark.parametrize("record", NEGATIVE, ids=lambda x: x["schema"] + "-" + x["code"])
def test_negative_golden_is_refused_by_schema_and_model(record):
    with pytest.raises(SchemaError):
        Draft202012Validator(schema_for(record["schema"])).validate(record["value"])
    with pytest.raises(ValidationError):
        SCHEMA_MODELS[record["schema"]].model_validate(record["value"])


@pytest.mark.parametrize("key", ["owner", "owner_user_id", "owner_pseudonym", "site", "channel_id", "source_revision", "job_id"])
def test_client_identity_is_refused_even_when_it_matches_trusted_binding(key):
    value = vector("client_submission")
    value[key] = "TEST-native-derived-identity"
    with pytest.raises(ValidationError):
        SCHEMA_MODELS["client_submission"].model_validate(value)


@pytest.mark.parametrize("record", HMAC["vectors"], ids=lambda v: v["input"]["key_id"])
def test_hmac_golden_exactly_matches_existing_signer(record):
    args = record["input"]
    body = base64.b64decode(record["body_b64"])
    canonical = canonical_hmac(body=body, **args)
    assert canonical == record["canonical"]
    assert not canonical.endswith("\n")
    assert hmac_signature(canonical, bytes.fromhex(HMAC["test_key_hex"])) == record["signature_b64"]
    from urllib.parse import urlsplit
    target = urlsplit(args["target_uri"])
    key = ServiceKey(args["key_id"], ServicePurpose(args["purpose"]), args["site"], bytes.fromhex(HMAC["test_key_hex"]))
    headers = sign_http_request(
        ServiceAuthRequest(args["method"], target.scheme, args["authority"], target.path, target.query, {}, body),
        key=key, owner_user_id=args["owner"], channel_id=args["channel"], nonce=args["nonce"],
        created=datetime.fromtimestamp(args["created"], UTC), signature_ttl_seconds=args["expires"] - args["created"],
    )
    assert headers["Signature"] == "pyhms=:" + record["signature_b64"] + ":"
    assert headers["Signature-Input"] == "pyhms=" + canonical.split('"@signature-params": ')[1]


@pytest.mark.parametrize("field,value", [
    ("method", "GET"), ("authority", "wrong.invalid"), ("target_uri", "https://wrong.invalid/"),
    ("purpose", "result-write"), ("site", "other.invalid"), ("owner", "p-other"),
    ("channel", "dm-other"), ("nonce", "TEST-nonce-other-0000"), ("created", 1),
    ("key_id", "TEST-other-key"),
])
def test_hmac_every_security_claim_changes_signature_or_is_rejected(field, value):
    record = HMAC["vectors"][0]
    args = {**record["input"], field: value}
    try:
        canonical = canonical_hmac(body=base64.b64decode(record["body_b64"]), **args)
    except ContractRefusal:
        return
    assert hmac_signature(canonical, bytes.fromhex(HMAC["test_key_hex"])) != record["signature_b64"]


@pytest.mark.parametrize("case", SEMANTICS["permit_starts"])
def test_permit_expiry_is_exclusive_and_single_use(case):
    permit = StagePermit.model_validate(vector("stage_permit"))
    kwargs = dict(now_ms=case["at_ms"], binding=permit.binding, stage=permit.stage, digest=permit.dependency_hash, consumer=permit.consumer, used=case["used"])
    if case["code"]:
        with pytest.raises(ContractRefusal) as error:
            validate_start(permit, **kwargs)
        assert error.value.code == case["code"]
    else:
        validate_start(permit, **kwargs)


@pytest.mark.parametrize("window", [0, -1, 1001])
def test_permit_invalid_start_window_refused(window):
    permit = vector("stage_permit")
    permit["start_before_ms"] = permit["issued_at_ms"] + window
    with pytest.raises(ValidationError):
        StagePermit.model_validate(permit)


@pytest.mark.parametrize("change", ["binding", "stage", "dependency_hash", "consumer"])
def test_permit_cannot_move_between_jobs_stages_dependencies_or_consumers(change):
    permit = StagePermit.model_validate(vector("stage_permit"))
    args = dict(binding=permit.binding, stage=permit.stage, digest=permit.dependency_hash, consumer=permit.consumer, now_ms=permit.issued_at_ms, used=False)
    if change == "binding":
        args["binding"] = permit.binding.model_copy(update={"source_revision": 2})
    else:
        args[{"dependency_hash":"digest"}.get(change,change)] = "other"
    with pytest.raises(ContractRefusal, match="dependency_mismatch"):
        validate_start(permit, **args)


def test_idempotent_business_replay_is_distinct_from_changed_payload():
    golden = SEMANTICS["idempotency"]
    original = vector("control_request")
    assert idempotency_key(site=original["site"], purpose="jobs", event_type="submit", identity="msg-test-a", revision=1) == golden["key"]
    assert replay_outcome(original_digest=None, incoming_digest=golden["digest"]) == "accepted"
    assert replay_outcome(original_digest=golden["digest"], incoming_digest=golden["digest"]) == "duplicate"
    with pytest.raises(ContractRefusal, match="idempotency_conflict"):
        replay_outcome(original_digest=golden["digest"], incoming_digest=golden["changed_digest"])


def test_tuple_filter_cannot_form_cross_semester_cartesian_product():
    scope = TupleFilter.model_validate(vector("tuple_filter"))
    generated = qdrant_filter(scope)
    assert generated == SEMANTICS["tuple_filter"]
    def matches(payload):
        return any(all(payload.get(c["key"]) == c["match"]["value"] for c in term["must"]) for term in generated["should"])
    assert all(matches(t.model_dump()) for t in scope.any_of)
    assert not matches(SEMANTICS["tuple_negative"])
    with pytest.raises(ValidationError):
        TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=[{**scope.any_of[0].model_dump(), "site":"other.invalid"}])
    with pytest.raises(ValidationError):
        TupleFilter(site=scope.site, owner_pseudonym=scope.owner_pseudonym, any_of=[{"kind":"private","site":scope.site,"owner_pseudonym":"other","resource_id":"res-a","resource_version":1}])


def test_manifest_binds_all_dependencies_not_model_citations():
    manifest = PromptManifest.model_validate(vector("prompt_manifest"))
    changed = manifest.model_copy(update={"dependencies": manifest.dependencies[:-1]})
    assert dependency_hash(manifest) != dependency_hash(changed)
    result = EncryptedResult.model_validate(vector("encrypted_result"))
    validate_result_digests(result)
    with pytest.raises(ContractRefusal, match="dependency_mismatch"):
        validate_result_digests(result.model_copy(update={"manifest": changed}))


@pytest.mark.parametrize("kind", ["history", "summary", "image"])
def test_a0_rejects_deferred_prompt_inputs(kind):
    manifest = vector("prompt_manifest")
    entry = deepcopy(manifest["dependencies"][1])
    entry.update(dependency_id="deferred-a", kind=kind, derived_from=["question-a"])
    manifest["dependencies"].append(entry)
    with pytest.raises(ValidationError, match="profile_disabled"):
        PromptManifest.model_validate(manifest)


def test_encrypted_result_real_aead_vector_and_aad_binding():
    result = EncryptedResult.model_validate(vector("encrypted_result"))
    key = bytes.fromhex(SEMANTICS["vault_test_key_hex"])
    cipher = base64.b64decode(result.ciphertext_b64)
    nonce = base64.b64decode(result.nonce_b64)
    assert AESGCM(key).decrypt(nonce, cipher, result_aad(result)) == b"Synthetic encrypted answer"
    changed = result.model_copy(update={"binding": result.binding.model_copy(update={"source_revision": 2})})
    with pytest.raises(InvalidTag):
        AESGCM(key).decrypt(nonce, cipher, result_aad(changed))
    with pytest.raises(ValidationError):
        EncryptedResult.model_validate({**vector("encrypted_result"), "expires_at_ms": result.created_at_ms + 30*86400*1000 + 1})


@pytest.mark.parametrize("name,limit,validator", [("control_request",CONTROL_BYTES,validate_control_bytes),("control_response",CONTROL_BYTES,validate_response_bytes),("inference_request",INFERENCE_BYTES,validate_inference_bytes)])
def test_exact_transport_byte_ceiling(name, limit, validator):
    raw = canonical_json(vector(name))
    padded = raw + b" " * (limit-len(raw))
    validator(padded)
    with pytest.raises(ContractRefusal, match="size_limit"):
        validator(padded+b" ")


def test_control_event_cap_and_key_purpose_and_owner_binding():
    request = vector("control_request")
    event = request["events"][0]
    request["events"] = [{**event,"event_id":f"event-{i}"} for i in range(26)]
    with pytest.raises(ValidationError):
        ControlRequest.model_validate(request)
    request = vector("control_request")
    request["purpose"] = "library-admin"
    with pytest.raises(ValidationError, match="purpose_denied"):
        ControlRequest.model_validate(request)
    model = ControlRequest.model_validate(vector("control_request"))
    validate_control_principal(model,site=model.site,purpose=model.purpose,owner="p-test-a",channel="dm-test-a")
    with pytest.raises(ContractRefusal, match="not_authorized"):
        validate_control_principal(model,site=model.site,purpose=model.purpose,owner="p-test-b",channel="dm-test-a")


def test_response_must_match_original_poll_request_and_native_owner():
    request = ControlRequest.model_validate(vector("control_request"))
    response = ControlResponse.model_validate(vector("control_response"))
    raw = canonical_json(request.model_dump(mode="json"))
    validate_response_binding(response,request=request,request_body=raw,owner="p-test-a",channel="dm-test-a")
    for changes in [{"poll_nonce":"TEST-incorrect-poll-nonce"},{"request_digest":"f"*64},{"acks":[]},{"site":"other.invalid"}]:
        with pytest.raises(ContractRefusal, match="response_mismatch"):
            validate_response_binding(response.model_copy(update=changes),request=request,request_body=raw,owner="p-test-a",channel="dm-test-a")
    with pytest.raises(ContractRefusal, match="response_mismatch"):
        validate_response_binding(response,request=request,request_body=raw,owner="p-test-b",channel="dm-test-a")


@pytest.mark.parametrize("body", [b'{"a":1,"a":2}',b'{"a":NaN}',b'{"a":1.0}',b'\xff',b'[] trailing'])
def test_ambiguous_or_non_utf8_json_is_refused(body):
    with pytest.raises(ContractRefusal, match="invalid_contract"):
        parse_json(body)


def test_inference_permit_cannot_authorize_a_substituted_prompt():
    inference = vector("inference_request")
    inference.update(prompt="Substituted prompt",prompt_digest=sha256(b"Substituted prompt"))
    with pytest.raises(ContractRefusal, match="dependency_mismatch"):
        validate_inference_bytes(canonical_json(inference))
    inference = vector("inference_request")
    inference["permit"]["binding"]["source_revision"] = 2
    with pytest.raises(ValidationError, match="dependency_mismatch"):
        InferenceRequest.model_validate(inference)


def test_contract_runtime_has_no_imports_from_application_or_bridge():
    for path in CONTRACTS.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            imports = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""] if isinstance(node, ast.ImportFrom) else []
            assert all(not x.startswith(("scr", "bridge", "raven_chat_bridge")) for x in imports), path


@pytest.mark.parametrize("name", ["control_request", "control_response", "stage_permit", "prompt_manifest", "encrypted_result", "inference_request", "file_response", "refusal"])
def test_missing_or_unknown_contract_version_is_refused_before_acceptance(name):
    data = vector(name)
    del data["contract"]
    with pytest.raises(ValidationError):
        SCHEMA_MODELS[name].model_validate(data)
    with pytest.raises(SchemaError):
        Draft202012Validator(schema_for(name)).validate(data)
    data["contract"] = "legacy-unverified"
    with pytest.raises(ValidationError):
        SCHEMA_MODELS[name].model_validate(data)


def test_submit_requires_explicit_native_access_contract_and_correct_question_digest():
    request = vector("control_request")
    del request["events"][0]["job"]["scope"]["contract"]
    with pytest.raises(ValidationError):
        ControlRequest.model_validate(request)
    request = vector("control_request")
    request["events"][0]["job"]["question"] = "Changed source revision text"
    with pytest.raises(ValidationError, match="dependency_mismatch"):
        ControlRequest.model_validate(request)
