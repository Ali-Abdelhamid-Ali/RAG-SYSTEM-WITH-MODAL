#!/usr/bin/env python3
"""Analyze A5 breakpoints; missing evidence stays unmeasured, generator faults invalidate."""
from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import datetime
import json
import math
from pathlib import Path


def timestamp(value):
    if isinstance(value, (float, int)):
        return float(value)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def percentile(values, p):
    if not values:
        return None
    values = sorted(values)
    index = (len(values)-1) * p / 100
    lower, upper = math.floor(index), math.ceil(index)
    return values[lower] + (values[upper]-values[lower]) * (index-lower)


def quantiles(values):
    return {f"p{p}": percentile(values, p) for p in (50, 95, 99)}


def slope(points):
    if len(points) < 2:
        return None
    origin = points[0][0]
    xs, ys = [x-origin for x, _ in points], [y for _, y in points]
    xm, ym = sum(xs)/len(xs), sum(ys)/len(ys)
    denominator = sum((x-xm)**2 for x in xs)
    return sum((x-xm)*(y-ym) for x, y in zip(xs, ys))/denominator if denominator else None


def saturated(sample):
    """Evidence order is sample time; simultaneous causes remain explicit."""
    result = []
    for row in sample.get("resources", []):
        if "k6" not in row["component"].lower() and max(row.get("cpu_percent", 0), row.get("memory_percent", 0)) >= 95:
            result.append(row["component"])
    db = sample.get("database", {}).get("status", {})
    if db.get("Innodb_row_lock_current_waits", 0) > 0:
        result.append("database_lock_wait")
    if db.get("max_connections") and db.get("Threads_connected", 0) >= db["max_connections"]:
        result.append("database_pool")
    modal = sample.get("modal", {})
    if modal.get("max_running") and modal.get("running", 0) >= modal["max_running"]:
        result.append("modelled_gpu" if modal.get("mode") == "modelled" else "fake_gpu")
    if sample.get("redis", {}).get("maxmemory") and sample["redis"].get("used_memory", 0) >= sample["redis"]["maxmemory"]:
        result.append("redis_memory")
    for name, value in sample.get("gateway", {}).items():
        if name.endswith(("pool_utilization", "capacity_utilization")) and value >= 1:
            result.append("gateway_pool")
    return result


