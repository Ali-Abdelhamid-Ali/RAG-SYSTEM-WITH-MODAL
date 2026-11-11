"""Run one Harness² v2 variant on the production answer path (inside the dispatcher container).

    .venv/bin/python tools/dev/harness_eval/run.py --variant v0 --dry-run          # local: plan + checks only
    .venv/bin/python tools/dev/harness_eval/run.py --variant v0 [--kinds multipart,typo] [--ids a,b]
        [--split dev|heldout|all] [--repeat 3] [--retrieval-only] [--concurrency 3] [--tag -r1]

Reads ``cases_v2.json`` and, when present, ``.cache/harness/cases_v2.private.json`` (real texts),
the variant from ``variants_v2.json`` and the staged student files from
``.cache/harness/file_map.json``.  The bundle (cases, variant, images as base64, settings of the
run) is prepended to ``runner.py`` and piped over SSH to ``python -`` in the dispatcher
container; each JSON row is appended to ``.cache/harness/runs/<variant><tag>.jsonl`` (out of
git: answers may quote real questions).  The run calls the production model (paid) and writes
nothing to the database.

Checks before anything is sent (all also in ``--dry-run``):

* every ``env`` name of the variant is a settings name the code reads (a literal in ``scr/``),
  every ``prompt_overrides`` key names a string constant of ``scr.shared.prompts``;
* ``heldout`` cases run only with ``--split heldout|all`` and ``--allow-heldout`` (H3: the
  held-out split is frozen and is only read to verify a round, never to tune it);
* every image a case names exists; student-file cases without a staged file are reported (the
  runner skips them).
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib
import json
import subprocess
import sys
import uuid
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))  # the prompt-override check imports scr
CASES = HERE / "cases_v2.json"
PRIVATE = ROOT / ".cache/harness/cases_v2.private.json"
VARIANTS = HERE / "variants_v2.json"
FILE_MAP = ROOT / ".cache/harness/file_map.json"
RUNS = ROOT / ".cache/harness/runs"
HOST = "root@72.60.94.29"
REMOTE = "cd /opt/rag-assistant && source ops/dc.sh >/dev/null 2>&1; dc exec -T dispatcher python -"
RELEASE = "readlink -f /opt/rag-assistant/current"
#: Plan 2026-11-10 (phase 5): a release installed but not yet activated runs in
#: a one-off container of its own image (same network, secrets and volumes),
#: so the new code is measured on the production GPU before it serves anyone.
RELEASES_DIR = "/opt/rag-assistant/releases/"


def remote_script(bundle: dict) -> str:
    """``runner.py`` with the bundle bound, its ``__future__`` import kept first (Python requires it)."""

    source = (HERE / "runner.py").read_text(encoding="utf-8")
    future = "from __future__ import annotations\n"
    head = future if future in source else ""
    return (head + "import json as _json\nBUNDLE = _json.loads(" + repr(json.dumps(bundle, ensure_ascii=False)) + ")\n"
            + source.replace(future, "", 1))


#: Harness² Probe on unreleased code: the working tree's ``scr/`` is copied here
#: and mounted read-only over the image's ``/app/scr`` in the one-off container
#: only; the serving containers never see it.
OVERLAY_DIR = "/opt/rag-assistant/harness-src/scr"


def remote_command(release: str | None, *, overlay: bool = False) -> str:
    if not release:
        if overlay:
            raise SystemExit("--overlay-src needs --release (a one-off container)")
        return REMOTE
    if "/" in release or not release.replace("-", "").isalnum():
        raise SystemExit("--release takes a release directory name (the commit), nothing else")
    mount = f"-v {OVERLAY_DIR}:/app/scr:ro " if overlay else ""
    return ("cd /opt/rag-assistant && source ops/dc.sh >/dev/null 2>&1; "
            f"dcr {RELEASES_DIR}{release} run --rm --no-deps -T {mount}dispatcher python -")


def push_overlay() -> None:
    """Copy the working tree's ``scr/`` for ``--overlay-src`` (no caches)."""

    subprocess.run(["ssh", "-o", "BatchMode=yes", HOST, f"mkdir -p {OVERLAY_DIR}"], check=True)
    subprocess.run(["rsync", "-a", "--delete", "--exclude", "__pycache__", "--exclude", "*.pyc",
                    "-e", "ssh -o BatchMode=yes", str(ROOT / "scr") + "/", f"{HOST}:{OVERLAY_DIR}/"], check=True)
    subprocess.run(["ssh", "-o", "BatchMode=yes", HOST, f"chmod -R a+rX {OVERLAY_DIR}"], check=True)
