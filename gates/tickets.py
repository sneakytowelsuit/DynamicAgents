"""Gates for the ticket demo skills (hollow.yaml `gate_modules: [gates.example, gates.tickets]`).

`ticket-desk` (whoami, list, create) needs `ticket_writer` to load. `ticket-admin` loads freely;
its one dangerous tool, `close_stale_tickets`, is gated per tool (hollow.yaml
`mcp_servers.tickets.tool_gates`) by `bulk_close_approved`: an ASK gate approved by manager and
above, scoped to the exact call (used once).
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
    scope="call",  # an approval covers these exact arguments, once
    # Not the requester, even if they are a manager.
    approvers=ApproverPolicy(roles=frozenset(), min_level="manager", allow_self=False),
)
def bulk_close_approved(ctx: GateContext) -> GateResult:
    # Operator-set only: server environment or trusted context. Never client input.
    if ctx.request.trusted.get("bulk_close_approved") or os.environ.get("HOLLOW_BULK_CLOSE_OK"):
        return GateResult.allow()
    return GateResult.deny("Closing tickets in bulk needs sign-off from a manager or above.")
