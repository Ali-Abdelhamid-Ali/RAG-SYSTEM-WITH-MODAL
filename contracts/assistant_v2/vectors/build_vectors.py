"""Deterministic synthetic fixtures; TEST keys only, no network or app imports."""
from __future__ import annotations

import base64
import json
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from contracts.assistant_v2.models import (
    GENERAL_TEMPLATE,
    GENERAL_TEMPLATE_DIGEST,
    GENERAL_TEMPLATE_VERSION,
    Binding,
    ControlRequest,
    ControlResponse,
    EncryptedResult,
    InferenceRequest,
    PromptManifest,
    StagePermit,
    TupleFilter,
)
from contracts.assistant_v2.rules import canonical_hmac, canonical_json, dependency_hash, hmac_signature, idempotency_key, qdrant_filter, result_aad, sha256

DEST = Path(__file__).parent
TEST_HMAC_KEY = b"TEST-ONLY-assistant-v2-hmac-key-00"
TEST_VAULT_KEY = bytes(range(32))  # TEST ONLY
NOW = 1_792_361_600_000


def write(name: str, value: object) -> None:
    (DEST / name).write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main() -> None:
    binding = Binding(site="university.invalid", owner_pseudonym="p-test-a", channel_id="dm-test-a", source_id="msg-test-a", source_revision=1, job_id="job-test-a")
    academic = {"kind": "academic", "site": binding.site, "resource_id": "res-a", "resource_version": 1, "course_id": "course-a", "lesson_id": "lesson-a", "placement_id": "placement-a", "semester_id": "semester-a"}
    pins = {k: sha256(k.encode()) for k in ["model_digest", "tokenizer_digest", "image_digest", "template_digest", "policy_digest", "embedding_digest", "reranker_digest"]}
    pins.update(template_version="template-1", policy_version="policy-1")
    manifest = PromptManifest.model_validate({"contract":"assistant-v2", "binding": binding.model_dump(), "dependencies": [
        {"dependency_id": "question-a", "kind": "question", "digest": sha256(b"Synthetic test question"), "version": 1},
        {"dependency_id": "chunk-a", "kind": "chunk", "digest": sha256(b"Synthetic authorized chunk"), "version": 1, "resource": academic},
    ], "assembled_prompt_digest": sha256(b"Synthetic minimized prompt"), "pins": pins, "deployment": {"workspace_id": "TEST-workspace", "app_id": "TEST-app", "deployment_id": "TEST-deployment", "compute_region": "TEST-compute-region", "routing_region": "TEST-routing-region", "data_class": "TEST-approved-class", "approval_version": "TEST-approval-1"}})
    digest = dependency_hash(manifest)
    permit = StagePermit(contract="assistant-v2", permit_id="permit-a", checkpoint_id="checkpoint-a", binding=binding, stage="generation", dependency_hash=digest, policy_version="policy-1", issued_at_ms=NOW, start_before_ms=NOW+1000, consumer="gateway")
    result = EncryptedResult(contract="assistant-v2", event_id="result-event-a", result_id="result-a", binding=binding, manifest=manifest, dependency_hash=digest, key_id="TEST-vault-key", nonce_b64=base64.b64encode(b"TESTnonce000").decode(), ciphertext_b64="AAAA", ciphertext_digest=sha256(b""), aad_digest=sha256(b""), created_at_ms=NOW, expires_at_ms=NOW+86_400_000)
    aad = result_aad(result)
    encrypted = AESGCM(TEST_VAULT_KEY).encrypt(b"TESTnonce000", b"Synthetic encrypted answer", aad)
    result = result.model_copy(update={"aad_digest": sha256(aad), "ciphertext_b64": base64.b64encode(encrypted).decode(), "ciphertext_digest": sha256(encrypted)})
    idem = idempotency_key(site=binding.site, purpose="jobs", event_type="submit", identity=binding.source_id, revision=1)
    event = {"type": "submit", "event_id": "submit-a", "idempotency_key": idem, "job": {"binding": binding.model_dump(), "question": "Synthetic test question", "question_digest": sha256(b"Synthetic test question"), "course_id": "course-a", "scope": {"contract":"lms-access-v1", "policy_version": "policy-1", "checked_at_ms": NOW, "allowed": [academic]}, "deadline_ms": NOW+30_000}}
    control = ControlRequest(contract="assistant-v2", site=binding.site, purpose="jobs", poll_nonce="TEST-poll-nonce-0001", events=[event])
    response = ControlResponse(contract="assistant-v2", site=binding.site, poll_nonce=control.poll_nonce, request_digest=sha256(canonical_json(control.model_dump(mode="json"))), cursor="cursor-a", acks=[{"event_id": "submit-a", "idempotency_key": idem, "outcome": "accepted"}], events=[result], more=False)
    inference = InferenceRequest(contract="assistant-v2", request_id="inference-a", manifest=manifest, dependency_hash=digest, permit=permit, prompt="Synthetic minimized prompt", prompt_digest=sha256(b"Synthetic minimized prompt"), deadline_ms=NOW+30_000)
    other = {**academic, "resource_id": "res-b", "lesson_id": "lesson-b", "placement_id": "placement-b", "semester_id": "semester-b"}
    scope = TupleFilter(site=binding.site, owner_pseudonym=binding.owner_pseudonym, any_of=[academic, other])
    receipt = {"event_id": "result-event-a", "result_id": "result-a", "binding": binding.model_dump(), "dependency_hash": digest, "vault_id": "vault-a", "card_id": "card-a", "committed_at_ms": NOW+2000, "outcome": "stored"}
    catalog = {"catalog_id": "catalog-a", "catalog_version": 1, "resource": academic, "source_digest": sha256(b"TEST PDF"), "byte_length": 8, "page_count": 1, "upload_id": "upload-a", "part_count": 1, "generation": 1}
    catalog_request = ControlRequest(contract="assistant-v2", site=binding.site, purpose="library-admin", poll_nonce="TEST-poll-nonce-0002", events=[{"type":"catalog", "event_id":"catalog-event-a", "idempotency_key": idempotency_key(site=binding.site,purpose="library-admin",event_type="catalog",identity="catalog-a",revision=1), "catalog":catalog}])
    decision = {"checkpoint_id": permit.checkpoint_id, "binding": binding.model_dump(), "stage": permit.stage, "dependency_hash": digest, "outcome": "allow", "permit": permit.model_dump(mode="json")}
    decisions = ControlRequest(contract="assistant-v2", site=binding.site,purpose="chat-metadata",poll_nonce="TEST-poll-nonce-0003",events=[{"type":"decision","event_id":"decision-a","idempotency_key": idempotency_key(site=binding.site,purpose="chat-metadata",event_type="decision",identity="checkpoint-a",revision=1),"decision":decision}])
    part = {"site": binding.site,"upload_id":"upload-a","part_no":0,"catalog_version":1,"generation":1,"byte_length":8,"digest":sha256(b"TEST PDF")}
    records = [("control_request", control.model_dump(mode="json")), ("control_request",catalog_request.model_dump(mode="json")), ("control_request",decisions.model_dump(mode="json")), ("control_response", response.model_dump(mode="json")), ("prompt_manifest", manifest.model_dump(mode="json")), ("stage_permit", permit.model_dump(mode="json")), ("encrypted_result", result.model_dump(mode="json")), ("inference_request", inference.model_dump(mode="json")), ("tuple_filter", scope.model_dump(mode="json")), ("file_part",part), ("file_part_receipt",{"part":part,"outcome":"accepted","received_parts":[0]}), ("file_response",{"contract":"assistant-v2","site":binding.site,"poll_nonce":"TEST-file-signature-nonce-0001","request_digest":sha256(b"TEST PDF"),"receipt":{"part":part,"outcome":"accepted","received_parts":[0]}}), ("client_submission",{"question":"Synthetic test question","course_id":"course-a"}), ("refusal",{"contract":"assistant-v2", "code":"not_authorized","request_id":"request-a","retryable":False}), ("receipt",receipt)]
    # Keep historical vectors byte-identical; add the negotiated revision.
    general_pins = {**manifest.pins.model_dump(mode="json"), "template_version": GENERAL_TEMPLATE_VERSION,
                    "template_digest": GENERAL_TEMPLATE_DIGEST}
    general_prompt = GENERAL_TEMPLATE + canonical_json({"answer_mode": "general", "question": "Synthetic test question"}).decode()
    for reason in ("search_no_evidence", "course_no_resources"):
        general = PromptManifest.model_validate({**manifest.model_dump(mode="json"), "answer_mode": "general",
            "no_evidence_reason": reason, "decision_policy_version": "general-v1", "course_id": "course-a",
            "pins": general_pins, "assembled_prompt_digest": sha256(general_prompt.encode()),
            "dependencies": [{"dependency_id": binding.source_id, "kind": "question", "version": 1,
                              "digest": sha256(b"Synthetic test question")}]})
        general_digest = dependency_hash(general)
        gp = permit.model_copy(update={"dependency_hash": general_digest})
        gr = result.model_copy(update={"manifest": general, "dependency_hash": general_digest,
                                      "nonce_b64": base64.b64encode(b"TESTnonce001").decode()})
        general_aad = result_aad(gr)
        cipher = AESGCM(TEST_VAULT_KEY).encrypt(b"TESTnonce001", b"Synthetic general answer", general_aad)
        gr = gr.model_copy(update={"aad_digest": sha256(general_aad), "ciphertext_b64": base64.b64encode(cipher).decode(),
                                   "ciphertext_digest": sha256(cipher)})
        gi = inference.model_copy(update={"manifest": general, "dependency_hash": general_digest, "permit": gp,
                                           "prompt": general_prompt, "prompt_digest": sha256(general_prompt.encode())})
        records.extend([("prompt_manifest", general.model_dump(mode="json")), ("encrypted_result", gr.model_dump(mode="json")),
                        ("inference_request", gi.model_dump(mode="json"))])
    course_job = {**event["job"], "general_answer_policy": "general-v1", "status_protocol": "question-card-v1",
                  "scope": {"contract": "course-question-v1", "course_id": "course-a", "policy_version": "policy-1",
                            "checked_at_ms": NOW, "catalog_complete": True}}
    records.append(("control_request", {**control.model_dump(mode="json"), "events": [{**event, "job": course_job}]}))
    for phase, sequence in (("searching", 12), ("warming", 13), ("generating", 14)):
        records.append(("control_response", {**response.model_dump(mode="json"), "events": [
            {"type": "status", "event_id": "status-" + phase, "binding": binding.model_dump(mode="json"),
             "status": phase, "sequence": sequence}]}))
    records.append(("control_response", {**response.model_dump(mode="json"), "events": [
        {"type": "checkpoint", "event_id": "general-checkpoint-event", "checkpoint_id": "general-checkpoint",
         "binding": binding.model_dump(mode="json"), "stage": "generation", "dependency_hash": general_digest,
         "dependencies": general.model_dump(mode="json")["dependencies"], "manifest": general.model_dump(mode="json"),
         "requested_at_ms": NOW, "deadline_ms": NOW+30000}]}))
    # Deployment revision: approved capacity is authenticated manifest metadata.
    for minimum in (0, 1):
        for maximum in (1, 2, 4):
            capacity = {**manifest.model_dump(mode="json"), "deployment": {
                **manifest.deployment.model_dump(mode="json"), "min_containers": minimum,
                "max_containers": maximum, "cold_start_policy": "min0-snapshot-wake",
                "cold_start_approval_version": "TEST-capacity-approval-1"}}
            records.append(("prompt_manifest", PromptManifest.model_validate(capacity).model_dump(mode="json")))
    write("valid.json", [{"schema": name, "value": value} for name,value in records])
    write("semantics.json", {"permit_starts": [{"at_ms":NOW-1,"used":False,"code":"permit_not_yet_valid"},{"at_ms":NOW,"used":False,"code":None},{"at_ms":NOW+999,"used":False,"code":None},{"at_ms":NOW+1000,"used":False,"code":"permit_expired"},{"at_ms":NOW,"used":True,"code":"permit_used"}], "idempotency": {"key":idem,"digest":sha256(canonical_json(event)),"changed_digest":sha256(b"changed"),"outcomes":["accepted","duplicate","idempotency_conflict"]}, "tuple_filter":qdrant_filter(scope), "tuple_negative":{**academic,"semester_id":"semester-b"}, "vault_test_key_hex":TEST_VAULT_KEY.hex()})
    signatures=[]
    for i, (purpose,path,query,owner,channel,body) in enumerate([
        ("jobs","/v2/bridge/control","cursor=c%2B1&wait=0",binding.owner_pseudonym,binding.channel_id,canonical_json(control.model_dump(mode="json"))),
        ("library-admin","/v2/bridge/files/upload-a/parts/0","catalog_version=1&generation=1",None,None,b"TEST PDF"),
        ("result-write","/v2/bridge/control","",binding.owner_pseudonym,binding.channel_id,canonical_json(response.model_dump(mode="json"))),
        ("jobs","/v2/bridge/control","value=%2F%2B&x=2&x=1","TEST-طالب","TEST-قناة",b"{}"),
    ]):
        args={"method":"PUT" if "files" in path else "POST","authority":"rag.university.invalid:8443","target_uri":"https://rag.university.invalid:8443"+path+("?"+query if query else ""),"purpose":purpose,"site":binding.site,"owner":owner,"channel":channel,"created":NOW//1000,"expires":NOW//1000+300,"nonce":f"TEST-signature-nonce-{i:04}","key_id":f"TEST-{purpose}-key"}
        canonical=canonical_hmac(body=body,**args)
        signatures.append({"input":args,"body_b64":base64.b64encode(body).decode(),"canonical":canonical,"signature_b64":hmac_signature(canonical,TEST_HMAC_KEY)})
    write("hmac.json", {"test_key_hex":TEST_HMAC_KEY.hex(),"vectors":signatures})
    capacity_negative = []
    for patch in ({"max_containers": 0}, {"max_containers": 3}, {"max_containers": 5},
                  {"max_containers": 1}, {"max_containers": 2}, {"min_containers": 0},
                  {"cold_start_policy": "min0-snapshot-wake"},
                  {"cold_start_approval_version": "TEST-unbound-approval"},
                  {"revision": "assistant-v2-deployment-v999"}):
        capacity_negative.append({"schema": "prompt_manifest", "value": {
            **manifest.model_dump(mode="json"), "deployment": {
                **manifest.deployment.model_dump(mode="json"), **patch}}, "code": "invalid_contract"})
    write("negative.json", capacity_negative + [
        {"schema":"client_submission","value":{"question":"Synthetic","course_id":"course-a","owner_pseudonym":"p-test-b"},"code":"client_owner_forbidden"},
        {"schema":"client_submission","value":{"question":"Synthetic","course_id":"course-a","owner_user_id":"TEST-other"},"code":"client_owner_forbidden"},
        {"schema":"tuple_filter","value":{"site":binding.site,"owner_pseudonym":binding.owner_pseudonym,"any_of":[]},"code":"invalid_contract"},
        {"schema":"file_part","value":{**part,"byte_length":1_048_577},"code":"invalid_contract"},
        {"schema":"stage_permit","value":{**permit.model_dump(mode="json"),"single_use":False},"code":"invalid_contract"},
    ])


if __name__ == "__main__":
    main()
