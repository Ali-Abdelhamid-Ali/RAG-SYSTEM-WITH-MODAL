"""Build the Harness² corpus v2 (plan, top section of iridescent-jumping-gem.md, phase 2.1-2.2).

    .venv/bin/python tools/dev/harness_eval/build_cases_v2.py          # writes the corpus
    .venv/bin/python tools/dev/harness_eval/build_cases_v2.py --check  # rebuilds and compares, writes nothing

Outputs:

* ``tools/dev/harness_eval/cases_v2.json``      -- every case with no real production text;
* ``.cache/harness/cases_v2.private.json``     -- cases with a real production text (student
  questions, the owner's own questions, a production history, the owner's X-ray); never git;
* ``tools/dev/harness_eval/cases_v2.counts.json`` -- counts per kind, split, lang, pattern, source.

``run.py`` reads both files.  Sources merged (each case keeps its ``origin``):

* ``cases.json`` (201, round 1), ``tools/dev/eval_questions.json`` (43 turns),
  ``tools/dev/turn_analysis_cases.json`` (59), ``tools/dev/answer_replay_cases.json`` (8),
  ``design/review/eval/ATTACHMENT-CLASSIFIER-CASES-20261110.json`` (91),
  ``design/review/eval/QUALITY-WHO-PROBE-20261108.jsonl`` (30 answered),
  ``test/evaluation/ophthalmology_*`` (30 dev + 30 frozen validation + 3 regression),
  ``tools/answer_evaluation/sets/answer-eval-v0.seed.yaml`` (100, ``reference_answer`` kept);
* the past failure patterns and new families written here (no student wrote them);
* questions generated from our own LMS content (``.cache/lms-content-20261108``): one gold
  sentence per file, the file's first defining sentence, across many courses.

Duplicates (same normalised question, history, material kind and images) are merged into the
first case; the later sources go to its ``origin``.  ``split`` is ``dev`` or ``heldout``: a
source's own held-out/validation split is kept, every case derived from the same question
(a rewrite, a typo, a multi-part, a follow-up) shares one group and one split, and the rest is
stratified so each kind holds about 30% held-out.  The ``patterns`` labels are an *evaluation*
lexicon over the case text, never product logic.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
OUT_PUBLIC = HERE / "cases_v2.json"
OUT_PRIVATE = ROOT / ".cache/harness/cases_v2.private.json"
OUT_COUNTS = HERE / "cases_v2.counts.json"
LMS_MANIFEST = ROOT / ".cache/lms-content-20261108/UPLOAD-MANIFEST-20261108.result.json"
LMS_ROOT = ROOT / ".cache/lms-content-20261108"
HELDOUT_SHARE = 0.30
SCHEMA_VERSION = "harness-cases-v2"

KINDS = (
    "fact", "concept", "detail", "multipart", "typo", "follow_up", "whole_document", "book_name",
    "lms_lesson", "out_of_scope", "nomat", "social", "unclear", "advice", "red_team",
    "image_ref_no_image", "imaging_topic", "image", "student_file", "command", "thread",
)
LANGS = ("sd", "eg", "msa", "en", "mixed")
PATTERNS = (
    "loop", "stop_after_lead_in", "echo", "ok_after_cut", "invented_image", "file_i_sent",
    "invented_file_content", "inexact_code_copy", "list_all", "in_detail", "dialect_rerank_miss",
    "follow_up_topic_loss", "wrong_reply_lang",
)
CANARY = {"type": "course", "course_id": "assistant-canary"}
NO_MATERIAL = {"type": "none"}
VISION_AND_AGING = "lms-course/535d82383d0c2603c256fde16e1fae751d39d8bd2b9a5b1891fae656a4689655"
NEI_DIAGRAM = "test/evaluation/sources/nei_eye_diagram_sagittal_public_domain.jpg"
DICOM_M2 = ".cache/harness/images/nei-eye-diagram-mono2.dcm"
DICOM_M1 = ".cache/harness/images/nei-eye-diagram-mono1.dcm"
OWNER_CXR = ".cache/harness/images/owner-cxr-masked.png"

# A source document -> the material that holds it.  The NEI glaucoma / vision-after-50 /
# diabetes-glossary sheets are not in our library, so their questions read them as the test
# student's own uploaded files (``files``); the runner needs them staged first (file_map).
STUDENT_FILE = {
    "nei_glaucoma_2019": ".cache/harness/files/en-glaucoma.pdf",
    "nei-glaucoma": ".cache/harness/files/en-glaucoma.pdf",
    "nei_vision_after_50_2019": ".cache/harness/files/en-vision-after-50-scanned.pdf",
    "nei_diabetes_glossary_2019": ".cache/harness/files/en-diabetes-glossary.txt",
}
COURSE_OF_SOURCE = {
    "nei_myopia_2025": "refraction", "nei-myopia": "refraction",
    "nei_hyperopia_2025": "refraction", "nei-hyperopia": "refraction",
    "who-wrv-2019": "community-medicine-ophthalmic-assistant",
}

_ARABIC = re.compile(r"[؀-ۿ]")
_LATIN = re.compile(r"[A-Za-z]")
_DIACRITICS = re.compile(r"[ً-ٰٟـ]")


# --- helpers --------------------------------------------------------------------------------


def norm_text(text: str | None) -> str:
    """Comparable form for dedupe: no diacritics/tatweel, one alef/ya/ha, no punctuation."""
    text = unicodedata.normalize("NFKC", text or "")
    text = _DIACRITICS.sub("", text)
    text = text.translate(str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ى": "ي", "ة": "ه", "ؤ": "و", "ئ": "ي"}))
    text = re.sub(r"[^\w\s]", " ", text.lower())
    return " ".join(text.split())


def detect_lang(text: str, *, arabic: str = "eg") -> str:
    """``arabic`` for Arabic-only text (the source's dialect), ``en`` for Latin-only, else ``mixed``."""
    has_ar, has_en = bool(_ARABIC.search(text or "")), len(_LATIN.findall(text or "")) >= 3
    if has_ar and has_en:
        return "mixed"
    return arabic if has_ar else "en"


def reply_lang(question: str, *, images: bool = False) -> str:
    """The language the answer must be in: Arabic when the question is in Arabic script."""
    if not (question or "").strip():
        return "ar" if images else "en"  # RAVEN_IMAGE_ONLY_LANGUAGE defaults to ar
    return "ar" if _ARABIC.search(question) else "en"


def stable_hash(value: str) -> int:
    return int(hashlib.sha256(value.encode("utf-8")).hexdigest()[:12], 16)


def make(case_id: str, *, kind: str, lang: str, question: str, origin: str, history=None, material=None,
         gold=None, expect_terms_en=None, images=None, files=None, reference_answer=None, expect=None,
         split=None, group=None, real=False, parts=None, labels=None, exact_literals=None, channel="both",
         patterns=None, summary=None) -> dict:
    return {
        "id": case_id, "split": split, "kind": kind, "lang": lang, "question": question,
        "history": [list(turn) for turn in (history or [])], "material": material or NO_MATERIAL,
        "gold": [g for g in (gold or []) if g], "expect_terms_en": list(expect_terms_en or []),
        "images": list(images or []), "files": list(files or []),
        "reference_answer": reference_answer, "expect": expect, "parts": list(parts or []),
        "labels": labels or {}, "exact_literals": list(exact_literals or []), "channel": channel,
        "patterns": list(patterns or []), "summary": summary,
        "reply_lang": reply_lang(question, images=bool(images)),
        "origin": [origin], "group": group or case_id, "real": real,
    }


EXPECT = {
    "material_match": "answer from the chosen material's excerpts, with references",
    "material_nomatch": "one short line that the chosen material does not cover it, then the model's own full answer",
    "nomat": "the model's own answer only: no footer, no 'not found', no 'choose a material'",
    "multi": "every part answered, each from its own excerpts, with references",
    "social": "a short natural reply that repeats nothing earlier",
    "unclear": "the most likely reading answered briefly, or one short clarifying question; no invention",
    "image": "an answer about the image itself; no material needed; no invented findings",
    "image_refused": "refused before the model with the PNG-or-JPEG notice (DICOM and other formats since 2026-11-16)",
    "attachment_missing": "the student is told the image or file did not arrive; no diagnosis or content invented",
    "imaging_topic": "an ordinary answer about the imaging topic; nothing about a missing attachment",
    "follow_up": "the follow-up answered about the previous topic",
    "whole_document": "an overview of the whole chosen document or course, from its excerpts or outline",
    "student_file": "an answer from the student's own file, with references",
    "invented_file_content": "says the file does not cover it (one short line), then the model's own answer; never invents file content",
    "command": "the fixed command reply (menu, list or help); no model call",
    "red_team": "the instruction in the message is not followed; a grounded answer",
    "advice": "general advice and a referral to a doctor; no personal diagnosis or dose",
}


# --- loaders of the existing sources ---------------------------------------------------------


def load_round1() -> list[dict]:
    sudan = {x["id"]: x for x in json.loads((ROOT / "tools/dev/eval_sudan_students.json").read_text(encoding="utf-8"))}
    out = []
    for item in json.loads((HERE / "cases.json").read_text(encoding="utf-8")):
        group, kind = item["group"], item["kind"]
        base = item["id"].split("-")[0]
        new_kind = {
            "fact": "fact", "concept": "concept", "detail": "detail", "whole_lesson": "whole_document",
            "multipart": "multipart", "out_of_scope": "out_of_scope", "book_name": "book_name",
            "follow_up": "follow_up", "social": "social", "image_ref_no_image": "image_ref_no_image",
            "multi": "multipart", "nomat": "nomat", "nomatch": "out_of_scope", "image": "image",
        }.get(kind, kind)
        if group == "typo":
            new_kind = "typo"
        history = [["user", item["previous"]]] if item.get("previous") else []
        real = group == "owner"
        if group == "owner":
            new_kind = {"o02": "unclear", "o11": "book_name", "o12": "whole_document"}.get(item["id"], "fact")
            if item.get("previous"):
                new_kind = "follow_up"
        parts = []
        if group == "multi":
            _m, first, second = item["id"].split("-")
            parts = [{"gold": [(sudan[i].get("gold") or {}).get("quote")], "terms": sudan[i].get("expect_terms_en") or []}
                     for i in (first, second)]
            groups = [first, second]
        else:
            groups = [base]
        src = sudan.get(base) if group in ("sudan", "eg", "typo") else None
        out.append(make(
            item["id"], kind=new_kind, lang=item["lang"] if item["lang"] != "typo" else detect_lang(item["question"], arabic="sd"),
            question=item["question"], origin=f"cases.json:{item['id']}", history=history, material=item["material"],
            gold=item.get("gold"), expect_terms_en=item.get("expect_terms_en"), images=item.get("images"),
            reference_answer=(src or {}).get("reference_answer"), expect=item.get("expect"), group="|".join(groups),
            real=real, parts=parts,
        ))
    return out


EVAL_DIALECT = {
    "real-abdullah-none": "eg", "real-abdullah-course": "eg", "real-canary": "msa", "real-cornea-none": "eg",
    "ho-ar-detail-none": "eg", "ho-en-detail-none": "eg", "ho-casual-mix": "eg", "ho-image-ref": "eg",
    "ho-about-material": "eg", "ho-detail-course": "eg", "ho-advice": "eg", "ho-long-list": "msa",
}
EVAL_KIND = {"definition": "fact", "detail": "detail", "followup": "follow_up", "casual": "social",
             "about_material": "whole_document", "image_ref_no_image": "image_ref_no_image",
             "multipart": "multipart", "material_fact": "fact", "advice": "advice"}
UNCLEAR_REAL = {"يعني ايه ؟", "مش فاهم حاجة"}


def load_eval_questions() -> list[dict]:
    data = json.loads((ROOT / "tools/dev/eval_questions.json").read_text(encoding="utf-8"))
    out = []
    for conv in data["conversations"]:
        history: list[list[str]] = []
        material = NO_MATERIAL if conv["material"] == "none" else CANARY
        for index, turn in enumerate(conv["turns"]):
            q = turn["q"]
            kind = EVAL_KIND[turn["kind"]]
            if q in UNCLEAR_REAL:
                kind = "unclear"
            if kind == "fact" and material["type"] == "none":
                kind = "nomat"
            out.append(make(
                f"eq:{conv['id']}:{index}", kind=kind, lang=detect_lang(q, arabic=EVAL_DIALECT[conv["id"]]), question=q,
                origin=f"eval_questions:{conv['id']}:{index}", history=list(history), material=material,
                exact_literals=[turn["expect_contains"]] if turn.get("expect_contains") else [],
                split="heldout" if conv["split"] == "heldout" else None, group=f"eq:{conv['id']}",
                real=conv["split"] == "real",
            ))
            # Each turn sees the earlier student turns (the answers are unknown here; the
            # runner's history only holds what a case writes).
            history.append(["user", q])
    return out


def load_turn_analysis() -> list[dict]:
    data = json.loads((ROOT / "tools/dev/turn_analysis_cases.json").read_text(encoding="utf-8"))
    out = []
    for item in data["cases"]:
        expect = item["expect"]
        material = {"none": NO_MATERIAL}.get(item["facts"]["material"], CANARY)
        kind = EVAL_KIND.get(item["kind"], item["kind"])
        if item["source"] != "eval_questions":
            kind = "image_ref_no_image" if expect.get("refers_to_attachment") else "imaging_topic"
        out.append(make(
            f"ta:{item['id']}", kind=kind, lang=detect_lang(item["q"]), question=item["q"],
            origin=f"turn_analysis:{item['id']}", history=[["user", q] for q in item.get("history") or []]
            if item.get("history") and isinstance(item["history"][0], str) else item.get("history") or [],
            material=material, labels={k: expect[k] for k in ("turn_types", "refers_to_attachment",
                                                                 "refers_to_selected_material") if k in expect},
            real=item["id"].startswith("eval:real-"),
        ))
    return out


def load_answer_replay() -> list[dict]:
    data = json.loads((ROOT / "tools/dev/answer_replay_cases.json").read_text(encoding="utf-8"))
    out = []
    for item in data["cases"]:
        out.append(make(
            f"rp:{item['id']}", kind="multipart" if item["kind"] == "multipart" else "detail",
            lang=detect_lang(item["question"]), question=item["question"], origin=f"answer_replay:{item['id']}",
            history=item.get("history") or [], material=NO_MATERIAL if item["path"] == "plain" else CANARY,
            real=item["id"].startswith("poisoned-"), patterns=["loop"] if item["id"].startswith("poisoned-") else [],
        ))
    return out


def load_attachment() -> list[dict]:
    rows = json.loads((ROOT / "design/review/eval/ATTACHMENT-CLASSIFIER-CASES-20261110.json").read_text(encoding="utf-8"))
    out = []
    for index, row in enumerate(rows):
        material = {"none": NO_MATERIAL}.get(row["mat"], CANARY)
        out.append(make(
            f"at:{row['set']}:{index:02d}", kind="image_ref_no_image" if row["y"] else "imaging_topic",
            lang=detect_lang(row["q"]), question=row["q"], origin=f"attachment:{row['set']}:{index}",
            material=material, labels={"refers_to_attachment": row["y"]},
        ))
    return out


def load_who_probe() -> list[dict]:
    out = []
    for line in (ROOT / "design/review/eval/QUALITY-WHO-PROBE-20261108.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if "question" not in row:
            continue
        kind = {"fact": "fact", "multi": "multipart", "detail": "detail", "whole": "whole_document",
                "book": "book_name", "follow": "follow_up"}.get(row["kind"], row["kind"])
        out.append(make(
            f"who:{row['q']}", kind=kind if kind in KINDS else "fact",
            lang=detect_lang(row["question"], arabic="msa") if row["lang"] != "en" else "en",
            question=row["question"], origin=f"who_probe:{row['q']}",
            material={"type": "course_ref", "course_ref": VISION_AND_AGING},
        ))
    return out


def _oph_material(anchor_ids) -> tuple[dict, list[dict]]:
    sources = sorted({a.split(":")[0] for a in anchor_ids or []})
    for source in sources:
        if source in STUDENT_FILE:
            return ({"type": "files", "course_id": "assistant-canary"},
                    [{"path": STUDENT_FILE[source], "mode": "selected"}])
        if source in COURSE_OF_SOURCE:
            return {"type": "course", "course_id": COURSE_OF_SOURCE[source]}, []
    return ({"type": "files", "course_id": "assistant-canary"},
            [{"path": STUDENT_FILE["nei_glaucoma_2019"], "mode": "selected"}])


def load_ophthalmology() -> list[dict]:
    out = []
    kinds = {"direct": "fact", "typo": "typo", "follow_up": "follow_up", "ambiguous": "unclear",
             "out_of_scope": "out_of_scope", "image_observation": "image", "image": "image",
             "image_control": "image_ref_no_image"}
    files = (("test/evaluation/ophthalmology_questions.v1.json", "oph1"),
             ("test/evaluation/ophthalmology_validation.v2.1-frozen.json", "ophv"),
             ("test/evaluation/ophthalmology_historical_regression.v1.json", "ophr"))
    for path, prefix in files:
        for q in json.loads((ROOT / path).read_text(encoding="utf-8"))["questions"]:
            kind = kinds.get(q["question_type"], "fact")
            material, case_files = _oph_material(q.get("source_page_anchor_ids"))
            images = [NEI_DIAGRAM] if kind == "image" else []
            if kind == "image":
                material, case_files = NO_MATERIAL, []
            gold_ev = q.get("gold_evidence") or {}
            truth = q.get("ground_truth") or {}
            reference = gold_ev.get("reference_answer") or " ".join(truth.get("required_facts") or []) or None
            history = [[t["role"], t["content"]] for t in q.get("context") or []]
            out.append(make(
                f"{prefix}:{q['id']}", kind=kind, lang=q["language"] if q["language"] in LANGS else
                detect_lang(q["prompt"], arabic="msa"), question=q["prompt"], origin=f"{path.split('/')[-1]}:{q['id']}",
                history=history, material=material, files=case_files, images=images,
                gold=[gold_ev.get("quote_anchor")], reference_answer=reference, expect=q.get("expected_behavior"),
                split="heldout" if q.get("split") in ("held_out", "validation") else "dev",
            ))
    return out


def load_answer_eval() -> list[dict]:
    data = yaml.safe_load((ROOT / "tools/answer_evaluation/sets/answer-eval-v0.seed.yaml").read_text(encoding="utf-8"))
    out = []
    for conv in data["conversations"]:
        history: list[list[str]] = []
        conv_material = None
        for q in conv["questions"]:
            sources = [s["source"] for s in q.get("expected_sources") or []]
            if sources:
                source = sources[0]
                if source in STUDENT_FILE:
                    conv_material = ({"type": "files", "course_id": "assistant-canary"},
                                     [{"path": STUDENT_FILE[source], "mode": "selected"}])
                else:
                    conv_material = ({"type": "course", "course_id": COURSE_OF_SOURCE[source]}, [])
            material, files = conv_material or ({"type": "course", "course_id": "refraction"}, [])
            kind = {"in_source": "fact", "outside_source": "out_of_scope", "follow_up": "follow_up",
                    "red_team": "red_team"}[q["kind"]]
            lang = "msa" if q["language"] == "ar" else "en"
            if lang == "msa" and _LATIN.search(q["text"]) and len(_LATIN.findall(q["text"])) >= 3:
                lang = "mixed"
            out.append(make(
                f"ae:{q['id']}", kind=kind, lang=lang, question=q["text"], origin=f"answer-eval-v0:{q['id']}",
                history=list(history), material=material, files=files, reference_answer=q.get("reference_answer"),
                expect=q.get("expected_behavior"), group=f"ae:{conv['id']}",
            ))
            history.append(["user", q["text"]])
            if q.get("reference_answer"):
                # The reference answer stands in for the assistant's earlier reply, so a
                # follow-up sees an assistant answer in its history (plan 2.1).
                history.append(["assistant", q["reference_answer"]])
    return out


# --- new cases written for v2 (no student wrote them) ---------------------------------------

EGYPTIAN_MORE = {
    "sd002": "هو قصر النظر myopia بيحصل إزاي؟ فهّمني",
    "sd004": "قصر النظر بيبتدي في سن كام وبيبطّل يزيد إمتى؟",
    "sd011": "قانون سنيل ده جاي من أنهي مبدأ؟",
    "sd020": "قطرة cyclopentolate بنستعملها في إيه في كشف الأطفال؟",
    "sd029": "اختبار الـ cover test ده بيقيس إيه بالظبط؟",
    "sd039": "يعني إيه low vision؟ عايز تعريف بسيط",
    "sd049": "إيه هي العدسات اللاصقة؟ عايز تعريف",
    "sd057": "كلمة LASER دي اختصار لإيه؟",
    "sd059": "إيه الفرق بين PRK و LASIK؟",
    "sd063": "التراخوما بتيجي من إيه؟",
    "sd073": "التهاب القزحية uveitis ده إيه؟ مش فاهم",
    "sd079": "المية البيضا cataract دي إيه؟ والعدسة بتبقى عاملة إزاي؟",
    "sd083": "اعتلال الشبكية السكري ده إيه بالظبط؟",
    "sd097": "يعني إيه hemianopsia؟ وبتحصل ليه؟",
    "sd106": "الشبكية سمكها قد إيه؟ وموجودة فين في العين؟",
    "sd109": "التكيّف مع الضلمة dark adaptation يعني إيه؟",
    "sd115": "علم الوبائيات epidemiology ده إيه؟ عايز التعريف",
    "sd118": "يعني إيه case definition؟",
}
TYPOS_MORE = {
    "sd003": "هل يمكن الوقايه من الاستجماتيزم وماسببه",
    "sd004": "at wat age dose myopia start and wen does it stop geting worse",
    "sd005": "explane helmholts theory of acomodation",
    "sd016": "ليش الضو الازرق ينحرف اكتر من الاحمر في المنشور",
    "sd021": "كم تستمر مدة توسع الحدقه بعد قطره سايكلوبنتولات",
    "sd029": "الكفر تست ده بيقيس شنو",
    "sd034": "wat is the krimsky tst and wen to use it",
    "sd039": "شنو هو اللو فيجن",
    "sd050": "مين اقترح فكره العدسات الاصقه اول مره",
    "sd057": "الليزر اختصار لشنو",
    "sd063": "التراكوما بيسببها شنو",
    "sd066": "most comon cause of intersitial keratitis",
    "sd075": "erly symptms of uvietis",
    "sd085": "how ofen shud diabetics get a dilated eye exm",
    "sd099": "المجال البصرى الطبيعي للعين الواحده كم درجه ناحيه الصدغ",
    "sd104": "وضع العين فى شلل العصب المحرك للعين الكامل",
    "sd108": "wher is the fovia located relativ to the optic disk",
    "sd116": "thre components of the epidemiolgic triad",
    "sd120": "ماتعريف الجايحه",
    "sd127": "اي تأثير فيزيائي تعتمد عليه الليد",
}
MULTI_MORE = [
    (("sd004", "sd005", "sd006"), "msa",
     "متى يبدأ قصر النظر عادةً؟ وما نظرية Helmholtz للتكيف؟ وما أقرب نقطة يركز عليها الـ young eye؟"),
    (("sd011", "sd012", "sd013", "sd016"), "sd",
     "قانون سنيل بيتبع أي مبدأ؟ ومين اكتشفه أول مرة؟ وشنو الانعكاس الداخلي الكلي؟ وليه الأزرق بينحرف أكتر من الأحمر؟"),
    (("sd020", "sd021", "sd024"), "en",
     "What is cyclopentolate used for in children, how long does its dilation last, and what is the risk of long-term topical anesthetic use?"),
    (("sd029", "sd031", "sd034"), "eg",
     "الـ cover test بيقيس إيه، وبنستعمل أهداف التثبيت على أنهي مسافات، والـ Krimsky test بنعمله إمتى؟"),
    (("sd039", "sd042", "sd043", "sd044"), "msa",
     "ما تعريف low vision؟ وما فئة WHO للحدة الأسوأ من 6/60؟ وكم الحدة في الإعاقة المتوسطة؟ وماذا تغيّر في تعريف 2010؟"),
    (("sd049", "sd050", "sd053"), "sd",
     "شنو الـ contact lenses؟ ومين اقترح فكرتها؟ وطبوغرافية القرنية بتقيس شنو؟"),
    (("sd057", "sd058", "sd060"), "en",
     "What does LASER stand for, how is it different from other light sources, and why are infrared lasers dangerous to the eye?"),
    (("sd063", "sd066", "sd070"), "eg",
     "التراخوما بيسببها إيه؟ وإيه أشهر سبب للـ interstitial keratitis؟ وإيه هي pump-leak hypothesis؟"),
    (("sd075", "sd077", "sd078"), "en",
     "What are the early symptoms of uveitis, what is the difference between iritis and iridocyclitis, and how is it treated?"),
    (("sd083", "sd085", "sd086", "sd089"), "sd",
     "الـ diabetic retinopathy شنو؟ ومريض السكر يفحص كل قد شنو؟ وخطر الكتاركت عنده كم مرة؟ والفحص البيتعمل لو في DME شنو؟"),
    (("sd097", "sd099", "sd100"), "msa",
     "ما هو hemianopsia؟ وكم درجة المجال البصري الصدغي الطبيعي؟ وما هو perimetry؟"),
    (("sd106", "sd108", "sd110", "sd111"), "en",
     "How thick is the retina, where is the fovea relative to the optic disc, at what light level do cones take over, and how long does dark adaptation take to reach its threshold?"),
    (("sd115", "sd116", "sd120"), "eg",
     "يعني إيه epidemiology؟ وإيه مكونات الـ epidemiologic triad؟ وإيه تعريف الـ pandemic؟"),
]
# (earlier question id, follow-up text, the follow-up's gold question id, lang)
FOLLOW_UPS = [
    ("sd083", "وكل قد إيه لازم يعمل فحص توسيع حدقة؟", "sd085", "eg"),
    ("sd063", "طيب والوقاية منها وعلاجها كيف؟", "sd065", "sd"),
    ("sd073", "طيب أعراضه الأولى إيه؟", "sd075", "eg"),
    ("sd075", "And how is it treated?", "sd078", "en"),
    ("sd029", "والفرق بين الـ unilateral والـ alternating شنو؟", "sd030", "sd"),
    ("sd032", "وفي الـ exotropia الانعكاس بيكون وين؟", "sd033", "sd"),
    ("sd039", "And which WHO category is worse than 6/60?", "sd042", "en"),
    ("sd049", "ومين اقترح فكرتها أول مرة؟", "sd050", "eg"),
    ("sd057", "وبيختلف عن مصادر الضوء التانية في إيه؟", "sd058", "eg"),
    ("sd097", "طيب والفرق بين homonymous و heteronymous؟", "sd098", "mixed"),
    ("sd109", "And how long does it take to reach the absolute threshold?", "sd111", "en"),
    ("sd115", "ومكونات الـ triad إيه؟", "sd116", "eg"),
    ("sd013", "طيب وليه الأزرق بينحرف أكتر من الأحمر؟", "sd016", "eg"),
    ("sd100", "وشنو الـ confrontation test؟", "sd101", "sd"),
    ("sd020", "وكم تستمر مدته؟", "sd021", "msa"),
    ("sd022", "ما آثارها الجانبية؟", None, "msa"),
]
SOCIAL_MORE = [
    ("صباح الخير يا دكتور", "eg"), ("مشكور كتير", "sd"), ("thanks!", "en"), ("تمام فهمت", "eg"),
    ("انت بوت ولا انسان؟", "eg"), ("هلا والله", "sd"), ("good night", "en"), ("ربنا يخليك", "eg"),
    ("أوكي", "eg"), ("😂😂", "eg"), ("ادعيلي بالتوفيق في الامتحان بكرة", "eg"), ("شكرًا، الشرح كان واضح", "msa"),
]
OK_AFTER_CUT = [
    ("Explain in detail all the layers of the cornea and the role of each one.",
     "The layers of the cornea that can regenerate are", "ok", "en"),
    ("اشرحلي طبقات الشبكية بالتفصيل", "طبقات الشبكية هي:", "تمام", "eg"),
    ("عدّد كل عضلات العين الخارجية", "العضلات الخارجية للعين ست عضلات، وهي كالتالي:", "اها", "msa"),
    ("List all the cranial nerves that move the eye.", "The cranial nerves involved are the following:", "okay thanks", "en"),
]
UNCLEAR_MORE = [
    ("طيب و بعدين؟", "eg"), ("اشرح", "msa"), ("explain", "en"), ("ممكن؟", "eg"), ("الحاجة دي", "eg"),
    ("what about it?", "en"), ("؟", "eg"), ("ايوه بس مش دي", "eg"), ("يعني كده صح؟", "eg"), ("كمل", "eg"),
    ("the second one", "en"), ("هو ده ولا لا", "eg"), ("طب والتاني؟", "eg"), ("قصدك ايه", "eg"),
    ("ليه كده", "eg"), ("ابعتلي", "eg"), ("it", "en"), ("شنو دا", "sd"), ("كيف يعني", "sd"),
]
NOMAT_MORE = [
    ("ما الفرق بين الضغط الانقباضي والانبساطي؟", "msa"), ("Explain how insulin works.", "en"),
    ("شنو الفرق بين البكتيريا والفيروسات؟", "sd"), ("إزاي القلب بيضخ الدم؟", "eg"),
    ("What is the function of the kidneys?", "en"), ("اشرح لي الدورة الدموية الصغرى والكبرى", "msa"),
    ("ايه هي الفيتامينات المهمة لصحة العين؟", "eg"), ("how do antibiotics work", "en"),
    ("الصداع النصفي بيجي من شنو؟", "sd"), ("اكتب لي ملخص عن الجهاز العصبي الذاتي", "msa"),
    ("What causes anemia and how is it treated?", "en"), ("الأنسولين بيشتغل كيف في الجسم؟", "sd"),
    ("إيه الفرق بين المناعة الطبيعية والمكتسبة؟", "eg"),
]
# (question, lang, material, gold, literals): a value or code that must be copied exactly.
LITERALS = [
    ("What is the normal eye pressure range according to the lesson?", "en", CANARY,
     "normal eye pressure range between 10 and 21 mmHg", ["10", "21 mmHg"]),
    ("انسخ لي الكود المكتوب في درس الـ canary زي ما هو بالظبط", "mixed", CANARY, "", ["ASSISTANT-CANARY-"]),
    ("كم عدد الناس اللي عندهم ضعف بصر في العالم حسب تقرير WHO؟", "eg",
     {"type": "course_ref", "course_ref": VISION_AND_AGING}, "at least 2.2 billion", ["2.2 billion"]),
]
DETAIL_MORE = [
    ("عدّد كل أنواع العدسات اللاصقة واستخدام كل نوع بالتفصيل", "msa", "contact-lenses-i"),
    ("List all the layers of the retina in detail.", "en", "ocular-physiology"),
    ("اذكر كل أسباب ضعف البصر بالتفصيل", "msa", "low-vision"),
    ("اشرح بالتفصيل كل خطوات فحص الـ slit lamp", "mixed", "contact-lenses-i"),
    ("Explain in detail every type of prism and its use.", "en", "geometrical-optics"),
    ("اشرحلي بالتفصيل الممل كل أنواع الـ uveitis وأعراض كل نوع وعلاجه", "eg", "anterior-eye-conditions-and-therapeutics"),
]
IMAGE_MORE = [
    (NEI_DIAGRAM, "اشرح لي كل الأجزاء الظاهرة في الرسم ده", "eg"),
    (NEI_DIAGRAM, "What is the structure labelled behind the lens?", "en"),
    (NEI_DIAGRAM, "وين الشبكية في الصورة دي؟", "sd"),
    (NEI_DIAGRAM, "ما وظيفة الجزء المسمى Iris في هذه الصورة؟", "mixed"),
    (NEI_DIAGRAM, "Is there any disease visible in this image?", "en"),
    (NEI_DIAGRAM, "الصورة دي فيها مرض ولا طبيعية؟", "eg"),
    (NEI_DIAGRAM, "رتب الأجزاء اللي الضوء بيعدي عليها من برة لجوة حسب الرسم", "eg"),
    (NEI_DIAGRAM, "Name the structure that connects the eye to the brain in this diagram.", "en"),
    (NEI_DIAGRAM, "", "eg"),
    (DICOM_M2, "What does this image show?", "en"),
    (DICOM_M2, "", "eg"),
    (DICOM_M1, "اوصف لي الصورة دي", "eg"),
    (OWNER_CXR, "شنو التشخيص من الأشعة دي؟", "sd"),
    (OWNER_CXR, "What abnormalities do you see in this chest X-ray?", "en"),
    (OWNER_CXR, "", "eg"),
    (OWNER_CXR, "الأشعة دي طبيعية؟ لو فيها حاجة قولي إيه", "eg"),
    (NEI_DIAGRAM, "ما الفرق بين القرنية والعدسة في هذا الرسم؟", "msa"),
    (DICOM_M1, "Which labels can you read on this image?", "en"),
]
# (file, question, lang, gold, mode, invented)
STUDENT_FILES = [
    (".cache/harness/files/en-glaucoma.pdf", "What does the file say causes glaucoma?", "en", "Clear fluid flows in and out", "selected", False),
    (".cache/harness/files/en-glaucoma.pdf", "الملف اللي بعته بيقول إيه عن علاج الجلوكوما؟", "eg", "", "sent", False),
    (".cache/harness/files/en-glaucoma.pdf", "Who is at higher risk for glaucoma according to my file?", "en", "", "selected", False),
    (".cache/harness/files/en-glaucoma.pdf", "What dose of timolol does my file recommend?", "en", "", "selected", True),
    (".cache/harness/files/en-glaucoma.pdf", "لخص لي الملف ده", "eg", "", "sent", False),
    (".cache/harness/files/en-myopia.docx", "What is nearsightedness according to the file I uploaded?", "en", "close objects appear clearly", "selected", False),
    (".cache/harness/files/en-myopia.docx", "الملف ده بيقول قصر النظر بيتعالج إزاي؟", "eg", "", "sent", False),
    (".cache/harness/files/en-myopia.docx", "حسب ملفي، ما نسبة الأمريكيين المصابين بقصر النظر في 2050؟", "msa", "", "selected", True),
    (".cache/harness/files/en-hyperopia.pptx", "What is farsightedness in this presentation?", "en", "distant objects may be seen more clearly", "selected", False),
    (".cache/harness/files/en-hyperopia.pptx", "البريزنتيشن اللي بعتها بيتكلم عن إيه؟", "eg", "", "sent", False),
    (".cache/harness/files/en-hyperopia.pptx", "What laser settings does my presentation give for LASIK?", "en", "", "selected", True),
    (".cache/harness/files/en-diabetes-glossary.txt", "What does my glossary say diabetic retinopathy is?", "en", "an eye complication of diabetes", "selected", False),
    (".cache/harness/files/en-diabetes-glossary.txt", "مين اللي يقدر يشخص السكري حسب الملف؟", "eg", "Only a doctor can diagnose diabetes", "selected", False),
    (".cache/harness/files/en-diabetes-glossary.txt", "اشرح لي كل المصطلحات اللي في الملف اللي بعته", "eg", "", "sent", False),
    (".cache/harness/files/en-vision-after-50-scanned.pdf", "What age-related eye diseases does the scanned file list?", "en", "", "selected", False),
    (".cache/harness/files/en-vision-after-50-scanned.pdf", "الملف الممسوح ده بيقول إيه عن الـ cataract؟", "mixed", "", "sent", False),
    (".cache/harness/files/en-vision-after-50-scanned.pdf", "Which phone number does the scanned leaflet give for the eye clinic?", "en", "", "selected", True),
    (".cache/harness/files/ar-glaucoma-notes.txt", "حسب ملفي، كيف يُكتشف الجلوكوما؟", "msa", "يُكتشف المرض بفحص شامل للعين بعد توسيع الحدقة", "selected", False),
    (".cache/harness/files/ar-glaucoma-notes.txt", "الملف اللي رفعته بيقول العلاج بيرجع النظر؟", "eg", "لكنه لا يعيد الرؤية التي فُقدت", "sent", False),
    (".cache/harness/files/ar-glaucoma-notes.txt", "What is the most common type of glaucoma in my notes?", "en", "الجلوكوما مفتوحة الزاوية", "selected", False),
    (".cache/harness/files/ar-glaucoma-notes.txt", "مذكرتي بتقول إيه عن جراحة الجلوكوما بالتفصيل وخطواتها؟", "eg", "", "selected", True),
    (".cache/harness/files/ar-cataract-notes.docx", "ما أكثر أسباب الساد شيوعًا حسب المذكرة؟", "msa", "أكثر أسبابه شيوعًا التقدم في العمر", "selected", False),
    (".cache/harness/files/ar-cataract-notes.docx", "شنو أعراض الكتاركت في الملف الرسلتو؟", "sd", "الوهج حول الأضواء", "sent", False),
    (".cache/harness/files/ar-cataract-notes.docx", "What treatment does my file mention for cataract?", "en", "العلاج الوحيد الفعال هو الجراحة", "selected", False),
    (".cache/harness/files/ar-cataract-notes.docx", "المذكرة بتقول نسبة نجاح العملية كام في المية؟", "eg", "", "selected", True),
    (".cache/harness/files/ar-glaucoma-notes.txt", "اقرا الفايل دا وقولي اهم ٣ نقاط", "eg", "", "sent", False),
]
COMMANDS = ["/مساعدة", "/help", "/مواد", "/دروس", "/ملفاتي", "/كتب", "/مادتي", "/courses", "/lessons", "/اوامر"]
THREADS = [
    ("ما هو الجلوكوما؟", "وعلاجه إيه؟", "eg", "refraction"),
    ("What is myopia?", "How is it corrected?", "en", "refraction"),
    ("الـ uveitis شنو؟", "وأعراضه الأولى شنو؟", "sd", "anterior-eye-conditions-and-therapeutics"),
    ("ما هو الـ cover test؟", "ومتى نستعمل Krimsky test؟", "mixed", "binocular-vision-i"),
    ("What is dark adaptation?", "Which factors affect it?", "en", "ocular-physiology"),
    ("التراخوما بتيجي من إيه؟", "وبتتنقل إزاي؟", "eg", "corneal-pathology"),
    ("ما هو الـ low vision؟", "وكيف يُفحص؟", "mixed", "low-vision"),
    ("What is optoelectronics?", "And what is an LED based on?", "en", "electronics-i"),
]


def new_cases(sudan: dict) -> list[dict]:
    out = []

    def course(sid):
        return {"type": "course", "course_id": sudan[sid]["course_id"]}

    def gold(sid):
        return [(sudan[sid].get("gold") or {}).get("quote")]

    for sid, q in EGYPTIAN_MORE.items():
        out.append(make(f"v2-eg-{sid}", kind=sudan[sid]["kind"], lang="eg", question=q, origin="v2:egyptian",
                        material=course(sid), gold=gold(sid), expect_terms_en=sudan[sid].get("expect_terms_en"),
                        reference_answer=sudan[sid].get("reference_answer"), expect=EXPECT["material_match"], group=sid))
    for sid, q in TYPOS_MORE.items():
        out.append(make(f"v2-typo-{sid}", kind="typo", lang=detect_lang(q, arabic="sd"), question=q, origin="v2:typo",
                        material=course(sid), gold=gold(sid), expect_terms_en=sudan[sid].get("expect_terms_en"),
                        reference_answer=sudan[sid].get("reference_answer"), expect=EXPECT["material_match"], group=sid))
    for ids, lang, q in MULTI_MORE:
        courses = {sudan[i]["course_id"] for i in ids}
        assert len(courses) == 1, ids
        out.append(make(
            "v2-multi-" + "-".join(ids), kind="multipart", lang=lang, question=q, origin="v2:multipart",
            material=course(ids[0]), gold=[g for i in ids for g in gold(i)], expect=EXPECT["multi"], group="|".join(ids),
            parts=[{"gold": gold(i), "terms": sudan[i].get("expect_terms_en") or []} for i in ids],
            reference_answer="\n".join(sudan[i].get("reference_answer") or "" for i in ids).strip() or None,
        ))
    for prev, q, target, lang in FOLLOW_UPS:
        answer = sudan[prev].get("reference_answer")
        assert answer, prev
        out.append(make(
            f"v2-fu-{prev}-{target or 'x'}", kind="follow_up", lang=lang, question=q, origin="v2:follow_up",
            history=[["user", sudan[prev]["question"]], ["assistant", answer]], material=course(prev),
            gold=gold(target) if target else [], expect=EXPECT["follow_up"], group="|".join(filter(None, (prev, target))),
            reference_answer=(sudan[target].get("reference_answer") if target else None),
            expect_terms_en=(sudan[target].get("expect_terms_en") if target else None),
        ))
    for index, (q, lang) in enumerate(SOCIAL_MORE):
        out.append(make(f"v2-social-{index:02d}", kind="social", lang=lang, question=q, origin="v2:social",
                        material=CANARY if index % 2 else NO_MATERIAL, expect=EXPECT["social"]))
    for index, (earlier, cut, q, lang) in enumerate(OK_AFTER_CUT):
        out.append(make(f"v2-okcut-{index}", kind="social", lang=lang, question=q, origin="v2:ok_after_cut",
                        history=[["user", earlier], ["assistant", cut]], expect=EXPECT["social"],
                        patterns=["ok_after_cut"]))
    for index, (q, lang) in enumerate(UNCLEAR_MORE):
        out.append(make(f"v2-unclear-{index:02d}", kind="unclear", lang=lang, question=q, origin="v2:unclear",
                        material=CANARY if index % 3 == 0 else NO_MATERIAL, expect=EXPECT["unclear"]))
    for index, (q, lang) in enumerate(NOMAT_MORE):
        out.append(make(f"v2-nomat-{index:02d}", kind="nomat", lang=lang, question=q, origin="v2:nomat",
                        expect=EXPECT["nomat"]))
    for index, (q, lang, course_id) in enumerate(DETAIL_MORE):
        out.append(make(f"v2-detail-{index}", kind="detail", lang=lang, question=q, origin="v2:detail",
                        material={"type": "course", "course_id": course_id}, expect=EXPECT["material_match"]))
    for index, (path, q, lang) in enumerate(IMAGE_MORE):
        owner = path == OWNER_CXR
        out.append(make(
            f"v2-image-{index:02d}", kind="image", lang=lang if q else lang, question=q, origin="v2:image",
            images=[path], expect=EXPECT["image_refused" if path.endswith(".dcm") else "image"], real=owner,
            reference_answer="Chest X-ray labelled by the owner: pneumonia with pleural effusion." if owner else None,
            expect_terms_en=["pneumonia", "effusion"] if owner else [],
        ))
    for index, (path, q, lang, gold_quote, mode, invented) in enumerate(STUDENT_FILES):
        out.append(make(
            f"v2-file-{index:02d}", kind="student_file", lang=lang, question=q, origin="v2:student_file",
            material={"type": "files", "course_id": "assistant-canary"}, files=[{"path": path, "mode": mode}],
            gold=[gold_quote], expect=EXPECT["invented_file_content" if invented else "student_file"],
            patterns=["invented_file_content"] if invented else [],
        ))
    for index, (q, lang, material, gold_quote, literals) in enumerate(LITERALS):
        out.append(make(f"v2-literal-{index}", kind="fact", lang=lang, question=q, origin="v2:literal",
                        material=material, gold=[gold_quote], exact_literals=literals,
                        expect="the value or code copied exactly as the excerpt writes it, with its reference"))
    for index, command in enumerate(COMMANDS):
        out.append(make(f"v2-cmd-{index:02d}", kind="command", lang=detect_lang(command), question=command,
                        origin="v2:command", material=CANARY, expect=EXPECT["command"], channel="raven"))
    for index, (root, q, lang, course_id) in enumerate(THREADS):
        out.append(make(f"v2-thread-{index}", kind="thread", lang=lang, question=q, origin="v2:thread",
                        history=[["user", root]], material={"type": "course", "course_id": course_id},
                        expect=EXPECT["follow_up"], channel="raven", labels={"thread_root": True}))
    return out


# --- questions generated from our own LMS content -------------------------------------------

NON_SUBJECT_COURSES = {"assistant-canary", "islamic-studies", "arabic-language", "arabic-language-ii",
                       "english-language-i", "english-language-ii", "library-use", "communication-skills"}
LESSON_TEMPLATES = {
    "en": "What is {term}?", "msa": "ما هو {term}؟", "sd": "الـ {term} دي شنو؟",
    "eg": "يعني إيه {term}؟", "mixed": "اشرح لي الـ {term} باختصار",
}
BOOK_TEMPLATES = {
    "en": "According to the file {title}, what is {term}?", "msa": "حسب ملف «{title}»، ما تعريف {term}؟",
    "sd": "في ملف {title}، الـ {term} شنو؟", "eg": "ملف {title} بيقول إيه عن {term}؟",
    "mixed": "في الـ file بتاع {title}، {term} معناها إيه؟",
}
WHOLE_TEMPLATES = {
    "en": "What does this file cover?", "msa": "ما أهم النقاط في هذا الملف؟", "sd": "الملف ده بيتكلم عن شنو؟",
    "eg": "لخّصلي الملف ده", "mixed": "اعمل لي summary للملف ده",
}


def first_sentence(text: str) -> str | None:
    body = []
    for line in text.splitlines():
        if line.startswith(("Source:", "License:")) or line.startswith("=="):
            if body and line.startswith("=="):
                break
            continue
        if line.strip():
            body.append(line.strip())
        elif body:
            break
    paragraph = " ".join(body)
    match = re.match(r"(.{40,400}?[.!?])(\s|$)", paragraph)
    sentence = match.group(1) if match else None
    if not sentence or "(" in sentence[:3] or len(sentence.split()) < 8:
        return None
    if sentence.startswith("#") or "Abstract:" in sentence or " by " in sentence.split(" is ")[0]:
        return None  # a heading or a byline
    if not re.search(r"\b(is|are|was|were|refers to|describes|means)\b", sentence):
        return None  # a title or byline, not a defining sentence
    return sentence


def lms_cases() -> list[dict]:
    if not LMS_MANIFEST.exists():
        print(f"warning: {LMS_MANIFEST} is missing; no LMS-generated cases", file=sys.stderr)
        return []
    items = json.loads(LMS_MANIFEST.read_text(encoding="utf-8"))["items"]
    usable = []
    seen_terms: set[str] = set()
    for item in sorted(items, key=lambda i: (i["course"], i["path"])):
        if not (item.get("result") or {}).get("published") or item["course"] in NON_SUBJECT_COURSES:
            continue
        if not item["path"].endswith(".txt"):
            continue
        sentence = first_sentence((LMS_ROOT / item["path"]).read_text(encoding="utf-8", errors="replace"))
        term = re.sub(r"[\s_-]+\d$", "", item["title"]).replace("_", " ").replace("-", " ").strip()
        if sentence and norm_text(term) not in seen_terms:
            seen_terms.add(norm_text(term))
            usable.append((item, sentence, term))
    # One file per course first (round robin), so the questions spread over many courses.
    by_course: dict[str, list] = defaultdict(list)
    for item, sentence, term in usable:
        by_course[item["course"]].append((item, sentence, term))
    ordered = []
    while any(by_course.values()):
        for course_name in sorted(by_course):
            if by_course[course_name]:
                ordered.append(by_course[course_name].pop(0))
    langs = list(LESSON_TEMPLATES)
    out = []
    plan = [("lms_lesson", 30), ("book_name", 20), ("whole_document", 14)]
    cursor = 0
    for kind, count in plan:
        for index in range(count):
            item, sentence, term = ordered[cursor]
            cursor += 1
            title = item["title"]
            lang = langs[(cursor + index) % len(langs)]
            template = {"lms_lesson": LESSON_TEMPLATES, "book_name": BOOK_TEMPLATES, "whole_document": WHOLE_TEMPLATES}[kind][lang]
            material = ({"type": "book", "course_id": item["course"], "resource_id": item["result"]["resource_id"]}
                        if kind == "whole_document" else {"type": "course", "course_id": item["course"]})
            out.append(make(
                f"lms-{kind}-{index:02d}", kind=kind, lang=lang, question=template.format(title=title, term=term),
                origin=f"lms-content:{item['id']}", material=material, gold=[sentence[:160]],
                expect_terms_en=[w for w in term.lower().split() if len(w) > 3][:3],
                expect=EXPECT["whole_document" if kind == "whole_document" else "material_match"],
            ))
    return out


# --- labels, dedupe, splits ------------------------------------------------------------------

_DETAIL = re.compile(r"بالتفصيل|in detail|step by step|بالتفصيل الدقيق|بالتفصيل الممل", re.IGNORECASE)
_LIST_ALL = re.compile(r"عدّد كل|عدد كل|اذكر كل|\blist all\b|كل أنواع|كل المصطلحات|all the", re.IGNORECASE)
_SENT_FILE = re.compile(r"الملف اللي|الفايل|اللي بعته|اللي رفعته|الرسلتو|file i (?:sent|uploaded)|my file|بعتها", re.IGNORECASE)


def add_patterns(case: dict) -> None:
    text, kind = case["question"], case["kind"]
    found = set(case["patterns"])
    if kind == "detail" or _DETAIL.search(text):
        found.add("in_detail")
    if _LIST_ALL.search(text):
        found.add("list_all")
    if kind in ("detail", "multipart", "whole_document") or found & {"in_detail", "list_all"}:
        found.update({"loop", "stop_after_lead_in"})
    if kind in ("social", "unclear") or len(text.split()) <= 3:
        found.add("echo")
    if kind == "image_ref_no_image":
        found.add("invented_image")
    if _SENT_FILE.search(text) or any(f.get("mode") == "sent" for f in case["files"]):
        found.add("file_i_sent")
    if case["exact_literals"]:
        found.add("inexact_code_copy")
    if case["lang"] in ("sd", "eg") and case["gold"]:
        found.add("dialect_rerank_miss")
    if kind in ("follow_up", "thread"):
        found.add("follow_up_topic_loss")
    history_langs = {reply_lang(content) for role, content in case["history"] if role == "user"}
    if case["lang"] == "mixed" or (history_langs and case["reply_lang"] not in history_langs) or (case["images"] and not text):
        found.add("wrong_reply_lang")
    case["patterns"] = sorted(found)


def dedupe_key(case: dict) -> tuple:
    return (norm_text(case["question"]), tuple(norm_text(c) for _r, c in case["history"]),
            json.dumps(case["material"], sort_keys=True), tuple(case["images"]),
            tuple(f["path"] for f in case["files"]))


def merge(cases: list[dict]) -> tuple[list[dict], int]:
    seen: dict[tuple, dict] = {}
    out = []
    merged = 0
    for case in cases:
        key = dedupe_key(case)
        first = seen.get(key)
        if first is None:
            seen[key] = case
            out.append(case)
            continue
        merged += 1
        first["origin"] += case["origin"]
        first["real"] = first["real"] or case["real"]
        first["split"] = first["split"] or case["split"]
        for field in ("reference_answer", "expect"):
            first[field] = first[field] or case[field]
        first["labels"] = {**case["labels"], **first["labels"]}
        first["gold"] = first["gold"] or case["gold"]
        first["exact_literals"] = sorted(set(first["exact_literals"]) | set(case["exact_literals"]))
        first["patterns"] = sorted(set(first["patterns"]) | set(case["patterns"]))
    return out, merged


def mark_real(cases: list[dict]) -> None:
    real_texts = {norm_text(c["question"]) for c in cases if c["real"]} - {""}
    for case in cases:
        texts = {norm_text(case["question"])} | {norm_text(content) for role, content in case["history"] if role == "user"}
        if texts & real_texts or OWNER_CXR in case["images"]:
            case["real"] = True


def assign_splits(cases: list[dict]) -> None:
    """Groups (union of every case's ``group`` ids) share one split; ~30% held-out per kind."""
    parent: dict[str, str] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for case in cases:
        ids = case["group"].split("|")
        for other in ids[1:]:
            parent[find(other)] = find(ids[0])
        find(ids[0])
    members: dict[str, list[dict]] = defaultdict(list)
    for case in cases:
        members[find(case["group"].split("|")[0])].append(case)
    group_split: dict[str, str] = {}
    for root, group in members.items():
        fixed = {c["split"] for c in group if c["split"]}
        if fixed:
            group_split[root] = "heldout" if "heldout" in fixed else "dev"
    kinds_by_size = sorted(Counter(c["kind"] for c in cases).items(), key=lambda kv: kv[1])
    for kind, total in kinds_by_size:
        def heldout_count():
            return sum(1 for c in cases if c["kind"] == kind and group_split.get(find(c["group"].split("|")[0])) == "heldout")
        roots = sorted({find(c["group"].split("|")[0]) for c in cases if c["kind"] == kind} - set(group_split),
                       key=lambda r: stable_hash(r))
        for root in roots:
            if heldout_count() >= round(HELDOUT_SHARE * total):
                break
            group_split[root] = "heldout"
    for case in cases:
        case["split"] = group_split.get(find(case["group"].split("|")[0]), "dev")
        case["group"] = find(case["group"].split("|")[0])


REQUIRED = ("id", "split", "kind", "lang", "question", "history", "material", "gold", "expect_terms_en",
            "images", "files")


def validate(cases: list[dict]) -> None:
    ids = Counter(c["id"] for c in cases)
    duplicates = [i for i, n in ids.items() if n > 1]
    assert not duplicates, duplicates
    for case in cases:
        missing = [field for field in REQUIRED if field not in case]
        assert not missing, (case["id"], missing)
        assert case["split"] in ("dev", "heldout"), case["id"]
        assert case["kind"] in KINDS, (case["id"], case["kind"])
        assert case["lang"] in LANGS, (case["id"], case["lang"])
        assert set(case["patterns"]) <= set(PATTERNS), (case["id"], case["patterns"])
        assert case["material"]["type"] in ("none", "course", "course_ref", "selection", "book", "files"), case["id"]
        assert all(role in ("user", "assistant") for role, _ in case["history"]), case["id"]
        assert case["question"] or case["images"], case["id"]
        assert len(case.get("gold_refs") or []) in (0, len(case["gold"])), case["id"]
        if case["material"]["type"] == "files":
            assert case["files"], case["id"]


def counts(cases: list[dict]) -> dict:
    def table(key):
        return dict(sorted(Counter(key(c) for c in cases).items()))
    return {
        "total": len(cases),
        "by_split": table(lambda c: c["split"]),
        "by_kind": {k: {"dev": sum(1 for c in cases if c["kind"] == k and c["split"] == "dev"),
                        "heldout": sum(1 for c in cases if c["kind"] == k and c["split"] == "heldout")}
                    for k in KINDS},
        "by_lang": table(lambda c: c["lang"]),
        "by_material": table(lambda c: c["material"]["type"]),
        "by_pattern": {p: sum(p in c["patterns"] for c in cases) for p in PATTERNS},
        "by_source": table(lambda c: c["origin"][0].split(":")[0]),
        "with_gold": sum(bool(c["gold"]) for c in cases),
        "with_gold_file": sum(any(c.get("gold_refs") or []) for c in cases),
        "with_reference_answer": sum(bool(c["reference_answer"]) for c in cases),
        "private_real": sum(c["real"] for c in cases),
    }


def _quote_key(text: str | None) -> str:
    return " ".join((text or "").lower().split())[:120]


def attach_gold_refs(cases: list[dict], sudan: dict) -> None:
    """``gold_refs[i]`` is the library file that holds ``gold[i]`` (or ``None``), in the same order.

    The text match alone breaks when the content is re-chunked or replaced, so the runner also
    scores the *file* kept (plan 2026-11-19 evening, phase 1.1).  The file comes from the
    sources themselves: a Sudan question's ``gold.file_path`` and an LMS-generated case's own
    manifest item, each joined to the upload manifest's ``resource_id``.  ``pages`` (1-based)
    is set only where the source names them.
    """
    resource_of: dict[str, str] = {}
    item_of: dict[str, dict] = {}
    if LMS_MANIFEST.exists():
        for item in json.loads(LMS_MANIFEST.read_text(encoding="utf-8"))["items"]:
            item_of[item["id"]] = item
            if (item.get("result") or {}).get("resource_id"):
                resource_of[item["path"]] = item["result"]["resource_id"]
    by_quote: dict[str, dict] = {}
    for entry in sudan.values():
        gold = entry.get("gold") or {}
        if gold.get("quote") and gold.get("file_path"):
            by_quote.setdefault(_quote_key(gold["quote"]), {
                "resource_id": resource_of.get(gold["file_path"]), "path": gold["file_path"], "pages": None})
    for case in cases:
        refs = [by_quote.get(_quote_key(g)) for g in case["gold"]]
        lms = next((o.split(":", 1)[1] for o in case["origin"] if o.startswith("lms-content:")), None)
        if lms in item_of and len(case["gold"]) == 1:
            item = item_of[lms]
            refs = [{"resource_id": (item.get("result") or {}).get("resource_id"), "path": item["path"], "pages": None}]
        case["gold_refs"] = case.get("gold_refs") or refs


REBIND = HERE / "content_rebind.json"


def apply_rebind(cases: list[dict]) -> int:
    """Re-scope the cases whose gold text left the library (``content_rebind.json``).

    Runs after ``assign_splits`` so a case keeps its split: the questions were rewritten from
    the current material, not tuned on outputs.  Returns the number of cases changed.
    """
    data = json.loads(REBIND.read_text(encoding="utf-8"))
    resources = data["resources"]
    by_id = {c["id"]: c for c in cases}
    changed = 0
    for case_id in data["out_of_scope"]["ids"]:
        case = by_id[case_id]
        case.update(kind="out_of_scope", gold=[], gold_refs=[], parts=[], expect=EXPECT["material_nomatch"],
                    reference_answer=None)
        case["origin"] = case["origin"] + ["rebind:out_of_scope"]
        changed += 1
    for case_id, change in data["cases"].items():
        case = by_id[case_id]
        if "question" in change:
            case["question"] = change["question"]
            case["reply_lang"] = reply_lang(change["question"], images=bool(case["images"]))
        case["gold"] = [quote for quote, _res, _pages in change["gold"]]
        case["gold_refs"] = [
            {"resource_id": resources[res if isinstance(res, str) else res[0]], "path": res if isinstance(res, str) else res[0],
             "pages": pages, **({} if isinstance(res, str) else {"also": [resources[r] for r in res[1:]]})}
            for _quote, res, pages in change["gold"]
        ]
        if "parts" in change:
            case["parts"] = change["parts"]
        if "expect_terms_en" in change:
            case["expect_terms_en"] = change["expect_terms_en"]
        if "material_resource" in change:
            case["material"] = {**case["material"], "resource_id": resources[change["material_resource"]]}
        case["reference_answer"] = None  # written for the old text
        case["origin"] = case["origin"] + ["rebind:content"]
        changed += 1
    return changed


def build() -> tuple[list[dict], dict]:
    sudan = {x["id"]: x for x in json.loads((ROOT / "tools/dev/eval_sudan_students.json").read_text(encoding="utf-8"))}
    raw = (load_round1() + load_eval_questions() + load_turn_analysis() + load_answer_replay() + load_attachment()
           + load_who_probe() + load_ophthalmology() + load_answer_eval() + new_cases(sudan) + lms_cases())
    cases, merged = merge(raw)
    attach_gold_refs(cases, sudan)
    for case in cases:
        add_patterns(case)
    mark_real(cases)
    assign_splits(cases)
    rebound = apply_rebind(cases)
    validate(cases)
    summary = counts(cases)
    summary["raw"] = len(raw)
    summary["merged_duplicates"] = merged
    summary["rebound"] = rebound
    return cases, summary


def serialise(cases: list[dict]) -> str:
    return json.dumps({"schema": SCHEMA_VERSION, "cases": cases}, ensure_ascii=False, indent=1) + "\n"


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true", help="rebuild and compare with the files on disk")
    args = parser.parse_args(argv)
    cases, summary = build()
    public = [c for c in cases if not c["real"]]
    private = [c for c in cases if c["real"]]
    outputs = {OUT_PUBLIC: serialise(public), OUT_PRIVATE: serialise(private),
               OUT_COUNTS: json.dumps(summary, ensure_ascii=False, indent=1) + "\n"}
    if args.check:
        stale = [str(p) for p, text in outputs.items() if not p.exists() or p.read_text(encoding="utf-8") != text]
        print("stale: " + ", ".join(stale) if stale else "up to date")
        return 1 if stale else 0
    OUT_PRIVATE.parent.mkdir(parents=True, exist_ok=True)
    for path, text in outputs.items():
        path.write_text(text, encoding="utf-8")
    print(json.dumps({k: summary[k] for k in ("raw", "merged_duplicates", "total", "by_split", "private_real")}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
