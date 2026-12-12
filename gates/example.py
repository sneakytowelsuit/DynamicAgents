"""Example gate predicates, wired by hollow.yaml (`gate_modules: [gates.example]`).

Predicates get a GateContext and may return a bool (False -> the gate's `message`) or a
GateResult with a specific reason. Sync or async. `GateResult.deny(..., problem_type=...,
extensions={...})` customises the RFC 9457 problem a failure produces (see network_available).
"""

from __future__ import annotations

import os
import socket

from hollow.core.gates import gate
from hollow.core.rbac import require_level, require_role
from hollow.core.types import ApproverPolicy, GateContext, GateResult


@gate("network_available", message="No network connectivity.")
def network_available(ctx: GateContext) -> GateResult:
    """Cheap TCP connect to a public resolver; the client hint `offline` forces
    failure (restrictive only: a hint may deny, never grant)."""
    if ctx.request.policy.client_hints.get("offline"):
        return GateResult.deny(
            "Network is disabled for this request (policy attribute offline).",
            problem_type="network-unavailable",  # resolved against problems.base_uri
            extensions={"retry_after_s": 60, "retryable": True, "reason_code": "offline_policy"},
        )
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=2).close()
    except OSError as e:
        return GateResult.deny(
            f"Cannot reach the network ({e.__class__.__name__}: {e}).",
            problem_type="network-unavailable",
            extensions={"retry_after_s": 60, "retryable": True, "reason_code": "unreachable"},
        )
    return GateResult.allow()


# RBAC gates: roles/levels are requirements of a *gate*, not global standing.
gate("on_call_role", on_deny="halt")(require_role("oncall"))
gate("manager_or_above", message="Needs a manager or above.")(require_level("manager"))


@gate(
    "release_approved",
    on_deny="ask",
    # Who may approve THIS gate: a release-manager, or anyone director+. Not the requester.
    approvers=ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director"),
)
def release_approved(ctx: GateContext) -> GateResult:
    """Release work needs a human sign-off unless the operator pre-approved it (trusted
    context or HOLLOW_RELEASE_OK in the server environment). Client hints are never consulted."""
    if ctx.request.trusted.get("release_approved") or os.environ.get("HOLLOW_RELEASE_OK"):
        return GateResult.allow()
    return GateResult.deny("Release work needs sign-off from a release manager.")
