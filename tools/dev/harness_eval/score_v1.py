"""Score harness-variant runs against the requirements (Harness² round 1, 2026-11-09).

    .venv/bin/python tools/dev/harness_eval/score.py v0 v1 [r-t2 ...]

Reads ``design/review/harness/runs/<variant>.jsonl`` and prints one comparison table per
measure.  The refusal markers below are an *evaluation* lexicon (they flag answers that tell
the student something is missing); they are data for scoring, never product logic.
"""
from __future__ import annotations

import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

RUNS = Path(__file__).resolve().parents[3] / "design/review/harness/runs"
REFUSAL = re.compile(
    r"لا تثبت|مالقيت|ما لقيت|لم أجد|لا أجد|غير موجود|لا توجد معلومات|لا يحتوي|لا تحتوي|ليست متوفرة|غير متوفر"
    r"|اختار مادة|اختر الم|/مواد|المادة المختارة لا|لا أستطيع رؤية|لا يمكنني رؤية"
    r"|not contain|does not establish|do not establish|not in the (?:sources|excerpts|material)"
    r"|no course material|cannot see|choose (?:a|the) course|not available in",
    re.IGNORECASE,
)


def load(name):
    rows = {}
    for line in (RUNS / f"{name}.jsonl").read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        if row.get("event") or not row.get("id"):
            continue
        rows[row["id"]] = row
    return rows


def pct(n, d):
    return f"{100 * n / d:.1f}% ({n}/{d})" if d else "-"


def p(values, q):
    values = sorted(v for v in values if v is not None)
    return round(values[min(len(values) - 1, int(q * len(values)))], 1) if values else None


def measures(rows, cases):
    out = {}
    gold_rows = [r for r in rows.values() if cases[r["id"]]["gold"] and "gold_in_kept" in r
                 and cases[r["id"]]["group"] in ("sudan", "eg", "typo", "owner")]
    out["Recall (gold kept)"] = pct(sum(all(r["gold_in_kept"]) for r in gold_rows), len(gold_rows))
    by_lang = defaultdict(list)
    for r in gold_rows:
        by_lang[cases[r["id"]]["lang"]].append(all(r["gold_in_kept"]))
    for lang in sorted(by_lang):
        out[f"  Recall [{lang}]"] = pct(sum(by_lang[lang]), len(by_lang[lang]))
    multi = [r for r in rows.values() if cases[r["id"]]["group"] == "multi" and "gold_in_kept" in r]
    parts = [x for r in multi for x in r["gold_in_kept"]]
    out["Multi: parts with gold kept"] = pct(sum(parts), len(parts))
    out["Multi: both parts kept"] = pct(sum(all(r["gold_in_kept"]) for r in multi), len(multi))
    turned = [r for r in rows.values() if "turn_status" in r]
    out["Turn analysis failed"] = pct(sum(r["turn_status"] != "analyzed" for r in turned), len(turned))
    material = [r for r in rows.values() if cases[r["id"]]["material"]["type"] != "none"
                and not cases[r["id"]].get("images") and r.get("route") == "answer"]
    out["Material: fixed 'not found'"] = pct(sum(r.get("path") == "fixed_material_not_found" for r in material), len(material))
    out["Material: general (no excerpt)"] = pct(sum(str(r.get("path", "")).startswith("general") for r in material), len(material))
    out["Material: sourced"] = pct(sum(str(r.get("path", "")).startswith("sourced") for r in material), len(material))
    sourced = [r for r in material if str(r.get("path", "")).startswith("sourced") and "answer" in r]
    out["Sourced: guard would replace answer"] = pct(sum(bool(r.get("literal_guard_rejects")) for r in sourced), len(sourced))
    out["Sourced: cites [S#]"] = pct(sum((r.get("labels") or 0) > 0 for r in sourced), len(sourced))
    answered = [r for r in rows.values() if r.get("answer")]
    out["Answers with a refusal/missing note"] = pct(sum(bool(REFUSAL.search(r["answer"])) for r in answered), len(answered))
    for group in ("nomat", "nomatch", "owner", "image"):
        rows_g = [r for r in answered if cases[r["id"]]["group"] == group]
        out[f"  refusal/missing [{group}]"] = pct(sum(bool(REFUSAL.search(r["answer"])) for r in rows_g), len(rows_g))
    out["Degenerate answers"] = pct(sum(bool(r.get("degenerate")) for r in answered), len(answered))
    out["Foreign script (Cyrillic/CJK)"] = pct(sum(bool(r.get("foreign_script")) for r in answered), len(answered))
    ar = [r for r in answered if cases[r["id"]]["lang"] in ("sd", "msa", "eg", "typo", "mixed")
          and cases[r["id"]].get("expect_terms_en")]
    hits = [sum(t.lower() in r["answer"].lower() for t in cases[r["id"]]["expect_terms_en"])
            / len(cases[r["id"]]["expect_terms_en"]) for r in ar]
    out["Arabic: expected English terms present"] = f"{100 * statistics.fmean(hits):.1f}%" if hits else "-"
    out["Answer tokens p50"] = p([r.get("tokens") for r in answered], 0.5)
    out["Image answer tokens (mean)"] = (round(statistics.fmean([r.get("tokens") or 0 for r in answered
                                                                  if cases[r["id"]]["group"] == "image"]), 1)
                                         if any(cases[r["id"]]["group"] == "image" for r in answered) else "-")
    out["Seconds p50 / p95"] = f"{p([r.get('seconds') for r in rows.values()], 0.5)} / {p([r.get('seconds') for r in rows.values()], 0.95)}"
    out["Errors"] = sum(1 for r in rows.values() if r.get("error"))
    return out


def main(names):
    cases = {c["id"]: c for c in json.loads((Path(__file__).with_name("cases.json")).read_text(encoding="utf-8"))}
    results = {name: measures(load(name), cases) for name in names}
    keys = list(next(iter(results.values())))
    print("| measure | " + " | ".join(names) + " |")
    print("|---|" + "---|" * len(names))
    for key in keys:
        print(f"| {key} | " + " | ".join(str(results[n].get(key, "-")) for n in names) + " |")


if __name__ == "__main__":
    main(sys.argv[1:] or ["v0"])
