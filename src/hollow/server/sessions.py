"""Control plane: sessions, turns, approvals over the stores (SessionStore, EventLog,
ApprovalStore, Outbox) and a RuntimeClient. It never runs a turn itself.

* messages -> `InvokeRequest(MESSAGE, user_token=<caller's bearer>)` via the RuntimeClient;
* approval decisions -> decide + `resume` outbox message (atomically when the stores can), then
  `OutboxWorker` delivers `InvokeRequest(APPROVAL_DECIDED, principal=session owner,
  user_token=None)` with backoff;
* `sweep_expired` marks lapsed approvals EXPIRED and tells the session's stream.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
import uuid
from collections.abc import Mapping
from typing import Any

from hollow.core import rbac
from hollow.core.types import (
    Approval,
    ApprovalState,
    HollowEvent,
    InvokeKind,
    InvokeRequest,
    Policy,
    Principal,
    RuntimeClient,
    SessionRecord,
    StoredEvent,
)
from hollow.host.errors import Busy
from hollow.host.stores import RESUME_TOPIC, Stores, decide_and_enqueue

log = logging.getLogger(__name__)
EXCERPT = 200
SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class SessionBusy(Conflict):
    """A turn is already running in the session (retryable)."""


class InvalidId(ValueError):
    pass


def envelope(s: StoredEvent) -> dict[str, Any]:
    e = s.event
    return {
        "type": e.type,
        "session_id": e.session_id,
        "request_id": e.request_id,
        "seq": s.seq,
        "ts": s.ts,
        "data": dict(e.data),
    }


def approval_json(a: Approval) -> dict[str, Any]:
    return {
        "id": a.id,
        "session_id": a.session_id,
        "skill": a.skill,
        "gate": a.gate,
        "reason": a.reason,
        "requested_by": a.requested_by,
        "approvers": {
            "roles": sorted(a.approvers.roles),
            "min_level": a.approvers.min_level,
            "allow_self": a.approvers.allow_self,
        },
        "state": a.state.value,
        "decided_by": a.decided_by,
        "note": a.note,
        "expires_at": a.expires_at,
    }


def public(r: SessionRecord) -> dict[str, Any]:
    return {"id": r.id, "title": r.title, "owner": r.owner.subject, "created_at": r.created_at}


def is_running(events: list[StoredEvent]) -> bool:
    """A turn is running while the latest user_prompt has no `done` after it."""
    for s in reversed(events):
        if s.event.type == "done":
            return False
        if s.event.type == "user_prompt":
            return True
    return False


class ControlPlane:
    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        hierarchy: rbac.RoleHierarchy,
        *,
        auto_resume_on_grant: bool = True,
    ):
        self.stores = stores
        self.client = client
        self.hierarchy = hierarchy
        self.auto_resume = auto_resume_on_grant

    # -- sessions ------------------------------------------------------------------------

    async def create(
        self, principal: Principal, title: str | None, session_id: str | None = None
    ) -> SessionRecord:
        if session_id is not None and not SESSION_ID.fullmatch(session_id):
            raise InvalidId("session id must match [A-Za-z0-9][A-Za-z0-9._-]{0,127}")
        sid = session_id or uuid.uuid4().hex[:12]
        rec = await self.stores.sessions.create(
            SessionRecord(sid, principal, title or "New session", time.time())
        )
        if rec.owner.subject != principal.subject:
            raise Conflict(f"session {sid} already exists")
        return rec

    async def list_owned(self, principal: Principal) -> list[SessionRecord]:
        recs = await self.stores.sessions.list_for_owner(principal.subject)
        return sorted(recs, key=lambda r: -r.created_at)

    async def get_owned(self, session_id: str, principal: Principal) -> SessionRecord:
        """404 (not 403) for other people's sessions, so ids don't leak."""
        r = await self.stores.sessions.get(session_id)
        if r is None or r.owner.subject != principal.subject:
            raise NotFound(session_id)
        return r

    async def history(self, session_id: str) -> tuple[list[dict[str, Any]], bool]:
        evs = list(await self.stores.events.since(session_id, 0))
        return [envelope(s) for s in evs], is_running(evs)

    # -- turns ---------------------------------------------------------------------------

    async def start_turn(
        self,
        record: SessionRecord,
        principal: Principal,
        prompt: str,
        policy: Policy | None,
        user_token: str | None,
    ) -> str:
        rid = uuid.uuid4().hex[:8]
        req = InvokeRequest(
            InvokeKind.MESSAGE,
            record.id,
            rid,
            principal,
            prompt=prompt,
            policy=policy,
            user_token=user_token,
        )
        try:
            await self.client.invoke(req)
        except Busy as e:
            raise SessionBusy("a turn is already running in this session") from e
        return rid

    # -- approvals -----------------------------------------------------------------------

    async def _excerpt(self, a: Approval) -> str:
        """The prompt of the turn that raised the approval, found from the event log."""
        evs = await self.stores.events.since(a.session_id, 0)
        rid = next(
            (
                s.event.request_id
                for s in evs
                if s.event.type == "approval_requested" and s.event.data.get("approval_id") == a.id
            ),
            None,
        )
        prompt = next(
            (
                str(s.event.data.get("prompt", ""))
                for s in evs
                if s.event.type == "user_prompt" and s.event.request_id == rid
            ),
            "",
        )
        return prompt[:EXCERPT] + ("…" if len(prompt) > EXCERPT else "")

    async def _view(self, a: Approval, principal: Principal) -> dict[str, Any]:
        ok, why = rbac.can_approve(principal, a, self.hierarchy)
        if a.state is not ApprovalState.REQUESTED:
            ok, why = False, f"already {a.state.value}"
        s = await self.stores.sessions.get(a.session_id)
        return {
            **approval_json(a),
            "session_title": s.title if s else None,
            "requested_by_name": s.owner.name if s else None,
            "prompt_excerpt": await self._excerpt(a),
            "can_decide": ok,
            "why": why,
        }

    async def session_approvals(self, record: SessionRecord, principal: Principal):
        items = await self.stores.approvals.list_for_session(record.id)
        return [await self._view(a, principal) for a in items]

    async def inbox(self, principal: Principal, state: str = "requested") -> list[dict[str, Any]]:
        if state == "requested":
            items: list[Approval] = list(await self.stores.approvals.list_pending())
        else:
            items = [
                a
                for r in await self.stores.sessions.list_for_owner(principal.subject)
                for a in await self.stores.approvals.list_for_session(r.id)
                if state == "all" or a.state.value == state
            ]
        out = []
        for a in items:
            v = await self._view(a, principal)
            if v["can_decide"] or a.requested_by == principal.subject:
                out.append(v)
        return out

    async def decide(
        self, principal: Principal, approval_id: str, granted: bool, note: str | None
    ) -> dict[str, Any]:
        """Raises NotFound, rbac.ApprovalForbidden, Conflict."""
        try:
            a = await decide_and_enqueue(
                self.stores,
                approval_id,
                principal,
                granted=granted,
                hierarchy=self.hierarchy,
                note=note,
                enqueue=self.auto_resume,
            )
        except KeyError as e:
            raise NotFound(approval_id) from e
        except ValueError as e:
            raise Conflict(str(e)) from e
        await self._emit(
            a.session_id,
            "approval_decided",
            {
                "approval_id": a.id,
                "skill": a.skill,
                "gate": a.gate,
                "granted": granted,
                "state": a.state.value,
                "decided_by": principal.subject,
                "decided_by_name": principal.name,
                "note": note,
            },
        )
        return await self._view(a, principal)

    async def _emit(self, session_id: str, type_: Any, data: dict[str, Any]) -> None:
        evs = await self.stores.events.since(session_id, 0)
        rid = next((s.event.request_id for s in reversed(evs) if s.event.request_id), "")
        await self.stores.events.append(HollowEvent(type_, session_id, rid, data))

    async def sweep_expired(self) -> list[Approval]:
        expired = list(await self.stores.approvals.expire_due(time.time()))
        for a in expired:
            await self._emit(
                a.session_id,
                "approval_decided",
                {
                    "approval_id": a.id,
                    "skill": a.skill,
                    "gate": a.gate,
                    "granted": False,
                    "state": "expired",
                },
            )
        return expired


class OutboxWorker:
    """Delivers `resume` outbox messages to the runtime as APPROVAL_DECIDED invocations run as
    the session owner with no user token. Failures (Busy, runtime down) retry with backoff;
    redelivery is idempotent because the request id derives from the approval id."""

    def __init__(
        self,
        stores: Stores,
        client: RuntimeClient,
        *,
        poll_s: float = 1.0,
        max_backoff_s: float = 300.0,
    ):
        self.stores = stores
        self.client = client
        self.poll_s = poll_s
        self.max_backoff_s = max_backoff_s
        self._stop = asyncio.Event()

    async def run_once(self) -> int:
        msgs = await self.stores.outbox.claim(RESUME_TOPIC, 10, 60.0)
        for m in msgs:
            try:
                sid = m.key
                rec = await self.stores.sessions.get(sid)
                if rec is None:
                    log.warning("dropping resume for unknown session %s", sid)
                    await self.stores.outbox.complete(m.id)
                    continue
                aid = str(m.payload["approval_id"])
                await self.client.invoke(
                    InvokeRequest(
                        InvokeKind.APPROVAL_DECIDED,
                        sid,
                        f"approval:{aid}",
                        rec.owner,
                        prompt=await self._continuation_prompt(aid, m.payload),
                        approval_id=aid,
                        user_token=None,
                    )
                )
                await self.stores.outbox.complete(m.id)
            except Exception as e:
                delay = min(2.0 ** max(m.attempts - 1, 0), self.max_backoff_s)
                if not isinstance(e, Busy):
                    log.warning("resume delivery failed (%s): %s", m.id, e)
                await self.stores.outbox.retry_later(m.id, f"{type(e).__name__}: {e}", delay)
        return len(msgs)

    async def _continuation_prompt(self, aid: str, payload: Mapping[str, Any]) -> str | None:
        """Name the approver (not their IdP subject id) in the continuation turn. None lets the
        runtime fall back to its own wording."""
        name = payload.get("decided_by_name")
        a = await self.stores.approvals.get(aid)
        if not name or a is None:
            return None
        if a.state is ApprovalState.GRANTED:
            return f"Approval for {a.skill} was granted by {name}; continue the original request."
        note = f" ({a.note})" if a.note else ""
        return f"Approval for {a.skill} was {a.state.value} by {name}{note}."

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                n = await self.run_once()
            except Exception:
                log.exception("outbox worker iteration failed")
                n = 0
            if n == 0:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self.poll_s)

    def stop(self) -> None:
        self._stop.set()
