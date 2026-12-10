"""FastAPI app implementing the Phase 2 service contract (DESIGN.md)."""

import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from hollow.core.approvals import InMemoryApprovalStore
from hollow.core.config import HollowConfig, import_gate_modules, load_config
from hollow.core.gates import GateEngine, default_registry
from hollow.core.rbac import ApprovalForbidden
from hollow.core.runtime import HollowRuntime
from hollow.core.types import ApprovalStore, OnDeny, Policy, Principal
from hollow.server.auth import Authenticator, AuthSettings
from hollow.server.sessions import Conflict, NotFound, Session, SessionManager

log = logging.getLogger(__name__)
KEEPALIVE_S = 15.0


class CreateSession(BaseModel):
    title: str | None = None


class PolicyBody(BaseModel):
    allow_skills: list[str] | None = None
    deny_skills: list[str] | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class MessageBody(BaseModel):
    prompt: str = Field(min_length=1)
    policy: PolicyBody | None = None


class DecisionBody(BaseModel):
    granted: bool
    note: str | None = None


def build_runtime(
    config: HollowConfig, approvals: ApprovalStore, config_dir: Path
) -> HollowRuntime:
    """Production wiring: Claude SDK adapter, local skill sources, router from config."""
    from hollow.adapters.claude_sdk import ClaudeSDKAdapter
    from hollow.router import build_router
    from hollow.sources import LocalSkillSource

    if str(config_dir) not in sys.path:  # gate_modules resolve relative to the config dir
        sys.path.insert(0, str(config_dir))
    import_gate_modules(config)
    engine = GateEngine(
        default_registry,
        approvals,
        timeout_s=config.gate_timeout_s,
        default_approvers=config.rbac.default_approvers.to_policy(),
    )
    overrides: dict[str, Any] = {}
    if os.environ.get("HOLLOW_MODEL"):
        overrides["model"] = os.environ["HOLLOW_MODEL"]
    adapter = ClaudeSDKAdapter.from_config(config, engine, **overrides)
    sources = [LocalSkillSource(s.path) for s in config.skills if s.type == "local"]
    return HollowRuntime(config, sources, engine, build_router(config.router), adapter.factory)


