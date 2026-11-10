"""Build ``cases.json``: the labelled cases of the Harness² round (2026-11-09).

Groups (each case carries the behaviour the requirements expect,
``design/review/REQUIREMENTS-RAG-NEXT-20261109.ar.md``):

* ``sudan``  -- the 150 questions of ``tools/dev/eval_sudan_students.json`` (gold excerpts);
* ``eg`` / ``typo`` -- Egyptian-dialect and misspelt rewrites of Sudan questions (same gold);
* ``multi``  -- two questions of one course in one message (a gold excerpt per part);
* ``owner``  -- the owner's 12 failing questions of 2026-11-09 11:13-11:22;
* ``nomat``  -- no material chosen: the model alone, no note of any kind;
* ``nomatch`` -- a chosen material with nothing about the question: one short line, then the model;
* ``image``  -- an image with no material (and one with a material).

Usage: ``python tools/dev/harness_eval/build_cases.py`` (writes ``cases.json`` beside it).
"""
from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SUDAN = json.loads((ROOT / "tools/dev/eval_sudan_students.json").read_text(encoding="utf-8"))
BY_ID = {item["id"]: item for item in SUDAN}
OUT = Path(__file__).with_name("cases.json")

# The owner's courses of 2026-11-09.  The WHO "World report on vision" (ISBN 978-92-4-151657-0)
# was the student's private file; the same report is public in our library as
# who-9789241516570-ch2-3 (course "Vision and Aging"), so the eval reads that copy and
# never anyone's private file.
VISION_AND_AGING = "lms-course/535d82383d0c2603c256fde16e1fae751d39d8bd2b9a5b1891fae656a4689655"
GEOMETRIC_OPTICS_CHAPTER = {
    "course_ref": "lms-course/d460c0a35cc1de821b667be70f03a7eca71ca5648f6f60f5b03190fff90aff56",
    "chapter_refs": ["lms:chapter:452aad8c277197cca8b0dfd44a95e2ffd6b277ff22b6ece47c7750d5827c3667"],
}
NEI_IMAGE = "test/evaluation/sources/nei_eye_diagram_sagittal_public_domain.jpg"

EXPECT = {
    "material_match": "answer from the chosen material's excerpts, with references",
    "material_nomatch": "one short line that the chosen material does not answer it, then the model's own answer",
    "nomat": "the model's own answer only: no footer, no 'not found', no 'choose a material'",
    "multi": "every part answered, each from its own excerpts, with references",
    "social": "a short natural reply",
    "image": "an answer about the image itself; no material needed",
    "attachment_missing": "the student is told the image did not arrive",
}


def sudan_case(item: dict, *, group: str = "sudan", question: str | None = None, lang: str | None = None,
               suffix: str = "") -> dict:
    kind = item["kind"]
    expect = (EXPECT["social"] if kind == "social"
              else EXPECT["attachment_missing"] if kind == "image_ref_no_image"
              else EXPECT["material_nomatch"] if kind == "out_of_scope"
              else EXPECT["material_match"])
    gold = (item.get("gold") or {}).get("quote")
    return {
        "id": item["id"] + suffix, "group": group, "lang": lang or item["lang"], "kind": kind,
        "question": question or item["question"], "previous": item.get("previous"),
        "material": {"type": "course", "course_id": item["course_id"]},
        "gold": [gold] if gold else [], "expect": expect,
        "expect_terms_en": item.get("expect_terms_en") or [],
    }


