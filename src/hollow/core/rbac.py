"""RBAC helpers: gate predicates over roles/levels, and authorized approval decisions.

Roles are about *gates*, not global standing: a gate may require a role or a job level to
pass (`require_role`, `require_level`), and an ASK gate declares who may approve it
(`ApproverPolicy`). Anyone can be a requester; whether they can also approve their own request
is the gate's `allow_self`.
"""

from __future__ import annotations

from hollow.core.types import (
    Approval,
    ApprovalStore,
    ApproverPolicy,
    GateContext,
    GatePredicate,
    GateResult,
    Principal,
    RoleHierarchy,
)

ROLE_PREFIX = "role:"


def recipients_of(principal: Principal, hierarchy: RoleHierarchy) -> frozenset[str]:
    """Every notification recipient address this principal answers to: their own subject, and
    `role:<r>` for each role they hold after level expansion (so `role:manager` also reaches
    directors and admins)."""
    return frozenset({principal.subject}) | {
        ROLE_PREFIX + r for r in hierarchy.expand(principal.roles)
    }


def policy_recipients(policy: ApproverPolicy) -> list[str]:
    """The role addresses that reach exactly the principals `policy` lets decide (ignoring
    `allow_self`): one per role, plus `role:<min_level>`, which level expansion extends to every
    higher level. Sorted, without duplicates."""
    names = set(policy.roles)
    if policy.min_level:
        names.add(policy.min_level)
    return [ROLE_PREFIX + n for n in sorted(names)]


class ApprovalForbidden(PermissionError):
    """The principal may not decide this approval. `str(e)` is a user-presentable reason."""


def _what(ctx: GateContext) -> str:
    return f"use {ctx.skill.name}" if ctx.skill else "do this"


def require_role(*roles: str, message: str | None = None) -> GatePredicate:
    """Pass if the requester holds ANY of `roles` (after level expansion). A failure is a
    plain denial (never approvable); `required` in the problem says what would have passed."""
    wanted = frozenset(roles)

    def predicate(ctx: GateContext) -> GateResult:
        p = ctx.request.principal
        who = p.name or p.subject
        held = ctx.request.rbac.expand(p.roles)
        if held & wanted:
            return GateResult.allow()
        has = ", ".join(sorted(held)) or "no roles"
        need = (
            f"the role '{sorted(wanted)[0]}'"
            if len(wanted) == 1
            else "one of the roles " + ", ".join(f"'{r}'" for r in sorted(wanted))
        )
        return GateResult.deny(
            message or f"Only users with {need} can {_what(ctx)}; {who} has: {has}.",
            extensions={"required": {"roles": sorted(wanted), "min_level": None}},
        )

    return predicate


def require_level(level: str, message: str | None = None) -> GatePredicate:
    """Pass if the requester's job level is at least `level`."""

    def predicate(ctx: GateContext) -> GateResult:
        p, h = ctx.request.principal, ctx.request.rbac
        who = p.name or p.subject
        if h.meets(p.roles, level):
            return GateResult.allow()
        return GateResult.deny(
            message
            or f"Only users at level '{level}' or above can {_what(ctx)}; "
            f"{who} is '{h.level_of(p.roles) or 'none'}'.",
            extensions={"required": {"roles": [], "min_level": level}},
        )

    return predicate


def can_approve(
    principal: Principal, approval: Approval, hierarchy: RoleHierarchy
) -> tuple[bool, str]:
    """(allowed, reason). Pure; no I/O. The reason explains a refusal to the would-be approver."""
    pol: ApproverPolicy = approval.approvers
    if principal.subject == approval.requested_by and not pol.allow_self:
        return False, "you requested this approval and this gate does not allow self-approval"
    held = hierarchy.expand(principal.roles)
    if pol.roles and held & pol.roles:
        return True, "role"
    if pol.min_level and hierarchy.meets(held, pol.min_level):
        return True, "level"
    need = []
    if pol.roles:
        need.append(f"one of the roles {sorted(pol.roles)}")
    if pol.min_level:
        need.append(f"level '{pol.min_level}' or above")
    return False, "approving this needs " + (" or ".join(need) or "an approver policy (none set)")


async def decide(
    store: ApprovalStore,
    approval_id: str,
    principal: Principal,
    *,
    granted: bool,
    hierarchy: RoleHierarchy,
    note: str | None = None,
) -> Approval:
    """Authorized decision. Raises KeyError (unknown id), ApprovalForbidden, or ValueError
    (already decided)."""
    approval = await store.get(approval_id)
    if approval is None:
        raise KeyError(f"unknown approval {approval_id!r}")
    ok, why = can_approve(principal, approval, hierarchy)
    if not ok:
        raise ApprovalForbidden(why)
    return await store.decide(approval_id, granted=granted, decided_by=principal.subject, note=note)
