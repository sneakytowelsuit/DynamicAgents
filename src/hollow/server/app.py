"""FastAPI control plane implementing the Phase 2 service contract (DESIGN.md) over the
phase-3a stores. Turns run in an agent runtime reached through a RuntimeClient:

* HOLLOW_DATABASE_URL  stores DSN (absent: in-memory stores)
* HOLLOW_RUNTIME_URL   REST runtime (`POST /invocations`); absent: the runtime runs in-process
* HOLLOW_RUNTIME_SECRET  HMAC secret shared with the runtime (required with HOLLOW_RUNTIME_URL)
* HOLLOW_AUTO_RESUME=0 disables the outbox `resume` on approval decisions
* HOLLOW_APPROVAL_SWEEP_S  expiry sweep interval (default 60)
"""

import asyncio
import contextlib
import json
import logging
import os
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from hollow.core import problems as P
from hollow.core.config import HollowConfig, SkillGateRule, import_gate_modules, load_config
from hollow.core.gates import GateRegistry, default_registry, overlay_for, stricter
from hollow.core.rbac import ApprovalForbidden
from hollow.core.types import ApproverPolicy, OnDeny, Policy, Principal, RuntimeClient, SkillSource
from hollow.host import AgentHost, HttpRuntimeClient, LocalRuntimeClient
from hollow.host.problem_http import (
    ProblemError,
    busy_headers,
    describe,
    install_problem_handlers,
)
from hollow.host.stores import Stores, open_stores
from hollow.server.approvals_api import install_approvals_v2, problem_for
from hollow.server.auth import Authenticator, AuthSettings
from hollow.server.sessions import (
    Conflict,
    ControlPlane,
    Invalid,
    InvalidId,
    NotFound,
    OutboxWorker,
    SessionBusy,
    approval_json,
    envelope,
    public,
)
from hollow.sources.factory import mcp_source_names, review_source_names
from hollow.sources.origin import origin_of
from hollow.summarize import build_summarizer

log = logging.getLogger(__name__)
KEEPALIVE_S = 15.0


class CreateSession(BaseModel):
    id: str | None = None
    title: str | None = None


class PolicyBody(BaseModel):
    allow_skills: list[str] | None = None
    deny_skills: list[str] | None = None
    #: Untrusted hints. Never grant anything (gates must not allow on them; DESIGN.md).
    client_hints: dict[str, Any] = Field(default_factory=dict)
    #: Deprecated name for `client_hints`, accepted for older clients.
    attributes: dict[str, Any] = Field(default_factory=dict)


class MessageBody(BaseModel):
    prompt: str = Field(min_length=1)
    policy: PolicyBody | None = None


class DecisionBody(BaseModel):
    granted: bool
    note: str | None = None
    # approvals v2
    effective_at: float | str | None = None  # grant now, effective later (ISO 8601 or epoch)
    valid_for_s: float | None = None  # grant validity from effective_at (<= approval TTL)
    auto_approve_s: float | None = None  # also create a standing approval for this requester


@dataclass
class Catalog:
    """What /api/skills needs: skill listing and gate registry (no model, no adapter)."""

    sources: SkillSource
    registry: GateRegistry
    skill_gates: Mapping[str, SkillGateRule] = field(default_factory=dict)


def bearer_token(request: Request) -> str | None:
    h = request.headers.get("authorization", "")
    scheme, _, tok = h.partition(" ")
    return tok.strip() if scheme.lower() == "bearer" and tok.strip() else None


