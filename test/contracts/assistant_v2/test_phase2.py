"""Phase-2 contract security and legacy wire/hash compatibility; no runtime IO."""
from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from jsonschema import ValidationError as SchemaError
from pydantic import ValidationError

from contracts.assistant_v2.generate_schemas import schema_for
from contracts.assistant_v2.models import SCHEMA_MODELS, PromptManifest
from contracts.assistant_v2.phase2 import (
    IMAGE_BYTES,
    PDF_BYTES,
    PHASE2_REVISION,
    PHASE2_SCHEMA_MODELS,
    REFUSAL_REASONS,
    Capabilities,
    ImageInput,
    Phase2Code,
    Phase2Inputs,
    Phase2PromptManifest,
    Phase2Refusal,
    Phase2RefusalError,
    PrivateResource,
    phase2_dependency_hash,
    validate_phase2_client,
    validate_phase2_dependencies,
    validate_phase2_live,
)
from contracts.assistant_v2.rules import canonical_json, dependency_hash
from contracts.assistant_v2.vectors.build_phase2_vectors import NOW, records

CONTRACTS = Path(__file__).resolve().parents[3] / "contracts/assistant_v2"
GOLDEN = json.loads((CONTRACTS / "vectors/phase2.json").read_text())
LEGACY = json.loads((CONTRACTS / "vectors/valid.json").read_text())
BY_NAME = {v["name"]: v for v in GOLDEN["valid"]}


def vector(name):
    return deepcopy(BY_NAME[name]["value"])


def negative_value(record):
    value = vector(record["base"])
    for change in record["changes"]:
        parent = value
        for part in change["path"][:-1]:
            parent = parent[part]
        key = change["path"][-1]
        if change["op"] == "delete":
            del parent[key]
        else:
            parent[key] = deepcopy(change["value"])
    return value


@pytest.mark.parametrize("record", GOLDEN["valid"], ids=lambda v: v["name"])
def test_phase2_valid_golden_schema_and_model(record):
    schema = schema_for(record["schema"])
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(record["value"])
    PHASE2_SCHEMA_MODELS[record["schema"]].model_validate(record["value"])


@pytest.mark.parametrize("name", PHASE2_SCHEMA_MODELS)
def test_phase2_schema_drift_and_local_references(name):
    schema = json.loads((CONTRACTS / f"schemas/{name}.schema.json").read_text())
    assert schema == schema_for(name)
    assert '"$ref": "http' not in json.dumps(schema)
    assert any(v["schema"] == name for v in GOLDEN["valid"])


@pytest.mark.parametrize("record", GOLDEN["negative"], ids=lambda v: v["name"])
def test_phase2_negative_golden_contracts(record):
    value = negative_value(record)
    schema = Draft202012Validator(schema_for(record["schema"]))
    if record["structural"]:
        with pytest.raises(SchemaError):
            schema.validate(value)
    else:
        # JSON Schema does not replace the mandatory relational validators.
        schema.validate(value)
    if record["code"] == "client_owner_forbidden":
        with pytest.raises(Phase2RefusalError) as exc:
            validate_phase2_client(value)
        assert exc.value.code == Phase2Code.CLIENT_OWNER_FORBIDDEN
    with pytest.raises(ValidationError) as exc:
        PHASE2_SCHEMA_MODELS[record["schema"]].model_validate(value)
    if record["code"] not in {"invalid_contract", "client_owner_forbidden"}:
        assert record["code"] in str(exc.value)


def test_phase2_vectors_reproduce_and_manifest_digest_is_fixed():
    assert records() == GOLDEN
    manifest = Phase2PromptManifest.model_validate(vector("phase2_prompt_manifest"))
    assert phase2_dependency_hash(manifest) == GOLDEN["manifest_hash"]


def test_extended_defaults_do_not_enable_any_feature():
    inputs = Phase2Inputs.model_validate(vector("extended-defaults-off"))
    assert inputs.profile == "extended"
    assert not any(inputs.capabilities.model_dump().values())
    assert not inputs.private_resources and not inputs.images and not inputs.memory_facts
    assert inputs.history is None and inputs.selection is None
    for capabilities in ({}, {"selection": True}):
        enabled = Capabilities.model_validate(capabilities)
        assert not enabled.private_resources and not enabled.images and not enabled.history and not enabled.memory


