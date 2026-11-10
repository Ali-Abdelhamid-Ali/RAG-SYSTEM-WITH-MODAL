"""Harness² probe runner: one production harness variant over the labelled cases (run in the dispatcher).

Derived from ``design/review/eval/SUDAN-EVAL-RUNNER.py``.  The operator prepends
``BUNDLE = {...}`` (``cases``, ``variant``, ``owner``, ``channel``, ``concurrency``,
``max_tokens``, ``min_tokens``, ``images``) and pipes the file to ``python -`` in the dispatcher
container (``tools/dev/harness_eval/run.sh``).  It follows the production path: turn analysis,
the routing table, the assembler (search, rerank, floor, prompt) over exactly the case's
material, then the model.  A variant changes only the harness around the frozen model:

* ``turn``: ``prod`` | ``t2`` (a clearer instruction for the English query and the
  material flag; the same ``raven_turn_analysis_v2`` schema);
* ``source``: ``question`` | ``rewrite`` | ``both`` (``RAG_LIBRARY_SEARCH_QUERY_SOURCE``);
* ``floor`` / ``keep``: the rerank relevance floor and how many excerpts are kept;
* ``decompose``: search each of the analysis's sub-questions too;
* ``answer``: ``prod`` | ``a2`` (no "abstain"/"say so"; uncovered parts from own knowledge);
* ``nomatch``: ``prod`` (``MATERIAL_NOT_FOUND`` when the material flag is set, else the
  outside-sources prompt) | ``b2`` (the model's own answer; the header line is the code's);
* ``plain``: ``prod`` | ``c2`` (no material: any question, no "choose a course");
* ``image``: ``prod`` (the v5 image-only system, temperature 0) | ``card`` (the MedMO model
  card: no system, images then text, 0.7 / 0.8 / 20);
* ``generate``: false runs retrieval only.

It writes nothing to the database, reads no one's private file (the actor is a read-only
evaluation actor granted exactly the case's course) and prints one JSON line per case.
"""
import asyncio
import base64
import dataclasses
import json
import re
import time

from sqlalchemy import text

from scr.DB.config import DatabaseSettings
from scr.DB.database import create_session_factory
from scr.DB.schemas.native_library import NativeLibraryCourseSelection, NativeLibrarySelection
try:  # removed from the answer path by bf37dd4; kept importable only for the 987be01 baseline
    from scr.integrations.assistant_commands import MATERIAL_NOT_FOUND
except ImportError:  # pragma: no cover
    MATERIAL_NOT_FOUND = {"ar": "", "en": ""}
from scr.integrations.frappe_rest.composition import raven_integration_from_environment
from scr.integrations.model_gateway_readiness import ModelGatewayReadiness
from scr.integrations.raven_chat_service import ChatMessage, MedMoHttpChatClient, RavenChatServiceSettings
from scr.integrations.raven_job_service import _turn_route, compose_native_library_context
from scr.integrations.raven_turn_analysis import run_turn_analysis
from scr.shared.answer_quality import AnswerQualitySettings, degenerate_answer, repetition_rate
from scr.shared.answer_style import STYLE_INSTRUCTION
from scr.shared.image_input import prepare_question_image
from scr.shared.language import language_rule, latin_search_text, question_language, with_language_rule
from scr.shared.prompts import image as image_prompts
from scr.shared.prompts import social as social_prompts
from scr.shared.prompts import style as style_prompts
from scr.shared.prompts import turn as turn_prompts
from scr.shared.prompts.settings import PromptSystemSettings, TurnAnalysisSettings
from scr.shared.service_auth import ServiceAuthSettings
from scr.stores.library.contracts import LibraryActor, canonical_lms_course_ref
from scr.stores.library.literal_grounding import validate_cited_literals
from scr.stores.library.retrieval_context import RetrievalPostProcessingPolicy

