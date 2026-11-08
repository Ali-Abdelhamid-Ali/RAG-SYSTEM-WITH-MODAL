"""Replay production prompts through the production model with chosen decoding profiles.

Plan 2026-11-08, phases 1-2.  The prompts are built here with the production
builders (``style.PLAIN_SYSTEM`` for an answer with no material,
``build_outside_sources_prompt`` when material is chosen but no excerpt passed
the floor) from:

* ``tools/dev/answer_replay_cases.json``: detail questions and the poisoned
  history of production job 2304dd01, each with history both as stored
  ("raw") and as the dispatcher now sends it ("cleaned",
  ``_without_cited_sources_blocks``);
* with ``--with-eval``, the answerable turns of ``tools/dev/eval_questions.json``.

The decoding profiles come from ``tools/dev/answer_replay_profiles.json``; a
sampled profile runs once per ``--seeds`` value.

Commands:

* ``bundle``  write the self-contained script (``answer_replay_runner.py`` plus
  the prompts) to stdout; no network.
* ``run``     pipe the bundle to ``python -`` inside the dispatcher container
  over SSH and write one JSON line per answer.  **Paid model calls.**
* ``score``   flag every answer with the code's own measures
  (``scr/shared/answer_quality.py``) and the eval checks
  (``tools/dev/assistant_eval.check_answer``), and print a summary per profile.
"""

from __future__ import annotations

import argparse
import base64
import json
import re
import subprocess
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scr.integrations.raven_job_service import _without_cited_sources_blocks  # noqa: E402
from scr.shared.answer_quality import (  # noqa: E402
    AnswerQualitySettings, degenerate_history_answer, new_word_count, repetition_rate,
)
from scr.shared.answer_style import STYLE_INSTRUCTION  # noqa: E402
from scr.shared.language import with_language_rule  # noqa: E402
from scr.shared.prompts import style as style_prompts  # noqa: E402
from scr.stores.library.retrieval_context import build_outside_sources_prompt  # noqa: E402
from tools.dev.assistant_eval import check_answer  # noqa: E402

HERE = Path(__file__).resolve().parent
CASES = HERE / "answer_replay_cases.json"
PROFILES = HERE / "answer_replay_profiles.json"
EVAL_QUESTIONS = HERE / "eval_questions.json"
RUNNER = HERE / "answer_replay_runner.py"
#: Eval kinds the answer prompt itself handles (the turn analysis routes the rest).
ANSWERED_KINDS = frozenset({"definition", "detail", "advice", "multipart"})
_ARABIC = re.compile(r"[؀-ۿ]")
_LATIN_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]{2,}")


@dataclass(frozen=True)
class _Item:
    role: str
    content: str


def load_profiles(path: Path, names: Sequence[str]) -> dict[str, dict[str, Any]]:
    profiles = json.loads(path.read_text(encoding="utf-8"))["profiles"]
    unknown = [name for name in names if name not in profiles]
    if unknown:
        raise SystemExit(f"unknown profile(s): {', '.join(unknown)}")
    return {name: dict(profiles[name]) for name in names}


def load_cases(path: Path, *, with_eval: bool, eval_path: Path = EVAL_QUESTIONS) -> list[dict[str, Any]]:
    cases = [dict(case) for case in json.loads(path.read_text(encoding="utf-8"))["cases"]]
    if with_eval:
        for conversation in json.loads(eval_path.read_text(encoding="utf-8"))["conversations"]:
            path_name = "plain" if conversation.get("material") == "none" else "outside"
            for index, turn in enumerate(conversation["turns"]):
                if turn["kind"] in ANSWERED_KINDS:
                    cases.append({"id": f"{conversation['id']}:{index}", "kind": turn["kind"],
                                  "path": path_name, "question": turn["q"], "history": []})
    return cases


def history_variants(history: Sequence[Sequence[str]]) -> dict[str, list[tuple[str, str]]]:
    """The history as stored, and as the dispatcher now sends it."""

    raw = [(role, content) for role, content in history]
    if not raw:
        return {"none": []}
    cleaned = _without_cited_sources_blocks([_Item(role, content) for role, content in raw], AnswerQualitySettings())
    return {"raw": raw, "cleaned": [(item.role, item.content) for item in cleaned]}


def build_messages(*, path: str, question: str, history: Sequence[tuple[str, str]]) -> list[dict[str, str]]:
    """The model messages production builds for this path."""

    if path == "plain":
        # The dispatcher's plain turn (``_close_with_language_rule``, plan
        # 2026-11-08 A5): the user turn closes with the language rule.
        pairs = [("system", style_prompts.PLAIN_SYSTEM), *history, ("user", with_language_rule(question, question=question))]
    elif path == "outside":
        prompt = build_outside_sources_prompt(
            question=question, prior_messages=tuple(history), additional_system_instruction=STYLE_INSTRUCTION,
        )
        pairs = list(prompt.messages)
    else:
        raise ValueError(f"unknown prompt path: {path}")
    return [{"role": role, "content": content} for role, content in pairs]