def create_app(
    *,
    host: AgentHost | None = None,
    stores: Stores | None = None,
    client: RuntimeClient | None = None,
    config: HollowConfig | None = None,
    authenticator: Authenticator | None = None,
    auto_resume_on_grant: bool | None = None,
    cors_origins: list[str] | None = None,
    sweep_interval_s: float | None = None,
    outbox_poll_s: float = 1.0,
    summary_poll_s: float = 1.0,
) -> FastAPI:
    """With no args everything is built from env (HOLLOW_CONFIG, HOLLOW_DATABASE_URL,
    HOLLOW_RUNTIME_URL, AUTH_MODE, ...). Tests inject a host (fake adapter) or stores+client."""
    holder: dict[str, Any] = {}
    owns_stores = False
    cfg = config or (host.config if host else None)
    if host is not None:
        stores = host.stores
        client = client or LocalRuntimeClient(host)
    if auto_resume_on_grant is None:
        auto_resume_on_grant = os.environ.get("HOLLOW_AUTO_RESUME", "1") != "0"
    if sweep_interval_s is None:
        sweep_interval_s = float(os.environ.get("HOLLOW_APPROVAL_SWEEP_S", "60"))

    cfg_path = Path(os.environ.get("HOLLOW_CONFIG", "hollow.yaml")).resolve()
    if cfg is None:
        cfg = load_config(cfg_path)
    hierarchy = cfg.rbac.hierarchy()
    base = cfg.problems.base_uri
    auth = authenticator or Authenticator(AuthSettings.from_env(), hierarchy)

    def make_catalog(h: AgentHost | None) -> Catalog:
        if h is not None:
            return Catalog(h.runtime.sources, h.runtime.engine.registry, cfg.skill_gates)
        from hollow.sources import CompositeSkillSource, LocalSkillSource

        if str(cfg_path.parent) not in sys.path:
            sys.path.insert(0, str(cfg_path.parent))
        import_gate_modules(cfg)
        local = [LocalSkillSource(x.path) for x in cfg.skills if x.type == "local"]
        return Catalog(
            CompositeSkillSource(local, on_conflict=cfg.on_conflict),
            default_registry,
            cfg.skill_gates,
        )

    def make_cp(st: Stores, cl: RuntimeClient) -> ControlPlane:
        default_approvers = cfg.rbac.default_approvers.to_policy()

        def gate_approvers(name: str) -> ApproverPolicy | None:
            spec = holder["catalog"].registry.get(name)
            return None if spec is None else (spec.approvers or default_approvers)

        cp = ControlPlane(
            st,
            cl,
            hierarchy,
            auto_resume_on_grant=auto_resume_on_grant,
            approvals_config=cfg.approvals,
            approval_ttl_s=cfg.rbac.approval_ttl_s,
            summarizer=build_summarizer(cfg.approvals.summarizer),
            default_approvers=default_approvers,
            gate_approvers=gate_approvers,
            review_sources=(
                review_source_names(host.runtime.sources) if host else mcp_source_names(cfg)
            ),
        )
        if host is not None:  # an in-process gateway drives MCP tasks the moment a decision lands
            cp.task_hook = host.gateway.tasks.on_decided
            cp.task_sweep = host.gateway.tasks.sweep
        return cp

    async def setup() -> None:
        """Late wiring for env-built apps (store pools need the running loop)."""
        nonlocal stores, client, host, owns_stores
        if stores is None:
            stores = await open_stores(os.environ.get("HOLLOW_DATABASE_URL"))
            owns_stores = True
        runtime_url = os.environ.get("HOLLOW_RUNTIME_URL")
        if client is None and runtime_url:
            secret = os.environ.get("HOLLOW_RUNTIME_SECRET")
            if not secret:
                raise RuntimeError("HOLLOW_RUNTIME_URL needs HOLLOW_RUNTIME_SECRET")
            client = HttpRuntimeClient(runtime_url, secret)
        if client is None:
            from hollow.host.factory import build_host

            host = build_host(cfg_path, stores, config=cfg)
            client = LocalRuntimeClient(host)
            # In-process runtime: the harness reaches the MCP gateway (and tickets reaches the
            # actor JWKS) on THIS server, so mount them here (HOLLOW_RUNTIME_SELF_URL -> :8000).
            from hollow.host.mount import mount_gateway

            mount_gateway(app, host)
        holder["catalog"] = make_catalog(host)
        holder["cp"] = make_cp(stores, client)
        holder["worker"] = OutboxWorker(stores, client, poll_s=outbox_poll_s)

    if stores is not None and client is not None:
        # Fully injected: wire synchronously so tests may use the app without lifespan.
        holder["catalog"] = make_catalog(host)
        holder["cp"] = make_cp(stores, client)
        holder["worker"] = OutboxWorker(stores, client, poll_s=outbox_poll_s)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if "cp" not in holder:
            await setup()
        worker: OutboxWorker = holder["worker"]
        cp: ControlPlane = holder["cp"]
        tasks: list[asyncio.Task[Any]] = []
        if host is not None:  # key/binary checks + probes, off the startup path
            tasks.append(asyncio.create_task(host.start_router_checks()))

        async def summary_loop() -> None:
            while True:  # approvals are created by the runtime; summarise them promptly
                await asyncio.sleep(summary_poll_s)
                try:
                    await cp.ensure_summaries()
                except Exception:
                    log.exception("approval summary loop failed")

        # --- orchestrator selection (docs/temporal.md) -------------------------------------
        # outbox (default): OutboxWorker + expiry/reminder sweeper polling loops.
        # temporal: outbox relay -> Temporal workflows own delivery retries, deadlines, reminders.
        from hollow.orchestration.config import config_from_env
        from hollow.orchestration.factory import build_orchestrator

        orchestrator = build_orchestrator(
            config_from_env(cfg),
            stores=stores,  # type: ignore[arg-type]  # set by setup() or injection
            client=client,  # type: ignore[arg-type]
            cp=cp,
            worker=worker,
            sweep_interval_s=sweep_interval_s,
        )
        await orchestrator.start()
        cp.orchestrator = orchestrator  # ControlPlane calls the on_approval_* hooks
        # --- end orchestrator selection ----------------------------------------------------
        if summary_poll_s > 0:
            tasks.append(asyncio.create_task(summary_loop()))
        try:
            yield
        finally:
            await orchestrator.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if host is not None:
                await host.aclose()
            close = getattr(client, "aclose", None)
            if close is not None and not isinstance(client, LocalRuntimeClient):
                await close()
            if owns_stores and stores is not None:
                await stores.aclose()

    app = FastAPI(title="hollow", lifespan=lifespan)
    app.state.authenticator = auth
    install_problem_handlers(app, base)
    app.state.holder = holder
    origins = cors_origins or os.environ.get("HOLLOW_CORS_ORIGINS", "http://localhost:5173").split(
        ","
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    def get_cp() -> ControlPlane:
        return holder["cp"]  # type: ignore[no-any-return]

    async def me(request: Request) -> Principal:
        p = await auth.authenticate(request)
        if "cp" in holder:
            holder["cp"].remember(p)  # standing approvals resolve users by name/email/subject
        return p

    Me = Annotated[Principal, Depends(me)]  # noqa: N806

    async def owned(session_id: str, p: Principal) -> Any:
        try:
            return await get_cp().get_owned(session_id, p)
        except NotFound:
            raise ProblemError(P.not_found("session not found", base_uri=base)) from None

    @app.get("/healthz")
    async def healthz() -> dict[str, Any]:
        """`ok` or `degraded` (always HTTP 200, so orchestrators don't kill a pod that is
        serving through router fallbacks). The runtime component comes from the in-process host or,
        in remote mode, from the runtime's /health through the client (when it offers one)."""
        comps: dict[str, Any] = {"control_plane": {"status": "ok"}}
        fn = getattr(client, "health", None)
        if fn is not None:
            try:
                comps["runtime"] = await asyncio.wait_for(fn(), 6.0)
            except Exception as e:
                comps["runtime"] = {"status": "degraded", "reason": f"{type(e).__name__}: {e}"}
        bad = any(c.get("status") == "degraded" for c in comps.values())
        return {"status": "degraded" if bad else "ok", "components": comps}

    @app.get("/api/problems/{slug}")
    async def problem_docs(slug: str) -> dict[str, Any]:
        """Documentation for a problem type (unauthenticated: the type URI may point here)."""
        reg = holder["catalog"].registry if "catalog" in holder else default_registry
        doc = describe(slug, reg)
        if doc is None:
            raise ProblemError(P.not_found(f"unknown problem type '{slug}'", base_uri=base))
        return doc

    @app.get("/api/me")
    async def get_me(p: Me) -> dict[str, Any]:
        return {
            "subject": p.subject,
            "name": p.name,
            "email": p.email,
            "roles": sorted(p.roles),
            "level": hierarchy.level_of(p.roles),
        }

    @app.get("/api/skills")
    async def skills(_: Me) -> list[dict[str, Any]]:
        out = []
        for m in await holder["catalog"].sources.list_skills():
            ov = overlay_for(holder["catalog"].skill_gates, m.name)
            requires = tuple(dict.fromkeys([*ov.requires, *m.requires]))
            mode = stricter(m.on_deny, ov.on_deny)
            if mode is None:  # strictest declared mode among the skill's gates
                modes = {
                    g.on_deny
                    for n in requires
                    if (g := holder["catalog"].registry.get(n)) is not None
                }
                mode = next((x for x in (OnDeny.HALT, OnDeny.ASK, OnDeny.DENY) if x in modes), None)
            out.append(
                {
                    "name": m.name,
                    "description": m.description,
                    "source": m.source,
                    "origin": origin_of(m),  # the MCP server label; None for a local skill
                    "requires": list(requires),
                    "on_deny": mode.value if mode else None,
                }
            )
        return out

    @app.post("/api/sessions")
    async def create_session(p: Me, body: CreateSession | None = None) -> dict[str, Any]:
        try:
            rec = await get_cp().create(p, body.title if body else None, body.id if body else None)
        except InvalidId as e:
            raise ProblemError(
                P.validation(
                    str(e), [{"loc": "body.id", "msg": str(e), "type": "pattern"}], base_uri=base
                )
            ) from None
        except Conflict as e:
            raise ProblemError(P.conflict(str(e), base_uri=base)) from None
        return public(rec)

    @app.get("/api/sessions")
    async def list_sessions(p: Me) -> list[dict[str, Any]]:
        return [public(r) for r in await get_cp().list_owned(p)]

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str, p: Me) -> dict[str, Any]:
        rec = await owned(session_id, p)
        events, running = await get_cp().history(session_id)
        return {**public(rec), "running": running, "events": events}

    @app.post("/api/sessions/{session_id}/messages", status_code=202)
    async def post_message(
        session_id: str, body: MessageBody, request: Request, p: Me
    ) -> dict[str, str]:
        rec = await owned(session_id, p)
        pol = body.policy
        policy = Policy(
            allow_skills=tuple(pol.allow_skills) if pol and pol.allow_skills else ("*",),
            deny_skills=tuple(pol.deny_skills or ()) if pol else (),
            client_hints={**pol.attributes, **pol.client_hints} if pol else {},
        )
        try:
            rid = await get_cp().start_turn(rec, p, body.prompt, policy, bearer_token(request))
        except SessionBusy as e:
            prob = P.busy(str(e), base_uri=base)
            raise ProblemError(prob, busy_headers(prob)) from None
        except Conflict as e:
            raise ProblemError(P.conflict(str(e), base_uri=base)) from None
        return {"request_id": rid}

    @app.get("/api/sessions/{session_id}/events")
    async def events(
        session_id: str,
        request: Request,
        p: Me,
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        await owned(session_id, p)
        try:
            after = int(last_event_id) if last_event_id else 0
        except ValueError:
            after = 0

        async def stream() -> AsyncIterator[str]:
            it = get_cp().stores.events.tail(session_id, after)
            nxt: asyncio.Future[Any] | None = None
            yield ": connected\n\n"
            try:
                while True:
                    if nxt is None:
                        nxt = asyncio.ensure_future(anext(it))
                    done, _ = await asyncio.wait({nxt}, timeout=KEEPALIVE_S)
                    if not done:
                        if await request.is_disconnected():
                            return
                        yield ": keep-alive\n\n"
                        continue
                    try:
                        stored = nxt.result()
                    except StopAsyncIteration:
                        return
                    finally:
                        nxt = None
                    env = envelope(stored)
                    yield (
                        f"id: {env['seq']}\nevent: {env['type']}\n"
                        f"data: {json.dumps(env, default=str)}\n\n"
                    )
            finally:
                if nxt is not None:
                    nxt.cancel()
                    with contextlib.suppress(BaseException):
                        await nxt
                with contextlib.suppress(Exception):
                    await it.aclose()  # type: ignore[attr-defined]

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/sessions/{session_id}/approvals")
    async def session_approvals(session_id: str, p: Me) -> list[dict[str, Any]]:
        rec = await owned(session_id, p)
        return await get_cp().session_approvals(rec, p)  # type: ignore[no-any-return]

    @app.get("/api/approvals")
    async def inbox(p: Me, state: str = "requested") -> list[dict[str, Any]]:
        return await get_cp().inbox(p, state)

    @app.post("/api/approvals/{approval_id}/decision")
    async def decision(approval_id: str, body: DecisionBody, p: Me) -> dict[str, Any]:
        try:
            return await get_cp().decide(
                p,
                approval_id,
                body.granted,
                body.note,
                effective_at=body.effective_at,
                valid_for_s=body.valid_for_s,
                auto_approve_s=body.auto_approve_s,
            )
        except Invalid as e:
            raise problem_for(e, base) from None
        except NotFound:
            raise ProblemError(P.not_found("approval not found", base_uri=base)) from None
        except ApprovalForbidden as e:
            ext: dict[str, Any] = {"approval_id": approval_id}
            a = await get_cp().stores.approvals.get(approval_id)
            if a is not None:
                ext["approvers"] = approval_json(a)["approvers"]
            raise ProblemError(P.forbidden(str(e), base_uri=base, **ext)) from None
        except Conflict as e:
            raise ProblemError(P.conflict(str(e), base_uri=base, approval_id=approval_id)) from None

    # --- approvals v2 (docs/approvals-v2.md): re-request, summary review, snooze, standing ---
    install_approvals_v2(app, get_cp=get_cp, me=me, base=base)

    # --- audit log (docs/phase3-gateway-identity.md): owner per session, admins across all ---
    from hollow.server.audit import audit_router

    app.include_router(audit_router(lambda: get_cp().stores, me, hierarchy, base))

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO)
    uvicorn.run(
        create_app(),
        host=os.environ.get("HOLLOW_HOST", "127.0.0.1"),
        port=int(os.environ.get("HOLLOW_PORT", "8000")),
    )


if __name__ == "__main__":
    main()
