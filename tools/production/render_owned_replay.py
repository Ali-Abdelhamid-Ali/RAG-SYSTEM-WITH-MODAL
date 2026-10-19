#!/usr/bin/env python3
"""Offline deterministic replay config generator; never generates keys or credentials."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re

IMAGE_RE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9./:@_-]*\Z")
REPLAY_ROOT = "/opt/rag-bridge-replay"


def files(image: str, uid: int, gid: int, expected_image_id: str) -> dict[str, str]:
    if not IMAGE_RE.fullmatch(image) or not re.fullmatch(r"sha256:[0-9a-f]{64}", expected_image_id) or uid <= 0 or gid <= 0:
        raise ValueError("approved local tag/digest paired with exact image ID and nonroot UID/GID required")
    compose = {
        "name": "rag-bridge-replay",
        "services": {"replay": {
            "image": image, "pull_policy": "never", "user": f"{uid}:{gid}",
            "command": ["redis-server", "/run/replay/redis.conf"],
            "restart": "no", "read_only": True, "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"], "pids_limit": 64,
            "mem_limit": "256m", "cpus": 0.5,
            "logging": {"driver": "local", "options": {"max-size": "10m", "max-file": "3"}},
            "healthcheck": {"test": ["CMD", "/bin/sh", "/run/replay/health.sh"], "interval": "30s", "timeout": "10s", "retries": 3, "start_period": "15s"},
            "ports": [{"host_ip": "100.84.70.7", "target": 6379, "published": "16379", "protocol": "tcp"}],
            "volumes": ["rag-bridge-replay-data:/data",
                f"{REPLAY_ROOT}/redis.conf:/run/replay/redis.conf:ro",
                f"{REPLAY_ROOT}/secrets/replay.acl:/run/replay/replay.acl:ro",
                f"{REPLAY_ROOT}/secrets/tls:/run/replay/tls:ro",
                f"{REPLAY_ROOT}/secrets/health-password:/run/replay/health-password:ro",
                f"{REPLAY_ROOT}/health.sh:/run/replay/health.sh:ro"],
            "networks": ["replay"]}},
        "networks": {"replay": {"name": "rag-bridge-replay-network", "driver": "bridge",
            "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "nat"},
            "enable_ipv6": False, "ipam": {"config": [{"subnet": "172.30.252.0/24"}]}}},
        "volumes": {"rag-bridge-replay-data": {"name": "rag-bridge-replay-data"}}}
    config = """bind 0.0.0.0
protected-mode yes
port 0
tls-port 6379
tls-cert-file /run/replay/tls/replay.crt
tls-key-file /run/replay/tls/replay.key
tls-ca-cert-file /run/replay/tls/replay-ca.crt
tls-auth-clients no
aclfile /run/replay/replay.acl
dir /data
appendonly yes
appendfsync always
save ""
maxmemory 200mb
maxmemory-policy noeviction
logfile ""
"""
    health = """#!/bin/sh
set -eu
IFS= read -r REDISCLI_AUTH < /run/replay/health-password
export REDISCLI_AUTH
probe() { redis-cli --tls --cacert /run/replay/tls/replay-ca.crt --sni 100.84.70.7 -h 127.0.0.1 -p 6379 --user rag_replay --raw "$@"; }
[ "$(probe PING)" = PONG ]
[ "$(probe CONFIG GET appendonly)" = "appendonly
yes" ]
[ "$(probe CONFIG GET appendfsync)" = "appendfsync
always" ]
[ "$(probe CONFIG GET maxmemory-policy)" = "maxmemory-policy
noeviction" ]
probe INFO persistence | tr -d '\r' | grep -qx 'aof_enabled:1'
probe INFO persistence | tr -d '\r' | grep -qx 'aof_last_write_status:ok'
"""
    return {"health.sh": health, "approved-image-id": expected_image_id + "\n", "compose.json": json.dumps(compose, indent=2) + "\n", "redis.conf": config}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--expected-image-id", required=True)
    parser.add_argument("--uid", type=int, required=True)
    parser.add_argument("--gid", type=int, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    contents = files(args.image, args.uid, args.gid, args.expected_image_id)
    # Refuse overwrite; rendered source is public configuration only.
    args.out.mkdir(mode=0o750, parents=False, exist_ok=False)
    for name, content in contents.items():
        (args.out / name).write_text(content)
    print("owned replay configuration rendered; no secrets generated")


if __name__ == "__main__":
    main()
