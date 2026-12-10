"""Example gate predicates, wired by hollow.yaml (`gate_modules: [gates.example]`).

Predicates get a GateContext and may return a bool (False -> the gate's `message`) or a
GateResult with a specific reason. Sync or async.
"""

from __future__ import annotations

import os
import socket

from hollow.core.gates import gate
from hollow.core.types import GateContext, GateResult


@gate("network_available", message="No network connectivity.")
def network_available(ctx: GateContext) -> GateResult:
    """Cheap TCP connect to a public resolver; `policy.attributes['offline']` forces failure."""
    if ctx.request.policy.attributes.get("offline"):
        return GateResult.deny("Network is disabled for this request (policy attribute offline).")
    try:
        socket.create_connection(("1.1.1.1", 53), timeout=2).close()
    except OSError as e:
        return GateResult.deny(f"Cannot reach the network ({e.__class__.__name__}: {e}).")
    return GateResult.allow()


@gate("on_call_role", on_deny="halt")
def on_call_role(ctx: GateContext) -> GateResult:
    """Principal must hold the `oncall` role."""
    roles = ctx.request.principal.roles
    if "oncall" in roles:
        return GateResult.allow()
    who = ctx.request.principal.subject
    has = sorted(roles) or "none"
    return GateResult.deny(f"User '{who}' lacks the 'oncall' role (has: {has}).")


@gate("release_approved", on_deny="ask")
def release_approved(ctx: GateContext) -> GateResult:
    """Release work needs a human sign-off unless the caller pre-approved it by attribute/env."""
    if ctx.request.policy.attributes.get("release_approved") or os.environ.get("HOLLOW_RELEASE_OK"):
        return GateResult.allow()
    return GateResult.deny("Release work needs sign-off from a release manager.")