@pytest.mark.parametrize("kind", ["history", "summary", "image", "private"])
def test_legacy_extended_label_never_authorizes_deferred_inputs(kind):
    raw = deepcopy(next(v["value"] for v in LEGACY if v["schema"] == "prompt_manifest"))
    raw["profile"] = "extended"
    dependency = deepcopy(raw["dependencies"][1])
    dependency.update(dependency_id="TEST-deferred", derived_from=[raw["dependencies"][0]["dependency_id"]])
    if kind == "private":
        dependency["resource"] = vector("phase2_private_resource")["resource"]
    else:
        dependency["kind"] = kind
    raw["dependencies"].append(dependency)
    with pytest.raises(ValidationError, match="profile_disabled"):
        PromptManifest.model_validate(raw)


@pytest.mark.parametrize("name", ["control_request", "prompt_manifest", "inference_request", "encrypted_result"])
def test_old_consumers_refuse_unnegotiated_phase2_fields(name):
    raw = deepcopy(next(v["value"] for v in LEGACY if v["schema"] == name))
    raw["phase2_inputs"] = vector("phase2_inputs")
    with pytest.raises(ValidationError):
        SCHEMA_MODELS[name].model_validate(raw)
    with pytest.raises(SchemaError):
        Draft202012Validator(schema_for(name)).validate(raw)


@pytest.mark.parametrize("record", [v for v in LEGACY if v["schema"] == "prompt_manifest"])
def test_legacy_manifest_bytes_and_hash_stay_identical(record):
    manifest = PromptManifest.model_validate(record["value"])
    assert canonical_json(manifest.model_dump(mode="json")) == canonical_json(record["value"])
    assert dependency_hash(manifest) != GOLDEN["manifest_hash"]


@pytest.mark.parametrize("path", [
    ["inputs", "selection", "revision"], ["inputs", "selection", "choice", "chapter_id"],
    ["inputs", "memory_facts", 0, "revocation_revision"], ["inputs", "memory_facts", 0, "expires_at_ms"],
    ["inputs", "images", 0, "source_digest"], ["inputs", "private_resources", 0, "generation"],
    ["dependencies", 2, "digest"], ["pins", "policy_digest"],
])
def test_hash_binds_every_selection_input_and_revocation_field(path):
    raw = vector("phase2_prompt_manifest")
    original = Phase2PromptManifest.model_validate(raw)
    parent = raw
    for part in path[:-1]:
        parent = parent[part]
    prior = parent[path[-1]]
    parent[path[-1]] = prior - 1 if path[-1] == "expires_at_ms" else prior + 1 if isinstance(prior, int) else "f" * 64 if path[-1].endswith("digest") else "TEST-other"
    changed = Phase2PromptManifest.model_validate(raw)
    assert phase2_dependency_hash(changed) != phase2_dependency_hash(original)


@pytest.mark.parametrize("model,name,limits", [
    (PrivateResource, "phase2_private_resource", {"byte_length": PDF_BYTES, "page_count": 200}),
    (ImageInput, "phase2_image", {"byte_length": IMAGE_BYTES, "source_byte_length": IMAGE_BYTES,
                                "source_width": 4000, "source_height": 3000, "width": 4000, "height": 3000}),
])
def test_exact_resource_limits_are_inclusive(model, name, limits):
    raw = vector(name)
    raw.update(limits)
    model.model_validate(raw)


def live_args(inputs):
    return dict(binding=inputs.binding, thread_id=inputs.thread_id, course_id=inputs.course_id, enabled=inputs.capabilities,
                now_ms=NOW, selection_revision=inputs.selection.revision)


def test_fresh_operator_policy_and_selection_compare_fail_closed():
    inputs = Phase2Inputs.model_validate(vector("phase2_inputs"))
    args = live_args(inputs)
    validate_phase2_live(inputs, **args)
    cases = [({"enabled": Capabilities()}, Phase2Code.PROFILE_DISABLED),
             ({"thread_id": "TEST-other"}, Phase2Code.NOT_AUTHORIZED),
             ({"course_id": "TEST-other-course"}, Phase2Code.NOT_AUTHORIZED),
             ({"binding": inputs.binding.model_copy(update={"owner_pseudonym": "TEST-other"})}, Phase2Code.NOT_AUTHORIZED),
             ({"selection_revision": 2}, Phase2Code.STALE_REVISION),
             ({"selection_revision": None}, Phase2Code.STALE_REVISION)]
    for changes, expected in cases:
        with pytest.raises(Phase2RefusalError) as exc:
            validate_phase2_live(inputs, **{**args, **changes})
        assert exc.value.code == expected


@pytest.mark.parametrize("feature,path", [("private_resources", ["private_resources", 0]), ("images", ["images", 0]),
                                        ("history", ["history", "entries", 0]), ("memory", ["memory_facts", 0])])
