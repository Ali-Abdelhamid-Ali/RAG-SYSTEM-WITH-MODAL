"""Answer quality at the contract level, with the generation model stubbed.

api-flow-marker: p15-test-answer-quality-v1

Quality here is what the contract promises, not prose quality: citations
name only evidence that was retrieved and authorized for this student; the
displayed citations are exactly the sources the delivered answer cites, so a
retrieved source the answer did not cite is kept for audit but never shown
(M5.8); a model that cites a source it was never sent is refused rather than
delivered; an answer that displays no citation -- including one to a question
no excerpt matched, answered once from general knowledge -- is declared
outside the sources (M5.3, ق-ت) without adding a fixed no-sources footer;
and a withdrawn source stops being cited.

The compatibility job endpoints are explicitly enabled for this test; message
source and delivery use the current REST integration, not a production default.
"""
from __future__ import annotations

import json
import re

import pytest
from sqlalchemy import text

from scr.shared.service_auth import ServicePurpose
from scr.stores.library.lms_import import lms_node_alias

from scr.DB.schemas.native_library import OUTSIDE_SOURCES_DECLARATIONS, outside_sources_declared
from . import _fakes
from . import _harness as h
from . import _journey as j
from .test_80_raven_rest_inbox import (
    LMS_CHAPTER, LMS_CHAPTER_ALIAS, LMS_COURSE, LMS_LESSON, LMS_LESSON_ALIAS, LMS_REF, _seed_lms_course,
)

STRUCTURED = {
    "RAVEN_LIBRARY_STRUCTURED_ANSWER_ENABLED": "true",
    "RAVEN_LIBRARY_STRUCTURED_OUTPUT_TRANSPORT_VERIFIED": "true",
}


def _library_rest(start_api, world, tmp_path, *, structured=False):
    frappe = world.frappe
    for owner in (h.STUDENT_A, h.STUDENT_B):
        frappe.add_user(owner, roles=("Student", "LMS Student"), lms_courses=(LMS_COURSE,))
    frappe.add_user(h.MODERATOR, roles=("Moderator",), student_record=None)
    frappe.add_user(h.OUTSIDER, roles=("Student", "LMS Student"))
    frappe.site.put("LMS Course", {"name": LMS_COURSE, "title": "Cardiology", "published": 1})
    frappe.site.put("Course Lesson", {"name": LMS_LESSON, "course": LMS_COURSE, "chapter": LMS_CHAPTER})
    env = {**h.rest_mode_environment(world, tmp_path), "LEGACY_BRIDGE_ROUTES_ENABLED": "true"}
    if structured:
        env.update(STRUCTURED)
    api = start_api("native+library", workers=True, env=env)
    ctx = j.JourneyContext(api=api, runtime=api.runtime)
    _seed_lms_course(api)
    j.submit_document(ctx, course_ref=LMS_REF)
    fields = {"course_ref": LMS_REF, "chapter_ref": LMS_CHAPTER_ALIAS, "lesson_ref": LMS_LESSON_ALIAS,
              "title": "Heart failure guideline", "idempotency_key": j.key("public")}
    args = dict(path="/v1/admin/academic-resources", purpose=j.LIB_ADMIN, fields=fields,
                filename="guideline.txt", content=j.PUBLIC_TEXT.encode())
    accepted = j.ok(j.upload(ctx, owner=h.MODERATOR, **args), 202)
    j.exact_keys(accepted, j._ACCEPTED_KEYS)
    ctx.ids.update(pub_resource=accepted["resource_id"], pub_version=accepted["version_id"],
                   pub_job=accepted["job_id"])
    j.refused(ctx, j.upload(ctx, owner=h.STUDENT_A, **{**args, "fields": {**fields,
              "idempotency_key": j.key("student-public")}}), 403)
    api.settle()
    j.admin_publication(ctx)
    api.settle()
    return ctx