def analyze(samples, events=(), *, phases=None, recovery_required=True):
    grouped = defaultdict(list)
    for sample in samples:
        t = timestamp(sample["timestamp"])
        phase = str(sample.get("phase", "0"))
        if phases:
            phase = next((str(p["name"]) for p in phases if p["start"] <= t < p["end"]), None)
            if phase is None:
                continue
        grouped[phase].append(sample)
    event_groups = defaultdict(list)
    for event in events:
        phase = str(event.get("phase", "0"))
        if phases and not (event.get("tagged_phase", True) and phase in {str(p["name"]) for p in phases}):
            phase = next((str(p["name"]) for p in phases if p["start"] <= timestamp(event["timestamp"]) < p["end"]), None)
        if phase is not None:
            event_groups[phase].append(event)
    # Keep the final completed version of each job, including a completion in recovery.
    jobs = {}
    for sample in samples:
        for job in sample.get("database", {}).get("jobs", []):
            jobs[job["id"]] = job
    rows = []
    frappe_previous = 0
    for name, rows_in_phase in sorted(grouped.items(), key=lambda item: min(timestamp(s["timestamp"]) for s in item[1])):
        ordered = sorted(rows_in_phase, key=lambda s: timestamp(s["timestamp"]))
        start, end = timestamp(ordered[0]["timestamp"]), timestamp(ordered[-1]["timestamp"])
        spec = next((p for p in phases or [] if str(p["name"]) == name), {})
        duration = spec.get("end", end)-spec.get("start", start)
        start, end = spec.get("start", start), spec.get("end", end + 1e-6)
        prior = [s for s in samples if timestamp(s["timestamp"]) < start and "frappe" in s]
        if prior:
            frappe_previous = max(prior,key=lambda s:timestamp(s["timestamp"]))["frappe"].get("saturated",0)
        phase_jobs = [j for j in jobs.values() if start <= timestamp(j["accepted_at"]) < end]
        server_ms = [(timestamp(j["completed_at"])-timestamp(j["accepted_at"]))*1000 for j in phase_jobs if j.get("completed_at") and j["completed_at"] != "None"]
        ev = event_groups[name]
        client_ms = [e["client_ms"] for e in ev if e.get("client_ms") is not None]
        requests = sum(e.get("requests", 0) for e in ev)
        failures = sum(e.get("server_errors", 0) for e in ev)
        invalid, broken, missing = [], [], []
        if any(e.get("dropped_iterations", 0) > 0 for e in ev):
            invalid.append("dropped_iterations")
        for sample in ordered:
            if any("k6" in r["component"].lower() and r.get("cpu_percent", 0) > 80 for r in sample.get("resources", [])):
                invalid.append("generator_cpu_above_80")
            if any("fake-frappe" in r["component"].lower() and r.get("cpu_percent", 0) >= 95 for r in sample.get("resources", [])):
                invalid.append("fake_frappe_saturated")
            if any("k6" in r["component"].lower() and "cpu_percent" not in r for r in sample.get("resources", [])):
                missing.append("generator_cpu_percent")
            frappe = sample.get("frappe", {})
            if frappe.get("saturated", 0) > (frappe_previous or 0) or (frappe.get("max_running") and frappe.get("running", 0) >= frappe["max_running"]):
                invalid.append("fake_frappe_saturated")
            frappe_previous = frappe.get("saturated", 0)
        if requests and failures/requests > 0.001:
            broken.append("5xx_above_0.1_percent")
        if any(e.get("timeouts", 0) for e in ev):
            broken.append("timeout")
        if quantiles(server_ms)["p95"] is not None and quantiles(server_ms)["p95"] > 10000:
            broken.append("server_p95_above_10s")
        if any((not j.get("completed_at") or j["completed_at"] == "None") and timestamp(ordered[-1]["timestamp"])-timestamp(j["accepted_at"]) > 480 or
               j.get("completed_at") not in (None, "None") and timestamp(j["completed_at"])-timestamp(j["accepted_at"]) > 480 for j in phase_jobs):
            broken.append("question_over_8_minutes")
        queues = [(timestamp(s["timestamp"]), s["database"]["queue"]["depth"]) for s in ordered if "queue" in s.get("database", {})]
        growing_since = None
        for a, b in zip(queues, queues[1:]):
            if b[1] >= a[1] and b[0]-a[0] <= 10:
                growing_since = a[0] if growing_since is None else growing_since
                if b[0]-growing_since >= 60 and any(depth < b[1] for at, depth in queues if at >= growing_since):
                    broken.append("queue_growing_for_60s")
            else:
                growing_since = None
        if any(s.get("database", {}).get("queue", {}).get("uncertain", 0) > 0 or s.get("stuck_jobs", 0) > 0 for s in ordered):
            broken.append("uncertain_or_stuck_job")
        if any(s.get("database", {}).get("queue", {}).get("oldest_age_s", 0) > 480 for s in ordered):
            broken.append("question_over_8_minutes")
        if name == "recovery" and (not queues or queues[-1][1] > 0 or ordered[-1].get("database", {}).get("queue", {}).get("uncertain", 0)):
            broken.append("recovery_failed")
        if not server_ms and name != "recovery":
            missing.append("server_timing")
        if any(not j.get("completed_at") or j.get("completed_at") == "None" for j in phase_jobs) and name != "recovery":
            missing.append("incomplete_jobs")
        if name == "recovery" and "uncertain" not in ordered[-1].get("database", {}).get("queue", {}):
            missing.append("recovery_uncertain")
        if not queues:
            missing.append("queue")
        if not requests and name != "recovery":
            missing.append("client_requests")
        if any(s.get("errors") for s in ordered):
            missing.append("sampler_sources")
        if any(s.get("database", {}).get("jobs_truncated") for s in ordered):
            missing.append("truncated_jobs")
        first = next(((s["timestamp"], saturated(s)) for s in ordered if saturated(s)), None)
        error_events = [e for e in ev if e.get("server_errors", 0) or e.get("timeouts", 0)]
        offered = sum(e.get("offered", 0) for e in ev)
        completed = sum(e.get("completed", 0) for e in ev)
        rows.append({"phase": name, "duration_s": duration, "offered_per_s": offered/duration if duration > 0 else None,
                     "completed_per_s": completed/duration if duration > 0 else None,
                     "accepted": len(phase_jobs), "server_ms": quantiles(server_ms), "client_ms": quantiles(client_ms),
                     "first_error_at": min((e["timestamp"] for e in error_events), key=timestamp, default=None),
                     "queue_slope_per_s": slope(queues), "first_saturated": {"at": first[0], "components": first[1]} if first else None,
                     "invalid_reasons": sorted(set(invalid)), "break_reasons": sorted(set(broken)), "unmeasured": sorted(set(missing)),
                     "outcome": "invalid" if invalid else "broken" if broken else "unmeasured" if missing else "passed"})
    rows.sort(key=lambda row: next(timestamp(s["timestamp"]) for s in grouped[row["phase"]]))
    valid = [r for r in rows if r["outcome"] != "invalid"]
    breakpoint = next((r["phase"] for r in valid if r["outcome"] == "broken"), None)
    recovery = next((r for r in rows if r["phase"] == "recovery"), None)
    return {"phases": rows, "breakpoint": breakpoint, "last_passed": next((r["phase"] for r in reversed(valid[:next((i for i,r in enumerate(valid) if r["outcome"]=='broken'),len(valid))]) if r["outcome"] == "passed"), None),
            "recovery": recovery["outcome"] if recovery else "unmeasured" if recovery_required else "not_required",
            "claim": "local_application_with_simulated_gpu; not real GPU/server capacity"}


