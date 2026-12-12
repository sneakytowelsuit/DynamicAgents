"""Store bundle (`hollow.store`) plus the authorized decide-and-enqueue helper."""

from __future__ import annotations

import logging
import time

from hollow.core import rbac
from hollow.core.types import (
    SKILL_UPDATE_SESSION_PREFIX,
    Approval,
    ApprovalState,
    Principal,
    RoleHierarchy,
)
from hollow.store import Stores, open_stores

log = logging.getLogger(__name__)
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
    if approval.kind == "skill_update":
        return await _decide_skill_update(stores, approval, principal, granted=granted, note=note)
    # decided_by_name: the runtime only stores subjects; the continuation prompt shows a name.
    payload = {
        "approval_id": approval_id,
        "granted": granted,
        "decided_by_name": principal.name or principal.subject,
    }
    if enqueue:
        decided = await stores.decide_and_enqueue(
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
    else:
        decided = await stores.approvals.decide(
            approval_id,
            granted=granted,
            decided_by=principal.subject,
            note=note,
            effective_at=effective_at,
            expires_at=expires_at,
        )
    if granted and decided.state is ApprovalState.GRANTED:
        await _record_grant(stores, decided, principal, hierarchy)
    return decided


async def _record_grant(
    stores: Stores, approval: Approval, principal: Principal, hierarchy: RoleHierarchy
) -> None:
    """A grant that is in effect becomes a fact in the event history (docs/policy-dogwood.md),
    stamped with the server clock and the DECIDING principal's level from the RBAC hierarchy.
    A grant that takes effect later is recorded when a Dogwood gate first presents it (that
    gate's own `approval` event: same approval id, so never twice)."""
    if approval.effective_at is not None and approval.effective_at > time.time():
        return
    from hollow.core.config import HistoryConfig
    from hollow.policy.history import HistoryRecorder

    rec = HistoryRecorder(
        stores.history, HistoryConfig(), harness="hollow", clock=lambda: time.time()
    )
    await rec.record_approval(approval, decided_by_roles=principal.roles, hierarchy=hierarchy)


async def _decide_skill_update(
    stores: Stores, approval: Approval, principal: Principal, *, granted: bool, note: str | None
) -> Approval:
    """A review of a held remote skill version (docs/wave4.md section 2). It belongs to a
    skill source, not to a session: there is NO outbox message and nothing is resumed. The
    decision marks the version approved (it becomes the baseline) or rejected (never offered
    again). The approval is decided first; if updating the version fails, the source
    reconciles from the approval's state on its next refresh."""
    decided = await stores.approvals.decide(
        approval.id, granted=granted, decided_by=principal.subject, note=note
    )
    await stores.notifications.resolve(approval_id=approval.id, at=time.time())
    source = approval.session_id.removeprefix(SKILL_UPDATE_SESSION_PREFIX)
    if approval.skill is None or approval.skill_digest is None:
        return decided
    try:
        await stores.skill_versions.set_state(
            source, approval.skill, approval.skill_digest,
            "approved" if granted else "rejected", decided_by=principal.subject,
        )  # fmt: skip
    except KeyError:
        log.warning("review %s names an unknown skill version; nothing to update", approval.id)
    return decided
