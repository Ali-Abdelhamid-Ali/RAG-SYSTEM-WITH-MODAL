"""Prove safe admission allocations during gateway scaling and draining.

Only the pure reconciliation policy is imported. No Kubernetes request is made.
"""
from fractions import Fraction
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

import pytest

PATH = Path(__file__).resolve().parents[3] / "infrastructure/k8s/components/gateway-capacity/capacity.py"
spec = spec_from_file_location("gateway_capacity_policy", PATH)
policy = module_from_spec(spec)
sys.modules[spec.name] = policy
spec.loader.exec_module(policy)
Pod = policy.PodState
State = policy.State


def state(replicas, divisor, pods=None, observed=True):
    return State(replicas, divisor, observed, tuple(pods if pods is not None else [Pod(divisor, True)] * replicas))


def test_scale_up_divides_budgets_before_adding_replicas():
    first = policy.next_action(state(2, 2), 4, 8)
    assert (first.kind, first.value) == ("divisor", 4)
    rolling = state(2, 4, [Pod(2, True), Pod(4, True)])
    assert policy.next_action(rolling, 4, 8).kind == "wait"
    assert policy.next_action(state(2, 4), 4, 8) == policy.Action("replicas", 4)
    assert policy.next_action(state(4, 4), 4, 8).kind == "steady"


def test_scale_down_waits_for_terminating_processes_before_lowering_divisor():
    assert policy.next_action(state(4, 4), 2, 8) == policy.Action("replicas", 2)
    draining = state(2, 4, [Pod(4, True), Pod(4, True), Pod(4, False, terminating=True)])
    assert policy.next_action(draining, 2, 8).kind == "wait"
    assert policy.next_action(state(2, 4), 2, 8) == policy.Action("divisor", 2)
    assert policy.next_action(state(2, 2), 2, 8).kind == "steady"


def test_reversing_a_target_during_rollout_cannot_skip_the_wait():
    transitional = state(2, 6, [Pod(2, True), Pod(6, True)])
    assert policy.next_action(transitional, 3, 8).kind == "wait"
    assert policy.next_action(transitional, 1, 8) == policy.Action("replicas", 1)
    assert policy.next_action(state(2, 6), 3, 8) == policy.Action("replicas", 3)
    assert policy.next_action(state(3, 6), 3, 8) == policy.Action("divisor", 3)


def test_unready_or_unobserved_rollouts_do_not_release_scale_up():
    assert policy.next_action(state(2, 4, observed=False), 4, 8).kind == "wait"
    assert policy.next_action(state(2, 4, [Pod(4, True), Pod(4, False)]), 4, 8).kind == "wait"
    with pytest.raises(ValueError):
        policy.next_action(state(2, 2), 9, 8)


def test_readiness_gate_covers_extra_terminating_pods_even_with_zero_surge():
    # An old pod can still drain after Kubernetes creates its replacement.
    draining = state(2, 2, [Pod(2, True), Pod(2, False, terminating=True),
                            Pod(2, False, admitted=False)])
    assert policy.admission_candidate(draining) is None
    old_gone = state(2, 2, [Pod(2, True), Pod(2, False, admitted=False)])
    assert policy.admission_candidate(old_gone) == 1


def test_all_mixed_divisor_allocations_respect_the_global_budget():
    # Explore partially completed rollouts, pending pods and draining pods.
    # Every granted readiness gate must leave the exact rational sum <= 1.
    for old in range(1, 9):
        for new in range(1, 9):
            pods = [Pod(old, True)] * old + [Pod(new, False, admitted=False)] * new
            snapshot = state(old, new, pods)
            while pods:
                candidate = policy.admission_candidate(snapshot)
                if candidate is None:
                    occupied = next((i for i, p in enumerate(pods) if p.admitted), None)
                    if occupied is None:
                        break
                    pods.pop(occupied)  # a draining process has actually exited
                else:
                    p = pods[candidate]
                    pods[candidate] = Pod(p.divisor, True)
                allocation = sum((Fraction(1, p.divisor) for p in pods if p.admitted or p.terminating), Fraction(0))
                assert allocation <= 1, (old, new, pods)
                snapshot = state(old, new, pods)


# Exercise the real reconciliation glue against an in-memory Kubernetes API.
# The controller's main() and Kubernetes HTTP client are never started.
sys.modules["capacity"] = policy
controller_spec = spec_from_file_location("gateway_capacity_controller", PATH.with_name("controller.py"))
controller = module_from_spec(controller_spec)
controller_spec.loader.exec_module(controller)


def pod(name, divisor, admitted=False, terminating=False):
    conditions = [{"type": "ContainersReady", "status": "True"},
                  {"type": "Ready", "status": "True" if admitted and not terminating else "False"},
                  {"type": controller.READY_GATE, "status": "True" if admitted else "False"}]
    return {"metadata": {"name": name, "resourceVersion": "1", **({"deletionTimestamp": "2026-01-01T00:00:00Z"} if terminating else {})},
            "spec": {"containers": [{"name": "gateway", "env": [{"name": "GATEWAY_REPLICAS", "value": str(divisor)}]}],
                     "readinessGates": [{"conditionType": controller.READY_GATE}]},
            "status": {"phase": "Running", "conditions": conditions}}


