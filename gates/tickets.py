"""Gates for the ticket demo skills (hollow.yaml `gate_modules: [gates.example, gates.tickets]`).

Gates are per skill, not per tool, so the demo splits by blast radius:
`ticket-desk` (whoami, list, create) needs `ticket_writer`; `ticket-admin` (bulk close) is an ASK
gate approved by manager and above.
"""

from __future__ import annotations

import os

from hollow.core.gates import gate
from hollow.core.rbac import require_level
from hollow.core.types import ApproverPolicy, GateContext, GateResult

gate("ticket_writer", message="Creating tickets needs level senior or above.")(
    require_level("senior")
)


@gate(
    "bulk_close_approved",
    on_deny="ask",
    # Not the requester, even if they are a manager.
    approvers=ApproverPolicy(roles=frozenset(), min_level="manager", allow_self=False),
)
def bulk_close_approved(ctx: GateContext) -> GateResult:
    if ctx.request.policy.attributes.get("bulk_close_approved") or os.environ.get(
        "HOLLOW_BULK_CLOSE_OK"
    ):
        return GateResult.allow()
    return GateResult.deny("Closing tickets in bulk needs sign-off from a manager or above.")
