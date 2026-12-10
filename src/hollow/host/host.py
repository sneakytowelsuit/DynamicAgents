"""AgentHost: the harness-agnostic agent runtime.

One entry, `invoke(InvokeRequest)`, same shape whether called in-process or via
`hollow.host.http`. Per turn: ownership check, SessionLease (busy -> `Busy`), request-id
idempotency, event persistence, and cold rehydration from the stores:

* ledger: rebuilt from the session's stored `skill_loaded` events, but a skill is re-unlocked only
  after its LOAD gates pass again (`HollowRuntime.rehydrate`); every gate is evaluated afresh;
* workspace skills: re-materialized by the runtime on every turn;
* model conversation: the adapter resumes the harness transcript from `TranscriptStore` using
  the id in `SessionRecord.harness` (passed in `ctx.extra["harness"]`).

`ctx.extra` keys set by the host: `user_token` (str | None; identity-mode enforcement arrives
with the MCP gateway), `user_present`, `continuation`, `harness`, `context_notes`,
`loaded_skills` (cold only).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Any

from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine
from hollow.core.runtime import HollowRuntime
from hollow.core.types import (
    Approval,
    ApprovalState,
    HarnessAdapter,
    HollowEvent,
    InvokeKind,
    InvokeRequest,
    Policy,
    RequestContext,
    Router,
    SessionRecord,
    SkillSource,
)
from hollow.host.errors import BadRequest, Busy, NotOwner, SessionNotFound
from hollow.host.stores import Stores
from hollow.sources import LocalSkillSource

log = logging.getLogger(__name__)

NOT_PRESENT_NOTE = (
    "The user is not present in this turn: it was started by an approval decision, not by the "
    "user. Do not ask them questions; do what the approval unlocks, and leave anything that "
    "must run as the user for when they return."
)


@dataclass
class _Turn:
    req: InvokeRequest
    record: SessionRecord
    prompt: str
    continuation: bool
    rejected: Approval | None = None
    holder: str = ""  # lease holder id: unique per turn, so a second turn is `Busy`


class AgentHost:
    def __init__(
        self,
        config: HollowConfig,
        stores: Stores,
        engine: GateEngine,
        router: Router | None,
        adapter: HarnessAdapter,
        *,
        sources: SkillSource | Sequence[SkillSource] | None = None,
        lease_ttl_s: float = 120.0,
        holder: str | None = None,
    ):
        self.config = config
        self.stores = stores
        self.adapter = adapter
        self.lease_ttl_s = lease_ttl_s
        self.holder = holder or f"host-{uuid.uuid4().hex[:8]}"
        if sources is None:
            sources = [LocalSkillSource(s.path) for s in config.skills if s.type == "local"]
        factory = getattr(adapter, "factory", None) or (lambda plan: adapter)
        self.runtime = HollowRuntime(config, sources, engine, router, factory)
        self.hierarchy = config.rbac.hierarchy()
        self._tasks: set[asyncio.Task[None]] = set()
        bind = getattr(adapter, "bind_stores", None)
        if bind is not None:
            bind(stores)

    # -- public ------------------------------------------------------------------------

    async def invoke(self, req: InvokeRequest) -> None:
        """Run the turn to completion (events go to the EventLog). Raises Busy / NotOwner /
        SessionNotFound / BadRequest before doing any work."""
        turn = await self._prepare(req)
        if turn is not None:
            async for _ in self._execute(turn):
                pass

    async def invoke_stream(self, req: InvokeRequest) -> AsyncIterator[HollowEvent]:
        """Like `invoke`, but yields each event as it is persisted (for the REPL)."""
        turn = await self._prepare(req)
        if turn is not None:
            async for e in self._execute(turn):
                yield e

    async def submit(self, req: InvokeRequest) -> None:
        """Accept the request (all checks and the lease happen now, so Busy surfaces to the
        caller), then run the turn in the background."""
        turn = await self._prepare(req)
        if turn is None:
            return

        async def drain() -> None:
            async for _ in self._execute(turn):
                pass

        task = asyncio.create_task(drain())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @property
    def busy(self) -> bool:
        return bool(self._tasks)

    async def health(self, *, probe: bool = False) -> dict[str, Any]:
        """Detailed runtime health: `status` is `ok` or `degraded` (never an error: a degraded
        router still serves requests through its fallbacks)."""
        router = self.runtime.router
        fn = getattr(router, "health", None)
        if router is None:
            comp: dict[str, Any] = {"status": "disabled", "reason": "no router configured"}
        elif fn is None:
            comp = {"status": "ok", "router": getattr(router, "name", "?")}
        else:
            try:
                comp = await fn(probe=probe)
            except Exception as e:  # health must not raise
                comp = {"status": "degraded", "reason": f"{type(e).__name__}: {e}"}
        status = "degraded" if comp.get("status") == "degraded" else "ok"
        return {"status": status, "busy": self.busy, "components": {"router": comp}}

    async def start_router_checks(self) -> None:
        """Start-up key/binary checks and the configured probes (logs ERROR on misconfig)."""
        fn = getattr(self.runtime.router, "startup", None)
        if fn is not None:
            try:
                await fn()
            except Exception:
                log.exception("router start-up checks failed")

    async def aclose(self) -> None:
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        close = getattr(self.adapter, "aclose", None)
        if close is not None:
            await close()

    # -- accept ------------------------------------------------------------------------

    async def _prepare(self, req: InvokeRequest) -> _Turn | None:
        st = self.stores
        sid = req.session_id
        record = await st.sessions.get(sid)
        if record is None:
            if req.kind is not InvokeKind.MESSAGE:
                raise SessionNotFound(sid)
            if not (req.prompt or "").strip():
                raise BadRequest("a message needs a prompt")
            record = await st.sessions.create(
                SessionRecord(
                    id=sid,
                    owner=req.principal,
                    title=(req.prompt or "")[:60] or "New session",
                    created_at=time.time(),
                    policy=req.policy or Policy(),
                )
            )
        if record.owner.subject != req.principal.subject:
            raise NotOwner(f"{req.principal.subject} does not own session {sid}")

        holder = f"{self.holder}:{uuid.uuid4().hex[:8]}"
        if not await st.leases.acquire(sid, holder, self.lease_ttl_s):
            raise Busy(f"a turn is already running in session {sid}")
        try:
            turn = await self._build_turn(req, record)
            turn.holder = holder
            if not await st.sessions.claim_request(sid, req.request_id):
                await st.leases.release(sid, holder)  # duplicate delivery: no-op
                return None
            return turn
        except BaseException:
            await st.leases.release(sid, holder)
            raise

    async def _build_turn(self, req: InvokeRequest, record: SessionRecord) -> _Turn:
        if req.kind is InvokeKind.MESSAGE:
            if not (req.prompt or "").strip():
                raise BadRequest("a message needs a prompt")
            return _Turn(req, record, req.prompt or "", False)
        if req.kind is InvokeKind.RESUME:
            return _Turn(req, record, req.prompt or "Continue the original request.", True)
        # APPROVAL_DECIDED
        if not req.approval_id:
            raise BadRequest("approval_decided needs approval_id")
        a = await self.stores.approvals.get(req.approval_id)
        if a is None or a.session_id != record.id:
            raise BadRequest(f"approval {req.approval_id!r} does not belong to this session")
        who = a.decided_by or "an approver"
        if a.state is ApprovalState.GRANTED:
            prompt = req.prompt or (
                f"Approval for {a.skill} was granted by {who}; continue the original request."
            )
            return _Turn(req, record, prompt, True)
        note = f" ({a.note})" if a.note else ""
        prompt = req.prompt or f"Approval for {a.skill} was {a.state.value} by {who}{note}."
        return _Turn(req, record, prompt, True, rejected=a)

    # -- run ---------------------------------------------------------------------------

    async def _execute(self, turn: _Turn) -> AsyncIterator[HollowEvent]:
        req, sid = turn.req, turn.req.session_id
        done_seen = False
        released = False
        hb = asyncio.create_task(self._heartbeat(sid, turn.holder))

        async def release() -> None:
            nonlocal released
            if not released:
                released = True
                await asyncio.shield(self.stores.leases.release(sid, turn.holder))

        async def emit(type_: Any, **data: Any) -> HollowEvent:
            if type_ == "done":
                await release()  # idle before `done` is visible: a client may post right away
            e = HollowEvent(type_, sid, req.request_id, data)
            await self.stores.events.append(e)
            return e

        try:
            yield await emit(
                "user_prompt",
                prompt=turn.prompt,
                principal=req.principal.subject,
                continuation=turn.continuation,
            )
            if turn.rejected is not None:
                # A rejection leaves nothing for the model to do: say so, don't spend a call.
                a = turn.rejected
                note = f": {a.note}" if a.note else ""
                yield await emit(
                    "text",
                    text=(
                        f"The approval for '{a.skill}' was {a.state.value} by "
                        f"{a.decided_by or 'an approver'}{note}. That skill stays unavailable "
                        "in this session; send a new message if you want to proceed another way."
                    ),
                    system=True,
                )
                done_seen = True
                yield await emit("done", halted=False, model_run=False, approval=a.state.value)
                return
            ctx = await self._context(turn)
            async for e in self.runtime.run(ctx):
                if e.type == "done":
                    done_seen = True
                    await release()
                await self.stores.events.append(e)
                yield e
        except asyncio.CancelledError:
            raise
        except Exception as ex:
            log.exception("turn failed")
            yield await emit("error", message=f"{type(ex).__name__}: {ex}")
        finally:
            hb.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb
            if not done_seen:
                with contextlib.suppress(Exception):
                    await emit("done", error=True)
            await release()

    async def _context(self, turn: _Turn) -> RequestContext:
        req, record = turn.req, turn.record
        extra: dict[str, Any] = {
            "user_token": req.user_token,
            "user_present": req.user_token is not None or req.kind is InvokeKind.MESSAGE,
            "continuation": turn.continuation,
            "harness": dict(record.harness),
        }
        notes: list[str] = []
        if req.kind is not InvokeKind.MESSAGE and req.user_token is None:
            notes.append(NOT_PRESENT_NOTE)
        extra["context_notes"] = notes
        warm = getattr(self.adapter, "has_session", None)
        if warm is None or not warm(record.id):
            stored = await self.stores.events.since(record.id, 0)
            names = [s.event.data.get("skill") for s in stored if s.event.type == "skill_loaded"]
            extra["loaded_skills"] = list(dict.fromkeys(n for n in names if n))
        return RequestContext(
            record.id,
            req.request_id,
            req.principal,
            turn.prompt,
            req.policy or record.policy,
            approvals=self.stores.approvals,
            rbac=self.hierarchy,
            extra=extra,
        )

    async def _heartbeat(self, sid: str, holder: str) -> None:
        """Renew the lease while the turn runs (same-holder acquire extends it)."""
        while True:
            await asyncio.sleep(self.lease_ttl_s / 3)
            try:
                if not await self.stores.leases.acquire(sid, holder, self.lease_ttl_s):
                    log.warning("lost the lease for session %s", sid)
            except Exception:
                log.exception("lease heartbeat failed")
