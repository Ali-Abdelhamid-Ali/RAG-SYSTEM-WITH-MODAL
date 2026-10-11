"""Answer quality at the contract level, with the generation model stubbed.

api-flow-marker: p15-test-answer-quality-v1

Quality here is what the contract promises, not prose quality: citations
name only evidence that was retrieved and authorized for this student; a
model that cites a source it was never sent is refused rather than
delivered; no supporting evidence means a refusal without a model call; and
a withdrawn source stops being cited.
"""
from __future__ import annotations

import json
import re

from sqlalchemy import text

from scr.shared.service_auth import ServicePurpose

from scr.integrations.raven_job_contract import FAILURE_NOTICE_GENERAL
from . import _fakes
from . import _harness as h
from . import _journey as j

STRUCTURED = {
    "RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED": "true",
    "RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED": "true",
}


def _library(start_api, *, structured: bool = True) -> j.JourneyContext:
    api = start_api("native+library", workers=True, env=STRUCTURED if structured else None)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    j.bootstrap(ctx)
    j.submit_document(ctx)
    j.admin_submit_resource(ctx)
    api.settle()
    j.admin_publication(ctx)
    api.settle()
    return ctx


def _ask(ctx: j.JourneyContext, question: str, *, chapter_refs=None, private=True) -> tuple[str, dict]:
    message = ctx.bridge.post(j.CHANNEL_A, question)
    payload = j.job_body(ctx, owner=h.STUDENT_A, channel=j.CHANNEL_A, message_id=message.message_id, question=question,
                         selection=True)
    if chapter_refs is not None:
        payload["library_selection"]["chapter_refs"] = chapter_refs
    if not private:
        payload["library_selection"]["private_resource_ids"] = []
    accepted = j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=j.CHANNEL_A), 202)
    ctx.api.settle()
    status = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, j.CHANNEL_A, message.message_id),
                         owner=h.STUDENT_A, channel=j.CHANNEL_A))
    return message.message_id, {"accepted": accepted, "status": status}


def _answer_requests(ctx: j.JourneyContext) -> list[dict]:
    return [request for request in ctx.gateway.chat_requests if request.get("response_format")]


def test_a_grounded_answer_cites_only_retrieved_authorized_sources(db, start_api):
    ctx = _library(start_api)
    message_id, outcome = _ask(ctx, j.QUESTION_A)
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"]["outcome"] == "model"
    delivered = next(d for d in ctx.bridge.deliveries if d["question_message_id"] == message_id)
    sent = _answer_requests(ctx)[-1]
    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    sent_labels = set(_fakes.source_labels(sent["messages"]))
    assert sent_labels, "no labelled source reached the prompt"
    cited = set(re.findall(r"\[(S[1-9][0-9]*)\]", delivered["reply"]))
    assert cited and cited <= sent_labels, (cited, sent_labels)
    assert "BRAVO-SEVEN" not in prompt and "BRAVO-SEVEN" not in delivered["reply"]
    citations = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, j.CHANNEL_A, message_id),
                            owner=h.STUDENT_A, channel=j.CHANNEL_A))
    labels = {item["label"] for item in citations["citations"]}
    assert cited <= labels, "a label the answer cites has no citation record"
    assert labels <= sent_labels, "a citation names a source that was never sent to the model"
    assert {item["title"] for item in citations["citations"]} <= {"My cardiology notes", "Heart failure guideline"}


def test_a_model_citing_a_source_it_was_never_sent_is_refused_not_delivered(db, start_api):
    ctx = _library(start_api)
    before = len(_answer_requests(ctx))
    ctx.gateway.script.mode = "cite_unsent"
    try:
        message_id, outcome = _ask(ctx, "Which drug class reduces mortality?")
    finally:
        ctx.gateway.script.mode = "echo"
    assert outcome["status"]["status"] == "failed", outcome
    # The refused answer is never delivered.  Since 2026-10-11 the thread gets
    # the closed Arabic failure notice instead, through the same callback.
    delivered = [d["reply"] for d in ctx.bridge.deliveries if d["question_message_id"] == message_id]
    assert delivered == [FAILURE_NOTICE_GENERAL], "a fabricated citation was delivered"
    assert "S99" not in delivered[0]
    assert len(_answer_requests(ctx)) == before + 1, "a contract failure must not schedule another paid call"
    citations = j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, j.CHANNEL_A, message_id),
                       owner=h.STUDENT_A, channel=j.CHANNEL_A)
    assert citations.status_code == 404


def test_no_supporting_evidence_is_refused_without_a_model_call(db, start_api):
    ctx = _library(start_api)
    empty = j.ok(j.moderator(ctx, "POST", "/v1/admin/academic-resources/chapters",
                             json_body={"course_ref": h.COURSE_REF, "parent_alias": "course:api-flow", "title": "Empty"}), 201)
    before = len(ctx.gateway.chat_requests)
    message_id, outcome = _ask(ctx, "What does the empty chapter say about valves?", chapter_refs=[empty["local_alias"]],
                               private=False)
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"] == {"outcome": "no_context", "finish_reason": None, "fallback_status": "no_context"}
    answer_calls = [r for r in ctx.gateway.chat_requests[before:] if r.get("max_tokens", 0) and r.get("response_format")]
    assert answer_calls == [], "the model was asked to answer with no evidence"
    delivered = next(d for d in ctx.bridge.deliveries if d["question_message_id"] == message_id)
    assert delivered["reply"].strip() and "[S" not in delivered["reply"]


