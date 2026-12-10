"""Sessions, per-session event logs, and turn orchestration.

State is in-memory behind the small `SessionStore` / `EventLog` protocols so phase 3 can
swap in persistence (Temporal). Subscribers read the log by index, so a slow SSE client
can never block or grow a queue behind the runner: it just reads later (or reconnects with
Last-Event-ID and replays).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from hollow.core import rbac
from hollow.core.runtime import HollowRuntime
from hollow.core.types import (
    Approval,
    ApprovalState,
    ApprovalStore,
    HollowEvent,
    Policy,
    Principal,
    RequestContext,
)

log = logging.getLogger(__name__)
EXCERPT = 200


class NotFound(Exception):
    pass


class Conflict(Exception):
    pass


class EventLog(Protocol):
    def append(self, type: str, request_id: str, data: dict[str, Any]) -> dict[str, Any]: ...

    def since(self, seq: int) -> list[dict[str, Any]]: ...

    async def wait_after(self, seq: int, timeout: float) -> None:  # noqa: ASYNC109
        """Return when an event with seq > `seq` exists, or after `timeout`."""
        ...


class InMemoryEventLog:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self._events: list[dict[str, Any]] = []
        self._waiters: set[asyncio.Event] = set()

    def append(self, type: str, request_id: str, data: dict[str, Any]) -> dict[str, Any]:
        env = {
            "type": type,
            "session_id": self.session_id,
            "request_id": request_id,
            "seq": len(self._events) + 1,
            "ts": time.time(),
            "data": data,
        }
        self._events.append(env)
        for w in self._waiters:
            w.set()
        return env

    def since(self, seq: int) -> list[dict[str, Any]]:
        return self._events[max(seq, 0) :]

    async def wait_after(self, seq: int, timeout: float) -> None:  # noqa: ASYNC109
        if len(self._events) > seq:
            return
        w = asyncio.Event()
        self._waiters.add(w)
        try:
            await asyncio.wait_for(w.wait(), timeout)
        except TimeoutError:
            pass
        finally:
            self._waiters.discard(w)


@dataclass
class Session:
    id: str
    title: str
    owner: Principal  # latest principal of the owner (roles refreshed on each owner call)
    created_at: float
    log: EventLog
    running: bool = False
    last_request_id: str = ""
    prompts: dict[str, str] = field(default_factory=dict)  # request_id -> prompt

    def public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "owner": self.owner.subject,
            "created_at": self.created_at,
        }


class SessionStore(Protocol):
    def add(self, s: Session) -> None: ...
    def get(self, session_id: str) -> Session | None: ...
    def list_owned(self, subject: str) -> list[Session]: ...


class InMemorySessionStore:
    def __init__(self) -> None:
        self._s: dict[str, Session] = {}

    def add(self, s: Session) -> None:
        self._s[s.id] = s

    def get(self, session_id: str) -> Session | None:
        return self._s.get(session_id)

    def list_owned(self, subject: str) -> list[Session]:
        return [s for s in self._s.values() if s.owner.subject == subject]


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
    }


class SessionManager:
    def __init__(
        self,
        runtime: HollowRuntime,
        approvals: ApprovalStore,
        *,
        auto_resume_on_grant: bool = True,
        store: SessionStore | None = None,
    ):
        self.runtime = runtime
        self.approvals = approvals
        self.auto_resume = auto_resume_on_grant
        self.store = store or InMemorySessionStore()
        self.hierarchy = runtime.config.rbac.hierarchy()
        self._tasks: set[asyncio.Task[None]] = set()
        self._approval_prompt: dict[str, str] = {}  # approval_id -> triggering prompt

    # -- sessions ------------------------------------------------------------------------

    def create(self, principal: Principal, title: str | None) -> Session:
        sid = uuid.uuid4().hex[:12]
        s = Session(sid, title or "New session", principal, time.time(), InMemoryEventLog(sid))
        self.store.add(s)
        return s

    def list_owned(self, principal: Principal) -> list[Session]:
        return sorted(self.store.list_owned(principal.subject), key=lambda s: -s.created_at)

    def get_owned(self, session_id: str, principal: Principal) -> Session:
        """404 (not 403) for other people's sessions, so ids don't leak."""
        s = self.store.get(session_id)
        if s is None or s.owner.subject != principal.subject:
            raise NotFound(session_id)
        s.owner = principal  # refresh roles
        return s

    # -- turns ---------------------------------------------------------------------------

    def start_turn(
        self,
        s: Session,
        prompt: str,
        policy: Policy | None = None,
        *,
        continuation: bool = False,
    ) -> str:
        if s.running:
            raise Conflict("a turn is already running in this session")
        rid = uuid.uuid4().hex[:8]
        s.running = True
        s.last_request_id = rid
        s.prompts[rid] = prompt
        ctx = RequestContext(
            s.id,
            rid,
            s.owner,
            prompt,
            policy or Policy(),
            approvals=self.approvals,
            rbac=self.hierarchy,
        )
        task = asyncio.create_task(self._run(s, ctx, continuation))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return rid

    async def _run(self, s: Session, ctx: RequestContext, continuation: bool) -> None:
        rid = ctx.request_id
        s.log.append(
            "user_prompt",
            rid,
            {
                "prompt": ctx.prompt,
                "principal": ctx.principal.subject,
                "continuation": continuation,
            },
        )
        try:
            async for e in self.runtime.run(ctx):
                self._record(s, e)
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log.exception("turn failed")
            s.log.append("error", rid, {"message": f"{type(ex).__name__}: {ex}"})
        finally:
            s.running = False

    def _record(self, s: Session, e: HollowEvent) -> None:
        data = dict(e.data)
        if e.type == "approval_requested" and data.get("approval_id"):
            self._approval_prompt[data["approval_id"]] = s.prompts.get(e.request_id, "")
        if e.type == "done":
            s.running = False  # before the event is visible, so a client can post right away
        s.log.append(e.type, e.request_id, data)

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- approvals -----------------------------------------------------------------------

    def _view(self, a: Approval, principal: Principal) -> dict[str, Any]:
        ok, why = rbac.can_approve(principal, a, self.hierarchy)
        if a.state is not ApprovalState.REQUESTED:
            ok, why = False, f"already {a.state.value}"
        s = self.store.get(a.session_id)
        prompt = self._approval_prompt.get(a.id, "")
        return {
            **approval_json(a),
            "session_title": s.title if s else None,
            "requested_by_name": s.owner.name if s else None,
            "prompt_excerpt": prompt[:EXCERPT] + ("…" if len(prompt) > EXCERPT else ""),
            "can_decide": ok,
            "why": why,
        }

    async def session_approvals(self, s: Session, principal: Principal) -> list[dict[str, Any]]:
        return [self._view(a, principal) for a in await self.approvals.list_for_session(s.id)]

    async def inbox(self, principal: Principal, state: str = "requested") -> list[dict[str, Any]]:
        if state == "requested":
            items: Sequence[Approval] = await self.approvals.list_pending()
        else:
            items = [
                a
                for s in self.store.list_owned(principal.subject)
                for a in await self.approvals.list_for_session(s.id)
                if state == "all" or a.state.value == state
            ]
        out = []
        for a in items:
            v = self._view(a, principal)
            if v["can_decide"] or a.requested_by == principal.subject:
                out.append(v)
        return out

    async def decide(
        self, principal: Principal, approval_id: str, granted: bool, note: str | None
    ) -> dict[str, Any]:
        """Raises NotFound, rbac.ApprovalForbidden, Conflict."""
        try:
            a = await rbac.decide(
                self.approvals,
                approval_id,
                principal,
                granted=granted,
                hierarchy=self.hierarchy,
                note=note,
            )
        except KeyError as e:
            raise NotFound(approval_id) from e
        except ValueError as e:
            raise Conflict(str(e)) from e
        s = self.store.get(a.session_id)
        if s is not None:
            s.log.append(
                "approval_decided",
                s.last_request_id,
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
            if granted and self.auto_resume and not s.running:
                who = principal.name or principal.subject
                self.start_turn(
                    s,
                    f"Approval for {a.skill} was granted by {who}; "
                    "continue the original request.",
                    continuation=True,
                )  # runs as the session owner, never the approver
        return self._view(a, principal)
