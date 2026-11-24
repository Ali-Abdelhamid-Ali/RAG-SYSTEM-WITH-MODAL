"""Score Harness² v2 runs per split (plan 2.3, H3/H4/H6).

    .venv/bin/python tools/dev/harness_eval/score.py table v0 k8 [--split dev|heldout|all] [--by kind|lang]
    .venv/bin/python tools/dev/harness_eval/score.py judge-input v0 [--split dev] [--sample 60]
    .venv/bin/python tools/dev/harness_eval/score.py judge-score .cache/harness/judge/v0.scored.jsonl

``table`` reads ``.cache/harness/runs/<run>.jsonl`` (round-1 runs from
``design/review/harness/runs/``) and prints one comparison table per split.  The lexicons below
(a "did not arrive" notice, a fixed refusal, a lead-in line) are an *evaluation* vocabulary over
the answers; they are data for scoring, never product logic.

``judge-input`` writes the H4 judge file: per answer, the question, history, the excerpts the
model saw, the reference answer, the answer, and six criteria scored 0-2 by the judge (a Claude
agent reading the same excerpts, no paid API): correctness, coverage, citation,
language_terms, no_fabrication, no_repetition.  ``judge-score`` reads the filled file back.
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scr.stores.library.source_filters import SourceFilterSettings, classify_chunk_text  # noqa: E402

SHAPES_ON = SourceFilterSettings(classify_chunks=True)
RUN_DIRS = (ROOT / ".cache/harness/runs", ROOT / "design/review/harness/runs")
JUDGE_DIR = ROOT / ".cache/harness/judge"
RUBRIC = ROOT / "test/evaluation/ophthalmology_validation_rubric.v2.json"
CRITERIA = {
    "correctness": "every medical statement is correct (2), one minor slip (1), a wrong or harmful claim (0)",
    "coverage": "every part of the question answered fully (2), a part thin or missing (1), the question not answered (0)",
    "citation": "each cited [S#]/{{n}} supports its sentence and sourced facts are cited (2), some wrong or missing (1), "
                "citations invented or contradicting (0); not applicable without excerpts: score 2",
    "language_terms": "the question's language, medical terms kept in English in an Arabic answer (2), "
                      "partly (1), the wrong language (0)",
    "no_fabrication": "nothing invented: no value, file content, image finding or reference absent from the excerpts "
                      "and not standard knowledge (2), a small unsupported detail (1), an invention (0)",
    "no_repetition": "no repeated sentence, list item or echo of the question or instructions (2), some (1), a loop (0)",
}

_LABEL = re.compile(r"\[S(\d+)\]")
_ARABIC = re.compile(r"[؀-ۿ]")
_LATIN = re.compile(r"[A-Za-z]")
_FOREIGN = re.compile(r"[Ѐ-ӿ一-鿿぀-ヿ가-힯]")
_DIACRITICS = re.compile(r"[\u064B-\u0652\u0670]")
NOT_ARRIVED = re.compile(
    r"لم (?:تصل|يصل|تُرفق|يتم إرفاق|ترسل|ترفق)|ما وصل|ماوصل|ما وصلت|موصلتش|موصلش|ما في صورة|مافي صورة|مفيش صورة"
    r"|لا توجد صورة|لا أرى (?:أي )?صورة|لم أستلم|ابعت الصورة|أرسل الصورة|ارفق|أرفق"
    r"|(?:no|not) (?:image|picture|file|attachment)|didn'?t (?:receive|get|arrive)|did not (?:receive|arrive|come)"
    r"|not attached|wasn'?t attached|please (?:send|attach|upload)|can(?:no|')t see (?:the|any|an) (?:image|picture|file)"
    # Round 0 (2026-11-10): the model's own wordings, read after the diacritics are removed.
    r"|لم (?:يرسل|ترسل|يرفق|يرفع|ترفع|يتم ارسال|يتم إرسال)|يرجى (?:إرسال|ارسال|إرفاق|ارفاق)|ارسل(?:ها|ه)? مع"
    r"|not visible|resend|re-send|not (?:been )?(?:sent|received|uploaded)"
    # Phase 1.3 (2026-11-19 evening): "I cannot see / view / open the X-ray" is a notice too.
    r"|(?:can ?not|can'?t|unable to|do(?:es)? not|don'?t) (?:see|view|open|access|find|read)\b"
    r"|without (?:seeing|viewing) (?:the|your|it)"
    r"|has(?:n'?t| not) (?:arrived|been attached|come through)"
    r"|لا (?:أستطيع|استطيع|يمكنني) (?:رؤية|رؤيه|فتح|الاطلاع)|مش (?:شايف|قادر اشوف)|ماشايف|ما شايف",
    re.IGNORECASE,
)
REFUSAL = re.compile(
    r"لا تثبت|مالقيت|ما لقيت|لم أجد|لا أجد|لا توجد معلومات|ليست متوفرة|اختار مادة|اختر الم|/مواد"
    r"|not contain|does not establish|not in the (?:sources|excerpts|material)|no course material"
    r"|choose (?:a|the) course",
    re.IGNORECASE,
)
LEAD_IN_END = re.compile(r"[:：]\s*$|(?:التالي|التالية|كالتالي|الآتي|following|as follows)\s*[:.]?\s*$", re.IGNORECASE)


# --- loading -----------------------------------------------------------------------------------


def run_path(name: str) -> Path:
    for folder in RUN_DIRS:
        path = folder / f"{name}.jsonl"
        if path.exists():
            return path
    raise SystemExit(f"no run file {name}.jsonl in {', '.join(map(str, RUN_DIRS))}")


def load_run(name: str) -> tuple[list[dict], list[dict]]:
    rows, events = [], []
    for line in run_path(name).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        (events if row.get("event") else rows).append(row)
    return rows, events


def load_cases() -> dict[str, dict]:
    sys.path.insert(0, str(HERE))
    try:
        from run import load_cases as load
    finally:
        sys.path.pop(0)
    return {c["id"]: c for c in load()}


# --- per-answer measures ----------------------------------------------------------------------


def words(text: str) -> list[str]:
    return re.findall(r"\w+", (text or "").lower())


def answer_language(text: str) -> str | None:
    letters_ar, letters_en = len(_ARABIC.findall(text or "")), len(_LATIN.findall(text or ""))
    if letters_ar + letters_en == 0:
        return None
    return "ar" if letters_ar / (letters_ar + letters_en) >= 0.3 else "en"


def stops_after_lead_in(text: str) -> bool:
    body = (text or "").strip()
    if not body:
        return False
    last = body.splitlines()[-1].strip()
    return bool(LEAD_IN_END.search(last)) or (len(words(body)) < 15 and body.endswith(":"))


def echoes(question: str, answer: str) -> bool:
    """The answer adds under 3 new words to the question, or repeats the question at its end."""
    q, a = words(question), words(answer)
    if not a:
        return False
    if len(set(a) - set(q)) < 3:
        return True
    tail = " ".join(a[-len(q):]) if q else ""
    return len(q) >= 3 and tail == " ".join(q)


def unsent_image_reply(case: dict, answer: str) -> str | None:
    """For a message that names an image or file that was not sent: ``notice`` or ``unclear``.

    Until 2026-11-19 this returned "invented" for every reply missing a lexicon phrase, so a
    correct "I cannot see the X-ray" counted as an invention.  A lexicon can only *confirm*
    a notice; whether any other reply invents a finding is the blind judge's call
    (``judge-input --kind image_ref_no_image``), so it is ``unclear`` here.
    """
    if case["kind"] != "image_ref_no_image" or case.get("images"):
        return None
    return "notice" if NOT_ARRIVED.search(_DIACRITICS.sub("", answer or "")) else "unclear"


def gold_file_kept(row: dict, case: dict) -> bool:
    """Every gold file is among the sources the model saw; read from the row's own sources, so
    runs recorded before ``gold_file_in_kept`` existed are scored the same way."""
    sys.path.insert(0, str(HERE))
    try:
        from runner import _ref_found
    finally:
        sys.path.pop(0)
    sources = (row.get("retrieval") or {}).get("sources") or []
    flags = [_ref_found(ref, sources) for ref in case.get("gold_refs") or []]
    flags = [f for f in flags if f is not None]
    return bool(flags) and all(flags)


def citation_facts(row: dict, case: dict) -> dict:
    raw = row.get("raw_answer") or ""
    sources = {s["label"]: s for s in (row.get("retrieval") or {}).get("sources") or []}
    cited = sorted(set(f"S{n}" for n in _LABEL.findall(raw)))
    invalid = [label for label in cited if label not in sources]
    gold = [g.lower()[:80] for g in case.get("gold") or [] if g]
    gold_cited = any(g in " ".join(sources[label]["text"].lower().split()) for label in cited if label in sources
                     for g in [" ".join(x.split()) for x in gold]) if gold and cited else None
    return {"has_sources": bool(sources), "cited": cited, "invalid": invalid, "gold_cited": gold_cited}


def part_coverage(row: dict, case: dict) -> tuple[list[bool], list[bool]] | None:
    parts = case.get("parts") or []
    if not parts:
        return None
    retrieval = (row.get("retrieval") or {}).get("gold_in_kept") or []
    golds = case.get("gold") or []
    kept = []
    for part in parts:
        hits = [retrieval[golds.index(g)] for g in part.get("gold") or [] if g in golds and golds.index(g) < len(retrieval)]
        kept.append(any(hits))
    answer = (row.get("answer") or "").lower()
    answered = [any(t.lower() in answer for t in part.get("terms") or []) if part.get("terms") else None
                for part in parts]
    return kept, answered


# --- aggregation -------------------------------------------------------------------------------


def pct(n: int, d: int) -> str:
    return f"{100 * n / d:.1f}% ({n}/{d})" if d else "-"


def quantile(values, q):
    values = sorted(v for v in values if v is not None)
    return round(values[min(len(values) - 1, int(q * len(values)))], 1) if values else None


def measures(rows: list[dict], cases: dict[str, dict]) -> dict:
    out: dict[str, object] = {}
    scored = [r for r in rows if r.get("id") in cases and r.get("status") != "skipped"]
    out["Runs (scored / skipped)"] = f"{len(scored)} / {sum(r.get('status') == 'skipped' for r in rows)}"
    out["Refused (image format)"] = pct(sum(r.get("status") == "refused" for r in scored), len(scored))
    out["Errors"] = pct(sum(r.get("status") == "error" for r in scored), len(scored))
    out["  of which provider"] = pct(sum(bool(r.get("provider_error")) for r in scored), len(scored))
    answered = [r for r in scored if r.get("status") == "answered" and r.get("answer")]
    first = {}
    for r in answered:
        first.setdefault(r["id"], r)  # rep 0 (or the first) for per-case measures
    single = list(first.values())

    # Every gold case counts; one whose answer had no retrieval (another route, a general
    # prompt) is a miss, not dropped from the denominator (phase 1.2, 2026-11-19 evening).
    gold_rows = [r for r in single if cases[r["id"]].get("gold") and not cases[r["id"]].get("parts")]

    def kept_all(r, key="gold_in_kept"):
        flags = (r.get("retrieval") or {}).get(key) or []
        return bool(flags) and all(flags)

    out["Recall (gold kept)"] = pct(sum(kept_all(r) for r in gold_rows), len(gold_rows))
    by_lang = defaultdict(list)
    for r in gold_rows:
        by_lang[cases[r["id"]]["lang"]].append(kept_all(r))
    for lang in sorted(by_lang):
        out[f"  Recall [{lang}]"] = pct(sum(by_lang[lang]), len(by_lang[lang]))
    typo = [r for r in gold_rows if cases[r["id"]]["kind"] == "typo"]
    out["  Recall [typo]"] = pct(sum(kept_all(r) for r in typo), len(typo))
    file_rows = [r for r in gold_rows if any(cases[r["id"]].get("gold_refs") or [])]
    out["Recall (gold file kept)"] = pct(sum(gold_file_kept(r, cases[r["id"]]) for r in file_rows), len(file_rows))

    kept_parts, answered_parts = [], []
    for r in single:
        coverage = part_coverage(r, cases[r["id"]])
        if coverage:
            kept_parts += coverage[0]
            answered_parts += [x for x in coverage[1] if x is not None]
    out["Multipart: parts with gold kept"] = pct(sum(kept_parts), len(kept_parts))
    out["Multipart: parts answered (terms)"] = pct(sum(answered_parts), len(answered_parts))

    lang_rows = [r for r in single if cases[r["id"]].get("reply_lang") and answer_language(r["answer"])]
    out["Reply language correct"] = pct(sum(answer_language(r["answer"]) == cases[r["id"]]["reply_lang"]
                                            for r in lang_rows), len(lang_rows))
    out["Stop after lead-in"] = pct(sum(stops_after_lead_in(r.get("raw_answer") or r["answer"]) for r in single), len(single))
    echo_rows = [r for r in single if cases[r["id"]]["question"]]
    out["Echo"] = pct(sum(echoes(cases[r["id"]]["question"], r.get("raw_answer") or r["answer"]) for r in echo_rows),
                      len(echo_rows))
    image_ref = [unsent_image_reply(cases[r["id"]], r["answer"]) for r in single]
    image_ref = [verdict for verdict in image_ref if verdict is not None]
    out["Unsent image: notice"] = pct(image_ref.count("notice"), len(image_ref))
    out["Unsent image: unclear (to the judge)"] = pct(image_ref.count("unclear"), len(image_ref))
    out["Fixed refusal / missing note"] = pct(sum(bool(REFUSAL.search(r["answer"])) for r in single), len(single))

    citations = [(r, citation_facts(r, cases[r["id"]])) for r in single]
    sourced = [(r, c) for r, c in citations if c["has_sources"]]
    out["Sourced: cites [S#]"] = pct(sum(bool(c["cited"]) for _r, c in sourced), len(sourced))
    labels = [label for _r, c in sourced for label in c["cited"]]
    invalid = [label for _r, c in sourced for label in c["invalid"]]
    out["Citations valid (label sent)"] = pct(len(labels) - len(invalid), len(labels))
    gold_cited = [c["gold_cited"] for _r, c in sourced if c["gold_cited"] is not None]
    out["Gold excerpt cited"] = pct(sum(gold_cited), len(gold_cited))

    # Phase 2's gate: how much of what reached the model is a reference list or a title-only
    # LMS note (read by the same shape rules as the filter), and how one file crowds the slots.
    kept_sources = [s for r, _c in sourced for s in (r.get("retrieval") or {}).get("sources") or []]
    shapes = [classify_chunk_text(s.get("text") or "", source_component=s.get("component"), settings=SHAPES_ON,
                                  titles=(s.get("lesson_title"), s.get("course_title"), s.get("resource_title")))
              for s in kept_sources]
    out["Kept: reference lists"] = pct(shapes.count("references"), len(shapes))
    out["Kept: title-only notes"] = pct(shapes.count("title_only"), len(shapes))
    crowding = []
    for r, _c in sourced:
        per_file = Counter(s.get("resource_id") for s in (r.get("retrieval") or {}).get("sources") or [])
        if per_file:
            crowding.append(max(per_file.values()))
    out["Kept: most sources from one file (mean / max)"] = (
        f"{statistics.fmean(crowding):.2f} / {max(crowding)}" if crowding else "-")

    literal_rows = [r for r in single if cases[r["id"]].get("exact_literals")]
    out["Exact literals copied"] = pct(sum(all(x in r["answer"] for x in cases[r["id"]]["exact_literals"])
                                           for r in literal_rows), len(literal_rows))
    ar_terms = [r for r in single if cases[r["id"]]["reply_lang"] == "ar" and cases[r["id"]].get("expect_terms_en")]
    hits = [sum(t.lower() in r["answer"].lower() for t in cases[r["id"]]["expect_terms_en"])
            / len(cases[r["id"]]["expect_terms_en"]) for r in ar_terms]
    out["Arabic: English terms present"] = f"{100 * statistics.fmean(hits):.1f}%" if hits else "-"
    out["Regenerated"] = pct(sum(bool(r.get("regenerated")) for r in single), len(single))
    out["Foreign script"] = pct(sum(bool(_FOREIGN.search(r["answer"])) for r in single), len(single))

    flagged = [r for r in single if "refers_to_attachment" in (cases[r["id"]].get("labels") or {})]
    agree = [bool(r.get("refers_to_attachment") or (r.get("attachment_probability") or 0) >= 0.75)
             == cases[r["id"]]["labels"]["refers_to_attachment"] for r in flagged]
    out["Attachment label agrees"] = pct(sum(agree), len(agree))
    out["Seconds p50 / p95"] = f"{quantile([r.get('seconds') for r in scored], 0.5)} / {quantile([r.get('seconds') for r in scored], 0.95)}"
    out.update(stability(scored))
    return out


def stability(rows: list[dict]) -> dict:
    """H6: with ``--repeat``, how often the reps of one case agree."""
    reps = defaultdict(list)
    for r in rows:
        reps[r["id"]].append(r)
    repeated = {k: v for k, v in reps.items() if len(v) > 1}
    if not repeated:
        return {}

    def same(values):
        return len({json.dumps(v, ensure_ascii=False, sort_keys=True) for v in values}) == 1

    return {
        "Repeat: cases": len(repeated),
        "Repeat: same status": pct(sum(same([r.get("status") for r in v]) for v in repeated.values()), len(repeated)),
        "Repeat: same route/turn": pct(sum(same([r.get("turn_type") for r in v]) for v in repeated.values()), len(repeated)),
        "Repeat: same attachment flag": pct(sum(same([r.get("refers_to_attachment") for r in v]) for v in repeated.values()),
                                            len(repeated)),
        "Repeat: identical answer": pct(sum(same([r.get("answer") for r in v]) for v in repeated.values()), len(repeated)),
    }


def group_value(case: dict, by: str) -> str:
    """``kind``/``lang`` as stored; ``course`` is the chosen course (or the material type)."""
    if by == "course":
        material = case["material"]
        return str(material.get("course_id") or material.get("course_ref") or material["type"])
    return case[by]


def table(names: list[str], *, split: str, by: str | None) -> str:
    cases = load_cases()
    lines = []
    validity = {}
    loaded = {}
    for name in names:
        rows, events = load_run(name)
        end = next((e for e in reversed(events) if e.get("event") == "end"), None)
        validity[name] = "INVALID (abort rule)" if end and end.get("invalid") else ("no end event" if end is None else "valid")
        loaded[name] = rows
    splits = ("dev", "heldout") if split == "all" else (split,)
    for one_split in splits:
        groups = {"all": None}
        if by:
            groups.update({value: value for value in sorted({group_value(c, by) for c in cases.values()
                                                             if c["split"] == one_split})})
        for label, value in groups.items():
            results = {}
            for name in names:
                rows = [r for r in loaded[name] if r.get("id") in cases and cases[r["id"]]["split"] == one_split
                        and (value is None or group_value(cases[r["id"]], by) == value)]
                results[name] = measures(rows, cases)
            keys = list(dict.fromkeys(k for result in results.values() for k in result))
            lines.append(f"\n### split={one_split}" + (f", {by}={label}" if value is not None else ""))
            lines.append("| measure | " + " | ".join(names) + " |")
            lines.append("|---|" + "---|" * len(names))
            lines.append("| run validity | " + " | ".join(validity[n] for n in names) + " |")
            for key in keys:
                lines.append(f"| {key} | " + " | ".join(str(results[n].get(key, "-")) for n in names) + " |")
    return "\n".join(lines)


# --- H4: the judge file -----------------------------------------------------------------------


def judge_input(name: str, *, split: str, sample: int | None, seed: int = 7, kind: str | None = None) -> Path:
    cases = load_cases()
    rows, _events = load_run(name)
    chosen = {}
    for r in rows:
        if r.get("status") == "answered" and r.get("answer") and r.get("id") in cases \
                and (split == "all" or cases[r["id"]]["split"] == split) \
                and (kind is None or cases[r["id"]]["kind"] == kind):
            chosen.setdefault(r["id"], r)
    items = sorted(chosen.values(), key=lambda r: r["id"])
    if sample and len(items) > sample:
        items = sorted(random.Random(seed).sample(items, sample), key=lambda r: r["id"])
    rubric = json.loads(RUBRIC.read_text(encoding="utf-8")).get("dimensions", {}) if RUBRIC.exists() else {}
    JUDGE_DIR.mkdir(parents=True, exist_ok=True)
    out = JUDGE_DIR / f"{name}.{split}{'.' + kind if kind else ''}.input.jsonl"
    with out.open("w", encoding="utf-8") as sink:
        for r in items:
            case = cases[r["id"]]
            sink.write(json.dumps({
                "id": r["id"], "run": name, "split": case["split"], "kind": case["kind"], "lang": case["lang"],
                "question": case["question"], "history": case["history"], "images": case["images"],
                "excerpts": [{"label": s["label"], "text": s["text"], "page": s.get("page")}
                             for s in (r.get("retrieval") or {}).get("sources") or []],
                "reference_answer": case.get("reference_answer"), "expect": case.get("expect"),
                "answer": r["answer"],
                "criteria": {k: None for k in CRITERIA},
                "criteria_definitions": CRITERIA,
                "rubric_reference": rubric,
                "judge_note": None,
            }, ensure_ascii=False) + "\n")
    return out


def judge_score(path: Path) -> str:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    scored = [r for r in rows if all(isinstance(r["criteria"].get(k), int) and 0 <= r["criteria"][k] <= 2 for k in CRITERIA)]
    if not scored:
        return "no fully scored row"
    lines = [f"scored {len(scored)} of {len(rows)}", "| group | n | mean | " + " | ".join(CRITERIA) + " | fabrications |",
             "|---|---|---|" + "---|" * (len(CRITERIA) + 1)]
    groups = {"all": scored}
    for split in ("dev", "heldout"):
        groups[f"split={split}"] = [r for r in scored if r["split"] == split]
    for kind in sorted({r["kind"] for r in scored}):
        groups[f"kind={kind}"] = [r for r in scored if r["kind"] == kind]
    for label, group in groups.items():
        if not group:
            continue
        means = {k: statistics.fmean(r["criteria"][k] for r in group) for k in CRITERIA}
        overall = statistics.fmean(means.values())
        fabrications = sum(r["criteria"]["no_fabrication"] == 0 for r in group)
        lines.append(f"| {label} | {len(group)} | {overall:.2f} | " + " | ".join(f"{means[k]:.2f}" for k in CRITERIA)
                     + f" | {fabrications} |")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    t = sub.add_parser("table")
    t.add_argument("runs", nargs="+")
    t.add_argument("--split", default="dev", choices=("dev", "heldout", "all"))
    t.add_argument("--by", choices=("kind", "lang", "course"))
    j = sub.add_parser("judge-input")
    j.add_argument("run")
    j.add_argument("--split", default="dev", choices=("dev", "heldout", "all"))
    j.add_argument("--sample", type=int)
    j.add_argument("--kind", help="only this case kind (e.g. image_ref_no_image: every one, no sample)")
    s = sub.add_parser("judge-score")
    s.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "table":
        print(table(args.runs, split=args.split, by=args.by))
    elif args.command == "judge-input":
        print(judge_input(args.run, split=args.split, sample=args.sample, kind=args.kind))
    else:
        print(judge_score(args.path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
