"""Pure reconciliation policy for the gateway's process-local admission divisor.

A transition may under-use a global budget, but never intentionally multiplies
it. All terminating pods count until Kubernetes removes them. No new replica is
added before every old pod has adopted a sufficient divisor; no divisor is
lowered before excess/terminating pods have disappeared.
"""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Literal


@dataclass(frozen=True)
class PodState:
    divisor: int
    ready: bool
    terminating: bool = False
    admitted: bool = True
    containers_ready: bool = True


@dataclass(frozen=True)
class State:
    replicas: int
    divisor: int
    observed: bool
    pods: tuple[PodState, ...]

    def settled(self) -> bool:
        return self.observed and len(self.pods) == self.replicas and all(
            pod.ready and pod.admitted and not pod.terminating and pod.divisor == self.divisor for pod in self.pods
        )


@dataclass(frozen=True)
class Action:
    kind: Literal["replicas", "divisor", "wait", "steady"]
    value: int


def next_action(state: State, target: int, maximum: int) -> Action:
    """Return at most one mutation; the caller rereads all state after each one."""
    if not 1 <= target <= maximum or state.replicas < 1 or state.divisor < 1:
        raise ValueError("Invalid gateway capacity bounds")
    # Do not use the declaration alone as proof: old pods can outlive a replica
    # reduction for the full 660-second graceful termination period.
    if target < state.replicas:
        return Action("replicas", target)
    if target > state.replicas:
        if state.divisor < target:
            return Action("divisor", target)
        return Action("replicas", target) if state.settled() else Action("wait", target)
    if not state.settled():
        return Action("wait", target)
    if state.divisor != target:
        return Action("divisor", target)
    return Action("steady", target)


def admission_candidate(state: State) -> int | None:
    """Authorize one new Ready gate only when total live allocations fit.

    Deleting/unready admitted pods retain their share until their Pod objects
    disappear. This also covers terminating replicas that Deployment rolling
    updates may temporarily keep beyond maxSurge=0.
    """
    occupied = sum((Fraction(1, p.divisor) for p in state.pods if p.admitted or p.terminating), Fraction(0))
    for index, pod in enumerate(state.pods):
        if not pod.admitted and not pod.terminating and pod.containers_ready:
            if occupied + Fraction(1, pod.divisor) <= 1:
                return index
    return None