def _ask(ctx: j.JourneyContext, question: str, *, chapter_refs=None, private=True) -> tuple[str, dict]:
    frappe = ctx.api.world.frappe
    channel = frappe.dm(h.STUDENT_A)
    message = frappe.post(channel, h.STUDENT_A, question)
    payload = j.job_body(ctx, owner=h.STUDENT_A, channel=channel, message_id=message, question=question,
                         selection=True)
    payload["library_selection"].update(course_ref=LMS_REF, chapter_refs=[LMS_CHAPTER_ALIAS])
    if chapter_refs is not None:
        payload["library_selection"]["chapter_refs"] = chapter_refs
    if not private:
        payload["library_selection"]["private_resource_ids"] = []
    accepted = j.ok(j.jobs(ctx, "/v1/raven/jobs", payload, owner=h.STUDENT_A, channel=channel), 202)
    ctx.api.settle()
    status = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, channel, message),
                         owner=h.STUDENT_A, channel=channel))
    return message, {"accepted": accepted, "status": status}


def _delivery(ctx, message_id):
    from scr.shared.bidi import _strip_marks
    from scr.stores.documents.html_text import _html_to_text

    frappe = ctx.api.world.frappe
    [row] = frappe.replies(message_id)
    channel = frappe.site.documents["Raven Message"][message_id]["channel_id"]
    assert row["owner"] == frappe.assistant and row["channel_id"] == channel
    assert row["linked_message"] == message_id and row["name"] and row["text"]
    with ctx.api.app.state.raven_chat_session_factory() as session:
        reply_id = session.execute(text("SELECT raven_reply_message_id FROM rag_chat_jobs "
                                        "WHERE kind = 'answer' AND question_message_id = :message"),
                                   {"message": message_id}).scalar_one()
    assert row["name"] == reply_id
    return {"reply": _strip_marks(_html_to_text(row["text"], keep_source_newlines=False)),
            "reply_message_id": row["name"], "raw_html": row["text"]}


def _answer_requests(ctx: j.JourneyContext) -> list[dict]:
    # A text answer is free text since 2026-11-02 (no response_format): the
    # answer calls are the ones whose prompt ends with the current question.
    return [request for request in ctx.gateway.chat_requests if _is_answer_prompt(request)]


def _is_answer_prompt(request: dict) -> bool:
    """An answer prompt, sourced or general, ends with the current question (titles and summaries do not)."""

    return "CURRENT QUESTION (answer " in json.dumps(request.get("messages") or [], ensure_ascii=False)


def _declared(reply: str, language: str = "en") -> bool:
    return reply.endswith(j.outside_sources_footer(language)) and outside_sources_declared(reply)


def test_a_grounded_answer_cites_only_retrieved_authorized_sources(db, start_api, api_flow_world, tmp_path):
    ctx = _library_rest(start_api, api_flow_world, tmp_path)
    message_id, outcome = _ask(ctx, j.QUESTION_A)
    channel = api_flow_world.frappe.dm(h.STUDENT_A)
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"]["outcome"] == "model"
    delivered = _delivery(ctx, message_id)
    # A cited answer carries no outside-sources declaration (M5.3), old or new form.
    assert not any(delivered["reply"].startswith(text) for text in OUTSIDE_SOURCES_DECLARATIONS.values())
    assert not outside_sources_declared(delivered["reply"])
    sent = _answer_requests(ctx)[-1]
    prompt = json.dumps(sent["messages"], ensure_ascii=False)
    sent_labels = set(_fakes.source_labels(sent["messages"]))
    assert sent_labels, "no labelled source reached the prompt"
    assert not re.search(r"\[S[1-9][0-9]*\]", delivered["reply"])
    assert "BRAVO-SEVEN" not in prompt and "BRAVO-SEVEN" not in delivered["reply"]
    assert "BRAVO-SEVEN" not in delivered["raw_html"]
    citations = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, channel, message_id),
                            owner=h.STUDENT_A, channel=channel))
    labels = {item["label"] for item in citations["citations"]}
    assert labels and all(item["title"] in delivered["reply"] for item in citations["citations"])
    assert labels <= sent_labels, "a citation names a source that was never sent to the model"
    assert {item["title"] for item in citations["citations"]} <= {"My cardiology notes", "Heart failure guideline"}