OWNER = "student-a@test.albasarcamp.org"


def load_cases(*, private: bool = True, extra: Path | None = None) -> list[dict]:
    cases = json.loads(CASES.read_text(encoding="utf-8"))["cases"]
    if private and PRIVATE.exists():
        cases += json.loads(PRIVATE.read_text(encoding="utf-8"))["cases"]
    if extra is not None:
        # A separate labelled set (e.g. the 2026-11-11 image accuracy set) that
        # never joins the dev/held-out corpus.
        cases += json.loads(extra.read_text(encoding="utf-8"))["cases"]
    return cases


def select(cases: list[dict], *, split: str, kinds: str = "", ids: str = "", allow_heldout: bool = False) -> list[dict]:
    if split in ("heldout", "all") and not allow_heldout:
        raise SystemExit("the held-out split is frozen: pass --allow-heldout to verify a finished round (H3)")
    chosen = [c for c in cases if split == "all" or c["split"] == split]
    if kinds:
        chosen = [c for c in chosen if c["kind"] in set(kinds.split(","))]
    if ids:
        chosen = [c for c in chosen if c["id"] in set(ids.split(","))]
    return chosen


def settings_names_in_code() -> str:
    return "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in (ROOT / "scr").rglob("*.py"))


def check_variant(variant: dict, *, code: str | None = None) -> list[str]:
    """Problems of a variant (empty when it may run)."""
    problems = []
    code = settings_names_in_code() if code is None else code
    for name in variant.get("env") or {}:
        if f'"{name}"' not in code and f"'{name}'" not in code:
            problems.append(f"env {name}: no setting of that name is read in scr/")
    for dotted, text in (variant.get("prompt_overrides") or {}).items():
        module_name, _, attribute = dotted.rpartition(".")
        if not module_name.startswith("scr.shared.prompts."):
            problems.append(f"prompt {dotted}: outside scr.shared.prompts")
            continue
        try:
            value = getattr(importlib.import_module(module_name), attribute)
        except (ImportError, AttributeError):
            problems.append(f"prompt {dotted}: no such constant")
            continue
        if not isinstance(value, str) or not isinstance(text, str):
            problems.append(f"prompt {dotted}: not a string constant")
    return problems


def harness_commit() -> str:
    head = subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    runner = hashlib.sha256((HERE / "runner.py").read_bytes()).hexdigest()[:10]
    return f"{head}+runner:{runner}"


def build_bundle(cases: list[dict], variant: dict, args) -> dict:
    images = {}
    for case in cases:
        for path in case.get("images") or []:
            images[path] = base64.b64encode((ROOT / path).read_bytes()).decode()
    return {
        "cases": cases, "variant": variant, "images": images, "owner": OWNER, "selection_version": 1,
        "file_map": json.loads(FILE_MAP.read_text(encoding="utf-8")) if FILE_MAP.exists() else {},
        "concurrency": args.concurrency, "repeat": args.repeat, "retrieval_only": args.retrieval_only,
        "abort_window": args.abort_window, "abort_rate": args.abort_rate, "requeue_retries": args.requeue_retries,
        "run_id": uuid.uuid4().hex[:12], "harness_commit": harness_commit(),
    }


