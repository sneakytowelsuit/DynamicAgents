"""Audit read API (RFC 9457 errors). Mounted from app.py with two lines:

    from hollow.server.audit import audit_router
    app.include_router(audit_router(lambda: get_cp().stores, me, hierarchy, base))

* GET /api/sessions/{id}/audit  the session owner only (404 for everyone else, like the rest of
  the session API, so ids don't leak). Query: since, limit.
* GET /api/audit                level `admin` or above. Query: session_id, requester, since, limit.
"""

from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from hollow.core import problems as P
from hollow.core.types import AuditRecord, Principal, RoleHierarchy
from hollow.host.problem_http import ProblemError
from hollow.store import Stores

ADMIN_LEVEL = "admin"
MAX_LIMIT = 1000


def audit_json(r: AuditRecord) -> dict[str, Any]:
    d = asdict(r)
    d["identity_mode"] = r.identity_mode.value if r.identity_mode else None
    d["approval_ids"] = list(r.approval_ids)
    d["approvers"] = list(r.approvers)
    return d


def audit_router(
    get_stores: Callable[[], Stores],
    principal: Callable[..., Awaitable[Principal] | Principal],
    hierarchy: RoleHierarchy,
    base_uri: str = P.DEFAULT_BASE_URI,
    *,
    admin_level: str = ADMIN_LEVEL,
) -> APIRouter:
    """`principal` is the app's authentication dependency (e.g. `me` in app.py)."""
    router = APIRouter(tags=["audit"])
    Me = Annotated[Principal, Depends(principal)]  # noqa: N806
    Limit = Annotated[int, Query(ge=1, le=MAX_LIMIT)]  # noqa: N806

    @router.get("/api/sessions/{session_id}/audit")
    async def session_audit(
        session_id: str, p: Me, since: float | None = None, limit: Limit = 100
    ) -> list[dict[str, Any]]:
        rec = await get_stores().sessions.get(session_id)
        if rec is None or rec.owner.subject != p.subject:
            raise ProblemError(P.not_found("session not found", base_uri=base_uri))
        rows = await get_stores().audit.query(session_id=session_id, since=since, limit=limit)
        return [audit_json(r) for r in rows]

    @router.get("/api/audit")
    async def all_audit(
        p: Me,
        session_id: str | None = None,
        requester: str | None = None,
        since: float | None = None,
        limit: Limit = 100,
    ) -> list[dict[str, Any]]:
        if not hierarchy.meets(p.roles, admin_level):
            raise ProblemError(
                P.forbidden(
                    f"The audit log needs level '{admin_level}' or above.",
                    base_uri=base_uri,
                    required={"roles": [], "min_level": admin_level},
                )
            )
        rows = await get_stores().audit.query(
            session_id=session_id, requester=requester, since=since, limit=limit
        )
        return [audit_json(r) for r in rows]

    return router
