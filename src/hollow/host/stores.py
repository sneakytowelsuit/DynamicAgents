"""Store bundle (`hollow.store`) plus the authorized decide-and-enqueue helper."""

from __future__ import annotations

from hollow.core import rbac
from hollow.core.types import (
    Approval,
    Principal,
    RoleHierarchy,
)
from hollow.store import Stores, open_stores

RESUME_TOPIC = "resume"
__all__ = ["RESUME_TOPIC", "Stores", "decide_and_enqueue", "open_stores"]


async def decide_and_enqueue(
    stores: Stores,
    approval_id: str,
    principal: Principal,
    *,
    granted: bool,
    hierarchy: RoleHierarchy,
    note: str | None = None,
    enqueue: bool = True,
    effective_at: float | None = None,
    expires_at: float | None = None,
) -> Approval:
    """Authorized decision plus a `resume` outbox message for the owning session. Raises
    KeyError / rbac.ApprovalForbidden / ValueError as `rbac.decide` does.

    `effective_at` (a grant that takes effect later) delays the resume message to that time
    (outbox `not_before`); `expires_at` is when the grant stops counting.

    The decision and the outbox row are one transaction (`Stores.decide_and_enqueue`)."""
    approval = await stores.approvals.get(approval_id)
    if approval is None:
        raise KeyError(f"unknown approval {approval_id!r}")
    ok, why = rbac.can_approve(principal, approval, hierarchy)
    if not ok:
        raise rbac.ApprovalForbidden(why)
    # decided_by_name: the runtime only stores subjects; the continuation prompt shows a name.
    payload = {
        "approval_id": approval_id,
        "granted": granted,
        "decided_by_name": principal.name or principal.subject,
    }
    if enqueue:
        return await stores.decide_and_enqueue(
            approval_id,
            granted=granted,
            decided_by=principal.subject,
            note=note,
            topic=RESUME_TOPIC,
            key=approval.session_id,
            payload=payload,
            dedupe_key=f"approval:{approval_id}",
            effective_at=effective_at,
            expires_at=expires_at,
            not_before=effective_at if granted and effective_at else None,
        )
    return await stores.approvals.decide(
        approval_id,
        granted=granted,
        decided_by=principal.subject,
        note=note,
        effective_at=effective_at,
        expires_at=expires_at,
    )
