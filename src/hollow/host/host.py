"""AgentHost: the harness-agnostic agent runtime.

One entry, `invoke(InvokeRequest)`, same shape whether called in-process or via
`hollow.host.http`. Per turn: ownership check, SessionLease (busy -> `Busy`), request-id
idempotency, event persistence, and cold rehydration from the stores:

* ledger: rebuilt from the session's stored `skill_loaded` events, but a skill is re-unlocked only
  after its LOAD gates pass again (`HollowRuntime.rehydrate`); every gate is evaluated afresh;
* workspace skills: re-materialized by the runtime on every turn;
* model conversation: the adapter resumes the harness transcript from `TranscriptStore` using
  the id in `SessionRecord.harness` (passed in `ctx.extra["harness"]`).

`ctx.extra` keys set by the host: `user_token` (str | None; the gateway's credential broker
uses it for `user` mode), `user_present`, `continuation`, `harness`, `context_notes`,
`loaded_skills` (cold only), `approval_ids` (granted approvals of the session; the gateway
narrows it to the skill behind each tool call), `gateway` (`{"base_url", "token", "servers"}`:
how the harness reaches the MCP gateway this turn; the token is a per-turn capability token).

The MCP gateway (`hollow.gateway`) lives on `host.gateway`: mount it with
`hollow.host.mount.mount_gateway(app, host)`. It shares this process's warm session state, so it
only serves calls that arrive during a live turn.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from typing import Any

from hollow.core.config import HollowConfig
from hollow.core.gates import GateEngine
from hollow.core.runtime import HollowRuntime
from hollow.core.types import (
    Approval,
    ApprovalState,
    CredentialBroker,
    CredentialUnavailable,
    HarnessAdapter,
    HollowEvent,
    InvokeKind,
    InvokeRequest,
    Notification,
    Policy,
    Problem,
    RequestContext,
    Router,
    SessionRecord,
    SkillSource,
    server_trusted,
)
from hollow.gateway import CapabilityTokens, Gateway, StoreSessionResolver, resolve_secret
from hollow.gateway.sandbox import resolve_sandbox
from hollow.host.errors import BadRequest, Busy, NotOwner, SessionNotFound
from hollow.host.stores import Stores
from hollow.policy.dogwood import bind_history
from hollow.policy.history import HistoryRecorder, history_enabled
from hollow.sources.factory import build_sources

log = logging.getLogger(__name__)

WAITING_NOTE = (
    "A tool call earlier in this session ({calls}) could not run because it acts as the user and "
    "the user was not present. The user is back now: retry it once, then continue."
)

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
        broker: CredentialBroker | None = None,
        signer: Any | None = None,
        gateway_base_url: str | None = None,
        gateway_secret: str | None = None,
        gateway_connector: Any | None = None,
    ):
        self.config = config
        self.stores = stores
        self.adapter = adapter
        self.lease_ttl_s = lease_ttl_s
        self.holder = holder or f"host-{uuid.uuid4().hex[:8]}"
        self.broker: CredentialBroker = broker or UnconfiguredBroker(config.problems.base_uri)
        if sources is None:  # `type: mcp` sources connect as the agent through the same broker
            sources = build_sources(
                config, stores=stores, broker=self.broker, connector=gateway_connector
            )
        factory = getattr(adapter, "factory", None) or (lambda plan: adapter)
        self.runtime = HollowRuntime(
            config, sources, engine, router, factory, ledgers=stores.ledgers
        )
        # Operator tool gates (docs/wave4.md section 3) come from the config the host serves.
        engine.configure_tools(
            config.tool_gates, [m.to_spec() for m in config.mcp_servers], config.approver_fields
        )
        engine.configure_skill_gates(config.skill_gates)
        if config.authzen_mappings or any(m.authzen_mappings for m in config.mcp_servers):
            from hollow.policy.gate import install_approver_fields

            install_approver_fields(engine, config)
        self.hierarchy = config.rbac.hierarchy()
        self._tasks: set[asyncio.Task[None]] = set()
        bind = getattr(adapter, "bind_stores", None)
        if bind is not None:
            bind(stores)
        # -- MCP gateway: capability tokens, broker, the gateway itself --------------------
        self.signer = signer  # hollow.identity.ActorSigner | None (its JWKS is mounted too)
        self.tokens = CapabilityTokens(resolve_secret(gateway_secret))
        self.gateway_base_url = (
            gateway_base_url
            or os.environ.get("HOLLOW_RUNTIME_SELF_URL")
            or f"http://127.0.0.1:{os.environ.get('HOLLOW_RUNTIME_PORT', '8080')}"
        ).rstrip("/")
        self._bg: set[asyncio.Task[None]] = set()  # fire-and-forget notification writes
        gw_kw: dict[str, Any] = {}
        if gateway_connector is not None:
            gw_kw["connector"] = gateway_connector
        profile = getattr(adapter, "profile", None)
        if profile is None:
            raise ValueError(
                f"adapter {type(adapter).__name__} has no `profile` (hollow.core.profile."
                "HarnessProfile): the gateway needs its tool naming"
            )
        self.profile = profile
        # Event history (docs/policy-dogwood.md): the recorder the enforcement points and the
        # Dogwood gates share. None when history is off (no dogwood_gates, not enabled).
        self.history: HistoryRecorder | None = None
        if history_enabled(config):
            self.history = HistoryRecorder(stores.history, config.history, harness=profile.name)
        bind_history(engine.registry, self.history)
        bind_adapter = getattr(adapter, "bind_history", None)
        if bind_adapter is not None:
            bind_adapter(self.history)
        # The gateway reads sessions from the stores (cold sessions work; it could run in its own
        # process). A warm adapter only lends its live turn (user token, event stream).
        resolver = StoreSessionResolver(
            sessions=stores.sessions,
            ledgers=stores.ledgers,
            approvals=stores.approvals,
            sources=self.runtime.sources,
            events=stores.events,
            ledger_factory=getattr(adapter, "ledger_factory", None) or _no_ledger_factory,
            base_tools=config.base_tools if config.base_tools is not None else profile.base_tools,
            workspace_for=self.runtime.workspace_for,
            skills_subdir=config.skills_subdir,
            hierarchy=self.hierarchy,
            trusted_attributes=config.trusted_attributes,
            base_uri=config.problems.base_uri,
            live=adapter if hasattr(adapter, "live_turn") else None,
        )
        self.gateway = Gateway(
            [m.to_spec() for m in config.mcp_servers],
            self.broker,
            resolver,
            self.tokens,
            naming=profile.naming,
            audit=stores.audit,
            base_uri=config.problems.base_uri,
            on_wait_for_user=self._on_wait_for_user,
            engine=engine,
            sources=self.runtime.sources,
            ledgers=stores.ledgers,
            task_store=stores.tasks,
            history=self.history,
            sandbox=resolve_sandbox(config.script_sandbox, network=config.script_sandbox_network),
            **gw_kw,
        )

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

    def _on_wait_for_user(self, session_id: str, server: str, tool: str, problem: Problem) -> None:
        """A gateway call needed the user's own credential and the user was absent: leave a
        durable `waiting_for_user` notification for the session owner. The user's next turn that
        carries a user token reads (and resolves) it to add the retry hint, and the owner sees
        "session X needs you" in the bell. The gateway callback is sync, so the write is a task."""
        task = asyncio.get_running_loop().create_task(
            self._note_wait(session_id, self.profile.naming.full(server, tool))
        )
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)

    async def flush_notifications(self) -> None:
        """Wait for pending notification writes (tests, shutdown)."""
        if self._bg:
            await asyncio.gather(*self._bg, return_exceptions=True)

    async def _note_wait(self, session_id: str, label: str) -> None:
        try:
            rec = await self.stores.sessions.get(session_id)
            if rec is None:
                return
            store, key = self.stores.notifications, f"wait:{session_id}:{label}"
            n = Notification(
                id=uuid.uuid4().hex[:16],
                recipient=rec.owner.subject,
                type="waiting_for_user",
                data={"calls": [label], "title": rec.title},
                created_at=time.time(),
                dedupe_key=key,
                session_id=session_id,
            )
            if await store.add(n) is None:
                # Same tool waiting again: only a NEW notification if the earlier one was already
                # shown to the user's next turn (resolved); otherwise it is still pending.
                old = [
                    x
                    for x in await store.list(
                        rec.owner.subject, {rec.owner.subject}, include_resolved=True
                    )
                    if x.dedupe_key == key
                ]
                if old and all(x.resolved_at is not None for x in old):
                    await store.add(replace(n, dedupe_key=f"{key}:{int(n.created_at * 1000)}"))
        except Exception:
            log.exception("could not record the waiting-for-user notification")

    async def _take_waiting(self, session_id: str, owner: str) -> list[str]:
        """The tool calls that waited for this user, resolving their notifications."""
        pending = [
            n
            for n in await self.stores.notifications.list(owner, {owner})
            if n.type == "waiting_for_user" and n.session_id == session_id
        ]
        if not pending:
            return []
        await self.stores.notifications.resolve(
            session_id=session_id, type="waiting_for_user", at=time.time()
        )
        calls: list[str] = []
        for n in pending:
            for c in n.data.get("calls", ()):
                if c not in calls:
                    calls.append(c)
        return calls

    async def aclose(self) -> None:
        await self.flush_notifications()
        for t in list(self._tasks):
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self.gateway.aclose()
        close_broker = getattr(self.broker, "aclose", None)
        if close_broker is not None:
            await close_broker()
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
        if req.user_token is not None:
            try:
                calls = await self._take_waiting(record.id, record.owner.subject)
            except Exception:
                log.exception("could not read waiting-for-user notifications")
                calls = []
            if calls:
                notes.append(WAITING_NOTE.format(calls=", ".join(calls)))
        extra["context_notes"] = notes
        extra["approval_ids"] = [
            a.id
            for a in await self.stores.approvals.list_for_session(record.id)
            if a.state is ApprovalState.GRANTED
        ]
        extra["gateway"] = {
            "base_url": self.gateway_base_url,
            "token": self.tokens.issue(record.id, req.request_id, record.owner.subject),
            "servers": [m.name for m in self.config.mcp_servers],
        }
        warm = getattr(self.adapter, "has_session", None)
        if warm is None or not warm(record.id):
            stored = await self.stores.events.since(record.id, 0)
            names = [s.event.data.get("skill") for s in stored if s.event.type == "skill_loaded"]
            names += [e.skill for e in await self.stores.ledgers.load(record.id)]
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
            trusted=server_trusted(req.principal, self.config.trusted_attributes),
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


def _no_ledger_factory(base_tools: Sequence[str]) -> Any:
    from hollow.core.ledger import SessionLedger

    return SessionLedger(base_tools)


class UnconfiguredBroker:
    """Used when hollow.yaml has no `identity:` section: every credential request fails with a
    clear problem instead of sending anything downstream."""

    def __init__(self, base_uri: str):
        self.base_uri = base_uri

    async def credential_for(self, *, server: Any, tool: str, request: RequestContext) -> Any:
        from hollow.identity.problems import credential_unavailable

        raise CredentialUnavailable(
            credential_unavailable(
                "No identity provider is configured (hollow.yaml `identity:`), so tools on "
                f"'{server.name}' cannot get a credential.",
                base_uri=self.base_uri,
                reason="identity-not-configured",
            )
        )
