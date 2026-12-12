"""Live-server fixtures: a real uvicorn on a free port with a fake harness adapter (no model)."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
import uvicorn

from hollow.adapters.claude_sdk.profile import CLAUDE_PROFILE
from hollow.core.config import ApprovalsConfig, HollowConfig
from hollow.core.gates import GateEngine, GateRegistry
from hollow.core.types import ApproverPolicy, HollowEvent, Plan, Stage, Verdict
from hollow.host import AgentHost
from hollow.server.app import create_app
from hollow.sources import LocalSkillSource
from hollow.store import Stores, open_stores


def make_stores() -> Stores:
    async def go() -> Stores:
        return await open_stores(None)

    return asyncio.run(go())


SKILL = """---
name: deploy-prod
description: Deploy to production.
metadata:
  hollow-requires: "release_ok"
---
Deploy.
"""


class FakeAdapter:
    """Scripted harness. Prompts containing 'deploy' try to load deploy-prod through the real
    GateEngine (LOAD stage); 'slow' blocks until `release` is set."""

    name = "fake"
    profile = CLAUDE_PROFILE

    def __init__(self, engine: GateEngine):
        self.engine = engine
        self.release = threading.Event()
        self.seen: list[dict] = []
        self.requests: list = []

    def factory(self, plan: Plan) -> FakeAdapter:
        return self

    async def run(self, plan: Plan, workspace: Path):
        req = plan.request
        self.seen.append(dict(req.extra))
        self.requests.append(req)

        def ev(type_: str, **data: object) -> HollowEvent:
            return HollowEvent(type_, req.session_id, req.request_id, data)  # type: ignore[arg-type]

        if "slow" in req.prompt:
            while not self.release.is_set():  # noqa: ASYNC110
                await asyncio.sleep(0.02)
        if "deploy" in req.prompt:
            m = next(s for s in plan.visible_skills if s.name == "deploy-prod")
            d = await self.engine.evaluate(Stage.LOAD, req, m)
            if d.verdict is Verdict.PENDING:
                o = d.outcomes[0]
                yield ev(
                    "approval_requested",
                    approval_id=o.result.approval_id,
                    skill=m.name,
                    gate=o.gate,
                    reason=o.result.reason,
                )
            elif d.allowed:
                yield ev("skill_loaded", skill=m.name, principal=req.principal.subject)
        yield ev("text", text=f"echo: {req.prompt}")
        yield ev("done")


@dataclass
class Server:
    url: str
    adapter: FakeAdapter

    def client(self, user: str | None = None, roles: str = "") -> httpx.Client:
        headers = {"X-Dev-User": f"{user};{roles}"} if user else {}
        return httpx.Client(base_url=self.url, headers=headers, timeout=10)


@pytest.fixture
def approvals_cfg() -> dict:
    """Override per test module/test to change `approvals:` config (e.g. cooldown 0)."""
    return {"rerequest_cooldown_s": 0.0}


@pytest.fixture
def server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approvals_cfg: dict
) -> Iterator[Server]:
    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("HOLLOW_ALLOW_DEV_AUTH", "1")
    skills = tmp_path / "skills" / "deploy-prod"
    skills.mkdir(parents=True)
    (skills / "SKILL.md").write_text(SKILL)
    config = HollowConfig(
        workspace_root=tmp_path / "ws", approvals=ApprovalsConfig(**approvals_cfg)
    )
    registry = GateRegistry()
    registry.gate(
        "release_ok",
        on_deny="ask",
        message="release not approved",
        approvers=ApproverPolicy(roles=frozenset({"release-manager"}), min_level="director"),
    )(lambda ctx: False)
    stores = make_stores()
    engine = GateEngine(
        registry,
        stores.approvals,
        default_approvers=config.rbac.default_approvers.to_policy(),
        standing=stores.standing,
        approvals_config=config.approvals,
    )
    adapter = FakeAdapter(engine)
    host = AgentHost(
        config, stores, engine, None, adapter, sources=[LocalSkillSource(tmp_path / "skills")]
    )
    app = create_app(host=host, outbox_poll_s=0.05, sweep_interval_s=0.1)
    srv = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning", lifespan="on")
    )
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    deadline = time.time() + 10
    while not srv.started and time.time() < deadline:
        time.sleep(0.01)
    assert srv.started
    port = srv.servers[0].sockets[0].getsockname()[1]
    try:
        yield Server(f"http://127.0.0.1:{port}", adapter)
    finally:
        srv.should_exit = True
        t.join(timeout=10)


def wait_for(pred: Callable[[], bool], timeout: float = 5.0) -> None:
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return
        time.sleep(0.02)
    raise AssertionError("condition not met in time")