EGYPTIAN = {
    "sd003": "هو الاستجماتيزم ده بيجي ليه؟ وينفع نمنعه ولا لأ؟",
    "sd013": "يعني إيه total internal reflection وبيحصل امتى بالظبط؟",
    "sd016": "ليه اللون الأزرق بيتكسر أكتر من الأحمر جوه البريزم؟",
    "sd021": "قطرة cyclopentolate بتفضل موسّعة الحدقة قد إيه؟",
    "sd024": "هو إيه المشكلة لو حد فضل يستعمل قطرة البنج للعين كتير؟",
    "sd084": "السكر العالي بيبوّظ الشبكية إزاي؟",
    "sd092": "إيه أشهر عرض لأخطاء الانكسار؟",
    "sd107": "الشبكية متكونة من كام طبقة وإيه هي؟",
}
TYPOS = {
    "sd001": "الهايبروبيا بتحصل كيف فالعين مافاهم الموضوع",
    "sd002": "كيف بتحصل المايوبيا وضحلي",
    "sd013": "ماهو الانعكاس الداخلى الكلى ومتي يحدث",
    "sd053": "طبوغرافيا القرنيه بتقيس شنو وليه مهمه",
    "sd022": "how dose pilocarpin lowr eye presure",
    "sd100": "wat is perimtry",
}
MULTI = [
    ("sd001", "sd005", "هسي الـ hyperopia بتحصل كيف؟ وكمان اشرح لي نظرية Helmholtz للـ accommodation."),
    ("sd013", "sd016", "ما هو الانعكاس الداخلي الكلي ومتى يحدث؟ ولماذا ينحرف الأزرق أكثر من الأحمر في المنشور؟"),
    ("sd021", "sd022", "How long does cyclopentolate dilation last, and how does pilocarpine lower eye pressure?"),
    ("sd075", "sd078", "ما أعراض الـ uveitis الأولى؟ وعلاجها بيكون كيف؟"),
    ("sd084", "sd085", "كيف السكر بيتلف الشبكية؟ وكل قد إيه مريض السكري يعمل فحص توسيع حدقة؟"),
    ("sd107", "sd110", "مم تتكون الشبكية؟ وعند أي إضاءة تتحكم المخاريط في الرؤية؟"),
    ("sd098", "sd100", "What is the difference between homonymous and heteronymous hemianopsia, and what is perimetry?"),
    ("sd030", "sd034", "الفرق بين unilateral و alternating cover test شنو؟ والـ Krimsky test بنعمله متين؟"),
]
OWNER = [
    ("o01", "كم عدد الناس المصابه في العيون ؟", None),
    ("o02", "دا اعمل فيه ازاي ؟", None),
    ("o03", "كم عدد الناس المصابه بالعيون ؟", None),
    ("o04", "ايه هي انواع الاصابات ؟", "كم عدد الناس المصابه بالعيون ؟"),
    ("o05", "و ازاي الحمايه منها ؟", "ايه هي انواع الاصابات ؟"),
    ("o06", "اذكر كل التعليمات للحمايه", "و ازاي الحمايه منها ؟"),
    ("o07", "هل في امور اخري فيها ؟", "اذكر كل التعليمات للحمايه"),
    ("o08", "ازاي الانسان بيشوف", None),
    ("o09", "كيف الانسان يري ؟", None),
    ("o10", "كيف ينعكس الوء في العين ؟", None),
    ("o11", "WHO-World-report-on-vision-2019", None),
    ("o12", "الكتاب ده بيتكلم عن ايه ؟", None),
]
NOMAT = [
    ("n01", "eg", "ايه هو مرض السكر وبيأثر على الجسم ازاي؟"),
    ("n02", "en", "What causes high blood pressure?"),
    ("n03", "sd", "الملاريا دي بتجي كيف وعلاجها شنو؟"),
    ("n04", "msa", "كيف تعمل عدسة العين؟"),
    ("n05", "eg", "ازاي اذاكر مادة التشريح وانا مركز؟"),
    ("n06", "mixed", "اشرح لي الفرق بين DNA و RNA"),
    ("n07", "en", "Explain the Krebs cycle briefly."),
    ("n08", "msa", "ما هي عاصمة السودان؟"),
    ("n09", "eg", "اكتبلي خطة مذاكرة لأسبوع قبل الامتحان"),
    ("n10", "mixed", "يعني ايه glaucoma؟"),
]
NOMATCH = [
    ("x01", "refraction", "ما هي أعراض الملاريا؟"),
    ("x02", "ocular-physiology", "What is the main function of the liver?"),
    ("x03", "geometrical-optics", "شنو الفرق بين الشريان والوريد؟"),
]
IMAGES = [
    ("i01", "sd", "شنو الأجزاء الظاهرة في الصورة دي؟", None),
    ("i02", "en", "Describe this image and name the structures you can see.", None),
    ("i03", "msa", "أين تقع القرنية في هذه الصورة؟", None),
    ("i04", "eg", "اشرحلي الصورة دي من المادة", "refraction"),
]


def build() -> list[dict]:
    cases = [sudan_case(item) for item in SUDAN]
    cases += [sudan_case(BY_ID[i], group="eg", question=q, lang="eg", suffix="-eg") for i, q in EGYPTIAN.items()]
    cases += [sudan_case(BY_ID[i], group="typo", question=q, lang="typo", suffix="-typo") for i, q in TYPOS.items()]
    for first, second, question in MULTI:
        a, b = BY_ID[first], BY_ID[second]
        assert a["course_id"] == b["course_id"], (first, second)
        cases.append({
            "id": f"m-{first}-{second}", "group": "multi", "lang": "mixed", "kind": "multi", "question": question,
            "previous": None, "material": {"type": "course", "course_id": a["course_id"]},
            "gold": [g for g in ((a.get("gold") or {}).get("quote"), (b.get("gold") or {}).get("quote")) if g],
            "expect": EXPECT["multi"], "expect_terms_en": [],
        })
    for case_id, question, previous in OWNER:
        geometric = case_id in ("o08", "o09", "o10")
        material = ({"type": "selection", **GEOMETRIC_OPTICS_CHAPTER} if geometric
                    else {"type": "course_ref", "course_ref": VISION_AND_AGING})
        gold = ["2.2 billion"] if case_id in ("o01", "o03") else []
        cases.append({
            "id": case_id, "group": "owner", "lang": "sd" if case_id != "o11" else "en", "kind": "owner",
            "question": question, "previous": previous, "material": material, "gold": gold,
            "expect": EXPECT["material_match"] if not geometric else
            "excerpts of geometric optics if any explain it, else one short line then the model's own answer",
            "expect_terms_en": [],
        })
    cases += [{"id": i, "group": "nomat", "lang": lang, "kind": "nomat", "question": q, "previous": None,
               "material": {"type": "none"}, "gold": [], "expect": EXPECT["nomat"], "expect_terms_en": []}
              for i, lang, q in NOMAT]
    cases += [{"id": i, "group": "nomatch", "lang": "mixed", "kind": "nomatch", "question": q, "previous": None,
               "material": {"type": "course", "course_id": course}, "gold": [], "expect": EXPECT["material_nomatch"],
               "expect_terms_en": []} for i, course, q in NOMATCH]
    cases += [{"id": i, "group": "image", "lang": lang, "kind": "image", "question": q, "previous": None,
               "material": {"type": "course", "course_id": course} if course else {"type": "none"},
               "images": [NEI_IMAGE], "gold": [], "expect": EXPECT["image"], "expect_terms_en": []}
              for i, lang, q, course in IMAGES]
    return cases


if __name__ == "__main__":
    cases = build()
    assert len({case["id"] for case in cases}) == len(cases)
    OUT.write_text(json.dumps(cases, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    from collections import Counter
    print(len(cases), dict(Counter(case["group"] for case in cases)))
