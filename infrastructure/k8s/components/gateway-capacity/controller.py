"""Namespaced gateway capacity reconciler; executed only by its Kubernetes pod.

This script is never invoked by local validation. Its service account can patch
only the gateway Deployment, two public ConfigMaps, its own capacity status,
leader Lease, and gateway readiness conditions in pod status.
It cannot read Secrets, change admission policies, or create/delete workloads.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hmac
import json
import os
import ssl
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Thread
from urllib.parse import quote
from urllib.request import Request, urlopen

from prometheus_client import Gauge, generate_latest

from capacity import PodState, State, admission_candidate, next_action
from scr.operational_metrics import PrivateMetricsServer

TOKEN_ROOT = Path("/var/run/secrets/kubernetes.io/serviceaccount")
GROUP = "k8s.bdc.internal"
VERSION = "v1alpha1"
NAME = "gateway"
READY_GATE = "k8s.bdc.internal/gateway-admitted"
LEASE_SECONDS = 90
WRITE_WINDOW_SECONDS = 30
API_TIMEOUT_SECONDS = 5
POLL_SECONDS = 2
METRICS_PORT = 9108
SUCCESS = Gauge("rag_gateway_capacity_reconcile_success", "Last capacity reconciliation succeeded")
DIVISOR = Gauge("rag_gateway_capacity_divisor", "Declared gateway admission divisor")
REPLICAS = Gauge("rag_gateway_capacity_replicas", "Gateway Deployment desired replicas")
TARGET = Gauge("rag_gateway_capacity_target", "HPA capacity target")


class Kubernetes:
    def __init__(self, namespace: str):
        self.namespace = quote(namespace, safe="")
        host = os.environ["KUBERNETES_SERVICE_HOST"]
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        self.url = f"https://{host}:{os.environ.get('KUBERNETES_SERVICE_PORT_HTTPS', '443')}"
        self.context = ssl.create_default_context(cafile=str(TOKEN_ROOT / "ca.crt"))
        self.write_deadline = 0.0

    def request(self, method: str, path: str, body=None, *, patch_type="application/merge-patch+json"):
        if method == "PATCH" and "/leases/" not in path and time.monotonic() > self.write_deadline:
            raise RuntimeError("Capacity leader snapshot expired")
        headers = {"Authorization": "Bearer " + (TOKEN_ROOT / "token").read_text().strip()}
        payload = None
        if body is not None:
            headers["Content-Type"] = patch_type
            payload = json.dumps(body).encode()
        request = Request(self.url + path, data=payload, headers=headers, method=method)
        with urlopen(request, context=self.context, timeout=API_TIMEOUT_SECONDS) as response:
            # Resource contents are never printed or included in exception logs.
            return json.load(response)

    @property
    def deployment_path(self):
        return f"/apis/apps/v1/namespaces/{self.namespace}/deployments/{NAME}"

    @property
    def capacity_path(self):
        return f"/apis/{GROUP}/{VERSION}/namespaces/{self.namespace}/gatewaycapacities/{NAME}"

    def config_path(self, name):
        return f"/api/v1/namespaces/{self.namespace}/configmaps/{name}"


def gateway_container(pod_spec):
    return next(c for c in pod_spec["containers"] if c["name"] == NAME)


def divisor_of(pod_spec):
    return int(next(e["value"] for e in gateway_container(pod_spec)["env"] if e["name"] == "GATEWAY_REPLICAS"))


def read_state(deployment, pods):
    spec, status = deployment["spec"], deployment.get("status", {})
    live = [p for p in pods if p.get("status", {}).get("phase") not in {"Failed", "Succeeded"}]
    return State(
        replicas=spec["replicas"], divisor=divisor_of(spec["template"]["spec"]),
        observed=status.get("observedGeneration", 0) >= deployment["metadata"]["generation"],
        pods=tuple(PodState(
            divisor=divisor_of(p["spec"]),
            ready=any(c["type"] == "Ready" and c["status"] == "True" for c in p.get("status", {}).get("conditions", [])),
            terminating=bool(p["metadata"].get("deletionTimestamp")),
            admitted=(not any(g["conditionType"] == READY_GATE for g in p["spec"].get("readinessGates", []))) or any(c["type"] == READY_GATE and c["status"] == "True" for c in p.get("status", {}).get("conditions", [])),
            containers_ready=any(c["type"] == "ContainersReady" and c["status"] == "True" for c in p.get("status", {}).get("conditions", [])),
        ) for p in live),
    )


def deployment_patch(deployment, action):
    """Optimistic JSON patch prevents races with another Deployment writer."""
    patch = [{"op": "test", "path": "/metadata/resourceVersion", "value": deployment["metadata"]["resourceVersion"]}]
    if action.kind == "replicas":
        patch.append({"op": "replace", "path": "/spec/replicas", "value": action.value})
    elif action.kind == "divisor":
        containers = deployment["spec"]["template"]["spec"]["containers"]
        ci = next(i for i, c in enumerate(containers) if c["name"] == NAME)
        ei = next(i for i, e in enumerate(containers[ci]["env"]) if e["name"] == "GATEWAY_REPLICAS")
        patch.append({"op": "replace", "path": f"/spec/template/spec/containers/{ci}/env/{ei}/value", "value": str(action.value)})
    else:
        raise ValueError("No Deployment mutation for this action")
    return patch


def acquire_leadership(client: Kubernetes, identity: str):
    path = f"/apis/coordination.k8s.io/v1/namespaces/{client.namespace}/leases/gateway-capacity"
    lease = client.request("GET", path)
    now = datetime.now(timezone.utc)
    spec = lease.get("spec", {})
    holder = spec.get("holderIdentity")
    stamp = spec.get("renewTime")
    expiry = datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(seconds=LEASE_SECONDS) if stamp else now
    if holder and holder != identity and expiry > now:
        return False
    client.request("PATCH", path, {"metadata": {"resourceVersion": lease["metadata"]["resourceVersion"]}, "spec": {
        "holderIdentity": identity, "leaseDurationSeconds": LEASE_SECONDS, "renewTime": now.isoformat().replace("+00:00", "Z"),
    }})
    # A reconciliation may use only the first 30s of a 90s lease. API requests
    # time out at 5s; a slow/stale snapshot cannot consume the lease's tail.
    client.write_deadline = time.monotonic() + WRITE_WINDOW_SECONDS
    return True


def reconcile(client: Kubernetes, maximum: int):
    capacity = client.request("GET", client.capacity_path)
    deployment = client.request("GET", client.deployment_path)
    selector = quote("app.kubernetes.io/name=gateway", safe="")
    pods = client.request("GET", f"/api/v1/namespaces/{client.namespace}/pods?labelSelector={selector}")["items"]
    target = capacity["spec"]["replicas"]
    pods = sorted((p for p in pods if p.get("status", {}).get("phase") not in {"Failed", "Succeeded"}), key=lambda p: p["metadata"]["name"])
    state = read_state(deployment, pods)
    action = next_action(state, target, maximum)
    DIVISOR.set(state.divisor)
    REPLICAS.set(state.replicas)
    TARGET.set(target)
    candidate = admission_candidate(state)
    if candidate is not None:
        pod = pods[candidate]
        client.request("PATCH", f"/api/v1/namespaces/{client.namespace}/pods/{quote(pod['metadata']['name'], safe='')}/status", {
            "metadata": {"resourceVersion": pod["metadata"]["resourceVersion"]},
            "status": {"conditions": [{"type": READY_GATE, "status": "True", "reason": "BudgetAvailable", "message": "Capacity allocation fits the global gateway budget", "lastTransitionTime": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")}]},
        }, patch_type="application/strategic-merge-patch+json")
        # Reread Kubernetes' resulting Ready condition before changing capacity.
        return action
    if action.kind in {"divisor", "replicas"}:
        client.request("PATCH", client.deployment_path, deployment_patch(deployment, action), patch_type="application/json-patch+json")
    if action.kind == "steady":
        # Keep the public settings consistent with the actual steady state.
        # These writes are idempotent and contain no credentials.
        for name, key in (("gateway-scale", "replicas"), ("gateway-config", "GATEWAY_REPLICAS")):
            config = client.request("GET", client.config_path(name))
            if config.get("data", {}).get(key) != str(target):
                client.request("PATCH", client.config_path(name), {"metadata": {"resourceVersion": config["metadata"]["resourceVersion"]}, "data": {key: str(target)}})
    new_status = {
        "replicas": state.replicas, "selector": "app.kubernetes.io/name=gateway",
        "divisor": state.divisor, "phase": action.kind, "targetReplicas": target,
        "observedGeneration": capacity["metadata"]["generation"],
    }
    if capacity.get("status") != new_status:
        # A concurrent HPA target update causes a conflict and a fresh read on
        # the next tick, never an attempt to overwrite the HPA's desired value.
        client.request("PATCH", client.capacity_path + "/status", {
            "metadata": {"resourceVersion": capacity["metadata"]["resourceVersion"]}, "status": new_status,
        })
    return action


def main():
    namespace = (TOKEN_ROOT / "namespace").read_text().strip()
    maximum = int(os.environ["GATEWAY_MAX_REPLICAS"])
    token = Path("/run/metrics/token").read_text().strip().encode()
    if not 32 <= len(token) <= 256:
        raise SystemExit("Invalid metrics credential")

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/healthz":
                self.send_response(200)
                self.end_headers()
                return
            if self.path != "/metrics":
                self.send_error(404)
                return
            if not hmac.compare_digest(self.headers.get("Authorization", "").encode(), b"Bearer " + token):
                self.send_error(401)
                return
            payload = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *_args):
            pass

    server = PrivateMetricsServer(("0.0.0.0", METRICS_PORT), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    client = Kubernetes(namespace)
    while True:
        try:
            if acquire_leadership(client, os.environ["POD_UID"]):
                reconcile(client, maximum)
            SUCCESS.set(1)
        except Exception:
            # Any API timeout, malformed state, or optimistic concurrency
            # conflict pauses mutation. Do not print exception/response bodies.
            SUCCESS.set(0)
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