def test_a_model_citing_a_source_it_was_never_sent_shows_no_citation(db, start_api, api_flow_world, tmp_path):
    """Free text (2026-11-02): an unsent ``[S99]`` is stripped and the answer is declared."""
    ctx = _library_rest(start_api, api_flow_world, tmp_path)
    before = len(_answer_requests(ctx))
    ctx.gateway.script.mode = "fixed"
    ctx.gateway.script.fixed_text = "Fabricated claim [S99]."
    ctx.gateway.script.cite = "none"
    try:
        message_id, outcome = _ask(ctx, "Which drug class reduces mortality?")
    finally:
        ctx.gateway.script.mode = "echo"
        ctx.gateway.script.fixed_text = None
        ctx.gateway.script.cite = "first"
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"]["outcome"] == "outside_sources"
    delivered = [_delivery(ctx, message_id)["reply"]]
    assert len(delivered) == 1 and "S99" not in delivered[0] and not _declared(delivered[0])
    assert len(_answer_requests(ctx)) == before + 1, "a stripped citation must not schedule another paid call"


@pytest.mark.parametrize("structured", [False, True], ids=["free-text", "structured"])
def test_no_supporting_evidence_is_answered_once_from_general_knowledge(db, start_api, api_flow_world, tmp_path, structured):
    """A selection with no searchable excerpt is answered once from general knowledge.

    Renamed from ``..._is_deterministic_without_a_model_call``: since the
    restored RAG behaviour (3c2b076, "an empty text selection is answered from
    general knowledge"; M5.3 already priced it as one ``answer`` call) the
    worker sends the v8 general prompt -- no source label -- once, and the
    answer is ``outside_sources`` with ``fallback_status="no_context"``,
    closed by the no-sources footer, with no citation shown or recorded.
    """

    ctx = _library_rest(start_api, api_flow_world, tmp_path, structured=structured)
    empty = j.ok(j.moderator(ctx, "POST", "/v1/admin/academic-resources/chapters",
                             json_body={"course_ref": LMS_REF, "parent_alias": lms_node_alias("course", LMS_COURSE), "title": "Empty"}), 201)
    before = len(ctx.gateway.chat_requests)
    message_id, outcome = _ask(ctx, "What does the empty chapter say about valves?", chapter_refs=[empty["local_alias"]],
                               private=False)
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"] == {
        "outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "no_context",
    }
    answer_calls = [r for r in ctx.gateway.chat_requests[before:] if _is_answer_prompt(r)]
    assert len(answer_calls) == 1, "no-context is answered by exactly one general-knowledge call"
    assert all(not _fakes.source_labels(r.get("messages") or []) for r in ctx.gateway.chat_requests[before:])
    delivered = _delivery(ctx, message_id)
    # Student-modes plan 2026-11-09 (owner): no fixed footer or declaration.
    assert not _declared(delivered["reply"]), delivered["reply"][-160:]
    assert "[S" not in delivered["reply"]
    by_question, by_reply, relevance = _displayed(ctx, message_id)
    assert by_question["citations"] == [] and by_reply["citations"] == [] and relevance["sources"] == []
    assert _stored_cited_flags(ctx, message_id) == (0, 0)


def test_a_withdrawn_private_source_is_no_longer_cited(db, start_api, api_flow_world, tmp_path):
    ctx = _library_rest(start_api, api_flow_world, tmp_path)
    # Only cited sources are displayed; cite every sent source so the private
    # notes are displayed before the withdrawal whatever rank they retrieve at.
    ctx.gateway.script.cite = "all"
    try:
        message_id, outcome = _ask(ctx, j.QUESTION_A)
    finally:
        ctx.gateway.script.cite = "first"
    assert outcome["status"]["status"] == "delivered"
    before = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), message_id),
                         owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    assert "My cardiology notes" in {item["title"] for item in before["citations"]}
    j.ok(ctx.api.call("DELETE", f"/v1/data/my-files/{ctx.ids['a_file']}", purpose=ServicePurpose.LIBRARY,
                      owner=h.STUDENT_A), 202)
    ctx.api.settle()
    after = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), message_id),
                        owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    assert "My cardiology notes" not in {item["title"] for item in after["citations"]}


