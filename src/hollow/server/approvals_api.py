"""Approvals v2 endpoints (docs/approvals-v2.md): re-request, summary review, scheduling,
snooze/extend, notifications and standing approvals.

Mounted by `install_approvals_v2(app, get_cp=..., me=..., base=...)` from server/app.py. Visibility
rule for every endpoint: a caller who may not see an approval gets 404; one who sees it but is not
allowed the action gets 403.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from hollow.core import problems as P
from hollow.core.rbac import ApprovalForbidden
from hollow.core.types import Principal
from hollow.host.problem_http import ProblemError
from hollow.server.sessions import (
    Conflict,
    ControlPlane,
    Invalid,
    NotFound,
    RerequestLimited,
)


class RerequestBody(BaseModel):
    justification: str | None = None


class SummaryBody(BaseModel):
    summary: str | None = None
    share: bool


class ReminderBody(BaseModel):
    remind_at: float | str


class ExtendBody(BaseModel):
    deadline: float | str


class ReadBody(BaseModel):
    ids: list[str] | None = None  # None / omitted = all of the caller's


KEEPALIVE_S = 15.0


class StandingBody(BaseModel):
    requester: str = Field(min_length=1)  # username, name, email or subject
    gate: str = Field(min_length=1)
    skill: str | None = None
    duration_s: float | None = None
    ends_at: float | str | None = None
    note: str | None = None


def problem_for(e: Exception, base: str, **ext: Any) -> ProblemError:
    """Map control-plane exceptions to RFC 9457 problems."""
    if isinstance(e, NotFound):
        return ProblemError(P.not_found("not found", base_uri=base))
    if isinstance(e, ApprovalForbidden):
        return ProblemError(P.forbidden(str(e), base_uri=base, **ext))
    if isinstance(e, Invalid):
        err = [{"loc": f"body.{e.field}", "msg": str(e), "type": "value_error"}]
        return ProblemError(P.validation(str(e), err, base_uri=base))
    if isinstance(e, RerequestLimited):
        extn: dict[str, Any] = {"retryable": e.retry_after_s is not None, **ext}
        headers = {}
        if e.retry_after_s is not None:
            extn["retry_after_s"] = e.retry_after_s
            headers["Retry-After"] = str(e.retry_after_s)
        return ProblemError(
            P.make(base, P.PROBLEM_REREQUEST_LIMITED, detail=str(e), extensions=extn), headers
        )
    if isinstance(e, Conflict):
        return ProblemError(P.conflict(str(e), base_uri=base, **ext))
    raise e


def install_approvals_v2(
    app: FastAPI,
    *,
    get_cp: Callable[[], ControlPlane],
    me: Callable[..., Awaitable[Principal]],
    base: str,
) -> None:
    Me = Annotated[Principal, Depends(me)]  # noqa: N806

    async def run(coro: Awaitable[Any], **ext: Any) -> Any:
        try:
            return await coro
        except (NotFound, ApprovalForbidden, Invalid, Conflict) as e:
            raise problem_for(e, base, **ext) from None

    @app.post("/api/approvals/{approval_id}/rerequest")
    async def rerequest(approval_id: str, p: Me, body: RerequestBody | None = None) -> Any:
        """Requester only. New approval (supersedes this one) after a rejection or expiry."""
        cp = get_cp()
        return await run(
            cp.rerequest(p, approval_id, body.justification if body else None),
            approval_id=approval_id,
        )

    @app.patch("/api/approvals/{approval_id}/summary")
    async def patch_summary(approval_id: str, body: SummaryBody, p: Me) -> Any:
        """Requester only, while REQUESTED: edit the summary approvers see and/or send it."""
        return await run(get_cp().update_summary(p, approval_id, body.summary, body.share))

    @app.post("/api/approvals/{approval_id}/reminder")
    async def reminder(approval_id: str, body: ReminderBody, p: Me) -> Any:
        """Eligible approvers only: snooze ("decide later") with a personal reminder."""
        return await run(
            get_cp().set_reminder(p, approval_id, body.remind_at), approval_id=approval_id
        )

    @app.post("/api/approvals/{approval_id}/extend")
    async def extend(approval_id: str, body: ExtendBody, p: Me) -> Any:
        """Eligible approvers only: move the decision deadline later."""
        return await run(
            get_cp().extend_deadline(p, approval_id, body.deadline), approval_id=approval_id
        )

    @app.get("/api/notifications")
    async def notifications(p: Me, unread: bool = False) -> list[dict[str, Any]]:
        """The caller's own notifications (resolved ones hidden). Never anyone else's."""
        return await get_cp().notifications(p, unread_only=unread)

    @app.post("/api/notifications/read")
    async def read_notifications(p: Me, body: ReadBody | None = None) -> dict[str, int]:
        """Mark some (`ids`) or all of the caller's notifications read. Never deletes."""
        return {"read": await get_cp().mark_notifications_read(p, body.ids if body else None)}

    @app.delete("/api/notifications")
    async def clear_notifications(p: Me) -> dict[str, int]:
        """Kept for older clients: same as marking everything read."""
        return {"cleared": await get_cp().clear_notifications(p)}

    @app.get("/api/notifications/stream")
    async def notifications_stream(
        request: Request, p: Me, last_event_id: str | None = Header(default=None)
    ) -> StreamingResponse:
        """SSE of the caller's notifications: first the unread backlog (only the ones after
        `Last-Event-ID`, a notification id, when that is given), then live pushes. The
        subscription is opened BEFORE the backlog is read, so nothing falls in the gap;
        clients de-duplicate by id. A resolution is pushed as the same event with
        `resolved_at` set and no `id:` line; clients remove it."""
        cp = get_cp()
        sub = cp.stores.notifications.subscribe(cp.recipients(p))
        await sub.start()
        backlog = list(
            await cp.stores.notifications.list(p.subject, cp.recipients(p), include_resolved=True)
        )
        if last_event_id:
            ids = [n.id for n in backlog]
            if last_event_id in ids:
                backlog = backlog[ids.index(last_event_id) + 1 :]
        backlog = [n for n in backlog if n.read_at is None and n.resolved_at is None]

        async def frame(n: Any) -> str:
            data = json.dumps(await cp.notification_json(n), default=str)
            if n.resolved_at is not None:  # a resolution: no `id:`, so Last-Event-ID is kept
                return f"event: notification\ndata: {data}\n\n"
            return f"id: {n.id}\nevent: notification\ndata: {data}\n\n"

        async def stream() -> AsyncIterator[str]:
            seen: set[str] = set()
            nxt: asyncio.Future[Any] | None = None
            yield ": connected\n\n"
            try:
                for n in backlog:
                    seen.add(n.id)
                    yield await frame(n)
                while True:
                    if nxt is None:
                        nxt = asyncio.ensure_future(anext(sub))
                    done, _ = await asyncio.wait({nxt}, timeout=KEEPALIVE_S)
                    if not done:
                        if await request.is_disconnected():
                            return
                        yield ": keep-alive\n\n"
                        continue
                    try:
                        n = nxt.result()
                    except StopAsyncIteration:
                        return
                    finally:
                        nxt = None
                    if n.resolved_at is not None:
                        yield await frame(n)  # clients drop it; send even if seen
                    elif n.id not in seen:
                        seen.add(n.id)
                        yield await frame(n)
            finally:
                if nxt is not None:
                    nxt.cancel()
                    with contextlib.suppress(BaseException):
                        await nxt
                with contextlib.suppress(Exception):
                    await sub.aclose()

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/standing-approvals", status_code=201)
    async def create_standing(body: StandingBody, p: Me) -> Any:
        """Creator must satisfy the gate's approver policy (allow_self applies)."""
        return await run(
            get_cp().create_standing(
                p,
                requester=body.requester,
                gate=body.gate,
                skill=body.skill,
                duration_s=body.duration_s,
                ends_at=body.ends_at,
                note=body.note,
            )
        )

    @app.get("/api/standing-approvals")
    async def list_standing(
        p: Me, scope: str = "mine", include_inactive: bool = False
    ) -> list[dict[str, Any]]:
        """scope: mine (created by me) | covering (about me) | all (admins)."""
        if scope not in ("mine", "covering", "all"):
            raise problem_for(Invalid("scope must be mine, covering or all", "scope"), base)
        return await run(get_cp().list_standing(p, scope, include_inactive))  # type: ignore[no-any-return]

    @app.delete("/api/standing-approvals/{standing_id}")
    async def revoke_standing(standing_id: str, p: Me) -> Any:
        """Creator or admin."""
        return await run(get_cp().revoke_standing(p, standing_id))