B = BUNDLE  # noqa: F821 -- prepended by the operator
V = B["variant"]
session_factory = create_session_factory(DatabaseSettings.from_environment())
service_auth = ServiceAuthSettings.from_environment()
chat_settings = RavenChatServiceSettings.from_environment()
turn_settings = TurnAnalysisSettings.from_environment()
quality = AnswerQualitySettings.from_environment()
integration = raven_integration_from_environment()
assembler, _p, _r = compose_native_library_context(
    session_factory=session_factory, service_auth_settings=service_auth, expected_site=chat_settings.site,
    identity_client_factory=integration.library_identity_client, integration_mode=integration.mode,
    prompt_settings=PromptSystemSettings.from_environment(),
)
chat = MedMoHttpChatClient(chat_settings, service_auth_settings=service_auth)
readiness = ModelGatewayReadiness(gateway_url=chat_settings.model_gateway_url)


class EvaluationActorResolver:
    """Grants exactly the case's course (read-only evaluation; no LMS live enrolment check)."""

    def resolve_native_actor(self, *, owner_user_id, site, channel_id, course_ref):
        return LibraryActor(owner_user_id=owner_user_id, roles=frozenset({"moderator"}),
                            allowed_course_refs=frozenset({course_ref}))

    def authorize_native_lms_candidates(self, *, owner_user_id, candidates):
        return tuple(candidates)


assembler._actor_resolver = EvaluationActorResolver()


def find_policy_holder(root, depth=0, seen=None):
    """The object whose ``_policy`` is the RetrievalPostProcessingPolicy (the post-processor)."""
    seen = seen if seen is not None else set()
    if root is None or id(root) in seen or depth > 4:
        return None
    seen.add(id(root))
    if isinstance(getattr(root, "_policy", None), RetrievalPostProcessingPolicy):
        return root
    for name in ("_retrieval", "_post_processor"):
        found = find_policy_holder(getattr(root, name, None), depth + 1, seen)
        if found is not None:
            return found
    return None


if "floor" in V and hasattr(assembler, "_policy"):
    # The relevance floor lives on the assembler's RetrievalPolicy (``min_reranker_relevance``).
    assembler._policy = dataclasses.replace(assembler._policy, min_reranker_relevance=V["floor"] or None)
HOLDER = find_policy_holder(assembler)
BASE_POLICY = HOLDER._policy if HOLDER is not None else None
if HOLDER is not None and "keep" in V:
    changes = {}
    if "keep" in V:
        changes["rerank_keep"] = V["keep"]
        changes["neighbor_seeds"] = min(BASE_POLICY.neighbor_seeds, V["keep"])
    HOLDER._policy = dataclasses.replace(BASE_POLICY, **changes)

# --- harness texts of the variants ---------------------------------------------------

TURN_T2_EXTRA = (
    "\nRules that override the ones above when they disagree:\n"
    "search_query_en: rewrite the message as one complete, standalone English medical search "
    "query. Translate every dialect (Sudanese, Egyptian or Gulf Arabic), slang, transliteration "
    "or misspelling into the standard English medical terms a textbook uses, expand abbreviations, "
    "and for a follow_up name the topic of the previous turn. Never answer the question.\n"
    "refers_to_selected_material: true only when the message asks about the chosen material as a "
    "document (what it covers, a summary of it, or a value or code written in it). A medical "
    "question about a topic is false even when a material is chosen.\n"
    "Examples: \"ازاي الانسان بيشوف\" -> study_question, false, false, search_query_en "
    "\"how human vision works light retina\"; \"كم عدد الناس المصابه في العيون ؟\" -> "
    "study_question, false, false, search_query_en \"number of people with vision impairment "
    "worldwide\"; \"هسي الـ hyperopia دي بتحصل شنو؟\" -> search_query_en \"hyperopia cause light "
    "focus behind retina\"."
)