def inferred_phases(events):
    clocks = [e for e in events if "clock_ms" in e and "phase_start_ms" in e]
    if not clocks:
        return None
    origin = percentile([timestamp(e["timestamp"])-e["clock_ms"]/1000 for e in clocks], 50)
    observed_end = max(timestamp(e["timestamp"]) for e in events) + 1e-6
    specs = {}
    for e in clocks:
        specs[e["phase"]] = {"name": e["phase"], "start": origin+e["phase_start_ms"]/1000,
                             "end": min(observed_end, origin+e["phase_end_ms"]/1000)}
    return sorted(specs.values(), key=lambda p: p["start"])


def k6_events(lines):
    for line in lines:
        row = json.loads(line)
        if row.get("type") != "Point":
            continue
        point, metric = row["data"], row["metric"]
        value = point["value"]
        event = {"timestamp": point["time"], "phase": point.get("tags", {}).get("phase", "0"), "tagged_phase": "phase" in point.get("tags", {})}
        field = {"journey_client_ms": "client_ms", "questions_offered": "offered", "questions_completed": "completed", "dropped_iterations": "dropped_iterations", "journey_timeouts": "timeouts"}.get(metric)
        if metric == "phase_clock_ms":
            event.update(clock_ms=value, phase_start_ms=float(point["tags"]["phase_start_ms"]), phase_end_ms=float(point["tags"]["phase_end_ms"]))
        elif field:
            event[field] = value
        elif metric == "http_reqs":
            event["requests"] = value
        elif metric == "load_server_errors":
            event["server_errors"] = value
        elif metric == "load_errors" and point.get("tags", {}).get("reason") == "timeout":
            event["timeouts"] = value
        else:
            continue
        yield event


def markdown(result):
    def show(value):
        return "غير مقاس" if value is None else f"{value:.2f}"
    text = ["# تحليل الحمل المحلي", "", "محاكاة GPU؛ لا يثبت سقف L40S حقيقي.", "", "| المرحلة | النتيجة | معروض/ث | منجز/ث | server p50/p95/p99 ms | client p50/p95/p99 ms | ميل الطابور/ث |", "|---|---|---:|---:|---|---|---:|"]
    for row in result["phases"]:
        text.append(f"| {row['phase']} | {row['outcome']} | {show(row['offered_per_s'])} | {show(row['completed_per_s'])} | {' / '.join(show(v) for v in row['server_ms'].values())} | {' / '.join(show(v) for v in row['client_ms'].values())} | {show(row['queue_slope_per_s'])} |")
        text.append("")
        text.append(f"المرحلة {row['phase']}: أسباب الإلغاء={row['invalid_reasons']}؛ الانكسار={row['break_reasons']}؛ غير المقاس={row['unmeasured']}؛ بداية الأخطاء={row['first_error_at']}؛ أول تشبع مرصود={row['first_saturated']}.")
    text.extend(["", f"آخر مرحلة ناجحة: {result['last_passed']}؛ أول انكسار: {result['breakpoint']}؛ recovery: {result['recovery']}."])
    return "\n".join(text) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("samples", type=Path)
    parser.add_argument("--k6", type=Path)
    parser.add_argument("--phases", type=Path, help="JSON [{name,start,end}] UTC epoch seconds; use for synchronized stages")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    with args.samples.open() as stream:
        samples = [json.loads(line) for line in stream if line.strip()]
    events = []
    if args.k6:
        with args.k6.open() as stream:
            events = list(k6_events(stream))
    phases = json.loads(args.phases.read_text()) if args.phases else inferred_phases(events)
    result = analyze(samples, events, phases=phases)
    args.output.write_text(markdown(result))
    args.output.with_suffix(".json").write_text(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