class FakeKubernetes:
    namespace = "rag-assistant"
    deployment_path = "/deployment"
    capacity_path = "/capacity"

    def __init__(self):
        self.capacity = {"metadata": {"generation": 1, "resourceVersion": "1"}, "spec": {"replicas": 4}}
        self.deployment = {"metadata": {"generation": 1, "resourceVersion": "1"},
                           "spec": {"replicas": 2, "template": {"spec": pod("template", 2)["spec"]}},
                           "status": {"observedGeneration": 1}}
        self.pods = [pod("a", 2), pod("b", 2)]
        self.configs = {name: {"metadata": {"resourceVersion": "1"}, "data": {key: "2"}}
                        for name, key in (("gateway-scale", "replicas"), ("gateway-config", "GATEWAY_REPLICAS"))}
        self.mutations = []

    def config_path(self, name):
        return "/config/" + name

    def request(self, method, path, body=None, **kwargs):
        if method == "GET":
            if path == self.capacity_path:
                return self.capacity
            if path == self.deployment_path:
                return self.deployment
            if "/pods?" in path:
                return {"items": self.pods}
            return self.configs[path.rsplit("/", 1)[-1]]
        self.mutations.append((path, body))
        if path == self.deployment_path:
            assert kwargs["patch_type"] == "application/json-patch+json"
            assert body[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": self.deployment["metadata"]["resourceVersion"]}
            update = body[1]
            if update["path"] == "/spec/replicas":
                self.deployment["spec"]["replicas"] = update["value"]
            else:
                self.deployment["spec"]["template"]["spec"]["containers"][0]["env"][0]["value"] = update["value"]
            self.deployment["metadata"]["generation"] += 1
            self.deployment["metadata"]["resourceVersion"] = str(self.deployment["metadata"]["generation"])
            self.deployment["status"]["observedGeneration"] = self.deployment["metadata"]["generation"]
        elif "/pods/" in path:
            selected = next(p for p in self.pods if p["metadata"]["name"] == path.split("/")[-2])
            assert kwargs["patch_type"] == "application/strategic-merge-patch+json"
            assert body["metadata"]["resourceVersion"] == selected["metadata"]["resourceVersion"]
            for c in selected["status"]["conditions"]:
                if c["type"] in {controller.READY_GATE, "Ready"}:
                    c["status"] = "True"
        elif path.endswith("/status"):
            self.capacity["status"] = body["status"]
        else:
            self.configs[path.rsplit("/", 1)[-1]]["data"].update(body["data"])
        return {}


def test_reconciler_never_routes_an_extra_draining_pod_beyond_its_budget():
    client = FakeKubernetes()
    controller.reconcile(client, 8)  # admit initial a
    controller.reconcile(client, 8)  # admit initial b
    controller.reconcile(client, 8)  # update divisor before changing replicas
    assert controller.divisor_of(client.deployment["spec"]["template"]["spec"]) == 4
    assert client.deployment["spec"]["replicas"] == 2
    client.pods = [pod("a", 2, True), pod("b", 2, True, terminating=True), pod("c", 4)]
    controller.reconcile(client, 8)
    assert not controller.read_state(client.deployment, client.pods).pods[-1].admitted
    client.pods.pop(1)  # b actually exited
    controller.reconcile(client, 8)  # c now fits
    assert controller.read_state(client.deployment, client.pods).pods[-1].admitted
    client.pods = [pod("a", 2, True, terminating=True), pod("c", 4, True), pod("d", 4)]
    controller.reconcile(client, 8)  # d fits the remaining share, even while a drains
    assert client.deployment["spec"]["replicas"] == 2
    controller.reconcile(client, 8)  # still cannot scale up until a is gone
    assert client.deployment["spec"]["replicas"] == 2
    client.pods.pop(0)
    controller.reconcile(client, 8)
    assert client.deployment["spec"]["replicas"] == 4
    client.pods += [pod("e", 4), pod("f", 4)]
    controller.reconcile(client, 8)
    controller.reconcile(client, 8)
    controller.reconcile(client, 8)
    assert client.capacity["status"]["phase"] == "steady"
    assert client.configs["gateway-scale"]["data"]["replicas"] == "4"
    assert client.configs["gateway-config"]["data"]["GATEWAY_REPLICAS"] == "4"


def test_an_existing_unexpired_lease_prevents_a_second_controller_writer():
    from datetime import datetime, timezone

    class OtherLeader:
        namespace = "rag-assistant"

        def request(self, method, path, body=None):
            assert method == "GET"  # no PATCH is allowed for this contender
            return {"metadata": {"resourceVersion": "1"}, "spec": {
                "holderIdentity": "other-pod", "renewTime": datetime.now(timezone.utc).isoformat(),
            }}

    assert controller.acquire_leadership(OtherLeader(), "this-pod") is False


def test_expired_lease_is_claimed_optimistically_and_stale_writes_are_fenced():
    from datetime import datetime, timedelta, timezone
    import time

    class ExpiredLease:
        namespace = "rag-assistant"
        write_deadline = 0

        def request(self, method, path, body=None):
            if method == "GET":
                return {"metadata": {"resourceVersion": "old-version"}, "spec": {
                    "holderIdentity": "expired-pod",
                    "renewTime": (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat(),
                }}
            assert body["metadata"]["resourceVersion"] == "old-version"
            assert body["spec"]["holderIdentity"] == "new-pod"
            assert body["spec"]["leaseDurationSeconds"] == controller.LEASE_SECONDS == 90
            return {}

    lease = ExpiredLease()
    assert controller.acquire_leadership(lease, "new-pod") is True
    assert time.monotonic() < lease.write_deadline <= time.monotonic() + controller.WRITE_WINDOW_SECONDS
    client = object.__new__(controller.Kubernetes)
    client.write_deadline = 0
    with pytest.raises(RuntimeError, match="snapshot expired"):
        client.request("PATCH", "/deployment", {})  # rejected before reading any token or making HTTP