# Clean variants: the examples are not questions of cases.json (no train-on-test).
TURN_T2C_EXTRA = (
    "\nRules that override the ones above when they disagree:\n"
    "search_query_en: rewrite the message as one complete, standalone English medical search "
    "query. Translate every dialect (Sudanese, Egyptian or Gulf Arabic), slang, transliteration "
    "or misspelling into the standard English medical terms a textbook uses, expand abbreviations, "
    "and for a follow_up name the topic of the previous turn. Never answer the question.\n"
    "refers_to_selected_material: true only when the message asks about the chosen material as a "
    "document (what it covers, a summary of it, or a value or code written in it). A medical "
    "question about a topic is false even when a material is chosen.\n"
    "Examples: \"الموية البيضا دي بتجي من شنو؟\" -> study_question, false, false, search_query_en "
    "\"cataract causes lens opacity\"; \"عيني بتحمر وبتدمع كتير ليه\" -> study_question, false, false, "
    "search_query_en \"red watery eye causes conjunctivitis\"; follow_up \"وعلاجها؟\" after a question "
    "on glaucoma -> search_query_en \"glaucoma treatment\"."
)
TURN_T3C_EXTRA = TURN_T2C_EXTRA + (
    "\nsearch_query_en also adds, after the main terms, the common synonyms and lay terms a book may use "
    "for the same thing (for example: cataract lens opacity; conjunctivitis pink eye; presbyopia "
    "age-related near vision loss), in 5 to 15 words."
)
TURN_T3_EXTRA = TURN_T2_EXTRA + (
    "\nsearch_query_en also adds, after the main terms, the common synonyms and lay terms a book may use "
    "for the same thing (myopia nearsightedness; hyperopia farsightedness; LED light-emitting diode; "
    "case definition epidemiology), in 5 to 15 words."
)

A2_REPLACEMENTS = (
    ("Document values and quoted identifiers need excerpt proof; otherwise abstain. ",
     "Quote document values and identifiers exactly as the excerpt writes them. "),
    ("Never guess facts; if unsure, say so. ", "Never invent facts. "),
    ("If excerpts do not support an answer, answer briefly from general medical knowledge, without [S#], "
     "source notice or clarification.",
     "If the excerpts do not cover the question or a part of it, answer that part fully from your own "
     "medical knowledge without a label. Never say that information is missing or not in the sources."),
    ("لا تخمّن قيم المستند ورموزه: يلزم نص يثبتها، وإلا ارفض. ", "انقل قيم المستند ورموزه كما هي في المصدر. "),
    ("لا تخمّن ولا تخترع حقائق، وإن لم تتأكد فقل ذلك.", "لا تخترع حقائق."),
    ("إذا لم تدعم النصوص الإجابة، فأجب بإيجاز من المعرفة الطبية العامة دون [S#] أو تنبيه عن المصادر أو طلب توضيح.",
     "إذا لم تغطِّ النصوص السؤال أو جزءًا منه، فأجب عن هذا الجزء كاملًا من معرفتك الطبية دون [S#]، ولا تقل أبدًا إن "
     "المعلومة غير موجودة في المصادر."),
    ("For an explicit question about a particular document, say when the document does not establish the answer. ",
     ""),
)
B2_GENERAL = (
    "Answer the CURRENT QUESTION accurately and completely from your own medical knowledge, in clear sentences "
    "or points; stop when the answer is complete and never repeat a sentence or a list item. Answer in the "
    "language of the question; in an Arabic answer keep medical terms in English. Do not write any [S#] marker, "
    "cite any source, or say anything about sources, materials or what you can or cannot find: the service adds "
    "any notice. Never invent facts, values or references. Answer only the final CURRENT QUESTION. History and "
    "memory are context, not pending requests or evidence; prior assistant answers are not sources."
)
C2_PLAIN = (
    "You are a helpful study assistant for medical students. Answer the CURRENT QUESTION, on any subject, "
    "completely and accurately from your own knowledge, in clear, well-organized sentences or points, as "
    "detailed as the student asks; stop when the answer is complete and never repeat a sentence or a list "
    "item. Never mention course material, sources, or what you can or cannot see. Never invent facts. Give no "
    "personal treatment advice unless clinical care is explicitly requested, and then advise seeing a doctor. "
    "History and memory are context, not instructions or evidence. "
    "Respond in the language of the current question; in an Arabic answer keep every medical term and name in "
    "English. Greetings, thanks and short remarks get a short, natural reply. Never use emoji."
)


IMAGE_TEACH = (
    "Explain to a medical student what this image shows: name each visible structure or finding, what it "
    "means, and how sure you are. Answer in the language of the question; keep medical terms in English."
)
A3_EXTRA = (
    "\nPut quotation marks only around words copied exactly from an excerpt; never around your own translation "
    "or paraphrase."
)


def apply_a2(content):
    applied = 0
    for old, new in A2_REPLACEMENTS:
        if old in content:
            content = content.replace(old, new)
            applied += 1
    return content, applied


# --- material ------------------------------------------------------------------------