def plan(cases: list[dict], bundle: dict) -> dict:
    staged = bundle["file_map"]
    unstaged = sorted({f["path"] for c in cases for f in c.get("files") or [] if f["path"] not in staged})
    return {
        "cases": len(cases), "runs": len(cases) * bundle["repeat"], "by_kind": dict(Counter(c["kind"] for c in cases)),
        "by_split": dict(Counter(c["split"] for c in cases)), "images": len(bundle["images"]),
        "unstaged_files": unstaged,
        "skipped_for_files": sum(1 for c in cases if any(f["path"] in unstaged for f in c.get("files") or [])),
        "retrieval_only": bundle["retrieval_only"], "harness_commit": bundle["harness_commit"],
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", required=True)
    parser.add_argument("--split", default="dev", choices=("dev", "heldout", "all"))
    parser.add_argument("--allow-heldout", action="store_true")
    parser.add_argument("--kinds", default="")
    parser.add_argument("--ids", default="")
    parser.add_argument("--repeat", type=int, default=1, help="H6: run each case N times (greedy is not batch-invariant)")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--retrieval-only", action="store_true", help="turn analysis + retrieval; no answer generation")
    # Plan 2026-11-10: two exhausted provider failures in 50 cases mark a run
    # invalid (L18); one transient error does not end a 700-case run.
    parser.add_argument("--abort-window", type=int, default=50)
    parser.add_argument("--abort-rate", type=float, default=0.04)
    parser.add_argument("--requeue-retries", type=int, default=3)
    parser.add_argument("--tag", default="")
    parser.add_argument("--extra-cases", type=Path, default=None,
                        help="a JSON file of more cases ({\"cases\": [...]}), kept apart from the corpus")
    parser.add_argument("--release", default="", help="run in a one-off container of this installed release")
    parser.add_argument("--overlay-src", action="store_true",
                        help="mount the working tree's scr/ over the release image (Probe on unreleased code)")
    parser.add_argument("--dry-run", action="store_true", help="checks and the plan only; nothing is sent")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        raise SystemExit("--repeat must be at least 1")
    variants = {v["name"]: v for v in json.loads(VARIANTS.read_text(encoding="utf-8"))}
    if args.variant not in variants:
        raise SystemExit(f"unknown variant {args.variant}; known: {', '.join(variants)}")
    variant = variants[args.variant]
    problems = check_variant(variant)
    if problems:
        print("\n".join(problems), file=sys.stderr)
        return 2
    cases = select(load_cases(extra=args.extra_cases), split=args.split, kinds=args.kinds, ids=args.ids, allow_heldout=args.allow_heldout)
    if not cases:
        raise SystemExit("no case matches")
    bundle = build_bundle(cases, variant, args)
    summary = plan(cases, bundle)
    print(json.dumps(summary, ensure_ascii=False), file=sys.stderr)
    if args.dry_run:
        return 0
    release = subprocess.run(["ssh", "-o", "BatchMode=yes", HOST, RELEASE], capture_output=True, text=True)
    bundle["server_release"] = (args.release + ("+overlay" if args.overlay_src else "")) or release.stdout.strip().rsplit("/", 1)[-1] or None
    script = remote_script(bundle)
    RUNS.mkdir(parents=True, exist_ok=True)
    out = RUNS / f"{variant['name']}{args.tag}.jsonl"
    print(f"{summary['runs']} runs -> {out}", file=sys.stderr)
    with out.open("a", encoding="utf-8") as sink:
        if args.overlay_src:
            push_overlay()
        process = subprocess.Popen(["ssh", "-o", "BatchMode=yes", HOST, remote_command(args.release, overlay=args.overlay_src)], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        stdout, stderr = process.communicate(script)
        for line in stdout.splitlines():
            if line.startswith("{"):
                sink.write(line + "\n")
        if process.returncode:
            print(stderr[-3000:], file=sys.stderr)
    return process.returncode


if __name__ == "__main__":
    sys.exit(main())