def build_items(cases: Iterable[dict[str, Any]], profiles: dict[str, dict[str, Any]], seeds: Sequence[int]) -> list[dict[str, Any]]:
    items = []
    for case in cases:
        for history_name, history in history_variants(case.get("history") or []).items():
            messages = build_messages(path=case["path"], question=case["question"], history=history)
            for profile_name, sampling in profiles.items():
                sampled = float(sampling.get("temperature", 0) or 0) > 0
                for seed in (seeds if sampled else (None,)):
                    items.append({
                        "case": case["id"], "kind": case["kind"], "path": case["path"], "history": history_name,
                        "question": case["question"], "profile": profile_name, "sampling": sampling,
                        "seed": seed, "messages": messages,
                    })
    return items


def bundle(items: list[dict[str, Any]], *, concurrency: int, timeout_seconds: float = 600,
           retry_window_seconds: float = 900, retry_sleep_seconds: float = 15) -> str:
    payload = {"items": items, "concurrency": concurrency, "timeout_seconds": timeout_seconds,
               "retry_window_seconds": retry_window_seconds, "retry_sleep_seconds": retry_sleep_seconds}
    encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode()).decode()
    return f"BUNDLE_B64 = {encoded!r}\n" + RUNNER.read_text(encoding="utf-8")


def flag_row(row: dict[str, Any], quality: AnswerQualitySettings) -> dict[str, Any]:
    """The code's own measures plus the eval checks for one answer."""

    answer = row.get("answer") or ""
    question = row["question"]
    eval_flags = check_answer(question=question, answer=answer, kind=row["kind"])
    arabic = bool(_ARABIC.search(question))
    return {
        "ok": row.get("http") == 200,
        "degenerate": degenerate_history_answer(answer, question=question, settings=quality),
        "repetition_rate": round(repetition_rate(answer, ngram_words=quality.history_repetition_ngram_words), 3),
        "new_words": new_word_count(answer, question),
        "early_stop": eval_flags.early_stop,
        "loop": eval_flags.loop,
        "length_cut": row.get("finish_reason") == "length",
        "latin_terms": len(_LATIN_WORD.findall(answer)) if arabic else None,
        "tokens": row.get("completion_tokens") or 0,
    }


def summarize(rows: list[dict[str, Any]], quality: AnswerQualitySettings) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for row in rows:
        groups[f"{row['profile']}|{row['history']}"].append(flag_row(row, quality))
    summary = {}
    for name, flags in sorted(groups.items()):
        ok = [flag for flag in flags if flag["ok"]]
        arabic = [flag["latin_terms"] for flag in ok if flag["latin_terms"] is not None]
        summary[name] = {
            "n": len(flags), "ok": len(ok),
            "degenerate": sum(flag["degenerate"] is not None for flag in ok),
            "early_stop": sum(flag["early_stop"] for flag in ok),
            "loop": sum(flag["loop"] for flag in ok),
            "length_cut": sum(flag["length_cut"] for flag in ok),
            "max_repetition_rate": max((flag["repetition_rate"] for flag in ok), default=0.0),
            "mean_tokens": round(sum(flag["tokens"] for flag in ok) / len(ok)) if ok else 0,
            "mean_latin_terms_ar": round(sum(arabic) / len(arabic), 1) if arabic else None,
        }
    return summary


def read_rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _parse_seeds(text: str) -> list[int]:
    return [int(value) for value in text.split(",") if value.strip()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--profiles", default="current", help="comma-separated names from answer_replay_profiles.json")
    common.add_argument("--seeds", default="1,2,3", help="seeds for sampled profiles")
    common.add_argument("--with-eval", action="store_true", help="also replay the answerable eval_questions turns")
    common.add_argument("--concurrency", type=int, default=4)
    commands.add_parser("bundle", parents=[common], help="print the self-contained runner script")
    run = commands.add_parser("run", parents=[common], help="run on the production model (paid)")
    run.add_argument("--host", default="root@72.60.94.29")
    run.add_argument("--container", default="rag-assistant-dispatcher-1")
    run.add_argument("--out", type=Path, required=True)
    score = commands.add_parser("score", help="flag and summarize a run file")
    score.add_argument("rows", type=Path)
    args = parser.parse_args(argv)

    quality = AnswerQualitySettings()
    if args.command == "score":
        print(json.dumps(summarize(read_rows(args.rows), quality), ensure_ascii=False, indent=1))
        return 0
    profiles = load_profiles(PROFILES, [name.strip() for name in args.profiles.split(",") if name.strip()])
    items = build_items(load_cases(CASES, with_eval=args.with_eval), profiles, _parse_seeds(args.seeds))
    script = bundle(items, concurrency=args.concurrency)
    if args.command == "bundle":
        sys.stdout.write(script)
        return 0
    print(f"{len(items)} model calls", file=sys.stderr)
    with args.out.open("w", encoding="utf-8") as out:
        process = subprocess.run(
            ["ssh", "-o", "BatchMode=yes", args.host, f"docker exec -i {args.container} python -"],
            input=script.encode(), stdout=out, stderr=subprocess.PIPE, check=False,
        )
    if process.returncode != 0:
        sys.stderr.write(process.stderr.decode(errors="replace")[-2000:])
        return process.returncode
    print(json.dumps(summarize(read_rows(args.out), quality), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