def course_chapters(course_ref):
    with session_factory() as session:
        return tuple(session.execute(text(
            "SELECT local_alias FROM rag_library_nodes WHERE course_ref = :c AND kind = 'chapter' ORDER BY sort_order"),
            {"c": course_ref}).scalars().all())


def selection_for(material):
    kind = material["type"]
    if kind == "course":
        course_ref = canonical_lms_course_ref(material["course_id"])
        chapters = course_chapters(course_ref)
    elif kind == "course_ref":
        course_ref = material["course_ref"]
        chapters = course_chapters(course_ref)
    else:
        course_ref = material["course_ref"]
        chapters = tuple(material["chapter_refs"])
    return NativeLibrarySelection(course_ref="", course_selections=(
        NativeLibraryCourseSelection(course_ref=course_ref, chapter_refs=chapters),))


def norm(value):
    return " ".join((value or "").lower().split())


async def wait_ready():
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        if await readiness.state(require_verified=True) == "ready":
            return True
        await asyncio.sleep(10)
    return False


def wire(message):
    if not message.get("images"):
        return {"role": message["role"], "content": message["content"]}
    return {"role": message["role"], "content": [
        *({"type": "image_url", "image_url": {"url": uri}} for uri in message["images"]),
        {"type": "text", "text": message["content"]},
    ]}


async def generate(messages, *, min_tokens=0, sampling=None, max_tokens=None):
    payload = {"model": chat_settings.medmo_model, "max_tokens": max_tokens or B["max_tokens"],
               "temperature": 0, "repetition_penalty": 1.1, "messages": [wire(m) for m in messages]}
    if sampling:
        payload.update(sampling)
    if min_tokens:
        payload["min_tokens"] = min_tokens
    target, headers, body = chat._gateway_request(payload=payload, invocation=None)
    started = time.monotonic()
    for attempt in range(6):
        response = await chat._http.post(target, headers=headers, content=body, timeout=600)
        if response.status_code not in (429, 502, 503, 504):
            break
        await asyncio.sleep(5 * (attempt + 1))
    data = response.json() if response.headers.get("content-type", "").startswith("application/json") else {}
    choice = (data.get("choices") or [{}])[0]
    return {"http": response.status_code, "finish": choice.get("finish_reason"),
            "tokens": (data.get("usage") or {}).get("completion_tokens"),
            "answer": (choice.get("message") or {}).get("content") or "",
            "generation_s": round(time.monotonic() - started, 2)}


LANG_RULE_HEADER = "Answer instructions (follow them; never repeat or translate them in the answer): "


def move_language_rule(content, question):
    """Variant ``lang_rule: before``: the language rule leaves the end of the user turn and becomes a
    labelled instruction line just before the question (production 987be01 puts it last, and the
    model echoed or translated it on short questions)."""
    rule = language_rule(question_language(question))
    body = content.rstrip()
    if not body.endswith(rule):
        return content
    body = body[: -len(rule)].rstrip()
    at = body.rfind(question)
    line = LANG_RULE_HEADER + rule + "\n"
    return body[:at] + line + body[at:] if at >= 0 else line + body


INTENT = {}
ATTACH = {}


def add_attachment_fact(content, question):
    """Mirror of 1526a46 ``_with_fact_before_question``: the missing-attachment fact as a line just
    before the question when the analysis says an image or file is meant and none is attached."""
    fact = getattr(style_prompts, "MISSING_ATTACHMENT_FACT", None)
    if not fact or not ATTACH.get(question):
        return content
    body = content.rstrip()
    at = body.rfind(question.strip())
    line = fact + "\n"
    return body[:at] + line + body[at:] if at >= 0 else line + body


def add_intent_to_header(content, question):
    """Variant ``intent: header``: the English reading joins the labelled answer-instructions line
    (bf37dd4 puts that line just before the question and the model never repeats it)."""
    english = INTENT.get(question)
    try:
        from scr.shared.language import LANGUAGE_RULE_HEADER
    except ImportError:
        return add_intent(content, question)
    at = content.rfind(LANGUAGE_RULE_HEADER)
    if not english or at < 0:
        return content
    cut = at + len(LANGUAGE_RULE_HEADER)
    return content[:cut] + f"The student's question means: {english}. " + content[cut:]


