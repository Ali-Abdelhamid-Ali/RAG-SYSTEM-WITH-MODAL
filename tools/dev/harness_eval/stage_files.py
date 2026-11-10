"""Stage the corpus's student files for the test student (plan 2026-11-10, phase 2/5).

The ``student_file`` cases name files under ``.cache/harness/files/``.  This
uploads each one through the real mobile API as the test student (the path a
student uses: ``POST /v1/assistant/files``), waits until the library has it
``ready``, and writes ``.cache/harness/file_map.json``:
``{path: {"resource_id": <file_id>, "idempotency_key": "mobile-<request_id>-0"}}``.

A file already in the map and still listed is kept.  Credentials: the 0600
``email:password`` file the e2e uses; the password is never printed.

    .venv/bin/python tools/dev/harness_eval/stage_files.py --credentials <file>
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools" / "dev"))

from assistant_e2e import Mobile, _credentials as read_credentials, _data, mobile_token, student_session  # noqa: E402

FILES = ROOT / ".cache/harness/files"
FILE_MAP = ROOT / ".cache/harness/file_map.json"
SITE = "https://motc.albasarcamp.org"
API = "https://motc.albasarcamp.org/assistant-api"
COURSE = "assistant-canary"
READY_WAIT_SECONDS = 600


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="stage_files.py", description=__doc__.splitlines()[0])
    parser.add_argument("--credentials", type=Path, required=True)
    parser.add_argument("--course", default=COURSE)
    args = parser.parse_args(argv)
    user, password = read_credentials(args.credentials)
    mobile = Mobile(API, mobile_token(student_session(SITE, user, password), SITE))
    staged = json.loads(FILE_MAP.read_text(encoding="utf-8")) if FILE_MAP.exists() else {}
    listed = {item["file_id"]: item for item in _data(mobile.get("/v1/assistant/files", course=args.course, limit="50"))
              .get("files", [])}
    for path in sorted(FILES.iterdir()):
        key = str(path.relative_to(ROOT))
        if key in staged and staged[key]["resource_id"] in listed:
            print(f"kept   {path.name}")
            continue
        request_id = str(uuid.uuid4())
        content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        response = mobile.client.post(
            API + "/v1/assistant/files", data={"course": args.course, "request_id": request_id},
            files=[("file", (path.name, path.read_bytes(), content_type))],
        )
        if response.status_code != 202:
            print(f"REFUSED {path.name}: HTTP {response.status_code}", file=sys.stderr)
            continue
        file_id = _data(response)["files"][0]["file_id"]
        staged[key] = {"resource_id": file_id, "idempotency_key": f"mobile-{request_id}-0"}
        print(f"sent   {path.name} -> {file_id}")
    deadline = time.monotonic() + READY_WAIT_SECONDS
    while time.monotonic() < deadline:
        files = _data(mobile.get("/v1/assistant/files", course=args.course, limit="50")).get("files", [])
        states = {item["file_id"]: item.get("status") for item in files}
        waiting = [k for k, v in staged.items() if states.get(v["resource_id"]) not in {"ready", "failed"}]
        if not waiting:
            break
        time.sleep(10)
    states = {item["file_id"]: item.get("status") for item in
              _data(mobile.get("/v1/assistant/files", course=args.course, limit="50")).get("files", [])}
    for key, value in staged.items():
        print(f"{states.get(value['resource_id'])!s:<10} {Path(key).name}")
    FILE_MAP.write_text(json.dumps(staged, indent=2, ensure_ascii=False), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
