#!/usr/bin/env python3
"""Offline lifecycle plan generator: explicit ordered inputs, no guessed overrides."""
import argparse
import json
import os
from pathlib import Path

SERVICES = ["api", "dispatcher", "raven-inbox", "library-worker", "gateway", "mariadb-rag", "redis", "auth-replay", "qdrant"]


def absolute(value: str) -> str:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or any(c in value for c in "\r\n\x00"):
        raise argparse.ArgumentTypeError("explicit absolute path required")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stack-compose", action="append", type=absolute, required=True,
                        help="repeat in approved order: base, ALL existing overrides, restart-no last")
    parser.add_argument("--stack-env-file", action="append", type=absolute, required=True, help="repeat in order: .env.production then release.env, then any explicitly approved extra env files")
    parser.add_argument("--replay-compose", type=absolute, required=True)
    parser.add_argument("--receipts", type=absolute, required=True)
    parser.add_argument("--stack-image-ids", type=Path, required=True, help="nonsecret JSON service -> exact image ID from approved artifact")
    parser.add_argument("--approved-input-sha256", type=Path, required=True, help="root-reviewed JSON project -> exact Compose/env path SHA256 map")
    parser.add_argument("--approved-container-policy", type=Path, required=True, help="nonsecret root-reviewed project -> container IDs and exact bind metadata")
    parser.add_argument("--replay-image-id", required=True)
    parser.add_argument("--provisioning-receipt", type=absolute, required=True)
    parser.add_argument("--provisioning-receipt-sha256", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if len(args.stack_compose) < 2 or Path(args.stack_compose[-1]).name != "restart-no.override.yml" or len(set(args.stack_compose)) != len(args.stack_compose):
        parser.error("all approved Compose inputs required; restart-no.override.yml must be last")
    if len(args.stack_env_file)<2 or [Path(f).name for f in args.stack_env_file[:2]] != [".env.production","release.env"] or len(set(args.stack_env_file))!=len(args.stack_env_file):
        parser.error("ordered env inputs required: .env.production then release.env; duplicates refused")
    plan = {"version": 1, "projects": [
        {"name": "rag-assistant", "compose_files": args.stack_compose, "env_files": args.stack_env_file, "services": SERVICES, "expected_image_ids": json.loads(args.stack_image_ids.read_text())},
        {"name": "rag-bridge-replay", "compose_files": [args.replay_compose], "env_files": [], "services": ["replay"], "expected_image_ids": {"replay": args.replay_image_id}}],
        "receipt_directory": args.receipts, "provisioning_receipt": args.provisioning_receipt, "provisioning_receipt_sha256": args.provisioning_receipt_sha256}
    policies=json.loads(args.approved_container_policy.read_text())
    hashes=json.loads(args.approved_input_sha256.read_text())
    for project in plan["projects"]:
        policy=policies[project["name"]]
        project["expected_container_ids"]=policy["expected_container_ids"]
        project["binds"]=policy["binds"]
        project["input_sha256"]=hashes[project["name"]]
    fd=os.open(args.out, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600)
    with os.fdopen(fd,"w") as stream:
        json.dump(plan, stream, indent=2)
        stream.write("\n")
    print("explicit owned lifecycle plan rendered; no config or secrets read")


if __name__ == "__main__":
    main()
