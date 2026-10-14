#!/usr/bin/env python3
"""Own nft table only; authoring/render is offline, apply/check are root operations."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import subprocess
import sys

TABLE = "rag_port_guard"
HOST = "100.84.70.7"
BENCH = "100.114.37.110"
PORTS = [8443, 16379]
COMMENT = "rag-owned-port-guard-v1"


def transaction(existing: bool) -> str:
    prefix = f"delete table inet {TABLE}\n" if existing else ""
    return prefix + f'''table inet {TABLE} {{
 comment "{COMMENT}"
 chain ingress {{
  type filter hook prerouting priority -310; policy accept;
  meta nfproto ipv4 ip daddr {HOST} meta l4proto tcp tcp dport {{ 8443, 16379 }} iifname "tailscale0" ip saddr {BENCH} return
  meta nfproto ipv4 ip daddr {HOST} meta l4proto tcp tcp dport {{ 8443, 16379 }} drop
 }}
}}
'''


def match(left: dict, right: object) -> dict:
    return {"match": {"op": "==", "left": left, "right": right}}


def expected_rules() -> list[list[dict]]:
    base = [match({"meta": {"key": "nfproto"}}, "ipv4"),
            match({"payload": {"protocol": "ip", "field": "daddr"}}, HOST),
            match({"meta": {"key": "l4proto"}}, "tcp"),
            match({"payload": {"protocol": "tcp", "field": "dport"}}, {"set": PORTS})]
    return [base + [match({"meta": {"key": "iifname"}}, "tailscale0"),
                    match({"payload": {"protocol": "ip", "field": "saddr"}}, BENCH),
                    {"return": None}], base + [{"drop": None}]]


def normalize(expr: list[dict]) -> list[dict]:
    # nft may serialize anonymous set members in either order. No other relaxation.
    expr = json.loads(json.dumps(expr))
    for item in expr:
        rhs = item.get("match", {}).get("right")
        if isinstance(rhs, dict) and set(rhs) == {"set"}:
            if not all(type(v) is int for v in rhs["set"]):
                raise ValueError("unexpected set type")
            rhs["set"] = sorted(rhs["set"])
    return expr


def validate_table(doc: dict) -> None:
    tables, chains, rules = [], [], []
    for item in doc.get("nftables", []):
        if set(item) == {"metainfo"}:
            continue
        if len(item) != 1:
            raise ValueError("unexpected nft record")
        kind, value = next(iter(item.items()))
        if kind not in ("table", "chain", "rule"):
            raise ValueError("unexpected object in owned table")
        if value.get("family") != "inet" or value.get("table", value.get("name")) != TABLE:
            raise ValueError("unexpected table scope")
        if kind == "table":
            tables.append(value)
        elif kind == "chain":
            chains.append(value)
        else:
            rules.append(value)
    if len(tables) != 1 or tables[0].get("name") != TABLE or tables[0].get("comment") != COMMENT or tables[0].get("flags", []):
        raise ValueError("owned table identity mismatch")
    if len(chains) != 1 or chains[0].get("flags", []):
        raise ValueError("expected exactly one guard chain")
    chain = chains[0]
    if any(chain.get(k) != v for k, v in {"name": "ingress", "type": "filter", "hook": "prerouting", "prio": -310, "policy": "accept"}.items()):
        raise ValueError("guard chain semantics mismatch")
    if len(rules) != 2 or any(r.get("chain") != "ingress" for r in rules):
        raise ValueError("guard rule count/scope mismatch")
    if [normalize(r.get("expr", [])) for r in rules] != expected_rules():
        raise ValueError("guard rule semantics mismatch")


def run(argv: list[str], *, input_text: str | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(argv, input=input_text, text=True, capture_output=True, check=False, timeout=15)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("render", "check", "apply"))
    args = parser.parse_args()
    if args.action == "render":
        print(transaction(False), end="")
        return 0
    if os.geteuid() != 0:
        raise ValueError("root required for actual firewall operations")
    with open("/run/rag-port-guard.lock", "a", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        listing = run(["nft", "-j", "list", "table", "inet", TABLE])
        if args.action == "check":
            if listing.returncode:
                raise ValueError("guard table absent or unreadable")
            validate_table(json.loads(listing.stdout))
        else:
            if listing.returncode:
                # Missing table is allowed only when an independent full inventory succeeds.
                inventory = run(["nft", "-j", "list", "tables"])
                if inventory.returncode:
                    raise ValueError("cannot establish table absence")
                if any(v.get("table", {}).get("family") == "inet" and v["table"].get("name") == TABLE for v in json.loads(inventory.stdout).get("nftables", [])):
                    raise ValueError("existing owned table unreadable")
            else:
                validate_table(json.loads(listing.stdout))
            script = transaction(not listing.returncode)
            if run(["nft", "--check", "-f", "-"], input_text=script).returncode:
                raise ValueError("guard transaction validation failed; old rules retained")
            if run(["nft", "-f", "-"], input_text=script).returncode:
                raise ValueError("guard atomic transaction failed; old rules retained")
            verify = run(["nft", "-j", "list", "table", "inet", TABLE])
            if verify.returncode:
                raise ValueError("guard postcheck unavailable")
            validate_table(json.loads(verify.stdout))
    print("owned port guard verified")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, json.JSONDecodeError, subprocess.TimeoutExpired):
        print("owned port guard refused; inspect nonsecret inputs locally", file=sys.stderr)
        sys.exit(1)