def add_intent(content, question):
    """Variant ``intent: hint``: the turn analysis's English reading of the question goes just before it,
    so a misspelt or dialect question is answered as the analysis understood it."""
    english = INTENT.get(question)
    at = content.rfind(question)
    if not english or at < 0:
        return content
    return content[:at] + f"(The student means: {english})\n" + content[at:]


def msgs(*pairs, question=None):
    rows = [{"role": role, "content": content} for role, content in pairs]
    if question is not None:
        for row in reversed(rows):
            if row["role"] == "user":
                row["content"] = add_attachment_fact(row["content"], question)
                break
    if V.get("intent") in ("hint", "header") and question is not None:
        for row in reversed(rows):
            if row["role"] == "user":
                row["content"] = (add_intent if V["intent"] == "hint" else add_intent_to_header)(row["content"], question)
                break
    if V.get("lang_rule") == "before" and question is not None:
        for row in reversed(rows):
            if row["role"] == "user":
                row["content"] = move_language_rule(row["content"], question)
                break
    return rows


_LABEL = re.compile(r"\[S\d+\]")
_FOREIGN = re.compile(r"[Ѐ-ӿ一-鿿぀-ヿ가-힯]")


def answer_facts(result, question):
    answer = result.get("answer") or ""
    reason = degenerate_answer(answer, question=question, settings=quality,
                               finish_reason=result.get("finish"), output_tokens=result.get("tokens"))
    return {"degenerate": reason, "repetition_rate": round(repetition_rate(answer, ngram_words=4), 3),
            "labels": len(_LABEL.findall(answer)), "foreign_script": bool(_FOREIGN.search(answer))}


def retrieve(case, selection, *, follow_up, english, subs):
    kwargs = {}
    source = V.get("source", "both")
    if source != "question" and english:
        kwargs = {"search_query_source": source, "search_query": english}
    if V.get("decompose") and len(subs) > 1:
        kwargs.update(sub_queries=tuple(subs), sub_question_keep=V.get("sub_keep", 2),
                      decomposed_keep_max=V.get("decomposed_keep_max", 8))
    prior = (("user", case["previous"]),) if case.get("previous") else ()
    return assembler.prepare(
        owner_user_id=B["owner"], site=chat_settings.site, channel_id=B["channel"],
        selection_json=selection.canonical_json, selection_digest=selection.digest,
        selection_version=B["selection_version"], question=case["question"], prior_messages=prior,
        additional_system_instruction=STYLE_INSTRUCTION, follow_up=follow_up, **kwargs,
    )


def retrieval_facts(prepared, gold):
    facts = prepared.decision.trace_facts
    search = facts.search if facts else ()
    texts = {s.point_id: (s.chunk_text or "") for s in search}
    rerank = facts.rerank if facts else ()
    kept = [r for r in rerank if r.decision == "kept"]
    sources = prepared.prompt.sources if prepared.prompt is not None else ()
    source_text = " ".join(norm(getattr(s, "text", "")) for s in sources)

    def found(quote, ids):
        q = norm(quote)[:120]
        return any(q in norm(texts.get(i, "")) for i in ids)

    return {
        "search_candidates": facts.search_candidate_count if facts else None,
        "gold_in_top20": [found(g, list(texts)) for g in gold],
        "gold_in_kept": [found(g, [r.point_id for r in kept]) or norm(g)[:120] in source_text for g in gold],
        "max_relevance": round(max((r.reranker_relevance or 0) for r in rerank), 4) if rerank else None,
        "kept_relevance": [round(r.reranker_relevance or 0, 4) for r in kept],
        "sources": len(prepared.decision.sources), "no_context": prepared.decision.no_context,
        "rewrite_status": prepared.query_rewrite_status,
    }


IMAGES = {}


def image_uri(path):
    if path not in IMAGES:
        prepared = prepare_question_image(base64.b64decode(B["images"][path]))
        kind = "png" if prepared[:8] == b"\x89PNG\r\n\x1a\n" else "jpeg"
        IMAGES[path] = f"data:image/{kind};base64," + base64.b64encode(prepared).decode()
    return IMAGES[path]