def test_retrieval_ranks_the_relevant_source_first_and_never_crosses_owners(db, start_api, api_flow_world, tmp_path):
    """Through the answer path, the only live retrieval caller.

    Rewritten on 2026-10-11, when the retrieval-only ``POST /v1/nlp/search``
    (no caller) was removed: the same owner isolation is now proved through
    ``/v1/raven/jobs`` and ``/v1/raven/jobs/citations``.  B's own note is
    retrieved for B and ranks first; A cannot select it, and A's answer never
    retrieves, sends or cites it.
    """

    ctx = _library_rest(start_api, api_flow_world, tmp_path)
    question_b = "diuretic resistance mnemonic"
    message_b = ctx.api.world.frappe.post(ctx.api.world.frappe.dm(h.STUDENT_B), h.STUDENT_B, question_b)
    payload_b = {
        "owner_user_id": h.STUDENT_B, "channel_id": ctx.api.world.frappe.dm(h.STUDENT_B), "question_message_id": message_b,
        "source_revision": 0, "question": question_b,
        "library_selection": {"course_ref": LMS_REF, "chapter_refs": [LMS_CHAPTER_ALIAS],
                              "private_resource_ids": [ctx.ids["b_file"]]},
    }
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload_b, owner=h.STUDENT_B, channel=ctx.api.world.frappe.dm(h.STUDENT_B)), 202)
    ctx.api.settle()
    status_b = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_B, ctx.api.world.frappe.dm(h.STUDENT_B), message_b),
                           owner=h.STUDENT_B, channel=ctx.api.world.frappe.dm(h.STUDENT_B)))
    assert status_b["status"] == "delivered", status_b
    citations_b = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations",
                              j.status_body(h.STUDENT_B, ctx.api.world.frappe.dm(h.STUDENT_B), message_b),
                              owner=h.STUDENT_B, channel=ctx.api.world.frappe.dm(h.STUDENT_B)))["citations"]
    ranked_b = sorted(citations_b, key=lambda item: item["rank"])
    assert ranked_b and (ranked_b[0]["title"], ranked_b[0]["scope"]) == ("B secret notes", "private"), (
        "B's own matching note should rank first for B", ranked_b)

    question_a = "diuretic resistance mnemonic BRAVO-SEVEN"
    message_a = ctx.api.world.frappe.post(ctx.api.world.frappe.dm(h.STUDENT_A), h.STUDENT_A, question_a)
    payload_a = j.job_body(ctx, owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A), message_id=message_a,
                           question=question_a, selection=True)
    payload_a["library_selection"].update(course_ref=LMS_REF, chapter_refs=[LMS_CHAPTER_ALIAS])
    # A cannot select B's note: refused, not silently ignored.
    foreign = {**payload_a, "library_selection": {**payload_a["library_selection"],
                                                  "private_resource_ids": [ctx.ids["b_file"]]}}
    j.refused(ctx, j.jobs(ctx, "/v1/raven/jobs", foreign, owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)), 403, 404)
    before = len(ctx.gateway.chat_requests)
    j.ok(j.jobs(ctx, "/v1/raven/jobs", payload_a, owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)), 202)
    ctx.api.settle()
    status_a = j.ok(j.jobs(ctx, "/v1/raven/jobs/status", j.status_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), message_a),
                           owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    assert status_a["status"] == "delivered", status_a
    sent_to_model = json.dumps(ctx.gateway.chat_requests[before:], ensure_ascii=False)
    assert "Private note of student B" not in sent_to_model, "B's private note reached A's model prompt"
    delivered_a = _delivery(ctx, message_a)
    assert "Private note of student B" not in delivered_a["reply"]
    citations_a = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations",
                              j.status_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), message_a),
                              owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))["citations"]
    titles_a = {item["title"] for item in citations_a}
    assert "B secret notes" not in titles_a
    assert titles_a <= {"My cardiology notes", "Heart failure guideline"}, titles_a
    # Every search lease taken for these reads was released afterwards.
    with ctx.api.app.state.raven_chat_session_factory() as session:
        held = session.execute(text("SELECT COUNT(*) FROM rag_library_search_leases")).scalar_one()
    assert held == 0


def _labelled_answer_requests(ctx: j.JourneyContext, before: int) -> list[list[str]]:
    """Source labels of each answer prompt sent since ``before`` (titles and summaries carry none)."""

    labelled = [_fakes.source_labels(request.get("messages") or []) for request in ctx.gateway.chat_requests[before:]]
    return [sorted(set(labels), key=lambda label: int(label[1:])) for labels in labelled if labels]