def test_a_withdrawn_private_source_is_no_longer_cited(db, start_api):
    ctx = _library(start_api, structured=False)
    message_id, outcome = _ask(ctx, j.QUESTION_A)
    assert outcome["status"]["status"] == "delivered"
    before = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, j.CHANNEL_A, message_id),
                         owner=h.STUDENT_A, channel=j.CHANNEL_A))
    assert "My cardiology notes" in {item["title"] for item in before["citations"]}
    j.ok(ctx.api.call("DELETE", f"/v1/data/my-files/{ctx.ids['a_file']}", purpose=ServicePurpose.LIBRARY,
                      owner=h.STUDENT_A), 202)
    ctx.api.settle()
    after = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, j.CHANNEL_A, message_id),
                        owner=h.STUDENT_A, channel=j.CHANNEL_A))
    assert "My cardiology notes" not in {item["title"] for item in after["citations"]}


def test_retrieval_ranks_the_relevant_source_first_and_never_crosses_owners(db, start_api):
    """Through the answer path, the only live retrieval caller.

    Rewritten on 2026-10-11, when the retrieval-only ``POST /v1/nlp/search``
    (no caller) was removed: the same owner isolation is now proved through
    ``/v1/raven/jobs`` and ``/v1/raven/jobs/citations``.  B's own note is
    retrieved for B and ranks first; A cannot select it, and A's answer never
    retrieves, sends or cites it.
    """

    ctx = _library(start_api, structured=False)
    question_b = "diuretic resistance mnemonic"
    message_b = ctx.bridge.post(j.CHANNEL_B, question_b)
    payload_b = {
        "owner_user_id": h.STUDENT_B, "channel_id": j.CHANNEL_B, "question_message_id": message_b.message_id,
        "source_revision": 0, "question": question_b,
        "library_selection": {"course_ref": h.COURSE_REF, "chapter_refs": [h.CHAPTER],
                              "private_resource_ids": [ctx.ids["b_file"]]},
    }
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload_b, owner=h.STUDENT_B, channel=j.CHANNEL_B), 202)
    ctx.api.settle()
    status_b = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_B, j.CHANNEL_B, message_b.message_id),
                           owner=h.STUDENT_B, channel=j.CHANNEL_B))
    assert status_b["status"] == "delivered", status_b
    citations_b = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations",
                              j.status_body(h.STUDENT_B, j.CHANNEL_B, message_b.message_id),
                              owner=h.STUDENT_B, channel=j.CHANNEL_B))["citations"]
    ranked_b = sorted(citations_b, key=lambda item: item["rank"])
    assert ranked_b and (ranked_b[0]["title"], ranked_b[0]["scope"]) == ("B secret notes", "private"), (
        "B's own matching note should rank first for B", ranked_b)

    question_a = "diuretic resistance mnemonic BRAVO-SEVEN"
    message_a = ctx.bridge.post(j.CHANNEL_A, question_a)
    payload_a = j.job_body(ctx, owner=h.STUDENT_A, channel=j.CHANNEL_A, message_id=message_a.message_id,
                           question=question_a, selection=True)
    # A cannot select B's note: refused, not silently ignored.
    foreign = {**payload_a, "library_selection": {**payload_a["library_selection"],
                                                  "private_resource_ids": [ctx.ids["b_file"]]}}
    j.refused(ctx, j.jobs(ctx, "/v1/raven/jobs", foreign, owner=h.STUDENT_A, channel=j.CHANNEL_A), 403, 404)
    before = len(ctx.gateway.chat_requests)
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload_a, owner=h.STUDENT_A, channel=j.CHANNEL_A), 202)
    ctx.api.settle()
    status_a = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, j.CHANNEL_A, message_a.message_id),
                           owner=h.STUDENT_A, channel=j.CHANNEL_A))
    assert status_a["status"] == "delivered", status_a
    sent_to_model = json.dumps(ctx.gateway.chat_requests[before:], ensure_ascii=False)
    assert "Private note of student B" not in sent_to_model, "B's private note reached A's model prompt"
    delivered_a = next(d for d in ctx.bridge.deliveries if d["question_message_id"] == message_a.message_id)
    assert "Private note of student B" not in delivered_a["reply"]
    citations_a = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations",
                              j.status_body(h.STUDENT_A, j.CHANNEL_A, message_a.message_id),
                              owner=h.STUDENT_A, channel=j.CHANNEL_A))["citations"]
    titles_a = {item["title"] for item in citations_a}
    assert "B secret notes" not in titles_a
    assert titles_a <= {"My cardiology notes", "Heart failure guideline"}, titles_a
    # Every search lease taken for these reads was released afterwards.
    with ctx.api.app.state.raven_chat_session_factory() as session:
        held = session.execute(text("SELECT COUNT(*) FROM rag_library_search_leases")).scalar_one()
    assert held == 0