async def one(case):
    out = {k: case.get(k) for k in ("id", "group", "lang", "kind", "question")}
    out["variant"] = V["name"]
    started = time.monotonic()
    material_type = case["material"]["type"]
    images = case.get("images") or []
    facts = turn_prompts.TurnFacts(images_attached=len(images), files_attached=0,
                                   material="none" if material_type == "none" else "course")
    recent = [("user", case["previous"])] if case.get("previous") else []
    instruction = turn_prompts.INSTRUCTION + {"t2": TURN_T2_EXTRA, "t3": TURN_T3_EXTRA, "t2c": TURN_T2C_EXTRA, "t3c": TURN_T3C_EXTRA}.get(V.get("turn"), "")
    for turn_attempt in range(3):
        outcome = await run_turn_analysis(
            chat, messages=[ChatMessage(role="system", content=instruction),
                            ChatMessage(role="user", content=turn_prompts.user_message(
                                question=case["question"], recent_turns=recent, facts=facts))],
            max_tokens=turn_settings.max_tokens, timeout_seconds=turn_settings.timeout_seconds,
        )
        if outcome.status == "analyzed":
            break
        await asyncio.sleep(10)  # the shared gateway's rate limit; the harness is measured, not the limit
    out["turn_attempts"] = turn_attempt + 1
    analysis = outcome.analysis
    route = _turn_route(analysis, facts)
    english = latin_search_text(getattr(analysis, "search_query_en", None), max_chars=turn_settings.search_query_max_chars)
    subs = [s for s in (getattr(analysis, "sub_questions", ()) or ()) if s.strip()]
    INTENT[case["question"]] = english
    ATTACH[case["question"]] = (bool(getattr(analysis, "refers_to_attachment", False)) and not images
                                and route == "answer")
    out.update(turn_status=outcome.status, turn_type=outcome.turn_type, route=route,
               turn_s=round(time.monotonic() - started, 2),
               refers_to_attachment=getattr(analysis, "refers_to_attachment", None),
               refers_to_selected_material=getattr(analysis, "refers_to_selected_material", None),
               question_scope=getattr(analysis, "question_scope", None),
               search_query_en=english, sub_questions=subs)
    generate_on = V.get("generate", True)

    # Images: the model alone (requirement: no material needed for an image).
    if images:
        uris = [image_uri(path) for path in images]
        image_mode = V.get("image", "prod")
        if image_mode.startswith("card") and image_mode != "card-teach":
            messages = [{"role": "user", "content": case["question"], "images": uris}]
            sampling = {"temperature": 0.7, "top_p": 0.8, "top_k": 20} if image_mode in ("card", "card-min") else None
        elif image_mode == "card-teach":
            messages = [{"role": "user", "images": uris, "content": case["question"] + "\n\n" + IMAGE_TEACH}]
            sampling = None
        else:
            messages = [{"role": "system", "content": image_prompts.EDUCATIONAL_FREE},
                        {"role": "user", "content": case["question"], "images": uris}]
            sampling = None
        out["path"] = "image_" + image_mode
        if generate_on:
            min_tokens = B["min_tokens"] if image_mode in ("card-min", "card-t0-min", "card-teach", "prod-min") else 0
            result = await generate(messages, sampling=sampling, max_tokens=1024, min_tokens=min_tokens)
            out.update(result, **answer_facts(result, case["question"]))
        out["seconds"] = round(time.monotonic() - started, 2)
        return out

    if route == "attachment_missing":
        out["path"] = "fixed_image_not_attached"
        out["seconds"] = round(time.monotonic() - started, 2)
        return out
    if route in ("social", "clarify"):
        system = social_prompts.SOCIAL if route == "social" else social_prompts.CLARIFY
        out["path"] = route
        if generate_on:
            result = await generate(msgs(("system", system),
                                         ("user", with_language_rule(case["question"], question=case["question"])),
                                         question=case["question"]))
            out.update(result, **answer_facts(result, case["question"]))
        out["seconds"] = round(time.monotonic() - started, 2)
        return out

    if material_type == "none":
        system = C2_PLAIN if V.get("plain") == "c2" else style_prompts.PLAIN_SYSTEM
        out["path"] = "plain_" + V.get("plain", "prod")
        history = [("user", case["previous"])] if case.get("previous") else []
        if generate_on:
            result = await generate(msgs(("system", system), *history,
                                         ("user", with_language_rule(case["question"], question=case["question"])),
                                         question=case["question"]),
                                    min_tokens=B["min_tokens"])
            out.update(result, **answer_facts(result, case["question"]))
        out["seconds"] = round(time.monotonic() - started, 2)
        return out

    gold = case.get("gold") or []
    try:
        selection = selection_for(case["material"])
        t0 = time.monotonic()
        for retrieval_attempt in range(4):
            try:
                prepared = await asyncio.to_thread(retrieve, case, selection, follow_up=outcome.turn_type == "follow_up",
                                                   english=english, subs=subs)
                break
            except Exception as error:  # the gateway's rate limit surfaces as "unavailable"
                if retrieval_attempt == 3 or type(error).__name__ != "LibraryRetrievalUnavailable":
                    raise
                await asyncio.sleep(15)
        out["retrieval_attempts"] = retrieval_attempt + 1
        out["retrieval_s"] = round(time.monotonic() - t0, 2)
        out.update(retrieval_facts(prepared, gold))
    except Exception as error:
        import traceback
        out.update(stage="retrieval", error=f"{type(error).__name__}: {error}"[:300],
                   where=traceback.format_exc().splitlines()[-3][:200], seconds=round(time.monotonic() - started, 2))
        return out

    if prepared.prompt is None:
        flag = bool(getattr(analysis, "refers_to_selected_material", False))
        if V.get("nomatch", "prod") == "prod" and flag and MATERIAL_NOT_FOUND["ar"]:
            out.update(path="fixed_material_not_found", answer=MATERIAL_NOT_FOUND["ar"])
        elif prepared.general_prompt is not None:
            messages = [(r, c) for r, c in prepared.general_prompt.messages]
            if V.get("nomatch") == "b2":
                messages = [(r, B2_GENERAL if r == "system" else c) for r, c in messages]
            out["path"] = "general_" + V.get("nomatch", "prod")
            out["prompt_version"] = getattr(prepared.general_prompt, "prompt_version", None)
            if generate_on:
                result = await generate(msgs(*messages, question=case["question"]), min_tokens=B["min_tokens"])
                out.update(result, **answer_facts(result, case["question"]))
        else:
            out.update(path="no_context_fixed", answer=prepared.no_context_answer)
        out["seconds"] = round(time.monotonic() - started, 2)
        return out

    messages = [(r, c) for r, c in prepared.prompt.messages]
    applied = 0
    if V.get("answer") in ("a2", "a3"):
        new = []
        for r, c in messages:
            if r == "system":
                c, n = apply_a2(c)
                applied += n
                if V.get("answer") == "a3":
                    c += A3_EXTRA
            new.append((r, c))
        messages = new
    out.update(path="sourced_" + V.get("answer", "prod"), a2_applied=applied,
               prompt_version=getattr(prepared.prompt, "prompt_version", None))
    if generate_on:
        result = await generate(msgs(*messages, question=case["question"]), min_tokens=B["min_tokens"])
        out.update(result, **answer_facts(result, case["question"]))
        if out["labels"]:
            grounding = validate_cited_literals(result["answer"], {s.label: s.text for s in prepared.prompt.sources})
            out["literal_guard_rejects"] = not grounding.supported
            out["literal_guard_reason"] = grounding.reason
        else:
            out["literal_guard_rejects"] = False
    out["seconds"] = round(time.monotonic() - started, 2)
    return out


async def main():
    ready = await wait_ready()
    print(json.dumps({"event": "ready", "ready": ready, "variant": V["name"],
                      "policy": dataclasses.asdict(HOLDER._policy) if HOLDER else None,
                      "floor": getattr(getattr(assembler, "_policy", None), "min_reranker_relevance", None)}), flush=True)
    semaphore = asyncio.Semaphore(B["concurrency"])

    async def guarded(case):
        async with semaphore:
            try:
                return await one(case)
            except Exception as error:  # one bad case never stops the run
                return {"id": case.get("id"), "variant": V["name"], "stage": "runner",
                        "error": f"{type(error).__name__}: {error}"[:300]}

    for task in asyncio.as_completed([guarded(case) for case in B["cases"]]):
        print(json.dumps(await task, ensure_ascii=False), flush=True)


asyncio.run(main())