def create_app(
    *,
    runtime: HollowRuntime | None = None,
    approvals: ApprovalStore | None = None,
    authenticator: Authenticator | None = None,
    auto_resume_on_grant: bool | None = None,
    cors_origins: list[str] | None = None,
) -> FastAPI:
    """With no args, everything is built from env (HOLLOW_CONFIG, AUTH_MODE, ...). Tests inject
    a runtime (with a fake adapter) and the approval store its GateEngine uses."""
    if runtime is None:
        cfg_path = Path(os.environ.get("HOLLOW_CONFIG", "hollow.yaml")).resolve()
        config = load_config(cfg_path)
        approvals = approvals or InMemoryApprovalStore()
        runtime = build_runtime(config, approvals, cfg_path.parent)
    elif approvals is None:
        approvals = runtime.engine.approvals
        if approvals is None:
            raise ValueError("pass `approvals` (the store the runtime's GateEngine uses)")
    hierarchy = runtime.config.rbac.hierarchy()
    auth = authenticator or Authenticator(AuthSettings.from_env(), hierarchy)
    if auto_resume_on_grant is None:
        auto_resume_on_grant = os.environ.get("HOLLOW_AUTO_RESUME", "1") != "0"
    mgr = SessionManager(runtime, approvals, auto_resume_on_grant=auto_resume_on_grant)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        yield
        await mgr.aclose()
        close = getattr(runtime.adapter_factory, "__self__", None)
        if close is not None and hasattr(close, "aclose"):
            await close.aclose()

    app = FastAPI(title="hollow", lifespan=lifespan)
    app.state.manager = mgr
    app.state.authenticator = auth
    origins = cors_origins or os.environ.get(
        "HOLLOW_CORS_ORIGINS", "http://localhost:5173"
    ).split(",")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    async def me(request: Request) -> Principal:
        return await auth.authenticate(request)

    Me = Annotated[Principal, Depends(me)]  # noqa: N806

    def owned(session_id: str, p: Principal) -> Session:
        try:
            return mgr.get_owned(session_id, p)
        except NotFound:
            raise HTTPException(404, "session not found") from None

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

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
        for m in await runtime.sources.list_skills():
            mode = m.on_deny
            if mode is None:  # strictest declared mode among the skill's gates
                modes = {
                    g.on_deny
                    for n in m.requires
                    if (g := runtime.engine.registry.get(n)) is not None
                }
                mode = next((x for x in (OnDeny.HALT, OnDeny.ASK, OnDeny.DENY) if x in modes), None)
            out.append(
                {
                    "name": m.name,
                    "description": m.description,
                    "requires": list(m.requires),
                    "on_deny": mode.value if mode else None,
                }
            )
        return out

    @app.post("/api/sessions")
    async def create_session(
        p: Me, body: CreateSession | None = None
    ) -> dict[str, Any]:
        return mgr.create(p, body.title if body else None).public()

    @app.get("/api/sessions")
    async def list_sessions(p: Me) -> list[dict[str, Any]]:
        return [s.public() for s in mgr.list_owned(p)]

    @app.get("/api/sessions/{session_id}")
    async def get_session(session_id: str, p: Me) -> dict[str, Any]:
        s = owned(session_id, p)
        return {**s.public(), "running": s.running, "events": s.log.since(0)}

    @app.post("/api/sessions/{session_id}/messages", status_code=202)
    async def post_message(
        session_id: str, body: MessageBody, p: Me
    ) -> dict[str, str]:
        s = owned(session_id, p)
        pol = body.policy
        policy = Policy(
            allow_skills=tuple(pol.allow_skills) if pol and pol.allow_skills else ("*",),
            deny_skills=tuple(pol.deny_skills or ()) if pol else (),
            attributes=dict(pol.attributes) if pol else {},
        )
        try:
            return {"request_id": mgr.start_turn(s, body.prompt, policy)}
        except Conflict as e:
            raise HTTPException(409, str(e)) from None

    @app.get("/api/sessions/{session_id}/events")
    async def events(
        session_id: str,
        request: Request,
        p: Me,
        last_event_id: str | None = Header(default=None),
    ) -> StreamingResponse:
        s = owned(session_id, p)
        try:
            after = int(last_event_id) if last_event_id else 0
        except ValueError:
            after = 0

        async def stream() -> AsyncIterator[str]:
            nonlocal after
            yield ": connected\n\n"
            while True:
                for env in s.log.since(after):
                    after = env["seq"]
                    yield (
                        f"id: {env['seq']}\nevent: {env['type']}\n"
                        f"data: {json.dumps(env, default=str)}\n\n"
                    )
                if await request.is_disconnected():
                    return
                before = after
                await s.log.wait_after(after, KEEPALIVE_S)
                if after == before and not s.log.since(after):
                    yield ": keep-alive\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/sessions/{session_id}/approvals")
    async def session_approvals(session_id: str, p: Me) -> list[dict[str, Any]]:
        return await mgr.session_approvals(owned(session_id, p), p)

    @app.get("/api/approvals")
    async def inbox(p: Me, state: str = "requested") -> list[dict[str, Any]]:
        return await mgr.inbox(p, state)

    @app.post("/api/approvals/{approval_id}/decision")
    async def decision(
        approval_id: str, body: DecisionBody, p: Me
    ) -> dict[str, Any]:
        try:
            return await mgr.decide(p, approval_id, body.granted, body.note)
        except NotFound:
            raise HTTPException(404, "approval not found") from None
        except ApprovalForbidden as e:
            raise HTTPException(403, str(e)) from None
        except Conflict as e:
            raise HTTPException(409, str(e)) from None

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
