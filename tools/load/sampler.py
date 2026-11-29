#!/usr/bin/env python3
"""Read-only, local load sampler. JSONL contains metrics, never credentials/text."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
import json
import os
from pathlib import Path
import re
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


INTERVAL = 5.0
STATUS_NAMES = {"Threads_connected", "Threads_running", "Innodb_row_lock_current_waits", "Innodb_row_lock_time", "Max_used_connections", "Aborted_connects"}
OPEN_STATES = ("pending", "processing", "generating", "answered", "delivering")


def local_url(url):
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or parsed.hostname not in {"localhost", "127.0.0.1", "::1"} or parsed.username or parsed.password or parsed.fragment:
        raise ValueError("sampler requires a loopback URL without credentials")
    return url


def fetch(url, *, token=None):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with urlopen(Request(local_url(url), headers=headers), timeout=2) as response:
        payload = response.read(2 * 1024 * 1024 + 1)
    if len(payload) > 2 * 1024 * 1024:
        raise ValueError("metrics response too large")
    return payload.decode()


def metrics(text):
    """Drop labels entirely; retain sums of finite numeric public series only."""
    result = {}
    inflight, capacities = {}, {}
    for line in text.splitlines():
        match = re.match(r"^((?:rag_|gateway_|qdrant_|process_|go_|collections_|collection_|rest_|grpc_|app_)[A-Za-z0-9_:]*)(?:\{[^}]*\})?\s+(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)", line)
        if match:
            key, value = match.groups()
            result[key] = result.get(key, 0) + float(value)
            # Only bounded pool/limit labels contribute to a derived scalar.
            pool = re.search(r'pool="([A-Za-z0-9_.:-]{1,128})"', line)
            if pool and key == "gateway_pool_inflight":
                inflight[pool[1]] = inflight.get(pool[1], 0) + float(value)
            if pool and key == "gateway_pool_capacity" and 'limit="capacity"' in line:
                capacities[pool[1]] = float(value)
    ratios = [value/capacities[pool] for pool, value in inflight.items() if capacities.get(pool, 0) > 0]
    if ratios:
        result["gateway_pool_utilization"] = max(ratios)
    return result


def command(args):
    result = subprocess.run(args, capture_output=True, text=True, timeout=3, check=True)
    return result.stdout


def resources(mode="docker", runner=command):
    if mode == "docker":
        result = []
        for line in runner(["docker", "stats", "--no-stream", "--format", "{{json .}} "]).splitlines():
            row = json.loads(line)
            result.append({"component": row.get("Name", "unknown"), "cpu_percent": float(row["CPUPerc"].removesuffix("%")),
                           "memory_percent": float(row["MemPerc"].removesuffix("%"))})
        return result
    text = runner(["kubectl", "top", "pods", "--all-namespaces", "--no-headers", "--containers"])
    template = '{{range .items}}{{$ns := .metadata.namespace}}{{$pod := .metadata.name}}{{range .spec.containers}}{{$ns}} {{$pod}} {{.name}} {{.resources.limits.cpu}}{{"\n"}}{{end}}{{end}}'
    limits = {}
    for line in runner(["kubectl", "get", "pods", "--all-namespaces", "-o", "go-template=" + template]).splitlines():
        parts = line.split()
        if len(parts) == 4 and parts[3] not in {"<no", "<no value>", "<nil>"}:
            try:
                limits['/'.join(parts[:3])] = float(parts[3][:-1]) if parts[3].endswith('m') else float(parts[3])*1000
            except ValueError:
                continue
    result = []
    for line in text.splitlines():
        namespace, pod, container, cpu, memory = line.split()[:5]
        # kubectl reports cores, not utilization; do not invent CPU percentages.
        result.append({"component": f"{namespace}/{pod}/{container}", "cpu_millicores": float(cpu[:-1]) if cpu.endswith("m") else float(cpu) * 1000,
                       "memory_bytes": quantity(memory)})
        row = result[-1]
        if limits.get(row["component"], 0) > 0:
            row["cpu_percent"] = row["cpu_millicores"] / limits[row["component"]] * 100
    return result


def quantity(raw):
    match = re.fullmatch(r"([\d.]+)(Ki|Mi|Gi|Ti|K|M|G|T)?", raw)
    if not match:
        raise ValueError("invalid resource quantity")
    number, suffix = match.groups()
    factors = {None: 1, "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4, "K": 1000, "M": 1000**2, "G": 1000**3, "T": 1000**4}
    return float(number) * factors[suffix]


def database_snapshot(url, since, previous, engine_factory=None):
    """Explicit read-only transaction; no DDL/DML or credential-bearing errors."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    target = make_url(url)
    if target.host not in {"localhost", "127.0.0.1", "::1"} or not (target.database == "rag_local" or (target.database or "").startswith("rag_load_")) or target.get_backend_name() not in {"mysql", "mariadb"}:
        raise ValueError("only the isolated local rag_local/rag_load_* database may be sampled")
    engine = (engine_factory or create_engine)(target, connect_args={"connect_timeout": 2}, pool_pre_ping=True)
    try:
        with engine.connect() as connection:
            # START TRANSACTION is a transaction-mode statement, not a data write.
            connection.exec_driver_sql("START TRANSACTION READ ONLY")
            status = {key: int(value) for key, value in connection.exec_driver_sql("SHOW GLOBAL STATUS") if key in STATUS_NAMES}
            maximum = connection.exec_driver_sql("SHOW GLOBAL VARIABLES LIKE 'max_connections'").first()
            status["max_connections"] = int(maximum[1]) if maximum else None
            base = "FROM rag_chat_jobs WHERE owner_user_id LIKE :synthetic AND kind = 'answer' AND accepted_at >= :since"
            params = {"synthetic": "%@load-test.invalid", "since": since, "previous": previous}
            counts = connection.execute(text("SELECT COUNT(*) AS accepted, SUM(completed_at IS NOT NULL) AS completed, "
                "SUM(state IN ('pending','processing','generating','answered','delivering')) AS depth, "
                "SUM(state = 'uncertain') AS uncertain, "
                "MAX(CASE WHEN state IN ('pending','processing','generating','answered','delivering') THEN TIMESTAMPDIFF(MICROSECOND, accepted_at, UTC_TIMESTAMP(6))/1000000 END) AS oldest_age_s " + base), params).mappings().one()
            jobs = connection.execute(text("SELECT id, accepted_at, completed_at, state " + base +
                " AND (completed_at >= :previous OR completed_at IS NULL) ORDER BY accepted_at, id LIMIT 10001"), params).mappings().all()
            oldest = connection.execute(text("SELECT id, accepted_at, state " + base +
                " AND state IN ('pending','processing','generating','answered','delivering') ORDER BY accepted_at, id LIMIT 1"), params).mappings().first()
            connection.rollback()
            return {"oldest_job": {key: value.isoformat() + "Z" if isinstance(value, datetime) and value.tzinfo is None else str(value) for key, value in oldest.items()} if oldest else None,
                    "status": status, "queue": {key: float(value or 0) for key, value in counts.items()},
                    "jobs_truncated": len(jobs) > 10000,
                    "jobs": [{key: value.isoformat() + "Z" if isinstance(value, datetime) and value.tzinfo is None else value.isoformat() if isinstance(value, datetime) else None if value is None else str(value) for key, value in row.items()} for row in jobs[:10000]]}
    finally:
        engine.dispose()


