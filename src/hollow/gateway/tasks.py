"""MCP tasks for pending approvals (SEP-2663 tasks extension + SEP-2848 out-of-band approval).

A gated call (or a pending `load_skill`) from a client that declared the tasks extension does not
get a refusal: it gets a task. The task row is durable BEFORE the response is sent and IS the call
binding (tool, full arguments, session, owner, the approvals it waits on). Nothing here is a
grant. When every linked approval is granted the call is re-evaluated against current policy
(gates, ledger), the execution is claimed exactly once (compare-and-set on the task row), the
single-use approval is consumed against the stored arguments, and only then does the tool run;
the task completes with the real tool result.

Outcomes follow SEP-2848's table: a rejection or an expiry before the claim completes the task
with an `isError` result, `denied-not-executed` and a terminal envelope (`unavailable` for a
decision, `undisclosed` otherwise); `failed` is only for errors before the claim; after the claim
every outcome is `completed` with a disposition. Approver identities and comments never reach the
client.

Any gateway instance can drive a task (state lives in the store): `tasks/get` advances it, the
host calls `on_decided` when an approval is decided, and `sweep` covers expiries and claims whose
runner died.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import mcp_types as types
from mcp.shared.exceptions import MCPError

from hollow.core.types import ApprovalState, McpTask, TaskStore
from hollow.gateway import denials
from hollow.gateway.calls import Call
from hollow.gateway.session import SessionRefused
from hollow.gateway.tokens import Capability

if TYPE_CHECKING:
    from hollow.gateway.app import Gateway

log = logging.getLogger(__name__)

NOT_APPROVED = "The request was not approved. The tool did not run, and nothing took effect."
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

_BODY = {
    denials.EXECUTED: "Approved and executed: the tool ran and returned the result below.",
    denials.EXEC_ERROR: (
        "Approved and executed: the tool ran and returned an error; its effect may be partial. "
        "Do not repeat the call automatically unless repeating it is known to be safe."
    ),
    denials.UNKNOWN: (
        "Approved: the invocation started but its outcome is unknown, so its effect is "
        "unknown. Do not repeat the call automatically unless repeating it is known to be safe."
    ),
    denials.NOT_EXECUTED: "Approved, but the tool did not run, and nothing took effect.",
    denials.DENIED: NOT_APPROVED,
}


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


class TaskService:
    def __init__(
        self,
        gw: Gateway,
        store: TaskStore | None,
        *,
        ttl_s: float,
        poll_s: float,
        exec_deadline_s: float,
        grace_s: float = 0.5,
    ):
        self.gw = gw
        self.store = store
        self.ttl_s = ttl_s
        self.poll_s = poll_s
        self.exec_deadline_s = exec_deadline_s
        self.grace_s = grace_s  # how long `tasks/get` waits for a run it just started
        self._bg: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    @property
    def enabled(self) -> bool:
        return self.store is not None

    async def aclose(self) -> None:
        for t in list(self._bg.values()):
            t.cancel()
        await asyncio.gather(*self._bg.values(), return_exceptions=True)
        self._bg.clear()

    # -- wire shapes ----------------------------------------------------------------------

    def render(self, t: McpTask, *, create: bool = False) -> dict[str, Any]:
        """CreateTaskResult (`create`) or the `tasks/get` result. While the call has not been
        claimed the denial envelope with the `task` hint is repeated on every result; once it is
        claimed or terminal there is none (its presence means the operation has not run)."""
        d: dict[str, Any] = {
            "resultType": "task" if create else "complete",
            "taskId": t.task_id,
            "status": t.status,
            "createdAt": _iso(t.created_at),
            "lastUpdatedAt": _iso(t.updated_at),
            "ttlMs": t.ttl_ms,
            "pollIntervalMs": t.poll_interval_ms,
        }
        if t.status_message:
            d["statusMessage"] = t.status_message
        if t.pending:
            d["_meta"] = denials.envelope("available", [denials.hint_task()])
        if not create:  # a CreateTaskResult never carries result/error/inputRequests
            if t.status == "completed" and t.result is not None:
                d["result"] = dict(t.result)
            if t.status == "failed" and t.error is not None:
                d["error"] = dict(t.error)
        return d

    @staticmethod
    def _result(
        text: str, disposition: str, remediation: denials.Remediation | None = None
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {denials.DISPOSITION_KEY: disposition}
        if remediation:
            meta.update(denials.envelope(remediation))
        return {
            "resultType": "complete",
            "isError": disposition != denials.EXECUTED,
            "content": [{"type": "text", "text": text}],
            "_meta": meta,
        }

    def _wrap(self, out: types.CallToolResult, disposition: str) -> dict[str, Any]:
        """The tool's result, with the server's own outcome statement FIRST (SEP-2848: the body
        must say whether the invocation and its effect occurred, before the tool's content)."""
        body = out.model_dump(mode="json", by_alias=True, exclude_none=True)
        content = [{"type": "text", "text": _BODY[disposition]}, *body.get("content", [])]
        meta = {**(body.get("_meta") or {}), denials.DISPOSITION_KEY: disposition}
        body.update(content=content, _meta=meta, resultType="complete")
        body["isError"] = bool(out.is_error)
        return body

    # -- create / access --------------------------------------------------------------------

    async def create(
        self, c: Call, *, kind: str, name: str, approval_ids: tuple[str, ...], text: str
    ) -> dict[str, Any]:
        """Persist the task, then return its CreateTaskResult (durable before it is returned)."""
        assert self.store is not None
        now = time.time()
        task = McpTask(
            task_id=secrets.token_urlsafe(24),
            session_id=c.cap.session_id,
            owner=c.handle.owner or c.cap.subject,
            kind=kind,  # type: ignore[arg-type]
            name=name,
            server=c.server,
            tool=c.tool,
            args=dict(c.args),
            approval_ids=approval_ids,
            request_id=c.cap.request_id,
            status="working",
            status_message=denials.split_problem(text),
            created_at=now,
            updated_at=now,
            ttl_ms=int(self.ttl_s * 1000),
            poll_interval_ms=int(self.poll_s * 1000),
        )
        await self.store.create(task)
        return self.render(task, create=True)

    async def _owned(self, cap: Capability, task_id: str) -> McpTask:
        """The task, for its owner only. Unknown and foreign ids get the same error, so a
        caller cannot probe for other people's tasks."""
        assert self.store is not None
        t = await self.store.get(task_id)
        if t is None or t.session_id != cap.session_id or t.owner != cap.subject:
            raise MCPError(INVALID_PARAMS, "Invalid params: unknown task")
        return t

    async def get(self, cap: Capability, task_id: str) -> dict[str, Any]:
        t = await self._owned(cap, task_id)
        t = await self.advance(t, wait=True)
        return self.render(t)

    async def update(self, cap: Capability, task_id: str) -> dict[str, Any]:
        """tasks/update answers `inputRequests`; hollow never asks for input (approval happens
        out of band), so there is nothing to apply: acknowledge."""
        await self._owned(cap, task_id)
        return {"resultType": "complete"}

    async def cancel(self, cap: Capability, task_id: str) -> dict[str, Any]:
        """Cooperative: a task still pending is cancelled; a claimed or finished one is not."""
        assert self.store is not None
        t = await self._owned(cap, task_id)
        if t.pending:
            await self.store.finish(
                t.task_id, status="cancelled", at=time.time(), message="Cancelled by the client."
            )
        return {"resultType": "complete"}

    # -- advancing ----------------------------------------------------------------------------

    async def on_decided(self, approval_id: str) -> None:
        """An approval was decided: drive the tasks waiting on it (in the background)."""
        if self.store is None:
            return
        for t in await self.store.for_approval(approval_id):
            self._spawn(t)

    async def sweep(self) -> None:
        """Expire / drive every open task (a periodic safety net for decisions made while this
        process was away, expiries and claims whose runner died)."""
        if self.store is None:
            return
        for t in await self.store.list_open():
            await self.advance(t, wait=False)

    def _spawn(self, t: McpTask) -> asyncio.Task[None]:
        running = self._bg.get(t.task_id)
        if running is not None and not running.done():
            return running

        async def go() -> None:
            try:
                await self._advance(t.task_id)
            except Exception:
                log.exception("task %s could not be advanced", t.task_id)
            finally:
                self._bg.pop(t.task_id, None)

        task = asyncio.create_task(go())
        self._bg[t.task_id] = task
        return task

    async def advance(self, t: McpTask, *, wait: bool) -> McpTask:
        """Drive `t` as far as its approvals allow. With `wait`, give a run this call started a
        short grace period so a quick tool call completes within the same poll."""
        if t.terminal:
            return t
        running = self._spawn(t)
        if wait:
            with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(running), self.grace_s)
        else:
            await asyncio.wait({running})
        assert self.store is not None
        return await self.store.get(t.task_id) or t

    async def _advance(self, task_id: str) -> None:
        assert self.store is not None
        lock = self._locks.setdefault(task_id, asyncio.Lock())
        async with lock:
            t = await self.store.get(task_id)
            if t is None or t.terminal:
                return
            if t.claim_token is not None:
                await self._check_deadline(t)
                return
            await self._advance_pending(t)

    async def _check_deadline(self, t: McpTask) -> None:
        """A claimed task whose runner never finished (it died): at the execution deadline the
        outcome is unknown. Anyone may complete it with the claim's token."""
        assert self.store is not None and t.claimed_at is not None
        if time.time() - t.claimed_at < self.exec_deadline_s:
            return
        await self.store.finish(
            t.task_id,
            status="completed",
            at=time.time(),
            claim_token=t.claim_token,
            result=self._result(_BODY[denials.UNKNOWN], denials.UNKNOWN),
            disposition=denials.UNKNOWN,
        )

    async def _advance_pending(self, t: McpTask) -> None:
        store = self.gw.engine.approvals if self.gw.engine is not None else None
        if store is None:
            return
        now = time.time()
        states = []
        for aid in t.approval_ids:
            a = await store.get(aid)
            states.append(a)
        if any(a is None or a.state is ApprovalState.EXPIRED for a in states):
            await self._deny(t, "undisclosed")
            return
        if any(a is not None and a.state is ApprovalState.REJECTED for a in states):
            await self._deny(t, "unavailable")
            return
        if now >= t.created_at + (t.ttl_ms or 0) / 1000 and t.ttl_ms is not None:
            await self._deny(t, "undisclosed")  # the pending deadline passed
            return
        waiting = [
            a
            for a in states
            if a is not None
            and (
                a.state is ApprovalState.REQUESTED
                or (a.effective_at is not None and a.effective_at > now)
            )
        ]
        if waiting:
            return
        await self._execute(t)

    async def _deny(
        self, t: McpTask, remediation: denials.Remediation, *, claim_token: str | None = None
    ) -> None:
        assert self.store is not None
        await self.store.finish(
            t.task_id,
            status="completed",
            at=time.time(),
            claim_token=claim_token,
            result=self._result(NOT_APPROVED, denials.DENIED, remediation),
            disposition=denials.DENIED,
        )

    async def _fail(self, t: McpTask, message: str) -> None:
        assert self.store is not None
        await self.store.finish(
            t.task_id,
            status="failed",
            at=time.time(),
            error={"code": INTERNAL_ERROR, "message": message},
            message=message,
        )

    async def _execute(self, t: McpTask) -> None:
        """Every approval is granted: re-evaluate, claim once, run, complete."""
        assert self.store is not None
        gw = self.gw
        cap = Capability(t.session_id, t.request_id, t.owner, time.time() + 300)
        try:
            handle = await gw.resolve(cap)
        except SessionRefused:
            await self._deny(t, "undisclosed")  # the principal no longer owns a valid session
            return
        token = uuid.uuid4().hex

        async def claim() -> bool:
            assert self.store is not None
            return await self.store.claim(t.task_id, token, at=time.time()) is not None

        if t.kind == "load":
            await self._execute_load(t, handle, claim, token)
            return
        assert t.server is not None and t.tool is not None
        skill = gw._skill_for(handle, t.name)
        ids, who = await gw.approvals_for(handle, skill)
        c = Call(
            handle, cap, t.server, t.tool, t.name, dict(t.args), skill, ids, who, time.monotonic()
        )
        if not handle.ledger.permits(t.name, c.args):
            await self._deny(t, "undisclosed")  # its skill is no longer loaded / permitted
            return
        try:
            d, skill = await gw.evaluate_gate(c)  # fresh evaluation: an approval is no grant
        except Exception:
            log.exception("task %s: gate re-evaluation failed", t.task_id)
            await self._fail(t, "gate evaluation failed")
            return
        c.skill = skill
        c.ids, c.approvers = await gw.approvals_for(handle, skill)
        if not d.allowed:
            await self._deny(t, "undisclosed")
            return
        out = await gw._run_call(c, d, claim=claim)
        if out.lost_claim:
            return
        if out.denied:  # claimed, but the single-use approval could not be used
            await self._deny(t, "undisclosed", claim_token=token)
            return
        if not out.claimed:
            if out.waiting:  # a credential needs the user: stay pending and try again
                await self.store.set_message(
                    t.task_id,
                    "Approved; waiting for the user to be present before the tool can run.",
                    at=time.time(),
                )
                return
            await self._fail(t, "the approved call could not be started")
            return
        if out.ran == "unknown":
            disp = denials.UNKNOWN
        elif out.result.is_error:
            disp = denials.EXEC_ERROR
        else:
            disp = denials.EXECUTED
        await self.store.finish(
            t.task_id,
            status="completed",
            at=time.time(),
            claim_token=token,
            result=self._wrap(out.result, disp),
            disposition=disp,
        )

    async def _execute_load(self, t: McpTask, handle: Any, claim: Any, token: str) -> None:
        assert self.store is not None
        manifest = handle.visible.get(t.name)
        if manifest is None or not await claim():
            if manifest is None:
                await self._deny(t, "undisclosed")
            return
        res = await self.gw.do_load(handle, manifest)
        if not res.allowed:
            await self._deny(
                t, "unavailable" if not res.pending else "undisclosed", claim_token=token
            )
            return
        out = await self.gw.load_result(handle, manifest)
        disp = denials.EXEC_ERROR if out.is_error else denials.EXECUTED
        await self.store.finish(
            t.task_id,
            status="completed",
            at=time.time(),
            claim_token=token,
            result=self._wrap(out, disp),
            disposition=disp,
        )