def test_retained_inputs_expire_exclusively_without_retry_ttl_reset(feature, path):
    raw = vector("phase2_inputs")
    item = raw
    for part in path:
        item = item[part]
    item["expires_at_ms"] = NOW + 1
    inputs = Phase2Inputs.model_validate(raw)
    args = live_args(inputs)
    validate_phase2_live(inputs, **args)
    for now_ms in (NOW - 1, NOW + 1):
        with pytest.raises(Phase2RefusalError) as exc:
            validate_phase2_live(inputs, **{**args, "now_ms": now_ms})
        assert exc.value.code == Phase2Code.DEADLINE_EXCEEDED
        if now_ms == NOW + 1:
            assert exc.value.feature == feature


def test_revoked_ancestor_or_missing_fact_state_refuses_all_dependent_memory():
    manifest = Phase2PromptManifest.model_validate(vector("phase2_prompt_manifest"))
    authorized = frozenset(d.dependency_id for d in manifest.dependencies)
    fact = manifest.inputs.memory_facts[0]
    states = {fact.fact_id: fact.revocation_revision}
    validate_phase2_dependencies(manifest, authorized_dependency_ids=authorized, memory_revocation_revisions=states)
    for current in ({}, {fact.fact_id: fact.revocation_revision + 1}):
        with pytest.raises(Phase2RefusalError) as exc:
            validate_phase2_dependencies(manifest, authorized_dependency_ids=authorized, memory_revocation_revisions=current)
        assert exc.value.code == Phase2Code.MEMORY_REVOKED
    # Model citations are irrelevant: revoke any actual ancestor, including one
    # used only by a history summary/fact, and the next checkpoint denies it.
    for dependency in manifest.dependencies:
        with pytest.raises(Phase2RefusalError) as exc:
            validate_phase2_dependencies(manifest, authorized_dependency_ids=authorized - {dependency.dependency_id},
                                         memory_revocation_revisions=states)
        assert exc.value.code == Phase2Code.NOT_AUTHORIZED


@pytest.mark.parametrize("feature,code", [(feature, code) for feature, codes in REFUSAL_REASONS.items() for code in codes])
def test_every_defined_refusal_is_closed_and_has_no_free_text(feature, code):
    refusal = Phase2Refusal(contract=PHASE2_REVISION, feature=feature, code=code, request_id="TEST-request", retryable=False)
    assert refusal.code == code
    with pytest.raises(ValidationError):
        Phase2Refusal.model_validate({**refusal.model_dump(), "detail": "untrusted payload"})


@pytest.mark.parametrize("name,field", [("phase2_image", "reencoded"), ("phase2_image", "exif_stripped"),
                                      ("phase2_image", "animated"), ("phase2_memory_fact", "approved")])
def test_integer_boolean_claims_do_not_match_schema_or_validator(name, field):
    raw = vector(name)
    raw[field] = int(raw[field])
    with pytest.raises(ValidationError):
        PHASE2_SCHEMA_MODELS[name].model_validate(raw)
    with pytest.raises(SchemaError):
        Draft202012Validator(schema_for(name)).validate(raw)


@pytest.mark.parametrize("feature", ["facade", "stream", "shared_cache", "tracing", "tools"])
def test_uncontracted_capabilities_are_absent_and_refused(feature):
    with pytest.raises(ValidationError):
        Capabilities.model_validate({feature: True})


def test_phase2_retirement_map_covers_features_and_keeps_legacy_routes_retired():
    records = json.loads((CONTRACTS / "retired_routes.json").read_text())
    phase2 = records["phase2_contract"]
    assert phase2["revision"] == PHASE2_REVISION
    assert phase2["revives_legacy_routes"] is False
    assert set(phase2["consumers"]) == set(REFUSAL_REASONS)
    assert "WP2-DELETE" in phase2["consumers"]["private_resources"]
    for replacement in phase2["replacement_tests"]:
        path, _ = replacement.split("::")
        assert (CONTRACTS.parents[1] / path).is_file()
    assert all(r["status"] == "removed" for r in records["exposures"]
               if r["source"] == "bridge/raven_chat_bridge/api.py")


def test_omitted_picker_never_removes_single_course_binding():
    raw = vector("phase2_prompt_manifest")
    raw["inputs"]["selection"] = None
    raw["inputs"]["capabilities"]["selection"] = False
    Phase2PromptManifest.model_validate(raw)
    raw["dependencies"][1]["resource"]["course_id"] = "TEST-other-course"
    with pytest.raises(ValidationError, match="not_authorized"):
        Phase2PromptManifest.model_validate(raw)