def redis_snapshot(url):
    from redis import Redis
    parsed = urlsplit(url)
    if parsed.scheme not in {"redis", "rediss"} or parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise ValueError("Redis must be loopback")
    client = Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)
    try:
        info = client.info()
        fields = {"connected_clients", "blocked_clients", "used_memory", "maxmemory", "rejected_connections", "evicted_keys", "instantaneous_ops_per_sec"}
        return {key: info[key] for key in fields if key in info}
    finally:
        client.close()


def collect(sources, *, resource_mode="docker", database_url=None, redis_url=None, since=None, previous=None, fetcher=fetch, resource_reader=resources, db_reader=database_snapshot):
    sample = {"timestamp": datetime.now(UTC).isoformat(), "errors": {}}
    tasks = {name: lambda url=url, name=name: json.loads(fetcher(url)) if name in {"frappe", "modal"} else metrics(fetcher(url)) for name, url in sources.items()}
    tasks["resources"] = lambda: resource_reader(resource_mode)
    if database_url:
        tasks["database"] = lambda: db_reader(database_url, since, previous)
    if redis_url:
        tasks["redis"] = lambda: redis_snapshot(redis_url)
    with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
        pending = {name: pool.submit(task) for name, task in tasks.items()}
        for name, future in pending.items():
            try:
                sample[name] = future.result()
            except Exception as error:
                # Error strings/URLs may contain passwords. Only class names leave here.
                sample["errors"][name] = type(error).__name__
    return sample


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--seconds", type=float, default=600)
    parser.add_argument("--resources", choices=("docker", "kubectl"), default="docker")
    parser.add_argument("--frappe", default="http://127.0.0.1:18081/stats")
    parser.add_argument("--modal", default="https://127.0.0.1:18443/stats")
    parser.add_argument("--gateway", default="http://127.0.0.1:28000/metrics")
    parser.add_argument("--qdrant", default="http://127.0.0.1:26333/metrics")
    parser.add_argument("--phase", default="0")
    parser.add_argument("--gateway-token-file", type=Path)
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("seconds must be positive")
    sources = {name: local_url(getattr(args, name)) for name in ("frappe", "modal", "gateway", "qdrant")}
    token = args.gateway_token_file.read_text().strip() if args.gateway_token_file else None
    started = time.monotonic()
    since = datetime.now(UTC).replace(tzinfo=None)
    previous = since
    def fetcher(url):
        return fetch(url, token=token if url == sources["gateway"] else None)
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        while time.monotonic() - started < args.seconds:
            tick = time.monotonic()
            sample = collect(sources, resource_mode=args.resources, database_url=os.getenv("LOAD_DATABASE_URL"), redis_url=os.getenv("LOAD_REDIS_URL"),
                             since=since, previous=previous, fetcher=fetcher)
            sample.update(phase=args.phase, elapsed_s=tick-started)
            output.write(json.dumps(sample) + "\n")
            output.flush()
            # Overlap one sampling interval to include a transaction committed late.
            previous = datetime.fromisoformat(sample["timestamp"]).replace(tzinfo=None)
            delay = INTERVAL - (time.monotonic() - tick)
            if delay > 0:
                time.sleep(min(delay, max(0, args.seconds-(time.monotonic()-started))))


if __name__ == "__main__":
    main()