def _stored_cited_flags(ctx: j.JourneyContext, message_id: str) -> tuple[int, int]:
    """``(rows, cited rows)`` recorded in ``retrieval_results`` for one question."""

    with ctx.api.app.state.raven_chat_session_factory() as session:
        rows, cited = session.execute(
            text(
                "SELECT COUNT(*), COALESCE(SUM(cited), 0) FROM retrieval_results "
                "WHERE raven_query_message_id = :message_id"
            ),
            {"message_id": message_id},
        ).one()
    return int(rows), int(cited)


def _displayed(ctx: j.JourneyContext, message_id: str) -> tuple[dict, dict, dict]:
    """The three display surfaces of one delivered answer: citations, reply citations, relevance."""

    delivered = _delivery(ctx, message_id)
    reply = j.reply_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), str(delivered["reply_message_id"]))
    by_question = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations", j.status_body(h.STUDENT_A, ctx.api.world.frappe.dm(h.STUDENT_A), message_id),
                              owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    by_reply = j.ok(j.jobs(ctx, "/v1/raven/jobs/citations/reply", reply, owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    relevance = j.ok(j.jobs(ctx, "/v1/raven/jobs/relevance/reply", reply, owner=h.STUDENT_A, channel=ctx.api.world.frappe.dm(h.STUDENT_A)))
    return by_question, by_reply, relevance


@pytest.mark.parametrize("structured", [False, True], ids=["free-text", "structured"])
def test_only_the_sources_the_answer_cites_are_shown(db, start_api, api_flow_world, tmp_path, structured):
    """Several sources sent, the answer cites the last one: only that one is shown.

    It keeps its original rank and label (never renumbered to ``S1``), and
    every retrieved source stays recorded for audit with ``cited`` false.
    """

    ctx = _library_rest(start_api, api_flow_world, tmp_path, structured=structured)
    before = len(ctx.gateway.chat_requests)
    ctx.gateway.script.cite = "last"
    try:
        message_id, outcome = _ask(ctx, j.QUESTION_A)
    finally:
        ctx.gateway.script.cite = "first"
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"]["outcome"] == "model"
    prompts = _labelled_answer_requests(ctx, before)
    assert len(prompts) == 1, prompts
    sent = prompts[0]
    assert len(sent) >= 2, f"the precondition needs at least two sources sent, saw {sent}"
    last = sent[-1]
    delivered = _delivery(ctx, message_id)
    assert not re.search(r"\[S[1-9][0-9]*\]", delivered["reply"])

    by_question, by_reply, relevance = _displayed(ctx, message_id)
    for result in (by_question, by_reply):
        assert result["state"] == "available"
        assert [(item["label"], item["rank"]) for item in result["citations"]] == [(last, int(last[1:]))]
        j.assert_fixture_human_references(delivered["reply"], result["citations"])
    assert relevance["state"] == "available"
    assert [source["label"] for source in relevance["sources"]] == [last]
    # Every source sent is still recorded; only the cited one is flagged.
    assert _stored_cited_flags(ctx, message_id) == (len(sent), 1)


@pytest.mark.parametrize("structured", [False, True], ids=["free-text", "structured"])
def test_an_answer_with_no_citation_shows_no_sources(db, start_api, api_flow_world, tmp_path, structured):
    """An answer that cites nothing shows nothing, though its sources stay recorded.

    Free text: a model answer with no ``[S#]`` marker.  Structured: the model
    reports ``insufficient_sources`` with an empty citation list.
    """

    ctx = _library_rest(start_api, api_flow_world, tmp_path, structured=structured)
    before = len(ctx.gateway.chat_requests)
    ctx.gateway.script.cite = "none"
    try:
        message_id, outcome = _ask(ctx, j.QUESTION_A)
    finally:
        ctx.gateway.script.cite = "first"
    assert outcome["status"]["status"] == "delivered", outcome
    # M5.3: nothing cited, so the answer is declared outside the sources.
    assert outcome["status"]["terminal"] == {
        "outcome": "outside_sources", "finish_reason": "stop", "fallback_status": "none",
    }
    prompts = _labelled_answer_requests(ctx, before)
    assert len(prompts) == 1 and prompts[0], prompts
    delivered = _delivery(ctx, message_id)
    assert "[S" not in delivered["reply"]
    assert not _declared(delivered["reply"]), delivered["reply"][:160]

    by_question, by_reply, relevance = _displayed(ctx, message_id)
    assert by_question == {"state": "available", "citations": []}
    assert by_reply == {"state": "available", "citations": []}
    assert relevance == {"state": "available", "sources": []}
    assert _stored_cited_flags(ctx, message_id) == (len(prompts[0]), 0)


@pytest.mark.parametrize(("structured", "cite", "inline", "expected"), [
    # The same source cited twice is one displayed source.  The evidence
    # repository refuses duplicate cited labels, so a lost dedup would make a
    # paid answer ``uncertain`` instead of delivered.
    (False, ("S1", "S1"), None, ("S1",)),
    (True, ("S1",), "[S1] [S1]", ("S1",)),
    # A grouped list whose labels were all sent is a common model form; it is
    # normalized to ``[S1][S2]`` in the delivered text and both are shown.
    (False, ("S1", "S2"), "[S1, S2]", ("S1", "S2")),
    # A range is medical notation (sacral roots ``S2-S4``), never a citation:
    # it is delivered as written and shows nothing; a canonical marker beside
    # it still counts.
    (False, ("S1", "S2"), "[S1-S2]", ()),
    (False, ("S1",), "[S1-S2] [S1]", ("S1",)),
    # Structured: a declared label the text never marks is not displayed.
    (True, ("S1", "S2"), "[S1]", ("S1",)),
    # Structured: declared citations with no inline marker at all show none.
    (True, ("S1", "S2"), "", ()),
], ids=["free-text-repeated", "structured-repeated", "free-text-list", "free-text-range",
        "free-text-range-beside-a-marker", "structured-declared-but-unmarked",
        "structured-declared-without-any-marker"])
def test_displayed_sources_equal_the_markers_in_the_delivered_reply(db, start_api, api_flow_world, tmp_path, structured, cite, inline, expected):
    ctx = _library_rest(start_api, api_flow_world, tmp_path, structured=structured)
    before = len(ctx.gateway.chat_requests)
    ctx.gateway.script.cite = cite
    ctx.gateway.script.inline = inline
    try:
        message_id, outcome = _ask(ctx, j.QUESTION_A)
    finally:
        ctx.gateway.script.cite = "first"
        ctx.gateway.script.inline = None
    assert outcome["status"]["status"] == "delivered", outcome
    # M5.3: an answer displaying no citation is declared, and only that one.
    assert outcome["status"]["terminal"]["outcome"] == ("model" if expected else "outside_sources")
    prompts = _labelled_answer_requests(ctx, before)
    assert len(prompts) == 1, prompts
    sent = prompts[0]
    assert {"S1", "S2"} <= set(sent), f"the precondition needs S1 and S2 sent, saw {sent}"
    delivered = _delivery(ctx, message_id)
    assert not re.search(r"\[S[1-9][0-9]*\]", delivered["reply"])
    assert not _declared(delivered["reply"])

    by_question, by_reply, relevance = _displayed(ctx, message_id)
    for result in (by_question, by_reply):
        assert result["state"] == "available"
        assert [item["label"] for item in result["citations"]] == list(expected)
        j.assert_fixture_human_references(delivered["reply"], result["citations"])
    assert [source["label"] for source in relevance["sources"]] == list(expected)
    assert _stored_cited_flags(ctx, message_id) == (len(sent), len(expected))


@pytest.mark.parametrize("structured", [False, True], ids=["free-text", "structured"])
def test_an_arabic_question_outside_the_sources_is_declared_in_arabic(db, start_api, api_flow_world, tmp_path, structured):
    """The declaration follows the question's language (any Arabic letter makes it Arabic)."""

    ctx = _library_rest(start_api, api_flow_world, tmp_path, structured=structured)
    ctx.gateway.script.cite = "none"
    try:
        message_id, outcome = _ask(ctx, "ما الذي يخفف الاحتقان في قصور القلب؟")
    finally:
        ctx.gateway.script.cite = "first"
    assert outcome["status"]["status"] == "delivered", outcome
    assert outcome["status"]["terminal"]["outcome"] == "outside_sources"
    delivered = _delivery(ctx, message_id)
    assert not _declared(delivered["reply"], "ar"), delivered["reply"][:160]
    assert not delivered["reply"].endswith(j.outside_sources_footer("en"))

