"""Run one harness variant of ``variants.json`` on production (inside the dispatcher container).

    .venv/bin/python tools/dev/harness_eval/run.py --variant v0 [--groups owner,nomat] [--ids o01,o02]

The bundle (cases, the variant, the images as base64) is prepended to ``runner.py`` and piped
over SSH to ``python -`` in the dispatcher container.  Each result line is appended to
``design/review/harness/runs/<variant>.jsonl``.  The run reads production and calls the
production model; it writes nothing to the database.
"""
from __future__ import annotations

import argparse
import base64
import json
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
RUNS = ROOT / "design/review/harness/runs"
HOST = "root@72.60.94.29"
REMOTE = "cd /opt/rag-assistant && source ops/dc.sh >/dev/null 2>&1; dc exec -T dispatcher python -"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--variant", required=True)
    parser.add_argument("--groups", default="")
    parser.add_argument("--ids", default="")
    parser.add_argument("--concurrency", type=int, default=3)
    parser.add_argument("--tag", default="")
    args = parser.parse_args()
    variants = {v["name"]: v for v in json.loads((HERE / "variants.json").read_text(encoding="utf-8"))}
    variant = variants[args.variant]
    cases = json.loads((HERE / "cases.json").read_text(encoding="utf-8"))
    if args.groups:
        cases = [c for c in cases if c["group"] in set(args.groups.split(","))]
    if args.ids:
        cases = [c for c in cases if c["id"] in set(args.ids.split(","))]
    images = {p: base64.b64encode((ROOT / p).read_bytes()).decode()
              for c in cases for p in c.get("images") or []}
    bundle = {
        "cases": cases, "variant": variant, "images": images, "concurrency": args.concurrency,
        "owner": "student-a@test.albasarcamp.org", "channel": "harness-eval", "selection_version": 1,
        "max_tokens": 2048, "min_tokens": 48,
    }
    script = ("import json as _json\nBUNDLE = _json.loads(" + repr(json.dumps(bundle, ensure_ascii=False)) + ")\n"
              + (HERE / "runner.py").read_text(encoding="utf-8"))
    RUNS.mkdir(parents=True, exist_ok=True)
    out = RUNS / f"{variant['name']}{args.tag}.jsonl"
    print(f"{len(cases)} cases -> {out}", file=sys.stderr)
    with out.open("a", encoding="utf-8") as sink:
        process = subprocess.Popen(["ssh", "-o", "BatchMode=yes", HOST, REMOTE], stdin=subprocess.PIPE,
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
